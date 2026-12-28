"""Runtime configuration file format and read-only startup access.

All dependencies, including defaults and the state directory, are explicit.
Importing the schema never imports the environment or the application.
"""

from urllib.parse import urlsplit

from quark_vod.infrastructure.storage import private

MAX_BYTES = 32768
TOKEN_LIMIT = 1024
ADMIN_FILE = "admin-token"
SETTINGS_FILE = "runtime-settings.json"


def valid_admin_token(value):
    return type(value) is str and 16 <= len(value) <= 256 and all(0x21 <= ord(char) <= 0x7E for char in value)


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
    "ai_enabled",
    "ai_base_url",
    "ai_model",
    "ai_api_key",
    "quark_official_access_token",
    "quark_official_refresh_token",
    "quark_official_access_token_expires_at",
    "quark_official_device_id",
}


class RuntimeSettingsError(Exception):
    """Safe API/persistence error whose code never leaks secrets or paths."""

    def __init__(self, code="runtime_settings_unavailable", status=503):
        super().__init__(code)
        self.code = code
        self.status = status


def _invalid(code="runtime_settings_invalid", status=400):
    raise RuntimeSettingsError(code, status)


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
    try:
        parsed = urlsplit(cleaned)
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


def validate_stored(saved, defaults):
    if (
        type(saved) is not dict
        or not _STORED_FIELDS <= set(saved)
        or set(saved) - (_STORED_FIELDS | _OPTIONAL_STORED_FIELDS)
        or type(saved.get("schema")) is not int
        or saved["schema"] != 1
        or not private.revision_valid(saved.get("revision"))
        or saved["revision"] < 1
        or type(saved.get("jellyfin_enabled")) is not bool
        or ("ai_enabled" in saved and type(saved["ai_enabled"]) is not bool)
        or any(
            key in saved and (type(saved[key]) is not str or len(saved[key]) > 4096)
            for key in (
                "quark_official_access_token",
                "quark_official_refresh_token",
                "quark_official_access_token_expires_at",
                "quark_official_device_id",
            )
        )
    ):
        raise RuntimeSettingsError("runtime_settings_unavailable", 503)
    try:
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
            "quark_vod_root": _valid_mount_path(
                saved["quark_vod_root"], optional=True, default_value=mount + "/点播"
            ),
            "quark_play_root": _valid_mount_path(
                saved["quark_play_root"], optional=True, default_value=play_mount + "/点播"
            ),
            "pending_base_url": _valid_http_url(saved["pending_base_url"]),
            "tmdb_api_key": _valid_text(saved["tmdb_api_key"], 256),
            "jellyfin_enabled": saved["jellyfin_enabled"],
            "jellyfin_api_base": _valid_http_url(
                saved["jellyfin_api_base"], optional=not saved["jellyfin_enabled"]
            ),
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
                saved.get(
                    "quark_official_access_token_expires_at",
                    defaults["quark_official_access_token_expires_at"],
                ),
                64,
            ),
            "quark_official_device_id": _valid_text(
                saved.get("quark_official_device_id", defaults["quark_official_device_id"]), 256
            ),
        }
    except RuntimeSettingsError:
        raise RuntimeSettingsError("runtime_settings_unavailable", 503) from None


def _merge_secret(new_val, clear_flag, existing, limit):
    if new_val is not None and type(new_val) is not str:
        _invalid()
    if clear_flag is not None and type(clear_flag) is not bool:
        _invalid()
    cleaned = _valid_text(new_val or "", limit)
    if cleaned and clear_flag:
        _invalid()
    if clear_flag:
        return ""
    return cleaned or existing


def validate_update_payload(value, current_defaults):
    if (
        type(value) is not dict
        or not {"revision"} <= set(value)
        or set(value) - _PUT_FIELDS
        or not private.revision_valid(value.get("revision"))
    ):
        _invalid()
    jellyfin_enabled = value.get("jellyfin_enabled", False)
    if type(jellyfin_enabled) is not bool:
        _invalid()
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
        "pending_base_url": _valid_http_url(
            value.get("pending_base_url", current_defaults["pending_base_url"])
        ),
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


def merge(current, cleaned):
    """Resolve write-only fields only against the reread, locked generation."""
    if cleaned["revision"] != current["revision"]:
        raise RuntimeSettingsError("runtime_settings_conflict", 409)
    saved = {**current, **cleaned, "revision": current["revision"] + 1}
    for key, clear, limit in (
        ("openlist_admin_pass", "clear_openlist_pass", 512),
        ("tmdb_api_key", "clear_tmdb_api_key", 256),
        ("jellyfin_api_key", "clear_jellyfin_api_key", 256),
        ("ai_api_key", "clear_ai_api_key", 512),
    ):
        saved[key] = _merge_secret(cleaned[key], saved.pop(clear), current.get(key, ""), limit)
    return saved


def read_admin_token(data_dir):
    try:
        with private.directory(data_dir) as directory:
            if directory is None:
                return ""
            raw = private.read_bytes(directory, ADMIN_FILE, TOKEN_LIMIT)
            token = raw.decode().strip() if raw is not None else ""
        return token if valid_admin_token(token) else ""
    except (OSError, UnicodeError):
        return ""


def read(directory, defaults):
    try:
        value = private.read_json(directory, SETTINGS_FILE, MAX_BYTES)
        return None if value is None else validate_stored(value, defaults)
    except private.StateError:
        raise RuntimeSettingsError() from None


def read_saved(data_dir, defaults):
    try:
        with private.directory(data_dir) as directory:
            return None if directory is None else read(directory, defaults)
    except private.StateError:
        raise RuntimeSettingsError() from None
