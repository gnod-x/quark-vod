"""Trusted drive registration, cross-process admission and graceful detachment."""
from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import fcntl
import hashlib
import json
import inspect
import os
import re
import secrets

from .transfer_runtime import TransferNotReady
import threading

from . import config, runtime_settings as private

FILE = "plugins.json"
SCHEMA = 2
_CONTROL = "__control__"
MARKER = ".drive-runtime-initialized"
MAX_BYTES = 256 * 1024
BUILTINS = {
    "quark": "夸克网盘", "alipan": "阿里云盘", "p115": "115 网盘",
    "cloud189": "天翼云盘", "baidu": "百度网盘",
}
CAPABILITIES = ("inspect", "save", "resume", "playback", "remove")
_local = threading.local()


class DrivePluginError(TransferNotReady):
    code = "drive_plugin_invalid"

    def __init__(self, message="驱动接入状态无法确认", status=400):
        super().__init__(message)
        self.status = status


def _path():
    return os.path.join(os.path.abspath(config.DATA_DIR), "drive-runtime")


def _empty():
    return {"schema": SCHEMA, "revision": 0, "plugins": {}, "gates": {}}


def _initialized():
    directory = private._open_dir_readonly(config.DATA_DIR)
    if directory is None:
        return False
    try:
        raw = private._read_regular_bytes(directory, MARKER, 8)
        if raw is private._MISSING:
            return False
        if raw != b"1":
            raise DrivePluginError(status=503)
        return True
    finally:
        os.close(directory)


def _initialize(directory, doc):
    # Bind the stable control inode before persisting any per-drive identities.
    control = _ensure_gate(directory, _CONTROL, doc)
    os.close(control)
    raw = json.dumps(doc, ensure_ascii=False).encode()
    if len(raw) > MAX_BYTES:
        raise DrivePluginError("驱动登记数量或大小超过上限")
    if private._read_regular_bytes(directory, FILE, MAX_BYTES) != raw:
        private._write_atomic(directory, FILE, raw)
    # This marker lives outside drive-runtime: losing that tree must not
    # silently re-enable a previously detached drive or revive a stale token.
    if not _initialized():
        parent = private._open_dir_readonly(config.DATA_DIR)
        if parent is None:
            raise DrivePluginError(status=503)
        try:
            private._write_atomic(parent, MARKER, b"1")
        finally:
            os.close(parent)


