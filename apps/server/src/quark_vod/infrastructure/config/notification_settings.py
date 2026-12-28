"""Private, shared notification settings. Public views never contain bot tokens."""

from contextlib import contextmanager
import math
import re
import time

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private

MAX_BYTES = 16384
_SETTINGS = "notification-settings.json"
_RATE = "notification-test-rate.json"
_LOCK = "notification-settings.lock"
_TEST_INTERVAL = 30
_TOKEN = re.compile(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,200}\Z")
_CHAT = re.compile(r"-?[1-9][0-9]{0,19}\Z")


class SettingsError(Exception):
    def __init__(self, code="notification_settings_unavailable", status=503, retry_after=None):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after


def invalid():
    raise SettingsError("notification_invalid_request", 400)


def parse_request(raw):
    try:
        return private.parse_json(raw, MAX_BYTES)
    except private.StateError:
        invalid()


def validate_update(value):
    if (
        type(value) is not dict
        or set(value) != {"revision", "viewing_enabled", "telegram"}
        or not private.revision_valid(value["revision"])
        or type(value["viewing_enabled"]) is not bool
    ):
        invalid()
    tg = value["telegram"]
    if (
        type(tg) is not dict
        or not {"enabled", "chat_id"} <= set(tg)
        or set(tg) - {"enabled", "chat_id", "bot_token", "clear_token"}
        or type(tg["enabled"]) is not bool
        or type(tg["chat_id"]) is not str
        or ("bot_token" in tg and type(tg["bot_token"]) is not str)
        or ("clear_token" in tg and type(tg["clear_token"]) is not bool)
    ):
        invalid()
    chat = tg["chat_id"]
    token = tg.get("bot_token", "")
    if (
        len(chat) > 21
        or (chat and not _CHAT.fullmatch(chat))
        or len(token) > 222
        or (token and not _TOKEN.fullmatch(token))
        or (token and tg.get("clear_token", False))
    ):
        invalid()
    if tg["enabled"] and not chat:
        invalid()
    return value


def validate_test(value):
    if type(value) is not dict or set(value) != {"revision"} or not private.revision_valid(value["revision"]):
        invalid()
    return value["revision"]


@contextmanager
def _profile_lock():
    try:
        with private.locked(config.DATA_DIR, _LOCK) as directory:
            yield directory
    except (OSError, ValueError, RecursionError):
        raise SettingsError() from None


def _load(directory):
    saved = private.read_json(directory, _SETTINGS, MAX_BYTES)
    if saved is None:
        token = config._secret("NOTIFY_TELEGRAM_BOT_TOKEN")
        chat = config._value("NOTIFY_TELEGRAM_CHAT_ID")
        return {
            "revision": 0,
            "source": "environment",
            "viewing_enabled": config._value("NOTIFY_VIEWING_ENABLED", "0") == "1",
            "telegram": {"enabled": bool(token and chat), "chat_id": chat, "bot_token": token},
        }
    try:
        if (
            type(saved) is not dict
            or set(saved) != {"schema", "revision", "viewing_enabled", "telegram"}
            or type(saved["schema"]) is not int
            or saved["schema"] != 1
            or not private.revision_valid(saved["revision"])
            or saved["revision"] < 1
        ):
            raise SettingsError()
        value = {key: saved[key] for key in ("revision", "viewing_enabled", "telegram")}
        validate_update(value)
        if set(saved["telegram"]) != {"enabled", "chat_id", "bot_token"}:
            raise SettingsError()
        if saved["telegram"]["enabled"] and not saved["telegram"]["bot_token"]:
            raise SettingsError()
    except SettingsError:
        raise SettingsError() from None
    return {**value, "source": "server"}


def _view(settings):
    tg = settings["telegram"]
    return {
        "revision": settings["revision"],
        "source": settings["source"],
        "viewing_enabled": settings["viewing_enabled"],
        "telegram": {
            "enabled": tg["enabled"],
            "configured": bool(tg["bot_token"] and tg["chat_id"]),
            "token_configured": bool(tg["bot_token"]),
            "chat_id": tg["chat_id"],
        },
    }


def get_settings():
    with _profile_lock() as directory:
        return _view(_load(directory))


def runtime_settings():
    """Internal delivery snapshot; intentionally includes the private token."""
    with _profile_lock() as directory:
        return _load(directory)


def update_settings(value):
    validate_update(value)
    with _profile_lock() as directory:
        current = _load(directory)
        if value["revision"] != current["revision"]:
            raise SettingsError("notification_revision_conflict", 409)
        tg = value["telegram"]
        token = "" if tg.get("clear_token") else tg.get("bot_token") or current["telegram"]["bot_token"]
        if (token and not _TOKEN.fullmatch(token)) or (tg["enabled"] and not token):
            invalid()
        if not private.revision_valid(current["revision"] + 1):
            raise SettingsError()
        saved = {
            "schema": 1,
            "revision": current["revision"] + 1,
            "viewing_enabled": value["viewing_enabled"],
            "telegram": {"enabled": tg["enabled"], "chat_id": tg["chat_id"], "bot_token": token},
        }
        private.write_json(directory, _SETTINGS, saved, MAX_BYTES)
        return _view({**saved, "source": "server"})


def reserve_test(revision):
    validate_test({"revision": revision})
    with _profile_lock() as directory:
        current = _load(directory)
        if revision != current["revision"]:
            raise SettingsError("notification_revision_conflict", 409)
        if current["source"] != "server":
            raise SettingsError("notification_not_saved", 409)
        tg = current["telegram"]
        if not tg["enabled"]:
            raise SettingsError("notification_disabled", 409)
        if not tg["bot_token"] or not tg["chat_id"]:
            raise SettingsError("notification_not_configured", 409)
        now = time.time()
        rate = private.read_json(directory, _RATE, MAX_BYTES)
        if rate is not None:
            if (
                type(rate) is not dict
                or set(rate) != {"last_test_at"}
                or type(rate["last_test_at"]) not in (int, float)
                or not math.isfinite(rate["last_test_at"])
                or rate["last_test_at"] < 0
            ):
                raise SettingsError()
            remaining = rate["last_test_at"] + _TEST_INTERVAL - now
            if remaining > 0:
                raise SettingsError("notification_rate_limited", 429, max(1, math.ceil(remaining)))
        # Reserve before networking; failures also consume the persistent cooldown.
        private.write_json(directory, _RATE, {"last_test_at": now}, MAX_BYTES)
        return dict(tg)
