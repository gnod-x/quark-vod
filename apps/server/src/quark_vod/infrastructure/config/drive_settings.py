"""Revisioned private drive configuration; credentials are write-only at the API."""
from __future__ import annotations

import hashlib
import json
import os

from quark_vod.infrastructure.config import config, runtime_settings as private

FILE = "drive-settings.json"
MAX_BYTES = 128*1024
COMMON = {
    "account_id": ("账号 ID", False, "填写登录账户的稳定用户 ID。"),
    "root_id": ("点播目录 ID", False, "与下方点播路径对应的已存在网盘目录。"),
    "write_mount": ("OpenList 写入挂载", False, "此网盘的独立写挂载。"),
    "write_root": ("OpenList 点播路径", False, "原生目录 ID 在 OpenList 中对应的完整路径。"),
    "play_mount": ("OpenList 播放挂载", False, "播放器读取此网盘的挂载。"),
    "play_root": ("OpenList 播放点播路径", False, "与点播目录对应的播放路径。"),
}
PROVIDERS = {
    "alipan": {"name": "阿里云盘", "mount": "/阿里云盘", "fields": {
        "refresh_token": ("原生刷新令牌", True, "来自阿里云盘原生登录，不能使用开放平台令牌代替。"),
        "device_id": ("设备 ID", False, "用于原生接口设备会话。"),
        "app_id": ("客户端 App ID", False, "留空使用适配器的原生客户端标识。"),
        "drive_id": ("云盘 ID", False, "填写该账号资源盘的原生 drive_id。"),
    }},
    "p115": {"name": "115 网盘", "mount": "/115网盘", "fields": {
        "access_token": ("开放接口 Access Token", True, "用于自有目录和文件操作。"),
        "cookie": ("分享接口 Cookie", True, "仅用于分享读取与接收，不发送至第三方。"),
    }},
    "cloud189": {"name": "天翼云盘", "mount": "/天翼云盘", "fields": {
        "cookie": ("网页登录 Cookie", True, "使用已登录天翼云盘网页的 Cookie。"),
    }},
    "baidu": {"name": "百度网盘", "mount": "/百度网盘", "fields": {
        "cookie": ("网页登录 Cookie", True, "用于分享读取、保存和原生目录操作。"),
    }},
}
COMMON_KEYS = frozenset(COMMON) | {"enabled"}


def providers():
    from quark_vod.engine.drives.drive_plugins import configured_providers, DrivePluginError
    try:
        return {**PROVIDERS, **configured_providers()}
    except DrivePluginError:
        raise DriveSettingsError("网盘驱动状态无法安全读取", status=503) from None



class DriveSettingsError(RuntimeError):
    code = "drive_settings_invalid"
    status = 400

    def __init__(self, message="网盘配置无效", *, status=400):
        super().__init__(message)
        self.status = status


def _fields(drive_id, *, catalogue=None):
    catalogue = providers() if catalogue is None else catalogue
    if drive_id not in catalogue:
        raise DriveSettingsError("网盘类型未注册")
    result = {**COMMON, **catalogue[drive_id]["fields"]}
    if drive_id == "baidu":
        result["root_id"] = ("网盘内点播路径", False, "填写百度网盘内已存在的绝对目录，例如 /点播。")
    return result


def _defaults(drive_id, *, catalogue=None):
    catalogue = providers() if catalogue is None else catalogue
    provider = catalogue[drive_id]
    fields = _fields(drive_id, catalogue=catalogue)
    mount = provider["mount"]
    result = {key: "" for key in fields}
    result.update(enabled=False, write_mount=mount, write_root=mount + "/点播",
                  play_mount=mount, play_root=mount + "/点播")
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


def _validate_item(drive_id, item, *, catalogue=None):
    fields = _fields(drive_id, catalogue=catalogue)
    if type(item) is not dict or set(item)-(fields.keys() | {"enabled"}):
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
    for key in ("write_mount","write_root","play_mount","play_root"):
        path = cleaned.get(key,"")
        if not path.startswith("/") or path == "/" or "\\" in path or any(
                part in ("",".","..") for part in path.split("/")[1:]):
            raise DriveSettingsError("网盘路径必须是独立的绝对挂载路径")
        paths[key] = path
    for root, mount in (("write_root","write_mount"),("play_root","play_mount")):
        if paths[root] != paths[mount] and not paths[root].startswith(paths[mount]+"/"):
            raise DriveSettingsError("点播路径必须属于对应挂载")
    if cleaned.get("enabled") and (not cleaned.get("account_id") or not cleaned.get("root_id")):
        raise DriveSettingsError("启用前请填写账号 ID 和点播目录 ID")
    return cleaned


def _load(directory):
    try:
        raw = private._read_regular_bytes(directory, FILE, MAX_BYTES)
        if raw is private._MISSING:
            return {"schema": 1, "revision": 0, "drives": {}}
        doc = private.parse_json_bytes(raw, max_bytes=MAX_BYTES)
        if (type(doc) is not dict or set(doc) != {"schema", "revision", "drives"}
                or type(doc["schema"]) is not int or doc["schema"] != 1
                or not private._revision_valid(doc["revision"])
                or type(doc["drives"]) is not dict
                or set(doc["drives"]) - providers().keys()):
            raise DriveSettingsError()
        for drive_id, item in doc["drives"].items():
            _validate_item(drive_id, item)
        return doc
    except (private.RuntimeSettingsError, DriveSettingsError):
        raise DriveSettingsError("网盘配置无法安全读取", status=503) from None


