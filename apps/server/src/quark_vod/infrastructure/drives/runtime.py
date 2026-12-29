"""Trusted drive registration, cross-process admission and graceful detachment."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from functools import wraps
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import os
import threading

from quark_vod.domain.transfer_state import persisted_drive_id
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private
from quark_vod.domain.shares import BUILTINS, UnsupportedDriveError
from quark_vod.infrastructure.drives.document import (
    CONTROL, SCHEMA, MAX_BYTES, MAX_DRIVES, DrivePluginError, parse_document,
)

FILE = "plugins.json"
MARKER = ".drive-runtime-initialized"
_local = threading.local()


@dataclass(frozen=True, slots=True)
class Handle:
    directory: str = field(repr=False)
    ident: str
    generation: str
    capabilities: frozenset[str]
    bundle: str = ""
    digest: str = ""
    manifest: str = field(default="", repr=False)


def handle_for(directory, ident, item):
    if ident in BUILTINS:
        return Handle(directory, ident, item["generation"], BUILTINS[ident].capabilities)
    manifest = item["manifest"]
    return Handle(directory, ident, item["generation"], frozenset(manifest["capabilities"]),
                  item["bundle"], item["digest"], json.dumps(manifest, sort_keys=True, ensure_ascii=False))


def path():
    return os.path.join(os.path.abspath(config.DATA_DIR), "drive-runtime")


def _empty():
    return {"schema": SCHEMA, "revision": 0, "plugins": {}, "gates": {}}


def _initialized():
    directory = private.open_directory(config.DATA_DIR)
    if directory is None:
        return False
    try:
        raw = private.read_bytes(directory, MARKER, 8)
        if raw is None:
            return False
        if raw != b"1":
            raise DrivePluginError(status=503)
        return True
    finally:
        os.close(directory)


def _initialize(directory, doc):
    # Bind the stable control inode before persisting any per-drive identities.
    control = _ensure_gate(directory, CONTROL, doc)
    os.close(control)
    raw = json.dumps(doc, ensure_ascii=False).encode()
    if len(raw) > MAX_BYTES:
        raise DrivePluginError("驱动登记数量或大小超过上限")
    if private.read_bytes(directory, FILE, MAX_BYTES) != raw:
        private.write_bytes(directory, FILE, raw, MAX_BYTES)
    # This marker lives outside drive-runtime: losing that tree must not
    # silently re-enable a previously detached drive or revive a stale token.
    if not _initialized():
        parent = private.open_directory(config.DATA_DIR)
        if parent is None:
            raise DrivePluginError(status=503)
        try:
            private.write_bytes(parent, MARKER, b"1", 8)
        finally:
            os.close(parent)


def _load(directory):
    raw = private.read_bytes(directory, FILE, MAX_BYTES)
    if raw is None:
        if _initialized():
            raise DrivePluginError("已初始化的驱动状态缺失，停止接单", 503)
        return _empty()
    if not _initialized():
        raise DrivePluginError("驱动初始化标记缺失，停止接单", 503)
    doc = parse_document(raw)
    control = _gate(directory, CONTROL, doc)
    os.close(control)
    return doc


@contextmanager
def _snapshot():
    directory = None
    try:
        directory = private.open_directory(path())
        if directory is None:
            if os.path.lexists(path()) or _initialized():
                raise DrivePluginError(status=503)
            yield None, _empty()
        else:
            yield directory, _load(directory)
    except private.StateError:
        raise DrivePluginError(status=503) from None
    finally:
        if directory is not None:
            os.close(directory)


def read():
    with _snapshot() as (_, doc):
        return doc


def status():
    """Probe the registered gates against the exact document used for the projection."""
    with _snapshot() as (directory, doc):
        ids = (*BUILTINS, *(ident for ident in doc["plugins"] if ident not in BUILTINS))
        return doc["revision"], [
            (ident, entry(doc, ident), directory is not None and _busy(directory, ident, doc))
            for ident in ids
        ]


def commit(ident, revision, transition, *, stage=None):
    """Run one administrator transition under the same control lock as admission."""
    try:
        with private.locked(path()) as directory:
            doc = _load(directory)
            if type(revision) is not int or revision != doc["revision"]:
                raise DrivePluginError("驱动状态已变化，请刷新后重试", 409)
            previous = entry(doc, ident) if ident in BUILTINS else doc["plugins"].get(ident)
            item = transition(previous, doc["plugins"], lambda: _busy(directory, ident, doc))
            doc["plugins"][ident] = item
            doc["revision"] += 1
            if not private.revision_valid(doc["revision"]) or len(doc["plugins"]) > MAX_DRIVES:
                raise DrivePluginError("驱动登记数量或大小超过上限")
            # Keep local cache publication/rollback ordered with admission
            # and the durable generation change, including failed writes.
            with stage(item) if stage is not None else nullcontext():
                gate = _ensure_gate(directory, ident, doc)
                os.close(gate)
                _initialize(directory, doc)
    except private.StateError:
        raise DrivePluginError(status=503) from None


def entry(doc, ident):
    item = doc["plugins"].get(ident)
    if item is None and ident in BUILTINS:
        return {"state": "active", "generation": "0" * 32}
    if item is None:
        raise DrivePluginError("驱动尚未加载", 409)
    return item


def manifests():
    return {ident: item["manifest"] for ident, item in read()["plugins"].items()
            if ident not in BUILTINS}


def token(ident):
    return handle_for(path(), ident, entry(read(), ident))


def _held():
    pid = os.getpid()
    if getattr(_local, "pid", None) != pid:
        _local.pid = pid
        _local.held = {}
    return _local.held


def lock_name(ident):
    return private.CONTROL_LOCK if ident == CONTROL else ident + ".lock"


def lock_identity(info):
    return [info.st_dev, info.st_ino]


def _gate(directory, ident, doc):
    """Open a known stable inode; an absent identity is an unused drive."""
    expected = doc["gates"].get(ident)
    name = lock_name(ident)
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
        private.check_file(descriptor)
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (lock_identity(opened) != expected
                or lock_identity(named) != expected):
            raise DrivePluginError("驱动锁身份已变化，停止接单", 503)
        result, descriptor = descriptor, None
        return result
    except OSError:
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
    for key in (ident, CONTROL):
        prospective["gates"].setdefault(key, [2**128 - 1, 2**128 - 1])
    if len(json.dumps(prospective, ensure_ascii=False).encode()) > MAX_BYTES:
        raise DrivePluginError("驱动登记数量或大小超过上限")
    descriptor = None
    try:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        # private.locked already owns this control inode. All other gates
        # must be newly created; orphan files are never silently adopted.
        if ident != CONTROL:
            flags |= os.O_CREAT | os.O_EXCL
        descriptor = os.open(lock_name(ident), flags, 0o600, dir_fd=directory)
        private.check_file(descriptor)
        opened = os.fstat(descriptor)
        named = os.stat(lock_name(ident), dir_fd=directory, follow_symlinks=False)
        identity = lock_identity(opened)
        if lock_identity(named) != identity:
            raise DrivePluginError("驱动锁身份已变化，停止接单", 503)
        doc["gates"][ident] = identity
        result, descriptor = descriptor, None
        return result
    except OSError:
        raise DrivePluginError("驱动锁无法安全初始化，停止接单", 503) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


@contextmanager
def lease(handle):
    pid = os.getpid()
    ident = handle.ident
    if handle.directory != path():
        raise DrivePluginError("驱动不属于当前数据目录", 409)
    key = (handle.directory, ident)
    held = _held()
    if key in held:
        if held[key] != handle:
            raise DrivePluginError("驱动版本已变化", 409)
        yield
        return
    fd = None
    try:
        # Admission and drain use the same stable control lock. Never lock the
        # replaceable JSON inode. The active lock persists for the entire call.
        with private.locked(handle.directory) as directory:
            doc = _load(directory)
            registration = entry(doc, ident)
            if registration["state"] != "active" or handle_for(handle.directory, ident, registration) != handle:
                raise DrivePluginError("驱动已停止接单或版本已变化", 409)
            first_use = ident not in doc["gates"]
            fd = _ensure_gate(directory, ident, doc)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            # Only a new gate changes the registration. A later owner or
            # factory failure must leave the original document byte-for-byte.
            if first_use:
                _initialize(directory, doc)
    except OSError:
        raise DrivePluginError(status=503) from None
    else:
        # Errors from the operation itself must retain their original meaning.
        held[key] = handle
        yield
    finally:
        if fd is not None:
            held.pop(key, None)
            try:
                # A fork inherits the open file description, never the admission.
                # Release our lock even if a live child retains its copy of fd.
                if os.getpid() == pid:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def object_token(obj):
    try:
        handle = object.__getattribute__(obj, "__dict__").get("_hotplug_token")
    except (AttributeError, TypeError):
        return None
    if handle is not None and not isinstance(handle, Handle):
        raise DrivePluginError("网盘实例代次无效", 409)
    return handle


def bind(handle, session, drive):
    """Bind both objects only after checking both. Never relabel a retained operation."""
    if not admitted(handle):
        raise DrivePluginError("驱动尚未取得租约", 409)
    for obj in (session, drive):
        previous = object_token(obj)
        if previous is not None and previous != handle:
            raise DrivePluginError("旧驱动实例不能接管新版本", 409)
    session._hotplug_token = handle
    drive._hotplug_token = handle


@contextmanager
def operation(service):
    handle = object_token(service)
    if handle is None:
        yield
    else:
        with lease(handle):
            yield


class _GuardedOperation:
    """Resolve the lease at call time even if the operation predates mounting."""

    __slots__ = ("_owner", "__wrapped__")

    def __init__(self, owner, value):
        object.__setattr__(self, "_owner", owner)
        object.__setattr__(self, "__wrapped__", value)

    def __call__(self, *args, **kwargs):
        with operation(self._owner):
            return self.__wrapped__(*args, **kwargs)

    # Keep a callable's signature and mutable attributes on the original object.
    def __getattr__(self, name):
        return getattr(self.__wrapped__, name)

    def __setattr__(self, name, value):
        setattr(self.__wrapped__, name, value)


def guard_callable(obj, value):
    return _GuardedOperation(obj, value)


def admitted(handle):
    return _held().get((handle.directory, handle.ident)) == handle


def require_active(ident):
    try:
        item = entry(read(), ident)
        handle = handle_for(path(), ident, item)
        if item["state"] != "active" and not admitted(handle):
            raise DrivePluginError("驱动已停止接单", 409)
        return handle
    except DrivePluginError:
        raise UnsupportedDriveError("该网盘驱动当前未接单，请检查驱动状态") from None


def fingerprint(ident):
    doc = read()
    item = doc["plugins"].get(ident)
    return hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest() if item else ""


def fingerprint_value():
    return hashlib.sha256(json.dumps(read(), sort_keys=True).encode()).hexdigest()


def implementation(ident):
    item = read()["plugins"].get(ident)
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


def protect_service(function):
    @wraps(function)
    def protected(service, *args, **kwargs):
        with operation(service):
            return function(service, *args, **kwargs)
    return protected


def protect_row(function):
    @wraps(function)
    def protected(row, *args, **kwargs):
        ident = persisted_drive_id(row)
        with lease(token(ident)):
            return function(row, *args, **kwargs)
    return protected
