"""Explicit offline repair of restored drive runtime lock identities.

This command cannot prove that processes holding an unlinked lock inode have
stopped. Applying a plan requires the operator to stop every API, worker and
other writer first. It never changes account settings, owner files or data.
"""
from __future__ import annotations

from copy import deepcopy
import fcntl
import hashlib
import json
import os
import re
import secrets

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.drives import runtime
from quark_vod.domain.shares import BUILTINS
from quark_vod.infrastructure.drives import document

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class RuntimeMaintenanceError(RuntimeError):
    """Safe operator-facing error without source data, paths or credentials."""

    def __init__(self, code="drive_runtime_invalid"):
        super().__init__("驱动运行状态维护未完成，请核对完整恢复集并停止全部写者后重试")
        self.code = code


def _source(directory):
    raw = private.read_bytes(directory, runtime.FILE, document.MAX_BYTES)
    if raw is None:
        raise RuntimeMaintenanceError("drive_runtime_missing")
    return raw


def _require_marker(parent):
    raw = private.read_bytes(parent, runtime.MARKER, 8)
    if raw is None or raw != b"1":
        raise RuntimeMaintenanceError("drive_runtime_marker_invalid")


def _check_directories(parent, directory):
    current = private.open_directory(config.DATA_DIR)
    if current is None:
        raise RuntimeMaintenanceError("drive_runtime_source_changed")
    try:
        named_runtime = os.stat("drive-runtime", dir_fd=parent, follow_symlinks=False)
        if (runtime.lock_identity(os.fstat(current)) != runtime.lock_identity(os.fstat(parent))
                or runtime.lock_identity(named_runtime) != runtime.lock_identity(os.fstat(directory))):
            raise RuntimeMaintenanceError("drive_runtime_source_changed")
    finally:
        os.close(current)


def _open_lock(directory, ident, *, create=False):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(runtime.lock_name(ident), flags, 0o600, dir_fd=directory)
    except FileNotFoundError:
        if not create:
            return None
        raise
    try:
        private.check_file(fd)
        info = os.fstat(fd)
        named = os.stat(runtime.lock_name(ident), dir_fd=directory, follow_symlinks=False)
        if runtime.lock_identity(info) != runtime.lock_identity(named):
            raise RuntimeMaintenanceError()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeMaintenanceError("drive_runtime_busy") from None
        return fd
    except BaseException:
        os.close(fd)
        raise


def _plan(doc, raw):
    plugins = deepcopy(doc["plugins"])
    for ident in BUILTINS:
        plugins.setdefault(ident, {"state": "active", "generation": "0" * 32})
    if len(plugins) > document.MAX_DRIVES or not private.revision_valid(doc["revision"] + 1):
        raise RuntimeMaintenanceError("drive_runtime_limit")
    lock_ids = [document.CONTROL, *sorted(plugins)]
    prospective = {
        "schema": document.SCHEMA, "revision": doc["revision"] + 1,
        "plugins": deepcopy(plugins),
        "gates": {ident: [2**128 - 1, 2**128 - 1] for ident in lock_ids},
    }
    if len(json.dumps(prospective, ensure_ascii=False).encode()) > document.MAX_BYTES:
        raise RuntimeMaintenanceError("drive_runtime_limit")
    return plugins, lock_ids, {
        "source_schema": doc["schema"], "target_schema": document.SCHEMA,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "revision": doc["revision"], "source_revision": doc["revision"],
        "next_revision": doc["revision"] + 1,
        "generation_changes": len(plugins), "gate_bindings": len(lock_ids),
        "writers_must_be_stopped": True,
    }


