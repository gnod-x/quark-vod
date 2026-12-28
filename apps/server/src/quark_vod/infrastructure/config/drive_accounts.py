"""Revisioned private drive configuration; credentials are write-only at the API."""

from __future__ import annotations

from contextlib import contextmanager

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private

FILE = "drive-settings.json"
MAX_BYTES = 128 * 1024
COMMON = {
    "account_id": ("账号 ID", False, "填写登录账户的稳定用户 ID。"),
    "root_id": ("点播目录 ID", False, "与下方点播路径对应的已存在网盘目录。"),
    "write_mount": ("OpenList 写入挂载", False, "此网盘的独立写挂载。"),
    "write_root": ("OpenList 点播路径", False, "原生目录 ID 在 OpenList 中对应的完整路径。"),
    "play_mount": ("OpenList 播放挂载", False, "播放器读取此网盘的挂载。"),
    "play_root": ("OpenList 播放点播路径", False, "与点播目录对应的播放路径。"),
}
PROVIDERS = {
    "alipan": {
        "name": "阿里云盘",
        "mount": "/阿里云盘",
        "fields": {
            "refresh_token": ("原生刷新令牌", True, "来自阿里云盘原生登录，不能使用开放平台令牌代替。"),
            "device_id": ("设备 ID", False, "用于原生接口设备会话。"),
            "app_id": ("客户端 App ID", False, "留空使用适配器的原生客户端标识。"),
            "drive_id": ("云盘 ID", False, "填写该账号资源盘的原生 drive_id。"),
        },
    },
    "p115": {
        "name": "115 网盘",
        "mount": "/115网盘",
        "fields": {
            "access_token": ("开放接口 Access Token", True, "用于自有目录和文件操作。"),
            "cookie": ("分享接口 Cookie", True, "仅用于分享读取与接收，不发送至第三方。"),
        },
    },
    "cloud189": {
        "name": "天翼云盘",
        "mount": "/天翼云盘",
        "fields": {
            "cookie": ("网页登录 Cookie", True, "使用已登录天翼云盘网页的 Cookie。"),
        },
    },
    "baidu": {
        "name": "百度网盘",
        "mount": "/百度网盘",
        "fields": {
            "cookie": ("网页登录 Cookie", True, "用于分享读取、保存和原生目录操作。"),
        },
    },
}
COMMON_KEYS = frozenset(COMMON) | {"enabled"}


class DriveSettingsError(RuntimeError):
    code = "drive_settings_invalid"
    status = 400

    def __init__(self, message="网盘配置无效", *, status=400):
        super().__init__(message)
        self.status = status


def fields_for(drive_id, *, catalogue):
    if drive_id not in catalogue:
        raise DriveSettingsError("网盘类型未注册")
    result = {**COMMON, **catalogue[drive_id]["fields"]}
    if drive_id == "baidu":
        result["root_id"] = ("网盘内点播路径", False, "填写百度网盘内已存在的绝对目录，例如 /点播。")
    return result


def defaults(drive_id, *, catalogue):
    provider = catalogue[drive_id]
    fields = fields_for(drive_id, catalogue=catalogue)
    mount = provider["mount"]
    result = {key: "" for key in fields}
    result.update(
        enabled=False,
        write_mount=mount,
        write_root=mount + "/点播",
        play_mount=mount,
        play_root=mount + "/点播",
    )
    prefix = "VOD_DRIVE_" + drive_id.upper() + "_"
    try:
        for key in fields:
            result[key] = config._secret(prefix + key.upper()) or result[key]
        raw_enabled = config._value(prefix + "ENABLED", "0").lower()
        if raw_enabled not in ("0", "1", "false", "true", "no", "yes"):
            raise ValueError()
        result["enabled"] = raw_enabled in ("1", "true", "yes")
    except (OSError, ValueError, UnicodeError):
        raise DriveSettingsError("网盘环境配置无法安全读取", status=503) from None
    return result


def validate_item(drive_id, item, *, catalogue):
    fields = fields_for(drive_id, catalogue=catalogue)
    if type(item) is not dict or set(item) - (fields.keys() | {"enabled"}):
        raise DriveSettingsError()
    cleaned = {}
    for key, value in item.items():
        if key == "enabled":
            if type(value) is not bool:
                raise DriveSettingsError()
        else:
            secret = fields[key][1]
            if not isinstance(value, str) or len(value) > (32768 if secret else 2048):
                raise DriveSettingsError()
            if any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise DriveSettingsError()
            value = value.strip()
        cleaned[key] = value
    paths = {}
    for key in ("write_mount", "write_root", "play_mount", "play_root"):
        path = cleaned.get(key, "")
        if (
            not path.startswith("/")
            or path == "/"
            or "\\" in path
            or any(part in ("", ".", "..") for part in path.split("/")[1:])
        ):
            raise DriveSettingsError("网盘路径必须是独立的绝对挂载路径")
        paths[key] = path
    for root, mount in (("write_root", "write_mount"), ("play_root", "play_mount")):
        if paths[root] != paths[mount] and not paths[root].startswith(paths[mount] + "/"):
            raise DriveSettingsError("点播路径必须属于对应挂载")
    if cleaned.get("enabled") and (not cleaned.get("account_id") or not cleaned.get("root_id")):
        raise DriveSettingsError("启用前请填写账号 ID 和点播目录 ID")
    return cleaned


def _load(directory, catalogue):
    try:
        doc = private.read_json(directory, FILE, MAX_BYTES)
        if doc is None:
            return {"schema": 1, "revision": 0, "drives": {}}
        if (
            type(doc) is not dict
            or set(doc) != {"schema", "revision", "drives"}
            or type(doc["schema"]) is not int
            or doc["schema"] != 1
            or not private.revision_valid(doc["revision"])
            or type(doc["drives"]) is not dict
            or set(doc["drives"]) - catalogue.keys()
        ):
            raise DriveSettingsError()
        for drive_id, item in doc["drives"].items():
            validate_item(drive_id, item, catalogue=catalogue)
        return doc
    except (private.StateError, DriveSettingsError):
        raise DriveSettingsError("网盘配置无法安全读取", status=503) from None


@contextmanager
def edit(catalogue):
    try:
        with private.locked(config.DATA_DIR) as directory:
            doc = _load(directory, catalogue)
            yield directory, doc
    except private.TooLarge:
        raise DriveSettingsError("网盘配置总大小超过持久化上限") from None
    except private.StateError:
        raise DriveSettingsError("网盘配置无法安全保存", status=503) from None


def read(catalogue):
    try:
        with private.directory(config.DATA_DIR) as directory:
            if directory is None:
                return {"schema": 1, "revision": 0, "drives": {}}
            return _load(directory, catalogue)
    except private.StateError:
        raise DriveSettingsError("网盘配置目录无法安全读取", status=503) from None


def commit(directory, doc):
    if not private.revision_valid(doc["revision"]):
        raise DriveSettingsError("配置版本已达到上限", status=503)
    private.write_json(directory, FILE, doc, MAX_BYTES)
