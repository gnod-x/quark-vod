"""Private runtime setup, first-boot admin token bootstrap, and connection checks.

All secrets (admin token, OpenList password, TMDB API key, Jellyfin API key) are
stored only in 0600 files under DATA_DIR and are never returned in public views.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from quark_vod.infrastructure.http import api_http

MAX_BYTES = 32768
_MAX_TOKEN_BYTES = 1024
_ADMIN_TOKEN_FILE = "admin-token"
_SETTINGS_FILE = "runtime-settings.json"
_LOCK_FILE = "runtime-settings.lock"
_MISSING = object()
_SECRET_SENTINEL = "unreadable"


def _valid_admin_token(value):
    return (type(value) is str and 16 <= len(value) <= 256
            and all(0x21 <= ord(char) <= 0x7e for char in value))

_COMMON_FIELDS = {
    "openlist_api",
    "openlist_public",
    "openlist_admin_user",
    "openlist_admin_pass",
    "clear_openlist_pass",
    "quark_mount",
    "quark_play_mount",
    "quark_vod_root",
    "quark_play_root",
    "pending_base_url",
    "tmdb_api_key",
    "clear_tmdb_api_key",
    "jellyfin_enabled",
    "jellyfin_api_base",
    "jellyfin_public_url",
    "jellyfin_api_key",
    "clear_jellyfin_api_key",
    "ai_enabled",
    "ai_base_url",
    "ai_model",
    "ai_api_key",
    "clear_ai_api_key",
}
_PUT_FIELDS = {"revision"} | _COMMON_FIELDS
_STORED_FIELDS = {
    "schema",
    "revision",
    "openlist_api",
    "openlist_public",
    "openlist_admin_user",
    "openlist_admin_pass",
    "quark_mount",
    "quark_play_mount",
    "quark_vod_root",
    "quark_play_root",
    "pending_base_url",
    "tmdb_api_key",
    "jellyfin_enabled",
    "jellyfin_api_base",
    "jellyfin_public_url",
    "jellyfin_api_key",
}
_OPTIONAL_STORED_FIELDS = {
    "ai_enabled", "ai_base_url", "ai_model", "ai_api_key",
    "quark_official_access_token", "quark_official_refresh_token",
    "quark_official_access_token_expires_at", "quark_official_device_id",
}


class RuntimeSettingsError(Exception):
    """Safe API/persistence error whose code never leaks secrets or paths."""

    def __init__(self, code="runtime_settings_unavailable", status=503):
        super().__init__(code)
        self.code = code
        self.status = status


def _probe_json(response):
    raw = response.read(65537)
    if len(raw) > 65536:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _invalid(code="runtime_settings_invalid", status=400):
    raise RuntimeSettingsError(code, status)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def parse_json_bytes(raw: bytes, *, max_bytes: int = MAX_BYTES, error_code: str = "runtime_settings_invalid"):
    """Strictly parse a bounded UTF-8 JSON object without duplicate keys or NaN."""
    try:
        if len(raw) > max_bytes:
            _invalid(error_code)
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=lambda _v: (_ for _ in ()).throw(ValueError()),
        )
        if type(value) is not dict:
            _invalid(error_code)
        return value
    except RuntimeSettingsError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        _invalid(error_code)


def _revision_valid(value):
    return type(value) is int and 0 <= value < 2**53 - 1


def _private_file(fd):
    st = os.fstat(fd)
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or st.st_uid != os.geteuid()
        or stat.S_IMODE(st.st_mode) != 0o600
    ):
        raise RuntimeSettingsError("runtime_settings_unavailable", 503)


def _open_dir_readonly(path: str):
    """Open an existing directory safely with O_NOFOLLOW; return None if missing."""
    abs_path = os.path.abspath(path)
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in Path(abs_path).parts[1:]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError, OSError):
                os.close(fd)
                return None
            os.close(fd)
            fd = nxt
        st = os.fstat(fd)
        if st.st_mode & stat.S_IWOTH:
            os.close(fd)
            raise RuntimeSettingsError("runtime_settings_unavailable", 503)
        return fd
    except RuntimeSettingsError:
        raise
    except BaseException:
        os.close(fd)
        return None


def _ensure_dir_locked(path: str):
    abs_path = os.path.abspath(path)
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in Path(abs_path).parts[1:]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
        st = os.fstat(fd)
        if st.st_mode & stat.S_IWOTH:
            raise RuntimeSettingsError("runtime_settings_unavailable", 503)
        return fd
    except RuntimeSettingsError:
        os.close(fd)
        raise
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _locked(data_dir=None):
    from quark_vod.infrastructure.config import config

    target_dir = data_dir or config.DATA_DIR
    directory = lock = None
    try:
        directory = _ensure_dir_locked(target_dir)
        lock = os.open(
            _LOCK_FILE,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
        _private_file(lock)
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeSettingsError("runtime_settings_unavailable", 503)
                time.sleep(0.02)
        yield directory
    except RuntimeSettingsError:
        raise
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise RuntimeSettingsError("runtime_settings_unavailable", 503) from None
    finally:
        if lock is not None:
            os.close(lock)
        if directory is not None:
            os.close(directory)


def _read_regular_bytes(directory: int, name: str, max_bytes: int):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return _MISSING
    except OSError:
        raise RuntimeSettingsError("runtime_settings_unavailable", 503) from None
    with os.fdopen(fd, "rb") as stream:
        _private_file(stream.fileno())
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise RuntimeSettingsError("runtime_settings_unavailable", 503)
    return raw


def _write_atomic(directory: int, name: str, raw_bytes: bytes):
    temporary = "." + name + "." + secrets.token_hex(12)
    fd = None
    try:
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(raw_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _valid_http_url(value, *, optional=False):
    if type(value) is not str or len(value) > 512:
        _invalid()
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        if optional:
            return ""
        _invalid()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in cleaned):
        _invalid()
    parsed = urlsplit(cleaned)
    try:
        _ = parsed.port
    except ValueError:
        _invalid()
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        _invalid()
    return cleaned


def _valid_mount_path(value, *, optional=False, default_value=""):
    if type(value) is not str or len(value) > 256:
        _invalid()
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        if optional:
            return default_value
        _invalid()
    if (
        not cleaned.startswith("/")
        or cleaned == "/"
        or any(p in (".", "..") for p in cleaned.split("/"))
        or any(ord(c) < 32 or ord(c) == 127 for c in cleaned)
    ):
        _invalid()
    return cleaned


def _valid_text(value, maximum, *, allow_empty=True, single_line=True):
    if type(value) is not str or len(value) > maximum:
        _invalid()
    cleaned = value.strip()
    if not cleaned and not allow_empty:
        _invalid()
    if single_line and any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        _invalid()
    return cleaned


def _validate_stored_doc(saved):
    if (
        type(saved) is not dict
        or not _STORED_FIELDS <= set(saved)
        or set(saved) - (_STORED_FIELDS | _OPTIONAL_STORED_FIELDS)
        or type(saved.get("schema")) is not int
        or saved["schema"] != 1
        or not _revision_valid(saved.get("revision"))
        or saved["revision"] < 1
        or type(saved.get("jellyfin_enabled")) is not bool
        or ("ai_enabled" in saved and type(saved["ai_enabled"]) is not bool)
        or any(
            key in saved and (type(saved[key]) is not str or len(saved[key]) > 4096)
            for key in (
                "quark_official_access_token", "quark_official_refresh_token",
                "quark_official_access_token_expires_at", "quark_official_device_id",
            )
        )
    ):
        raise RuntimeSettingsError("runtime_settings_unavailable", 503)
    try:
        defaults = _environment_defaults()
        mount = _valid_mount_path(saved["quark_mount"])
        play_mount = _valid_mount_path(saved["quark_play_mount"])
        ai_enabled = saved.get("ai_enabled", defaults["ai_enabled"])
        return {
            "schema": 1,
            "revision": saved["revision"],
            "openlist_api": _valid_http_url(saved["openlist_api"]),
            "openlist_public": _valid_http_url(saved["openlist_public"]),
            "openlist_admin_user": _valid_text(saved["openlist_admin_user"], 128, allow_empty=False),
            "openlist_admin_pass": _valid_text(saved["openlist_admin_pass"], 512),
            "quark_mount": mount,
            "quark_play_mount": play_mount,
            "quark_vod_root": _valid_mount_path(saved["quark_vod_root"], optional=True, default_value=mount + "/点播"),
            "quark_play_root": _valid_mount_path(saved["quark_play_root"], optional=True, default_value=play_mount + "/点播"),
            "pending_base_url": _valid_http_url(saved["pending_base_url"]),
            "tmdb_api_key": _valid_text(saved["tmdb_api_key"], 256),
            "jellyfin_enabled": saved["jellyfin_enabled"],
            "jellyfin_api_base": _valid_http_url(saved["jellyfin_api_base"], optional=not saved["jellyfin_enabled"]),
            "jellyfin_public_url": _valid_http_url(saved["jellyfin_public_url"], optional=True),
            "jellyfin_api_key": _valid_text(saved["jellyfin_api_key"], 256),
            "ai_enabled": ai_enabled,
            "ai_base_url": _valid_http_url(
                saved.get("ai_base_url", defaults["ai_base_url"]), optional=not ai_enabled
            ),
            "ai_model": _valid_text(
                saved.get("ai_model", defaults["ai_model"]), 128, allow_empty=not ai_enabled
            ),
            "ai_api_key": _valid_text(saved.get("ai_api_key", ""), 512),
            "quark_official_access_token": _valid_text(
                saved.get("quark_official_access_token", defaults["quark_official_access_token"]), 4096
            ),
            "quark_official_refresh_token": _valid_text(
                saved.get("quark_official_refresh_token", defaults["quark_official_refresh_token"]), 4096
            ),
            "quark_official_access_token_expires_at": _valid_text(
                saved.get("quark_official_access_token_expires_at", defaults["quark_official_access_token_expires_at"]), 64
            ),
            "quark_official_device_id": _valid_text(
                saved.get("quark_official_device_id", defaults["quark_official_device_id"]), 256
            ),
        }
    except RuntimeSettingsError:
        raise RuntimeSettingsError("runtime_settings_unavailable", 503) from None


def read_bootstrapped_admin_token(data_dir=None) -> str:
    """Strictly read-only read of DATA_DIR/admin-token; returns '' when absent/invalid."""
    from quark_vod.infrastructure.config import config

    target_dir = data_dir or config.DATA_DIR
    if not os.path.lexists(os.path.join(os.path.abspath(target_dir), _ADMIN_TOKEN_FILE)):
        return ""
    directory = None
    try:
        directory = _open_dir_readonly(target_dir)
        if directory is None:
            return ""
        raw = _read_regular_bytes(directory, _ADMIN_TOKEN_FILE, _MAX_TOKEN_BYTES)
        if raw is _MISSING:
            return ""
        token = raw.decode("utf-8", errors="strict").strip()
    except (RuntimeSettingsError, UnicodeError, OSError):
        return ""
    finally:
        if directory is not None:
            os.close(directory)
    if not _valid_admin_token(token):
        return ""
    return token


def bootstrap_admin_token(token: str, data_dir=None):
    """Persist the initial operator admin token once if none is configured."""
    if type(token) is not str:
        _invalid("invalid_admin_token")
    cleaned = token.strip()
    if not _valid_admin_token(cleaned):
        _invalid("invalid_admin_token")

    from quark_vod.infrastructure.config import config

    with _locked(data_dir) as directory:
        # Check existing secret or any pre-existing token file via dir_fd (even symlink/unreadable)
        if config.get_admin_token():
            raise RuntimeSettingsError("admin_already_configured", 409)
        try:
            existing_fd = os.open(
                _ADMIN_TOKEN_FILE,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=directory,
            )
        except FileNotFoundError:
            existing_fd = None
        except OSError:
            raise RuntimeSettingsError("admin_already_configured", 409) from None
        if existing_fd is not None:
            os.close(existing_fd)
            raise RuntimeSettingsError("admin_already_configured", 409)
        _write_atomic(directory, _ADMIN_TOKEN_FILE, (cleaned + "\n").encode("utf-8"))
        config.refresh_admin_token()
    return {"ok": True}


def read_saved_readonly(data_dir=None):
    """Strictly read-only load of runtime-settings.json; returns None when absent."""
    from quark_vod.infrastructure.config import config

    target_dir = data_dir or config.DATA_DIR
    settings_path = os.path.join(os.path.abspath(target_dir), _SETTINGS_FILE)
    if not os.path.lexists(settings_path):
        return None
    directory = _open_dir_readonly(target_dir)
    if directory is None:
        raise RuntimeSettingsError("runtime_settings_unavailable", 503)
    try:
        raw = _read_regular_bytes(directory, _SETTINGS_FILE, MAX_BYTES)
        if raw is _MISSING:
            return None
        parsed = parse_json_bytes(raw, max_bytes=MAX_BYTES, error_code="runtime_settings_unavailable")
        return _validate_stored_doc(parsed)
    finally:
        os.close(directory)


def _environment_defaults():
    from quark_vod.infrastructure.config import config

    defaults = getattr(config, "_ENV_RUNTIME_DEFAULTS", {})
    return {
        "schema": 1,
        "revision": 0,
        "source": "environment",
        "openlist_api": defaults.get("openlist_api", config.OPENLIST_API),
        "openlist_public": defaults.get("openlist_public", config.OPENLIST_PUBLIC),
        "openlist_admin_user": defaults.get("openlist_admin_user", config.OPENLIST_ADMIN_USER),
        "openlist_admin_pass": defaults.get("openlist_admin_pass", config.OPENLIST_ADMIN_PASS),
        "quark_mount": defaults.get("quark_mount", config.QUARK_MOUNT),
        "quark_play_mount": defaults.get("quark_play_mount", config.QUARK_PLAY_MOUNT),
        "quark_vod_root": defaults.get("quark_vod_root", config.QUARK_VOD_ROOT),
        "quark_play_root": defaults.get("quark_play_root", config.QUARK_PLAY_ROOT),
        "pending_base_url": defaults.get("pending_base_url", config.PENDING_BASE_URL),
        "tmdb_api_key": defaults.get("tmdb_api_key", config._secret("TMDB_API_KEY")),
        "jellyfin_enabled": bool(defaults.get("jellyfin_enabled", config.VOD_JELLYFIN_ENABLED)),
        "jellyfin_api_base": defaults.get("jellyfin_api_base", config.JELLYFIN2_API),
        "jellyfin_public_url": defaults.get("jellyfin_public_url", config._value("VOD_JELLYFIN_PUBLIC_URL")),
        "jellyfin_api_key": defaults.get("jellyfin_api_key", config._secret("JELLYFIN2_KEY")),
        "ai_enabled": bool(defaults.get("ai_enabled", config.AI_PARSE_ENABLED)),
        "ai_base_url": defaults.get("ai_base_url", config.AI_PARSE_BASE_URL),
        "ai_model": defaults.get("ai_model", config.AI_PARSE_MODEL),
        "ai_api_key": defaults.get("ai_api_key", ""),
        "quark_official_access_token": defaults.get("quark_official_access_token", getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "")),
        "quark_official_refresh_token": defaults.get("quark_official_refresh_token", getattr(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "")),
        "quark_official_access_token_expires_at": defaults.get("quark_official_access_token_expires_at", ""),
        "quark_official_device_id": defaults.get("quark_official_device_id", ""),
    }


def _load(directory: int):
    raw = _read_regular_bytes(directory, _SETTINGS_FILE, MAX_BYTES)
    if raw is _MISSING:
        return _environment_defaults()
    parsed = parse_json_bytes(raw, max_bytes=MAX_BYTES, error_code="runtime_settings_unavailable")
    return {**_validate_stored_doc(parsed), "source": "server"}


def _has_env_ai_token() -> bool:
    from quark_vod.infrastructure.config import config

    try:
        return bool(config.load_cliproxy_token())
    except Exception:
        return False


def _tmdb_key_configured(doc) -> bool:
    """Use the same credential resolver as TMDB requests, returning a flag only."""
    if bool(doc.get("tmdb_api_key")):
        return True
    try:
        from quark_vod.integrations.hometheater import tmdb_populate

        return bool(tmdb_populate.read_tmdb_key())
    except Exception:
        return False


def _project_public(doc):
    from quark_vod.infrastructure.config import config
    from quark_vod.engine.search import search_plugins

    try:
        cookie_configured = bool(config.get_quark_cookie())
    except ValueError:
        cookie_configured = False
    reg_status = search_plugins.get_registry().status(refresh=True)
    enabled_count = int(reg_status.get("enabled_count") or 0)
    openlist_pass_ok = bool(doc["openlist_admin_pass"])
    tmdb_ok = _tmdb_key_configured(doc)
    jellyfin_key_ok = bool(doc["jellyfin_api_key"])
    ai_enabled = bool(doc.get("ai_enabled"))
    ai_base_url = doc.get("ai_base_url", "")
    ai_model = doc.get("ai_model", "")
    ai_key_ok = bool(doc.get("ai_api_key")) or _has_env_ai_token()
    oauth_token_ok = bool(doc.get("quark_official_access_token") or config.QUARK_OFFICIAL_ACCESS_TOKEN)
    openlist_ok = bool(doc["openlist_api"] and doc["openlist_admin_user"] and openlist_pass_ok)
    search_ok = enabled_count > 0
    jellyfin_ok = bool(doc["jellyfin_enabled"] and doc["jellyfin_api_base"] and jellyfin_key_ok)
    ai_ok = bool(ai_enabled and ai_base_url and ai_model)
    return {
        "revision": doc["revision"],
        "source": doc["source"],
        "openlist_api": doc["openlist_api"],
        "openlist_public": doc["openlist_public"],
        "openlist_admin_user": doc["openlist_admin_user"],
        "quark_mount": doc["quark_mount"],
        "quark_play_mount": doc["quark_play_mount"],
        "quark_vod_root": doc["quark_vod_root"],
        "quark_play_root": doc["quark_play_root"],
        "pending_base_url": doc["pending_base_url"],
        "jellyfin_enabled": doc["jellyfin_enabled"],
        "jellyfin_api_base": doc["jellyfin_api_base"],
        "jellyfin_public_url": doc["jellyfin_public_url"],
        "ai_enabled": ai_enabled,
        "ai_base_url": ai_base_url,
        "ai_model": ai_model,
        "secrets": {
            "openlist_pass_configured": openlist_pass_ok,
            "quark_cookie_configured": cookie_configured,
            "tmdb_key_configured": tmdb_ok,
            "jellyfin_key_configured": jellyfin_key_ok,
            "ai_key_configured": ai_key_ok,
            "quark_official_configured": oauth_token_ok,
            "quark_official_token_source": getattr(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "none"),
        },
        "readiness": {
            "openlist_configured": openlist_ok,
            "quark_cookie_configured": cookie_configured,
            "search_sources_configured": search_ok,
            "search_enabled_count": enabled_count,
            "tmdb_configured": tmdb_ok,
            "jellyfin_configured": jellyfin_ok,
            "ai_configured": ai_ok,
            "core_ready": bool(openlist_ok and cookie_configured and search_ok),
        },
    }


def public_view():
    """Return non-secret runtime settings and readiness flags without touching network."""
    saved = read_saved_readonly()
    doc = {**saved, "source": "server"} if saved is not None else _environment_defaults()
    return _project_public(doc)


def _merge_secret(new_val, clear_flag, existing):
    if new_val is not None and type(new_val) is not str:
        _invalid()
    if clear_flag is not None and type(clear_flag) is not bool:
        _invalid()
    cleaned = _valid_text(new_val or "", 512)
    if cleaned and clear_flag:
        _invalid()
    if clear_flag:
        return ""
    return cleaned or existing


def validate_update_payload(value):
    if (
        type(value) is not dict
        or not {"revision"} <= set(value)
        or set(value) - _PUT_FIELDS
        or not _revision_valid(value.get("revision"))
    ):
        _invalid()
    jellyfin_enabled = value.get("jellyfin_enabled", False)
    if type(jellyfin_enabled) is not bool:
        _invalid()
    current_defaults = _environment_defaults()
    ai_enabled = value.get("ai_enabled", current_defaults["ai_enabled"])
    if type(ai_enabled) is not bool:
        _invalid()
    mount = _valid_mount_path(value.get("quark_mount", current_defaults["quark_mount"]))
    play_mount = _valid_mount_path(value.get("quark_play_mount", current_defaults["quark_play_mount"]))
    return {
        "revision": value["revision"],
        "openlist_api": _valid_http_url(value.get("openlist_api", current_defaults["openlist_api"])),
        "openlist_public": _valid_http_url(value.get("openlist_public", current_defaults["openlist_public"])),
        "openlist_admin_user": _valid_text(
            value.get("openlist_admin_user", current_defaults["openlist_admin_user"]), 128, allow_empty=False
        ),
        "openlist_admin_pass": value.get("openlist_admin_pass", ""),
        "clear_openlist_pass": value.get("clear_openlist_pass", False),
        "quark_mount": mount,
        "quark_play_mount": play_mount,
        "quark_vod_root": _valid_mount_path(
            value.get("quark_vod_root", ""), optional=True, default_value=mount + "/点播"
        ),
        "quark_play_root": _valid_mount_path(
            value.get("quark_play_root", ""), optional=True, default_value=play_mount + "/点播"
        ),
        "pending_base_url": _valid_http_url(value.get("pending_base_url", current_defaults["pending_base_url"])),
        "tmdb_api_key": value.get("tmdb_api_key", ""),
        "clear_tmdb_api_key": value.get("clear_tmdb_api_key", False),
        "jellyfin_enabled": jellyfin_enabled,
        "jellyfin_api_base": _valid_http_url(
            value.get("jellyfin_api_base", ""), optional=not jellyfin_enabled
        ),
        "jellyfin_public_url": _valid_http_url(value.get("jellyfin_public_url", ""), optional=True),
        "jellyfin_api_key": value.get("jellyfin_api_key", ""),
        "clear_jellyfin_api_key": value.get("clear_jellyfin_api_key", False),
        "ai_enabled": ai_enabled,
        "ai_base_url": _valid_http_url(
            value.get("ai_base_url", current_defaults["ai_base_url"]), optional=not ai_enabled
        ),
        "ai_model": _valid_text(
            value.get("ai_model", current_defaults["ai_model"]), 128, allow_empty=not ai_enabled
        ),
        "ai_api_key": value.get("ai_api_key", ""),
        "clear_ai_api_key": value.get("clear_ai_api_key", False),
    }


def update_settings(value):
    """Compare-and-swap update for core/cinema runtime settings, hot-applied immediately."""
    cleaned = validate_update_payload(value)
    from quark_vod.infrastructure.config import config
    from quark_vod.application.playback import server

    with _locked() as directory:
        current = _load(directory)
        if cleaned["revision"] != current["revision"]:
            raise RuntimeSettingsError("runtime_settings_conflict", 409)
        next_revision = current["revision"] + 1
        if not _revision_valid(next_revision):
            raise RuntimeSettingsError("runtime_settings_unavailable", 503)
        saved = {
            "schema": 1,
            "revision": next_revision,
            "openlist_api": cleaned["openlist_api"],
            "openlist_public": cleaned["openlist_public"],
            "openlist_admin_user": cleaned["openlist_admin_user"],
            "openlist_admin_pass": _merge_secret(
                cleaned["openlist_admin_pass"], cleaned["clear_openlist_pass"], current["openlist_admin_pass"]
            ),
            "quark_mount": cleaned["quark_mount"],
            "quark_play_mount": cleaned["quark_play_mount"],
            "quark_vod_root": cleaned["quark_vod_root"],
            "quark_play_root": cleaned["quark_play_root"],
            "pending_base_url": cleaned["pending_base_url"],
            "tmdb_api_key": _merge_secret(
                cleaned["tmdb_api_key"], cleaned["clear_tmdb_api_key"], current["tmdb_api_key"]
            ),
            "jellyfin_enabled": cleaned["jellyfin_enabled"],
            "jellyfin_api_base": cleaned["jellyfin_api_base"],
            "jellyfin_public_url": cleaned["jellyfin_public_url"],
            "jellyfin_api_key": _merge_secret(
                cleaned["jellyfin_api_key"], cleaned["clear_jellyfin_api_key"], current["jellyfin_api_key"]
            ),
            "ai_enabled": cleaned["ai_enabled"],
            "ai_base_url": cleaned["ai_base_url"],
            "ai_model": cleaned["ai_model"],
            "ai_api_key": _merge_secret(
                cleaned["ai_api_key"], cleaned["clear_ai_api_key"], current.get("ai_api_key", "")
            ),
            "quark_official_access_token": current.get("quark_official_access_token", ""),
            "quark_official_refresh_token": current.get("quark_official_refresh_token", ""),
            "quark_official_access_token_expires_at": current.get("quark_official_access_token_expires_at", ""),
            "quark_official_device_id": current.get("quark_official_device_id", ""),
        }
        raw_bytes = (json.dumps(saved, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(raw_bytes) > MAX_BYTES:
            _invalid("runtime_settings_invalid")
        _write_atomic(directory, _SETTINGS_FILE, raw_bytes)
    config.apply_runtime_settings()
    server.reset_clients()
    return _project_public({**saved, "source": "server"})


def save_official_oauth(*, access_token, refresh_token, expires_at="", device_id="",
                        expected_credentials=None):
    """Store OAuth credentials without ever returning them to the caller."""
    for value, maximum in ((access_token, 4096), (refresh_token, 4096), (expires_at, 64), (device_id, 256)):
        if type(value) is not str or len(value.strip()) > maximum:
            _invalid("oauth_invalid")
    access_token = access_token.strip()
    refresh_token = refresh_token.strip()
    if not access_token or not refresh_token:
        _invalid("oauth_invalid")
    from quark_vod.infrastructure.config import config
    with _locked() as directory:
        current = _load(directory)
        if expected_credentials is not None:
            actual = tuple(current.get(key, "") for key in (
                "quark_official_access_token", "quark_official_refresh_token",
                "quark_official_device_id",
            ))
            if actual != expected_credentials:
                raise RuntimeSettingsError("runtime_settings_conflict", 409)
        next_revision = current["revision"] + 1
        saved = {**current, "revision": next_revision,
                 "quark_official_access_token": access_token,
                 "quark_official_refresh_token": refresh_token,
                 "quark_official_access_token_expires_at": expires_at.strip(),
                 "quark_official_device_id": device_id.strip()}
        saved.pop("source", None)
        raw = (json.dumps(saved, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if len(raw) > MAX_BYTES:
            _invalid("runtime_settings_invalid")
        _write_atomic(directory, _SETTINGS_FILE, raw)
    config.apply_runtime_settings()
    return _project_public({**saved, "source": "server"})


def clear_official_oauth():
    from quark_vod.infrastructure.config import config
    with _locked() as directory:
        current = _load(directory)
        saved = {**current, "revision": current["revision"] + 1,
                 "quark_official_access_token": "", "quark_official_refresh_token": "",
                 "quark_official_access_token_expires_at": "", "quark_official_device_id": ""}
        saved.pop("source", None)
        _write_atomic(directory, _SETTINGS_FILE, (json.dumps(saved, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
    config.apply_runtime_settings()
    return _project_public({**saved, "source": "server"})


def check_quark_cookie():
    """Explicit checks still obey the managed drive's admission and lease."""
    from quark_vod.engine.drives.drives import DriveError, driver_for_row
    from quark_vod.engine.drives.drive_plugins import DrivePluginError, operation
    try:
        transfer = driver_for_row({"pan_type": "quark"})
        with operation(transfer):
            return transfer.drive.check_cookie_alive()
    except (DriveError, DrivePluginError):
        return False, "夸克驱动未接单，请先恢复接单再检测"


