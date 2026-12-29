"""Private immutable account/root ownership for native transfer records."""
import hashlib
import json
import os
import re

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime
from quark_vod.domain.shares import BUILTINS
from quark_vod.infrastructure.storage import private
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.engine.drives.drive_protocol import DrivePaths, destination_digest, verify_destination
from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.domain.transfer_state import persisted_drive_id


def _location(transfer_id):
    if (isinstance(transfer_id, bool) or not isinstance(transfer_id, (int, str))
            or not str(transfer_id).isascii() or not str(transfer_id).isdecimal()
            or len(str(transfer_id)) > 19 or not 0 < int(transfer_id) < 2**63):
        raise TransferNotReady("原任务缺少稳定记录 ID")
    key = hashlib.sha256(os.path.abspath(config.STATE_DB).encode()).hexdigest()[:24]
    return os.path.join(config.DATA_DIR, "drive-owners", key), str(int(transfer_id)) + ".json"


def _quark(service):
    return isinstance(getattr(service, 'drive', None), QuarkDrive)


def _quark_scope(route, account, paths):
    if route != config.playback_settings():
        raise TransferNotReady("核对归属时播放配置已变化")
    return {
        "drive_id": "quark", "account": account,
        "write_mount": paths.write_mount, "write_root": paths.root,
        "play_mount": paths.play_mount, "play_root": paths.play_root,
        "backend": hashlib.sha256("\0".join((route.api, route.user)).encode()).hexdigest(),
    }


def _scope(service):
    drive = service.drive
    if _quark(service):
        route = config.playback_settings()
        return _quark_scope(route, drive.account_scope(), drive.paths)
    settings = getattr(drive, "settings", {})
    scope = {
        "drive_id": drive.drive_id,
        "account": drive.account_scope(),
        "native_drive": str(settings.get("drive_id") or ""),
        "root_id": getattr(drive, "root_id", ""),
        "write_mount": drive.paths.write_mount,
        "write_root": drive.paths.root,
        "play_mount": drive.paths.play_mount,
        "play_root": drive.paths.play_root,
    }
    if drive.drive_id not in BUILTINS:
        handle = runtime.object_token(drive)
        if (handle is None or handle != runtime.object_token(service) or not handle.digest
                or handle.ident != drive.drive_id or runtime.token(drive.drive_id) != handle):
            raise TransferNotReady("原任务的驱动实现无法核验")
        scope["implementation"] = handle.digest
    return scope


def _read(directory, name):
    try:
        value = private.read_json(directory, name, 8192)
        if value is None:
            return None
        if "implementation" in value and not _digest(value["implementation"]):
            raise TransferNotReady("原任务的驱动摘要无效")
        if "destination" in value and not _digest(value["destination"]):
            raise TransferNotReady("保存目录身份损坏")
        if "object" in value:
            leaf = value["object"]
            if (not isinstance(leaf, dict) or set(leaf) != {"fid", "size", "path_hash"}
                    or not _digest(leaf["path_hash"]) or not isinstance(leaf["fid"], str)):
                raise TransferNotReady("目标文件身份损坏")
            _object("", leaf["fid"], leaf["size"])
        return value
    except private.StateError:
        raise TransferNotReady("原任务账号绑定无法安全读取，已保留原记录") from None


def local_status(row):
    """Describe only what the local binding can prove, without loading plugins."""
    try:
        path, name = _location(row["id"])
        with private.directory(path) as directory:
            if directory is None:
                return "unreadable" if os.path.lexists(path) else "missing"
            binding = _read(directory, name)
        if binding is None:
            return "missing"
        scope = _binding_scope(binding)
        if not scope.get("account") or not scope.get("drive_id"):
            return "unreadable"
        if scope["drive_id"] != persisted_drive_id(row):
            return "mismatch"
        if scope["drive_id"] != "quark":
            return "unchecked"
        route = config.playback_settings()
        account = quark_accounts.pool.read_only_scope()
        if not account:
            return "unchecked"
        paths = DrivePaths(route.root, route.mount, route.play_mount, route.play_root)
        if scope != _quark_scope(route, account, paths):
            return "mismatch"
        leaf = binding.get("object")
        if not isinstance(leaf, dict) or not row["remote_path"]:
            return "incomplete"
        expected = _object(
            paths.write(row["remote_path"]), leaf.get("fid"), row["file_size"]
        )
        if expected != leaf or (row["save_file_fid"] and str(row["save_file_fid"]) != expected["fid"]):
            return "mismatch"
        return "matched"
    except (
        TransferNotReady,
        OSError,
        ValueError,
        TypeError,
        RecursionError,
    ):
        return "unreadable"


def bind(transfer_id, service):
    path, name = _location(transfer_id)
    expected = _scope(service)
    try:
        with private.locked(path) as directory:
            old = _read(directory, name)
            if old is not None and _binding_scope(old) != expected:
                raise TransferNotReady("原任务绑定其它账号或目录，已保留原记录")
            if old is None:
                private.write_json(directory, name, expected, 8192)
    except private.StateError:
        raise TransferNotReady("原任务账号绑定无法安全保存，已保留原记录") from None