def rebind_locks(*, apply=False, writers_stopped=False, expected_sha256=None):
    """Read a frozen plan, or apply it in an explicitly stopped-writer window."""
    if apply and (not writers_stopped or type(expected_sha256) is not str
                  or not _SHA256.fullmatch(expected_sha256)):
        raise RuntimeMaintenanceError("drive_runtime_apply_confirmation_required")
    directory = parent = None
    opened, created = {}, {}
    write_started = False
    try:
        parent = private.open_directory(config.DATA_DIR)
        directory = private.open_directory(runtime.path())
        if parent is None or directory is None:
            raise RuntimeMaintenanceError("drive_runtime_missing")
        _require_marker(parent)
        raw = _source(directory)
        doc = document.parse_document(raw, offline=True)
        plugins, lock_ids, result = _plan(doc, raw)
        if apply and result["source_sha256"] != expected_sha256:
            raise RuntimeMaintenanceError("drive_runtime_source_changed")
        missing = []
        # Opening existing locks only is read-only with respect to the files.
        # The control lock is held first, then every present per-drive lock.
        for ident in lock_ids:
            fd = _open_lock(directory, ident)
            if fd is None:
                missing.append(ident)
            else:
                opened[ident] = fd
        _check_directories(parent, directory)
        _require_marker(parent)
        if _source(directory) != raw:
            raise RuntimeMaintenanceError("drive_runtime_source_changed")
        result.update(mode="apply" if apply else "dry-run", missing_locks=len(missing))
        if not apply:
            return result
        for ident in missing:
            fd = _open_lock(directory, ident, create=True)
            opened[ident] = fd
            created[ident] = runtime.lock_identity(os.fstat(fd))
        # A concurrent writer or filesystem replacement is not repaired by guess.
        _check_directories(parent, directory)
        _require_marker(parent)
        if _source(directory) != raw:
            raise RuntimeMaintenanceError("drive_runtime_source_changed")
        gates = {}
        for ident, fd in opened.items():
            private.check_file(fd)
            actual = runtime.lock_identity(os.fstat(fd))
            named = os.stat(runtime.lock_name(ident), dir_fd=directory, follow_symlinks=False)
            if runtime.lock_identity(named) != actual:
                raise RuntimeMaintenanceError("drive_runtime_source_changed")
            gates[ident] = actual
        for item in plugins.values():
            item["generation"] = secrets.token_hex(16)
        target = {
            "schema": document.SCHEMA, "revision": doc["revision"] + 1,
            "plugins": plugins, "gates": gates,
        }
        encoded = json.dumps(target, ensure_ascii=False).encode()
        document.parse_document(encoded)
        # Once atomic persistence starts, a late fsync error cannot prove that
        # replacement did not happen. Preserve all identities for recovery.
        write_started = True
        private.write_bytes(directory, runtime.FILE, encoded, document.MAX_BYTES)
        return {**result, "revision": target["revision"], "result": "rebound"}
    except RuntimeMaintenanceError:
        raise
    except (OSError, ValueError, TypeError, KeyError,
            document.DrivePluginError):
        raise RuntimeMaintenanceError() from None
    finally:
        if not write_started and directory is not None:
            for ident, identity in created.items():
                try:
                    named = os.stat(runtime.lock_name(ident), dir_fd=directory,
                                    follow_symlinks=False)
                    if runtime.lock_identity(named) == identity:
                        os.unlink(runtime.lock_name(ident), dir_fd=directory)
                except OSError:
                    pass
        for fd in opened.values():
            os.close(fd)
        if directory is not None:
            os.close(directory)
        if parent is not None:
            os.close(parent)


def cli_main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="quark-vod drives", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    rebind = commands.add_parser("rebind-locks", allow_abbrev=False,
        help="Plan or apply offline repair after all API and worker writers stop")
    rebind.add_argument("--apply", action="store_true")
    rebind.add_argument("--writers-stopped", action="store_true",
        help="Confirm every API, worker and old writer has been stopped")
    rebind.add_argument("--expected-sha256", help="Frozen source_sha256 from dry-run")
    args = parser.parse_args(argv)
    try:
        result = rebind_locks(apply=args.apply, writers_stopped=args.writers_stopped,
                              expected_sha256=args.expected_sha256)
    except RuntimeMaintenanceError as error:
        print(json.dumps({"ok": False, "code": error.code, "error": str(error)},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0