def _load(directory):
    raw = private._read_regular_bytes(directory, FILE, MAX_BYTES)
    if raw is private._MISSING:
        if _initialized():
            raise DrivePluginError("已初始化的驱动状态缺失，停止接单", 503)
        return _empty()
    _initialized()
    doc = private.parse_json_bytes(raw, max_bytes=MAX_BYTES)
    if (type(doc) is not dict or set(doc) != {"schema", "revision", "plugins", "gates"}
            or type(doc["schema"]) is not int or doc["schema"] != SCHEMA
            or not private._revision_valid(doc["revision"]) or type(doc["plugins"]) is not dict
            or len(doc["plugins"]) > 69 or type(doc["gates"]) is not dict
            or len(doc["gates"]) > 69 + len(BUILTINS) + 1
            or _CONTROL not in doc["gates"]
            or not set(doc["plugins"]) <= doc["gates"].keys()):
        raise DrivePluginError(status=503)
    for ident, identity in doc["gates"].items():
        if (ident != _CONTROL and ident not in BUILTINS and ident not in doc["plugins"]
                or type(identity) is not list or len(identity) != 2
                or any(type(part) is not int or part < 0 for part in identity)
                or identity[1] == 0):
            raise DrivePluginError(status=503)
    control = _gate(directory, _CONTROL, doc)
    os.close(control)
    for ident, item in doc["plugins"].items():
        if (not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", ident) or type(item) is not dict
                or item.get("state") not in ("active", "draining", "unloaded")
                or type(item.get("generation")) is not str
                or not re.fullmatch(r"[0-9a-f]{32}", item.get("generation", ""))):
            raise DrivePluginError(status=503)
        if ident in BUILTINS:
            if set(item) != {"state", "generation"}:
                raise DrivePluginError(status=503)
        else:
            if (set(item) != {"state", "generation", "manifest", "bundle", "digest"}
                    or type(item["manifest"]) is not dict or item["manifest"].get("id") != ident
                    or type(item.get("digest")) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", item["digest"])
                    or type(item.get("bundle")) is not str
                    or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", item["bundle"])):
                raise DrivePluginError(status=503)
            from .drive_plugin_bundle import _manifest, PluginBundleError
            try:
                _manifest(item["manifest"])
            except (PluginBundleError, ValueError, TypeError, KeyError):
                raise DrivePluginError(status=503) from None
    return doc


def _read():
    directory = None
    try:
        directory = private._open_dir_readonly(_path())
        if directory is None:
            if os.path.lexists(_path()) or _initialized():
                raise DrivePluginError(status=503)
            return _empty()
        return _load(directory)
    except private.RuntimeSettingsError:
        raise DrivePluginError(status=503) from None
    finally:
        if directory is not None:
            os.close(directory)


def _entry(doc, ident):
    item = doc["plugins"].get(ident)
    if item is None and ident in BUILTINS:
        return {"state": "active", "generation": "0" * 32}
    if item is None:
        raise DrivePluginError("驱动尚未加载", 409)
    return item


def manifests():
    return {ident: item["manifest"] for ident, item in _read()["plugins"].items()
            if ident not in BUILTINS}


def token(ident):
    return (_path(), ident, _entry(_read(), ident)["generation"])


def _held():
    if not hasattr(_local, "held"):
        _local.held = {}
    return _local.held


def _lock_name(ident):
    return private._LOCK_FILE if ident == _CONTROL else ident + ".lock"


def _lock_identity(info):
    return [info.st_dev, info.st_ino]


def _gate(directory, ident, doc):
    """Open a known stable inode; an absent identity is an unused drive."""
    expected = doc["gates"].get(ident)
    name = _lock_name(ident)
    descriptor = None
    try:
        if expected is None:
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return None
            raise DrivePluginError("未登记的驱动锁已存在，停止接单", 503)
        descriptor = os.open(
            name, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=directory)
        private._private_file(descriptor)
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (_lock_identity(opened) != expected
                or _lock_identity(named) != expected):
            raise DrivePluginError("驱动锁身份已变化，停止接单", 503)
        result, descriptor = descriptor, None
        return result
    except (OSError, private.RuntimeSettingsError):
        raise DrivePluginError("驱动锁无法安全读取，停止接单", 503) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _ensure_gate(directory, ident, doc):
    """Initialize once while holding the control lock, then never recreate."""
    if ident in doc["gates"]:
        return _gate(directory, ident, doc)
    # Check the final shape before creating a new inode, including a first
    # control identity. Failure must not leave an orphan from an oversized load.
    prospective = {**doc, "gates": dict(doc["gates"])}
    for key in (ident, _CONTROL):
        prospective["gates"].setdefault(key, [2**128 - 1, 2**128 - 1])
    if len(json.dumps(prospective, ensure_ascii=False).encode()) > MAX_BYTES:
        raise DrivePluginError("驱动登记数量或大小超过上限")
    descriptor = None
    try:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        # private._locked already owns this control inode. All other gates
        # must be newly created; orphan files are never silently adopted.
        if ident != _CONTROL:
            flags |= os.O_CREAT | os.O_EXCL
        descriptor = os.open(_lock_name(ident), flags, 0o600, dir_fd=directory)
        private._private_file(descriptor)
        opened = os.fstat(descriptor)
        named = os.stat(_lock_name(ident), dir_fd=directory, follow_symlinks=False)
        identity = _lock_identity(opened)
        if _lock_identity(named) != identity:
            raise DrivePluginError("驱动锁身份已变化，停止接单", 503)
        doc["gates"][ident] = identity
        result, descriptor = descriptor, None
        return result
    except (OSError, private.RuntimeSettingsError):
        raise DrivePluginError("驱动锁无法安全初始化，停止接单", 503) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


@contextmanager
def lease(handle):
    path, ident, generation = handle
    if path != _path():
        raise DrivePluginError("驱动不属于当前数据目录", 409)
    key = (path, ident)
    held = _held()
    if key in held:
        if held[key] != generation:
            raise DrivePluginError("驱动版本已变化", 409)
        yield
        return
    fd = None
    try:
        # Admission and drain use the same stable control lock. Never lock the
        # replaceable JSON inode. The active lock persists for the entire call.
        with private._locked(path) as directory:
            doc = _load(directory)
            entry = _entry(doc, ident)
            if entry["state"] != "active" or entry["generation"] != generation:
                raise DrivePluginError("驱动已停止接单或版本已变化", 409)
            fd = _ensure_gate(directory, ident, doc)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            _initialize(directory, doc)
        held[key] = generation
        yield
    except private.RuntimeSettingsError:
        raise DrivePluginError(status=503) from None
    finally:
        if fd is not None:
            held.pop(key, None)
            os.close(fd)


def _object_token(obj):
    try:
        handle = object.__getattribute__(obj, "__dict__").get("_hotplug_token")
    except (AttributeError, TypeError):
        return None
    if (type(handle) is tuple and len(handle) == 3
            and all(isinstance(part, str) for part in handle)):
        return handle
    return None


@contextmanager
def operation(service):
    handle = _object_token(service)
    if handle is None:
        yield
    else:
        with lease(handle):
            yield


def guard_callable(obj, name, value):
    handle = _object_token(obj)
    if handle is None or name.startswith("_") or not callable(value):
        return value
    # Callable clients/Mock storage are resources, not drive operations.
    protocol_methods = {
        "is_ready", "ensure_ready", "check_write_ready", "resolve_share",
        "list_share_children", "prepare_save", "submit_save", "wait_task",
        "account_scope", "inventory_scope", "check_capacity", "ensure_root",
        "mkdir", "folder_id", "list_folder", "list_path", "rename_file",
        "exists", "direct_url", "media_url", "refresh_playback", "remove",
        "create_folder", "remove_file",
    }
    if not (inspect.ismethod(value) or inspect.isfunction(value) or name in protocol_methods):
        return value

    @wraps(value)
    def guarded(*args, **kwargs):
        with lease(handle):
            return value(*args, **kwargs)
    return guarded


def require_active(ident):
    try:
        if (_path(), ident) in _held():
            return
        doc = _read()
        if ident not in BUILTINS and ident not in doc["plugins"]:
            return
        if _entry(doc, ident)["state"] != "active":
            raise DrivePluginError("驱动已停止接单", 409)
    except DrivePluginError:
        from .drives import UnsupportedDriveError
        raise UnsupportedDriveError("该网盘驱动当前未接单，请检查驱动状态") from None


def fingerprint(ident):
    doc = _read()
    item = doc["plugins"].get(ident)
    return hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest() if item else ""


def fingerprint_value():
    return hashlib.sha256(json.dumps(_read(), sort_keys=True).encode()).hexdigest()


def implementation(ident):
    item = _read()["plugins"].get(ident)
    return item["digest"] if item and ident not in BUILTINS else ""


def configured_providers():
    return {ident: {
        "name": manifest["name"], "mount": "/" + ident,
        "fields": {key: (field["label"], field["secret"], field["help"])
                   for key, field in manifest["fields"].items()},
    } for ident, manifest in manifests().items()}


def _busy(directory, ident, doc):
    fd = _gate(directory, ident, doc)
    if fd is None:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)


