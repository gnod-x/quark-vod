"""First-run setup and revisioned runtime configuration commands."""

from contextlib import contextmanager

from quark_vod.infrastructure.config import config, runtime_document
from quark_vod.infrastructure.config.runtime_document import RuntimeSettingsError
from quark_vod.infrastructure.storage import private


@contextmanager
def _edit():
    try:
        with private.locked(config.DATA_DIR) as directory:
            yield directory
    except private.TooLarge:
        raise RuntimeSettingsError("runtime_settings_invalid", 400) from None
    except (OSError, ValueError, RecursionError):
        raise RuntimeSettingsError() from None


def bootstrap_admin_token(token: str):
    cleaned = token.strip() if type(token) is str else ""
    if not runtime_document.valid_admin_token(cleaned):
        raise RuntimeSettingsError("invalid_admin_token", 400)
    with _edit() as directory:
        if config.get_admin_token() or private.exists(directory, runtime_document.ADMIN_FILE):
            raise RuntimeSettingsError("admin_already_configured", 409)
        private.write_bytes(
            directory,
            runtime_document.ADMIN_FILE,
            (cleaned + "\n").encode(),
            runtime_document.TOKEN_LIMIT,
            create_only=True,
        )
    return {"ok": True}


def snapshot():
    """Internal private document. The administration API uses a separate projection."""
    saved = config.saved_runtime()
    if saved is None:
        return {**config._ENV_RUNTIME_DEFAULTS, "schema": 1, "revision": 0, "source": "environment"}
    return {**saved, "source": "server"}


def _current(directory):
    saved = runtime_document.read(directory, config._ENV_RUNTIME_DEFAULTS)
    return saved if saved is not None else {**config._ENV_RUNTIME_DEFAULTS, "schema": 1, "revision": 0}


def _commit(directory, saved):
    # All mutations, including OAuth rotation and removal, must remain readable.
    checked = runtime_document.validate_stored(saved, config._ENV_RUNTIME_DEFAULTS)
    private.write_json(directory, runtime_document.SETTINGS_FILE, checked, runtime_document.MAX_BYTES)


def save_settings(value):
    """Return this commit's private snapshot for the application projection."""
    cleaned = runtime_document.validate_update_payload(value, config._ENV_RUNTIME_DEFAULTS)
    with _edit() as directory:
        saved = runtime_document.merge(_current(directory), cleaned)
        _commit(directory, saved)
        config.apply_runtime_settings()
    return {**saved, "source": "server"}


def save_official_oauth(
    *, access_token, refresh_token, expires_at="", device_id="", expected_credentials=None
):
    """Store OAuth credentials without ever returning them to the caller."""
    for value, maximum in ((access_token, 4096), (refresh_token, 4096), (expires_at, 64), (device_id, 256)):
        if type(value) is not str or len(value.strip()) > maximum:
            raise RuntimeSettingsError("oauth_invalid", 400)
    access_token = access_token.strip()
    refresh_token = refresh_token.strip()
    if not access_token or not refresh_token:
        raise RuntimeSettingsError("oauth_invalid", 400)
    with _edit() as directory:
        current = _current(directory)
        if expected_credentials is not None:
            actual = tuple(
                current.get(key, "")
                for key in (
                    "quark_official_access_token",
                    "quark_official_refresh_token",
                    "quark_official_device_id",
                )
            )
            if actual != expected_credentials:
                raise RuntimeSettingsError("runtime_settings_conflict", 409)
        next_revision = current["revision"] + 1
        saved = {
            **current,
            "revision": next_revision,
            "quark_official_access_token": access_token,
            "quark_official_refresh_token": refresh_token,
            "quark_official_access_token_expires_at": expires_at.strip(),
            "quark_official_device_id": device_id.strip(),
        }
        _commit(directory, saved)
        config.apply_runtime_settings()
    return {"revision": saved["revision"]}


def clear_official_oauth():
    with _edit() as directory:
        current = _current(directory)
        saved = {
            **current,
            "revision": current["revision"] + 1,
            "quark_official_access_token": "",
            "quark_official_refresh_token": "",
            "quark_official_access_token_expires_at": "",
            "quark_official_device_id": "",
        }
        _commit(directory, saved)
        config.apply_runtime_settings()
    return {"revision": saved["revision"]}