def _binding_scope(saved):
    if not isinstance(saved, dict):
        raise TransferNotReady("任务归属记录损坏，已保留原记录")
    return {k: v for k, v in saved.items() if k not in ("object", "destination")}


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def bind_destination(row, service, parent, folder):
    """Persist the target directory identity before opening a submission."""
    path, name = _location(row["id"])
    if dict(db.get_transfer_by_id(row["id"]) or {}) != row:
        raise TransferNotReady("转存记录已变化，停止绑定")
    destination = destination_digest(parent, folder)
    expected = _scope(service)
    try:
        with private.locked(path) as directory:
            saved = _read(directory, name)
            if not saved or _binding_scope(saved) != expected or "object" in saved:
                raise TransferNotReady("保存目标或归属已变化，停止提交")
            if saved.get("destination") != destination:
                saved["destination"] = destination
                private.write_json(directory, name, saved, 8192)
            return saved
    except private.StateError:
        raise TransferNotReady("无法持久保存目标目录身份") from None


def folder_identity(drive, folder):
    """Some protocols address a folder by path but expose a separate persistent ID."""
    return drive.folder_identity(folder) if isinstance(drive, MountedDrive) else folder


def verify_parent(row, service, binding):
    if binding and "destination" in binding:
        item = dict(row)
        remote = service.paths.write(item.get("remote_path") or item.get("save_target") or "")
        if not service.paths.contains(remote):
            raise TransferNotReady("原目标超出点播目录")
        parent = remote.rsplit("/", 1)[0]
        folder = service.drive.folder_id(parent)
        verify_destination(binding, parent, folder_identity(service.drive, folder))


def _object(path, fid, size):
    if (type(fid) not in (str, int) or not str(fid).strip() or str(fid) == "0" or len(str(fid)) > 512
            or str(fid) != str(fid).strip() or any(ord(c) < 32 for c in str(fid))
            or (type(fid) is int and fid <= 0) or type(size) is not int or size <= 0):
        raise TransferNotReady("无法确认目标文件身份")
    return {"path_hash": hashlib.sha256(path.encode()).hexdigest(), "fid": str(fid), "size": size}


def remember_file(transfer_id, service, remote, entry, *, binding=None):
    """Persist the destination ID from verified readback, never a share's source ID."""
    path, name = _location(transfer_id)
    expected = _scope(service)
    leaf = _object(service.paths.write(remote), entry.get("fid"), entry.get("size"))
    try:
        with private.locked(path) as directory:
            old = _read(directory, name)
            if (not old or _binding_scope(old) != expected or (binding and old != binding)
                    or old.get("object", leaf) != leaf):
                raise TransferNotReady("转存账号或目标文件已改变，保留原记录")
            if "object" not in old:
                private.write_json(directory, name, {**old, "object": leaf}, 8192)
    except private.StateError:
        raise TransferNotReady("目标文件身份无法安全保存，已保留原任务") from None


def deletion_fid(row, service):
    """Old path-only Quark records remain playable but cannot authorize deletion."""
    saved = require(row, service)
    item = dict(row)
    if not saved or (_quark(service) and not service.drive.get_cookie()):
        raise TransferNotReady("旧文件缺少账号绑定，仅保留读取")
    verify_parent(row, service, saved)
    remote = service.paths.write(item.get("remote_path") or item.get("save_target") or "")
    leaf = saved.get("object")
    fid = item.get("save_file_fid")
    if "object" in saved:
        if not isinstance(leaf, dict) or leaf != _object(remote, leaf.get("fid"), item.get("file_size")):
            raise TransferNotReady("目标路径或大小已经改变，停止清理")
        if fid and str(fid) != leaf["fid"]:
            raise TransferNotReady("目标文件标识冲突，停止清理")
        return leaf["fid"]
    if (not fid or type(item.get("save_started_at")) is not int or item["save_started_at"] <= 0
            or service.paths.write(item.get("save_target") or "") != remote):
        raise TransferNotReady("缺少转存时的目标文件标识，停止清理")
    return _object(remote, fid, item.get("file_size"))["fid"]


def require(row, service):
    quark = _quark(service)
    if not isinstance(getattr(service, "paths", None), DrivePaths) or not hasattr(service, "drive"):
        return
    item = dict(row)
    durable = any(item.get(key) for key in (
        "remote_path", "save_target", "save_started_at", "save_task_id", "save_file_fid",
    ))
    if not item.get("id"):
        if durable:
            raise TransferNotReady("原任务缺少稳定记录 ID")
        return
    path, name = _location(item["id"])
    try:
        directory = private.open_directory(path)
        if directory is None:
            if durable and (not quark or os.path.lexists(path)):
                raise TransferNotReady("原任务缺少账号绑定，停止自动读取或清理")
            return
        try:
            old = _read(directory, name)
        finally:
            os.close(directory)
    except private.StateError:
        raise TransferNotReady("原任务账号绑定无法安全读取，已保留原记录") from None
    if old is None and (not durable or quark):
        return
    if _binding_scope(old) != _scope(service):
        raise TransferNotReady("原任务绑定其它账号或目录，已保留原记录")
    if "object" in old:
        leaf = old["object"]
        fid = item.get("save_file_fid")
        if fid and str(fid) != leaf["fid"]:
            raise TransferNotReady("原任务目标文件标识冲突")
        # During a failed rename commit save_target still has the old suffix.
        # The confirmed remote_path, once present, must match exactly.
        if item.get("remote_path"):
            remote = service.paths.write(item["remote_path"])
            if leaf != _object(remote, leaf["fid"], item.get("file_size")):
                raise TransferNotReady("原任务目标文件路径或大小已变化")
    return old


def same_parent(service, rows):
    """Recheck every parent binding before retiring a missing registration."""
    try:
        for row in rows:
            verify_parent(row, service, require(row, service))
        return True
    except Exception:
        return False