def public_view():
    from . import __version__
    from .drive_plugin_bundle import scan
    doc = _read()
    result = []
    # Read-only status does not create a data directory or operation lock.
    directory = private._open_dir_readonly(_path())
    try:
        for ident in (*BUILTINS, *(key for key in doc["plugins"] if key not in BUILTINS)):
            item = _entry(doc, ident)
            manifest = item.get("manifest", {})
            busy = False
            if directory is not None:
                fd = _gate(directory, ident, doc)
                if fd is not None:
                    try:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            busy = True
                    finally:
                        os.close(fd)
            result.append({
                "id": ident, "name": BUILTINS.get(ident) or manifest["name"],
                "version": manifest.get("version", __version__),
                "origin": "builtin" if ident in BUILTINS else "plugin",
                "state": item["state"], "busy": busy,
                "capabilities": manifest.get("capabilities", list(CAPABILITIES)),
            })
    except (OSError, private.RuntimeSettingsError):
        raise DrivePluginError(status=503) from None
    finally:
        if directory is not None:
            os.close(directory)
    discovered = scan()
    return {"revision": doc["revision"], "plugins": result, **discovered}


def _overlap(left, right):
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def _check_manifest(doc, candidate):
    manifest = candidate["manifest"]
    from .drive_settings import COMMON
    if set(manifest["fields"]) & COMMON.keys():
        raise DrivePluginError("插件字段不能覆盖公共账号与目录字段")
    from .drives import DRIVES
    for descriptor in DRIVES._by_id.values():
        if descriptor.drive_id != manifest["id"] and any(
                _overlap(a, b) for a in descriptor.hosts for b in manifest["share_hosts"]):
            raise DrivePluginError("分享域名与已有驱动重叠")
    for ident, other in doc["plugins"].items():
        if ident != manifest["id"] and ident not in BUILTINS and any(
                _overlap(a, b) for a in other["manifest"]["share_hosts"]
                for b in manifest["share_hosts"]):
            raise DrivePluginError("分享域名与已登记驱动重叠")