def _test_quark_connections(transfer):
    from quark_vod.infrastructure.config import config
    from quark_vod.integrations.openlist.openlist_client import OpenListClient, OpenListError

    if not config.OPENLIST_API or not config.OPENLIST_ADMIN_PASS:
        openlist_result = {"ok": False, "detail": "请先配置 OpenList 地址与管理员密码"}
    else:
        try:
            ol = OpenListClient(
                base=config.OPENLIST_API,
                user=config.OPENLIST_ADMIN_USER,
                password=config.OPENLIST_ADMIN_PASS,
            )
            entries = ol.list(config.QUARK_MOUNT)
            if isinstance(entries, list):
                openlist_result = {"ok": True, "detail": f"登录正常，挂载目录可读（{len(entries)} 项）"}
            else:
                openlist_result = {"ok": True, "detail": "OpenList 登录与挂载检查通过"}
        except OpenListError as exc:
            msg = str(exc)
            openlist_result = {"ok": False, "detail": "OpenList 验证失败：" + msg[:60]}
        except Exception as exc:
            openlist_result = {"ok": False, "detail": f"OpenList 连接失败（{type(exc).__name__}）"}

    cookie = ""
    try:
        cookie = config.get_quark_cookie()
    except ValueError:
        pass
    if not cookie:
        quark_result = {"ok": False, "detail": "尚未配置夸克 Cookie"}
    else:
        try:
            alive, status_msg = transfer.drive.check_cookie_alive()
            quark_result = {"ok": bool(alive), "detail": "有效" if alive else (str(status_msg)[:60] or "Cookie 已失效")}
        except Exception as exc:
            quark_result = {"ok": False, "detail": f"夸克校验异常（{type(exc).__name__}）"}

    return openlist_result, quark_result