def _encode_document(doc):
    raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise DriveSettingsError("网盘配置总大小超过持久化上限")
    return raw


def _read():
    directory = private._open_dir_readonly(config.DATA_DIR)
    if directory is None:
        if os.path.lexists(config.DATA_DIR):
            raise DriveSettingsError("网盘配置目录无法安全读取",status=503)
        return {"schema":1,"revision":0,"drives":{}}
    try:
        return _load(directory)
    finally:
        os.close(directory)


def _effective_all(doc):
    # Read plugin declarations once per evaluation, rather than reopening the
    # runtime tree for every field in every account. Execution still rereads
    # current configuration and lifecycle state on each admission.
    catalogue = providers()
    values = {
        drive_id: _validate_item(drive_id, {
            **_defaults(drive_id, catalogue=catalogue), **doc["drives"].get(drive_id, {})},
            catalogue=catalogue)
        for drive_id in catalogue
    }
    roots = [(config.QUARK_VOD_ROOT, "quark"), (config.QUARK_PLAY_ROOT, "quark")]
    for ident, item in values.items():
        if item["enabled"]:
            for root in (item["write_root"], item["play_root"]):
                if any(owner != ident and
                       (root == other or root.startswith(other+"/") or other.startswith(root+"/"))
                       for other, owner in roots):
                    raise DriveSettingsError("网盘点播路径存在重叠")
                roots.append((root, ident))
    return values


def effective(drive_id):
    _fields(drive_id)
    return _effective_all(_read())[drive_id]


def public_view():
    doc = _read()
    result=[]
    effective_values = _effective_all(doc)
    for drive_id, provider in providers().items():
        item = effective_values[drive_id]
        fields=_fields(drive_id)
        result.append({
            "id":drive_id,"name":provider["name"],"enabled":item["enabled"],
            "values":{key:value for key,value in item.items() if key in fields and not fields[key][1]},
            "secrets":{key:bool(item.get(key)) for key in fields if fields[key][1]},
            "fields":[{"key":key,"label":value[0],"secret":value[1],"help":value[2]}
                      for key,value in fields.items()],
        })
    return {"revision":doc["revision"],"drives":result}


def update(drive_id, payload):
    fields=_fields(drive_id)
    if type(payload) is not dict or set(payload)-{"revision","values","clear_secrets","enabled"}:
        raise DriveSettingsError()
    values=payload.get("values",{})
    cleared=payload.get("clear_secrets",[])
    if (type(values) is not dict or set(values)-fields.keys() or type(cleared) is not list
            or any(not isinstance(key, str) or key not in fields or not fields[key][1] for key in cleared)
            or any(key in values and values[key] for key in cleared)):
        raise DriveSettingsError()
    with private._locked() as directory:
        doc=_load(directory)
        if type(payload.get("revision")) is not int or payload["revision"] != doc["revision"]:
            raise DriveSettingsError("配置已变化，请重新读取后合并",status=409)
        merged={**_defaults(drive_id),**doc["drives"].get(drive_id,{})}
        for key,value in values.items():
            if fields[key][1] and value=="":
                continue
            merged[key]=value
        for key in cleared:
            merged[key]=""
        if "enabled" in payload:
            merged["enabled"]=payload["enabled"]
        cleaned=_validate_item(drive_id,merged)
        doc["drives"][drive_id]=cleaned
        _effective_all(doc)
        doc["revision"] += 1
        if not private._revision_valid(doc["revision"]):
            raise DriveSettingsError("配置版本已达到上限", status=503)
        private._write_atomic(directory, FILE, _encode_document(doc))
    from quark_vod.application.playback import server
    server.reset_clients()
    return public_view()


def rotate_secret(drive_id, key, old, new):
    """CAS rotate an existing credential; never replace a user's newer value.

    Provider token renewal does not change the public settings revision. All
    updates reread secrets under the same lock, so old UI drafts with blank
    secret fields preserve the newest value. Environment secrets are read-only.
    """
    fields = _fields(drive_id)
    if (key not in fields or not fields[key][1] or not isinstance(old, str)
            or not isinstance(new, str) or not new or len(new) > 32768
            or any(ord(char) < 32 or ord(char) == 127 for char in new)):
        raise DriveSettingsError()
    if old == new:
        return False
    # Read-only environments must not create a configuration file.
    if not _read()["drives"].get(drive_id, {}).get(key):
        return False
    with private._locked() as directory:
        doc = _load(directory)
        item = doc["drives"].get(drive_id, {})
        if item.get(key) != old:
            return False
        item[key] = new
        private._write_atomic(directory, FILE, _encode_document(doc))
        return True


def account_key(drive_id):
    if drive_id=="quark":
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        return QuarkDrive().account_scope()
    account = effective(drive_id).get("account_id","") if drive_id in providers() else ""
    from quark_vod.engine.drives.drive_plugins import fingerprint
    return hashlib.sha256(repr((drive_id, account, fingerprint(drive_id))).encode()).hexdigest()