def update(ident, payload):
    if (not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", ident) or type(payload) is not dict
            or set(payload) - {"revision", "action", "bundle", "digest"}
            or payload.get("action") not in ("load", "drain", "unload", "resume")):
        raise DrivePluginError()
    try:
        with private._locked(_path()) as directory:
            doc = _load(directory)
            if type(payload.get("revision")) is not int or payload["revision"] != doc["revision"]:
                raise DrivePluginError("驱动状态已变化，请刷新后重试", 409)
            old = doc["plugins"].get(ident)
            if ident in BUILTINS and old is None:
                old = {"state": "active", "generation": "0" * 32}
            action = payload["action"]
            if action == "load":
                if old and old["state"] != "unloaded":
                    raise DrivePluginError("请先停止接单并卸载当前版本", 409)
                if _busy(directory, ident, doc):
                    raise DrivePluginError("仍有网盘操作执行中", 409)
                item = {"state": "active", "generation": secrets.token_hex(16)}
                if ident not in BUILTINS:
                    from .drive_plugin_bundle import read_bundle, load_class
                    candidate = read_bundle(payload.get("bundle"))
                    if candidate["manifest"]["id"] != ident or candidate["digest"] != payload.get("digest"):
                        raise DrivePluginError("候选驱动已变化，请重新发现", 409)
                    _check_manifest(doc, candidate)
                    if old and candidate["manifest"] != old["manifest"] and any(
                            candidate["manifest"][key] != old["manifest"][key]
                            for key in ("share_hosts", "api_hosts", "share_prefix", "fields")):
                        raise DrivePluginError("新版本改变了账号或分享协议，请使用新的驱动 ID")
                    load_class(candidate)
                    item.update(candidate)
                elif set(payload) & {"bundle", "digest"}:
                    raise DrivePluginError()
            else:
                if old is None:
                    raise DrivePluginError("驱动尚未加载", 409)
                if set(payload) & {"bundle", "digest"}:
                    raise DrivePluginError()
                item = dict(old)
                if action == "drain":
                    if old["state"] == "unloaded":
                        raise DrivePluginError("驱动已经卸载", 409)
                    item["state"] = "draining"
                elif action == "unload":
                    if old["state"] == "active" or _busy(directory, ident, doc):
                        raise DrivePluginError("请先停止接单并等待操作完成", 409)
                    item["state"] = "unloaded"
                elif action == "resume":
                    if old["state"] != "draining":
                        raise DrivePluginError("只有停止接单中的驱动可恢复", 409)
                    item["state"] = "active"
            doc["plugins"][ident] = item
            doc["revision"] += 1
            raw = json.dumps(doc, ensure_ascii=False).encode()
            if (not private._revision_valid(doc["revision"]) or len(raw) > MAX_BYTES
                    or len(doc["plugins"]) > 69):
                raise DrivePluginError("驱动登记数量或大小超过上限")
            gate = _ensure_gate(directory, ident, doc)
            os.close(gate)
            _initialize(directory, doc)
        if action == "unload" and ident not in BUILTINS:
            from .drive_plugin_bundle import forget
            forget(ident)
        from . import server
        server.reset_clients()
        return public_view()
    except private.RuntimeSettingsError:
        raise DrivePluginError(status=503) from None


