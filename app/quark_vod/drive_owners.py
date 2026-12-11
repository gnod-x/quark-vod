"""Private immutable account/root ownership for native transfer records."""
import hashlib
import json
import os

from . import config, runtime_settings as private
from .drive_common import MountedDrive
from .transfer_runtime import TransferNotReady


def _location(transfer_id):
    if (isinstance(transfer_id, bool) or not isinstance(transfer_id, (int, str))
            or not str(transfer_id).isascii() or not str(transfer_id).isdecimal()
            or int(transfer_id) <= 0):
        raise TransferNotReady("原任务缺少稳定记录 ID")
    key = hashlib.sha256(os.path.abspath(config.STATE_DB).encode()).hexdigest()[:24]
    return os.path.join(config.DATA_DIR, "drive-owners", key), str(int(transfer_id)) + ".json"


def _scope(service):
    drive = service.drive
    from .drive_plugins import implementation
    scope = {
        "drive_id": drive.drive_id,
        "account": drive.account_scope(),
        "native_drive": str(drive.settings.get("drive_id") or ""),
        "root_id": drive.root_id,
        "write_mount": drive.paths.write_mount,
        "write_root": drive.paths.root,
        "play_mount": drive.paths.play_mount,
        "play_root": drive.paths.play_root,
    }
    digest = implementation(drive.drive_id)
    if digest:
        scope["implementation"] = digest
    return scope


def _read(directory, name):
    try:
        raw = private._read_regular_bytes(directory, name, 8192)
        if raw is private._MISSING:
            return None
        return private.parse_json_bytes(raw, max_bytes=8192)
    except private.RuntimeSettingsError:
        raise TransferNotReady("原任务账号绑定无法安全读取，已保留原记录") from None


def bind(transfer_id, service):
    if not isinstance(service.drive, MountedDrive):
        return
    path, name = _location(transfer_id)
    expected = _scope(service)
    try:
        with private._locked(path) as directory:
            old = _read(directory, name)
            if old is not None and old != expected:
                raise TransferNotReady("原任务绑定其它账号或目录，已保留原记录")
            if old is None:
                private._write_atomic(directory, name, json.dumps(expected).encode())
    except private.RuntimeSettingsError:
        raise TransferNotReady("原任务账号绑定无法安全保存，已保留原记录") from None


def require(row, service):
    if not isinstance(service.drive, MountedDrive):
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
        directory = private._open_dir_readonly(path)
        if directory is None:
            if durable:
                raise TransferNotReady("原任务缺少账号绑定，停止自动读取或清理")
            return
        try:
            old = _read(directory, name)
        finally:
            os.close(directory)
    except private.RuntimeSettingsError:
        raise TransferNotReady("原任务账号绑定无法安全读取，已保留原记录") from None
    if old is None and not durable:
        return
    if old != _scope(service):
        raise TransferNotReady("原任务绑定其它账号或目录，已保留原记录")
