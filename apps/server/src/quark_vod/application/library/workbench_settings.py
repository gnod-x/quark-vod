"""Revisioned, non-secret integration preferences, frozen once per worker task."""
import copy
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from quark_vod.infrastructure.config import config, automation_settings as store
from quark_vod.application.library.workbench_library import WorkbenchError

FILENAME = "workbench-settings.json"
FIELDS = {"revision", "rss_url", "douban_feeds", "telegram_allowed_chat_ids", "wecom_corp_id", "integrations"}
LINKS = {"jellyfin_href", "cinema_href", "iptv_href", "danmaku_href"}
VALUE_FIELDS = {"VOD_HOST_RSS_URL": "rss_url", "DOUBAN_WATCHLIST_RSS": "douban_feeds",
                "TELEGRAM_ALLOWED_CHAT_IDS": "telegram_allowed_chat_ids", "WECHAT_CORP_ID": "wecom_corp_id"}


def _invalid(code="workbench_settings_invalid", status=400):
    raise WorkbenchError(code, status)


def _text(value, maximum):
    if type(value) is not str or len(value) > maximum or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _invalid()
    return value


def _href(value):
    _text(value, 512)
    if value and (not value.startswith("/") or value.startswith("//") or "\\" in value
                  or any(c in value for c in "?#%") or any(p in (".", "..") for p in value.split("/"))
                  or not re.fullmatch(r"/[A-Za-z0-9_./-]*", value)):
        _invalid()
    return value


def _rss(value):
    _text(value, 2048)
    if not value:
        return value
    try:
        p = urlsplit(value)
        hosts = {x.strip().lower() for x in config._value("VOD_WEB_FEED_HOSTS", "kkpans.com,www.kkpans.com").split(",") if x.strip()}
        # An existing explicitly configured feed can be edited on its own origin.
        prior = urlsplit(config._value("VOD_HOST_RSS_URL", ""))
        if prior.scheme == "https" and prior.hostname:
            hosts.add(prior.hostname.lower())
        if p.scheme != "https" or p.hostname not in hosts or p.port not in (None, 443) or p.username is not None or p.password is not None or p.query or p.fragment:
            _invalid("workbench_feed_origin_not_allowed")
        if p.hostname in {"localhost"} or p.hostname.endswith((".local", ".internal", ".localhost")):
            _invalid()
        try:
            ipaddress.ip_address(p.hostname)
        except ValueError:
            pass
        else:
            _invalid()
    except (ValueError, AttributeError):
        _invalid()
    return value


def validate(value):
    if type(value) is not dict or set(value) != FIELDS or not store.revision_valid(value["revision"]):
        _invalid()
    result = copy.deepcopy(value)
    result["rss_url"] = _rss(value["rss_url"])
    feeds = value["douban_feeds"]
    if type(feeds) is not list or len(feeds) > 10 or any(type(x) is not str for x in feeds) or len(set(feeds)) != len(feeds):
        _invalid()
    from quark_vod.integrations.hometheater.douban_watchlist_sync import validate_feed
    for feed in feeds:
        _text(feed, 2048)
        try:
            validate_feed(feed)
        except ValueError:
            _invalid("workbench_douban_feed_invalid")
    chats = value["telegram_allowed_chat_ids"]
    if type(chats) is not list or len(chats) > 50 or any(type(x) is not str or not re.fullmatch(r"-?[1-9][0-9]{0,19}", x) for x in chats) or len(set(chats)) != len(chats):
        _invalid()
    corp = _text(value["wecom_corp_id"], 128)
    if corp and not re.fullmatch(r"[A-Za-z0-9_-]+", corp):
        _invalid()
    links = value["integrations"]
    if type(links) is not dict or set(links) != LINKS:
        _invalid()
    for href in links.values():
        _href(href)
    return result