def test_connections():
    """Explicit read-only connectivity check for OpenList, Quark Cookie, search and Jellyfin."""
    from quark_vod.infrastructure.config import config
    from quark_vod.engine.search import search_plugins
    from quark_vod.engine.drives.drives import DriveError, driver_for_row
    from quark_vod.engine.drives.drive_plugins import DrivePluginError, operation

    openlist_result = {"ok": False, "detail": "夸克驱动未接单，未检测挂载"}
    quark_result = {"ok": False, "detail": "夸克驱动未接单，请先恢复接单再检测"}
    try:
        transfer = driver_for_row({"pan_type": "quark"})
        with operation(transfer):
            openlist_result, quark_result = _test_quark_connections(transfer)
    except (DriveError, DrivePluginError):
        pass

    if not config.VOD_JELLYFIN_ENABLED:
        jellyfin_result = {"enabled": False, "ok": True, "detail": "未启用（独立点播模式）"}
    elif not config.JELLYFIN2_API:
        jellyfin_result = {"enabled": True, "ok": False, "detail": "未配置 Jellyfin 地址"}
    else:
        key = config.get_jellyfin2_key()
        try:
            endpoint = "/System/Info" if key else "/System/Info/Public"
            req = urllib.request.Request(config.JELLYFIN2_API + endpoint)
            if key:
                req.add_header("Authorization", f'MediaBrowser Token="{key}"')
            with api_http.urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    body = _probe_json(resp)
                    valid_server = (body is not None and isinstance(body.get("Id"), str)
                                    and isinstance(body.get("Version"), str)
                                    and bool(body["Id"].strip()) and bool(body["Version"].strip()))
                    jellyfin_result = {
                        "enabled": True,
                        "ok": bool(key) and valid_server,
                        "detail": ("Jellyfin 连接与密钥有效" if key and valid_server
                                   else "服务可达，但尚未填写 API Key" if not key
                                   else "Jellyfin 响应格式无效"),
                    }
                else:
                    jellyfin_result = {"enabled": True, "ok": False, "detail": f"HTTP {resp.status}"}
        except urllib.error.HTTPError as exc:
            jellyfin_result = {"enabled": True, "ok": False, "detail": f"HTTP {exc.code}"}
        except Exception as exc:
            jellyfin_result = {"enabled": True, "ok": False, "detail": f"连接失败（{type(exc).__name__}）"}

    reg_status = search_plugins.get_registry().status(refresh=True)
    enabled_nodes = int(reg_status.get("enabled_count") or 0)
    search_result = {
        "ok": enabled_nodes > 0,
        "enabled_count": enabled_nodes,
        "detail": f"已启用 {enabled_nodes} 个搜索节点" if enabled_nodes > 0 else "尚未启用搜索源，请前往搜索源配置",
    }

    if not config.AI_PARSE_ENABLED:
        ai_result = {"enabled": False, "ok": True, "detail": "未启用（使用拼音与规则检索）"}
    elif not config.AI_PARSE_BASE_URL or not config.AI_PARSE_MODEL:
        ai_result = {"enabled": True, "ok": False, "detail": "请先填写 AI 接口地址与模型名称"}
    else:
        try:
            ai_tok = config.load_cliproxy_token()
        except ValueError:
            ai_tok = ""
        try:
            req = urllib.request.Request(config.AI_PARSE_BASE_URL.rstrip("/") + "/models")
            if ai_tok:
                req.add_header("Authorization", f"Bearer {ai_tok}")
            with api_http.urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    body = _probe_json(resp)
                    models = body.get("data") if body is not None else None
                    valid_models = (isinstance(models, list) and bool(models)
                                    and all(isinstance(row, dict) and isinstance(row.get("id"), str)
                                            and bool(row["id"].strip()) for row in models))
                    model_listed = valid_models and any(
                        row["id"] == config.AI_PARSE_MODEL for row in models
                    )
                    ai_result = {
                        "enabled": True,
                        "ok": valid_models,
                        "model_listed": model_listed,
                        "detail": (f"AI 接口可达（模型: {config.AI_PARSE_MODEL[:32]}）"
                                   if model_listed else "AI 接口可达；配置模型未列出，调用能力待验证"
                                   if valid_models else "AI 接口响应格式无效"),
                    }
                else:
                    ai_result = {"enabled": True, "ok": False, "detail": f"HTTP {resp.status}"}
        except urllib.error.HTTPError as exc:
            ai_result = {"enabled": True, "ok": False, "detail": f"HTTP {exc.code}"}
        except Exception as exc:
            ai_result = {"enabled": True, "ok": False, "detail": f"连接失败（{type(exc).__name__}）"}

    return {
        "openlist": openlist_result,
        "quark": quark_result,
        "jellyfin": jellyfin_result,
        "search": search_result,
        "ai": ai_result,
        "ok": bool(openlist_result["ok"] and quark_result["ok"] and search_result["ok"]),
    }