def sync_registry(registry):
    from .drives import DriveCapabilities, DriveDescriptor
    records = manifests()
    previous = getattr(registry, "_plugin_ids", set())
    descriptors = {ident: value for ident, value in registry._by_id.items() if ident not in previous}
    factories = {ident: value for ident, value in registry._driver_factories.items() if ident not in previous}
    for ident, manifest in records.items():
        descriptors[ident] = DriveDescriptor(
            ident, manifest["name"], tuple(manifest["share_hosts"]),
            DriveCapabilities(**{key: key in manifest["capabilities"] for key in CAPABILITIES}),
            share_prefix=manifest["share_prefix"])
        factories[ident] = lambda client=None, ident=ident: plugin_service(ident, client)
    registry._by_id = descriptors
    registry._driver_factories = factories
    registry._plugin_ids = set(records)


def plugin_service(ident, client=None):
    from .drive_plugin_bundle import load_class
    from .transfer import TransferService
    entry = _entry(_read(), ident)
    adapter = load_class({key: entry[key] for key in ("bundle", "digest", "manifest")})
    return TransferService(adapter(openlist_client=client))


def build_service(ident, factory, client=None, preferred=None):
    from .transfer import TransferService
    if ident not in BUILTINS and ident not in _read()["plugins"]:
        return preferred if preferred is not None else factory(client)
    handle = token(ident)
    with lease(handle):
        service = preferred if preferred is not None else factory(client)
        if isinstance(service, TransferService):
            previous = _object_token(service)
            if previous is not None and previous != handle:
                raise DrivePluginError("旧驱动实例不能接管新版本", 409)
            service._hotplug_token = handle
            if service.drive is not service:
                service.drive._hotplug_token = handle
        return service


def protect_service(function):
    @wraps(function)
    def protected(service, *args, **kwargs):
        with operation(service):
            return function(service, *args, **kwargs)
    return protected


def protect_row(function):
    @wraps(function)
    def protected(row, *args, **kwargs):
        ident = str(dict(row).get("pan_type") or "quark")
        if ident not in BUILTINS and ident not in _read()["plugins"]:
            return function(row, *args, **kwargs)
        with lease(token(ident)):
            return function(row, *args, **kwargs)
    return protected


def protect_share(function):
    @wraps(function)
    def protected(url, *args, **kwargs):
        from .drives import parse_share
        ident = parse_share(url).drive_id
        if ident not in BUILTINS and ident not in _read()["plugins"]:
            return function(url, *args, **kwargs)
        with lease(token(ident)):
            return function(url, *args, **kwargs)
    return protected
