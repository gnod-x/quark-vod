"""Cross-process coordination for host jobs and the container.

Playback holds a shared library lease until readiness and activation complete.
Destructive jobs take an exclusive lease; overlapping maintenance skips safely.
Locks live in the shared data volume, never in a container's private /tmp.
"""
from contextlib import contextmanager
from functools import wraps
import fcntl
import hashlib
import json
import math
import os
import stat
import threading
import time
import urllib.request

from quark_vod.domain.identity import normalize
from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config

_local = threading.local()
_SESSION_LIMIT = 2 * 1024**2


class Busy(RuntimeError):
    pass


def work_lock_name(cat, title, season, variant=''):
    """One season identity for resolver, transfer, recovery and publishers."""
    return 'work:' + repr((normalize(cat), normalize(title).casefold(), season, variant))


def strm_write_lock(path):
    # Short content transactions also protect saved playback, which deliberately
    # bypasses the potentially slow season lock. Order: library, work, STRM.
    return file_lock('strm:' + os.path.abspath(path), timeout=2)


AUTOMATION_TASKS = ("staging", "ghosts", "airing", "upgrade", "digest")


def _lock_filename(name):
    return hashlib.sha256(name.encode()).hexdigest() + ".lock"


def _empty_lock(info):
    return stat.S_ISREG(info.st_mode) and info.st_size == 0 and info.st_nlink == 1


def _check_lock(directory, filename, descriptor):
    opened = os.fstat(descriptor)
    try:
        active = os.lstat(os.path.join(config.DATA_DIR, "locks"))
        named = os.lstat(filename, dir_fd=directory)
    except OSError:
        raise Busy("锁文件已变化，停止操作") from None
    if (not os.path.samestat(active, os.fstat(directory))
            or not _empty_lock(opened) or not _empty_lock(named)
            or not os.path.samestat(opened, named)):
        raise Busy("锁文件异常，停止操作")


@contextmanager
def _lock_directory():
    path = os.path.join(config.DATA_DIR, "locks")
    try:
        os.makedirs(path, mode=0o1777)
        os.chmod(path, 0o1777, follow_symlinks=False)
    except FileExistsError:
        pass
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield directory
    finally:
        os.close(directory)


def _open_lock(directory, filename):
    # Read-only descriptors also work for exclusive flock on Linux. Files
    # shared by root and non-root writers need no permission changes.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        return os.open(filename, flags, dir_fd=directory)
    except FileNotFoundError:
        try:
            return os.open(filename, flags | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=directory)
        except FileExistsError:
            return os.open(filename, flags, dir_fd=directory)


@contextmanager
def file_lock(name, *, exclusive=True, timeout=0):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("invalid lock timeout")
    pid = os.getpid()
    if getattr(_local, "pid", None) != pid:
        _local.pid, _local.held, _local.maintenance = pid, {}, False
    held = _local.held
    if name in held:
        if exclusive and not held[name]:
            raise RuntimeError("cannot upgrade an active shared lease")
        yield
        return
    # Offline pruning may try-lock the library without waiting.
    if timeout and name == "library" and any(key.startswith(("work:", "strm:")) for key in held):
        raise RuntimeError("library lease must precede work and STRM locks")
    if timeout and name.startswith("work:") and any(key.startswith("strm:") for key in held):
        raise RuntimeError("work lock must precede STRM locks")

    filename = _lock_filename(name)
    # Never unlink on release. Waiting peers may already hold this inode.
    with _lock_directory() as directory, os.fdopen(_open_lock(directory, filename), "rb") as stream:
        descriptor = stream.fileno()
        _check_lock(directory, filename, descriptor)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Busy("影院维护或转存正在进行，请稍后重试") from None
                time.sleep(min(0.05, remaining))
        _check_lock(directory, filename, descriptor)
        held[name] = exclusive
        try:
            yield directory, descriptor
        finally:
            held.pop(name)
            if os.getpid() == pid:
                fcntl.flock(stream, fcntl.LOCK_UN)


def playback_lease():
    return file_lock("library", exclusive=False, timeout=2)


@contextmanager
def maintenance_window(timeout=0):
    with file_lock("library", exclusive=True, timeout=timeout):
        if _local.maintenance:
            yield
            return
        ensure_idle()
        _local.maintenance = True
        try:
            yield
        finally:
            _local.maintenance = False


def maintenance(fn=None, *, timeout=0):
    def decorate(action):
        @wraps(action)
        def guarded(*args, **kwargs):
            with maintenance_window(timeout):
                return action(*args, **kwargs)
        return guarded

    return decorate if fn is None else decorate(fn)


def ensure_idle():
    """Do not remove/relocate media while Jellyfin reports an active session.

    Missing database/credentials and unknown session state stop maintenance.
    Offline business fixtures must explicitly substitute this external guard;
    absence of a production database is never evidence that the library is idle.
    """
    if not config.VOD_MAINTENANCE_ENABLED:
        raise Busy('自动维护未启用')
    if not config.VOD_JELLYFIN_ENABLED:
        raise Busy('未配置媒体库保护集成，暂缓维护')
    if not os.path.isfile(config.JELLYFIN2_DB):
        raise Busy('Jellyfin 保护数据库缺失或不可访问，暂缓维护')
    key = config.get_jellyfin2_key()
    if not key:
        raise Busy('无法读取 Jellyfin 凭证，暂缓维护')
    request = urllib.request.Request(config.JELLYFIN2_API + '/Sessions',
        headers={'Authorization': 'MediaBrowser Token="' + key + '"'})
    try:
        with api_http.urlopen(request, timeout=5) as response:
            payload = response.read(_SESSION_LIMIT + 1)
        if len(payload) > _SESSION_LIMIT:
            raise ValueError("oversized session response")
        sessions = json.loads(payload)
        if not isinstance(sessions, list) or not all(isinstance(s, dict) for s in sessions):
            raise ValueError('invalid session response')
    except Exception as exc:
        raise Busy('无法核对 Jellyfin 播放状态，暂缓维护') from exc
    if any(session.get('NowPlayingItem') is not None for session in sessions):
        raise Busy('Jellyfin 正在播放，暂缓维护')