def _environment_defaults():
    raw = config._value("DOUBAN_WATCHLIST_RSS", "")
    try:
        feeds = json.loads(raw) if raw.startswith("[") else [s.strip() for s in raw.split(",") if s.strip()]
    except ValueError:
        feeds = []
    return {"revision": 0, "rss_url": config._value("VOD_HOST_RSS_URL", ""),
            "douban_feeds": feeds if isinstance(feeds, list) else [],
            "telegram_allowed_chat_ids": [s.strip() for s in config._value("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if s.strip()],
            "wecom_corp_id": config._value("WECHAT_CORP_ID", ""),
            "integrations": {key: config._value("VOD_WEB_" + key.upper(), "") for key in LINKS}}


def _read_saved():
    target = Path(config.DATA_DIR) / FILENAME
    try:
        if any(p.is_symlink() for p in (target, *target.parents)):
            _invalid("workbench_settings_unavailable", 503)
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        _invalid("workbench_settings_unavailable", 503)
    try:
        with os.fdopen(fd, "rb") as stream:
            s = os.fstat(stream.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) != 0o600 or s.st_nlink != 1:
                _invalid("workbench_settings_unavailable", 503)
            raw = stream.read(32769)
        if len(raw) > 32768:
            raise ValueError()
        value = json.loads(raw)
        return validate(value)
    except (ValueError, TypeError, UnicodeError, KeyError):
        _invalid("workbench_settings_unavailable", 503)


def execution_snapshot():
    return copy.deepcopy(_read_saved() or _environment_defaults())


def effective_value(name, default=""):
    field = VALUE_FIELDS.get(name)
    if field is None:
        return config._value(name, default)
    snapshot = os.environ.get("VOD_WORKBENCH_SETTINGS_SNAPSHOT")
    if snapshot:
        try:
            value = json.loads(snapshot)
            if type(value) is not dict or field not in value:
                raise ValueError()
        except (ValueError, TypeError):
            _invalid("workbench_settings_snapshot_invalid", 503)
    else:
        value = execution_snapshot()
    result = value[field]
    if field == "douban_feeds":
        return json.dumps(result, ensure_ascii=False)
    if field == "telegram_allowed_chat_ids":
        return ",".join(result)
    return str(result)


def _has(function):
    try:
        return bool(function())
    except (ValueError, OSError):
        return False


def public():
    value = execution_snapshot()
    warnings = []
    # Existing environment files may contain feed credentials; the Web only
    # accepts and exposes non-secret configuration. Never echo such values.
    try:
        _rss(value["rss_url"])
    except WorkbenchError:
        value["rss_url"] = ""
        warnings.append("服务器 RSS 地址含未获准或私密部分，请在服务器检查")
    try:
        from quark_vod.integrations.hometheater.douban_watchlist_sync import validate_feed
        for feed in value["douban_feeds"]:
            validate_feed(feed)
    except (ValueError, TypeError, AttributeError):
        value["douban_feeds"] = []
        warnings.append("服务器豆瓣配置无效，请在服务器检查")
    for key, href in value["integrations"].items():
        try:
            _href(href)
        except WorkbenchError:
            value["integrations"][key] = ""
            warnings.append("服务器集成链接需要检查")
    value.update(warnings=warnings)
    value.update(effective="next_task", secrets={
        "ai_configured": _has(config.load_cliproxy_token),
        "jellyfin_configured": _has(config.get_jellyfin2_key),
        "telegram_configured": _has(lambda: config._secret("TELEGRAM_BOT_TOKEN")),
        "wecom_configured": _has(lambda: config._secret("WECHAT_CALLBACK_TOKEN")) and _has(lambda: config._secret("WECHAT_ENCODING_AES_KEY")),
    })
    return value


def update(value):
    checked = validate(value)
    with store.locked() as directory:
        current = _read_saved() or _environment_defaults()
        if current["revision"] != checked["revision"]:
            _invalid("workbench_settings_conflict", 409)
        checked["revision"] += 1
        store.write_json(directory, FILENAME, checked)
    return public()
