"""Descriptor-relative persistence for service-owned private state.

Only ENOENT means absent. A read never creates a directory or lock. Writers
must hold the file's stable business lock through the read/decide/write cycle.
No API errors, configuration, application services or implicit paths live here.
"""

from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import stat
import time

DAILY_REPORT = "daily_update_status.json"
CONTROL_LOCK = "runtime-settings.lock"  # Also the persisted drive-runtime control inode.
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class StateError(OSError):
    """Never include a path, input, secret or upstream message in diagnostics."""

    def __init__(self):
        super().__init__("private state unavailable")


class InvalidText(StateError):
    """Syntactically valid JSON containing a non-Unicode string."""


class TooLarge(StateError):
    pass


class LockBusy(StateError):
    pass


def revision_valid(value):
    return type(value) is int and 0 <= value < 2**53 - 1


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise StateError()
        value[key] = item
    return value


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise StateError()
    return value


def parse_json(raw: bytes, limit: int, *, kind=dict):
    """Strict UTF-8, no duplicate keys, non-finite numbers or ambiguous null."""
    if type(limit) is not int or limit < 1 or len(raw) > limit:
        raise TooLarge()
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_finite, parse_float=_finite
        )
        # json.loads accepts isolated UTF-16 surrogate escapes. Never accept
        # text that the UTF-8 storage encoder would be unable to write back.
        if b"\\u" in raw:
            json.dumps(value, ensure_ascii=False).encode()
        if value is None or not isinstance(value, kind):
            raise StateError()
        return value
    except UnicodeEncodeError:
        raise InvalidText() from None
    except (ValueError, RecursionError, OverflowError):
        raise StateError() from None


def _name(name):
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise StateError()
    return name


def open_directory(path, *, create=False, owned=False):
    """Return a caller-owned descriptor. Missing read-only directories return None."""
    fd = None
    try:
        fd = os.open("/", _DIR_FLAGS)
        for part in Path(os.path.abspath(path)).parts[1:]:
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    return None
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                os.fsync(fd)
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_mode & stat.S_IWOTH or (owned and info.st_uid != os.geteuid()):
            raise StateError()
        result, fd = fd, None
        return result
    except (OSError, ValueError):
        raise StateError() from None
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def directory(path, *, create=False, owned=False):
    fd = open_directory(path, create=create, owned=owned)
    try:
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _daily_report(directory, info):
    # Older checkpoints used the process umask. Group write is safe only
    # inside a directory accessible solely by its owner.
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o002
    ):
        raise StateError()
    if info.st_mode & 0o020:
        parent = os.fstat(directory)
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
            raise StateError()


def _validate(_directory, info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise StateError()


def check_file(fd):
    _validate(None, os.fstat(fd))


def _stat(directory, name):
    if type(directory) is not int:
        raise StateError()
    try:
        return os.stat(_name(name), dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise StateError() from None


def exists(directory, name):
    """Any existing directory entry blocks first-time initialization."""
    return _stat(directory, name) is not None


def _open_lock(path, parent, name, timeout):
    lock = None
    try:
        lock = os.open(_name(name), os.O_RDWR | os.O_CREAT | _FLAGS, 0o600, dir_fd=parent)
        check_file(lock)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockBusy()
                time.sleep(min(remaining, 0.02))
        # A waiter may have opened a lock that disappeared during contention.
        with directory(path) as current:
            if current is None or not os.path.samestat(os.fstat(current), os.fstat(parent)):
                raise StateError()
        named = _stat(parent, name)
        check_file(lock)
        if named is None or not os.path.samestat(os.fstat(lock), named):
            raise StateError()
        result, lock = lock, None
        return result
    except StateError:
        raise
    except OSError:
        raise StateError() from None
    finally:
        if lock is not None:
            os.close(lock)


@contextmanager
def locked(path, name=CONTROL_LOCK, *, timeout=2.0, owned=False):
    """Lock a separate inode. Do not translate exceptions from the caller."""
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("invalid lock timeout")
    with directory(path, create=True, owned=owned) as parent:
        pid = os.getpid()
        lock = _open_lock(path, parent, name, timeout)
        try:
            yield parent
        finally:
            try:
                # A forked child may still own a duplicate descriptor.
                if os.getpid() == pid:
                    fcntl.flock(lock, fcntl.LOCK_UN)
            finally:
                os.close(lock)


def _read_bytes(directory, name, limit, validate):
    if type(directory) is not int or type(limit) is not int or limit < 1:
        raise StateError()
    try:
        try:
            fd = os.open(_name(name), os.O_RDONLY | _FLAGS, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            validate(directory, os.fstat(fd))
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise TooLarge()
        return raw
    except StateError:
        raise
    except OSError:
        raise StateError() from None


def read_bytes(directory, name, limit):
    return _read_bytes(directory, name, limit, _validate)


def read_json(directory, name, limit, *, kind=dict):
    raw = read_bytes(directory, name, limit)
    return None if raw is None else parse_json(raw, limit, kind=kind)


def _target(directory, name, validate=_validate):
    info = _stat(directory, name)
    if info is None:
        return None
    validate(directory, info)
    return _identity(info)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


def _publish(directory, name, raw, limit, validate, create_only):
    """Replace one private file. A late directory fsync failure is outcome-unknown."""
    if type(limit) is not int or limit < 1 or len(raw) > limit:
        raise TooLarge()
    previous = _target(directory, name, validate)
    if create_only and previous is not None:
        raise StateError()
    temporary = ".qv-" + secrets.token_hex(16)
    created = None
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            created = os.fstat(fd)
            os.fchmod(fd, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
            check_file(fd)
        named = _stat(directory, temporary)
        if (
            named is None
            or not os.path.samestat(created, named)
            or _target(directory, name, validate) != previous
        ):
            raise StateError()
        if create_only:
            # linkat provides atomic no-replace even against a non-cooperating
            # creator. Until the scratch name is gone all reads fail closed.
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            os.unlink(temporary, dir_fd=directory)
        else:
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        created = None
        os.fsync(directory)
    except OSError:
        raise StateError() from None
    finally:
        if created is not None:
            try:
                # Never unlink a colliding name or another writer's replacement.
                named = _stat(directory, temporary)
                if named is not None and os.path.samestat(created, named):
                    os.unlink(temporary, dir_fd=directory)
            except OSError:
                pass  # Cleanup must not mask the original publication failure.


def write_bytes(directory, name, raw, limit, *, create_only=False):
    _publish(directory, name, raw, limit, _validate, create_only)


def _encode(value):
    if not isinstance(value, (dict, list)):
        raise StateError()
    try:
        raw = (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise StateError() from None
    return raw


def write_json(directory, name, value, limit, *, create_only=False):
    write_bytes(directory, name, _encode(value), limit, create_only=create_only)


def read_daily_report(directory, limit):
    raw = _read_bytes(directory, DAILY_REPORT, limit, _daily_report)
    return None if raw is None else parse_json(raw, limit)


def write_daily_report(directory, value, limit):
    # The sole legacy exception is the previous checkpoint. New files are 0600.
    _publish(directory, DAILY_REPORT, _encode(value), limit, _daily_report, False)


def remove(directory, name, *, missing_ok=False, expected=None):
    current = _target(directory, name)
    if current is None:
        if missing_ok:
            return
        raise StateError()
    if expected is not None and current != _identity(expected):
        raise StateError()
    try:
        os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    except OSError:
        raise StateError() from None
