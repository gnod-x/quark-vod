"""Offline lock pruning. Runtime leases never depend on the scheduler's task list."""

import fcntl
import os
import re

from quark_vod.infrastructure.config.automation_settings import TASKS
from quark_vod.infrastructure.database.coordination import (
    AUTOMATION_TASKS, Busy, _check_lock, _empty_lock, _lock_filename, file_lock,
)

_LOCK_NAME = re.compile(r"[0-9a-f]{64}\.lock")


def _singleton_locks():
    names = {
        "library", "workbench:global", "workbench-calendar", "workbench-skip-rules",
        "workbench-mkv", "episode-artwork", "rss-subscriber", "douban-watchlist",
        "telegram-wishlist", "wecom-wishlist",
    }
    names.update("automation:" + task for task in (*AUTOMATION_TASKS, *TASKS))
    return {_lock_filename(name) for name in names}


def _inspect_lock(directory, name, dry_run):
    before = os.lstat(name, dir_fd=directory)
    if not _empty_lock(before):
        return "kept"
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "active"
        locked = os.fstat(fd)
        current = os.lstat(name, dir_fd=directory)
        if (not _empty_lock(locked) or not _empty_lock(current)
                or not os.path.samestat(before, locked) or not os.path.samestat(locked, current)):
            return "kept"
        if not dry_run:
            os.unlink(name, dir_fd=directory)
        return "eligible"
    finally:
        os.close(fd)


def prune_lock_files(*, dry_run=True, writers_stopped=False):
    """Offline only. An idle flock cannot rule out another writer about to wait."""
    if not dry_run and not writers_stopped:
        raise ValueError("清理锁文件前必须确认全部写入进程已停止")
    scanned = active = eligible = errors = 0
    with file_lock("library", exclusive=True, timeout=0) as lease:
        if lease is None:
            raise Busy("不能在其他片库操作中清理锁文件")
        directory, descriptor = lease
        reserved = _singleton_locks()
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".lock"):
                    continue
                scanned += 1
                if not _LOCK_NAME.fullmatch(entry.name) or entry.name in reserved:
                    continue
                _check_lock(directory, _lock_filename("library"), descriptor)
                try:
                    outcome = _inspect_lock(directory, entry.name, dry_run)
                except OSError:
                    errors += 1
                    continue
                active += outcome == "active"
                eligible += outcome == "eligible"
    pruned = 0 if dry_run else eligible
    return {
        "dry_run": dry_run, "scanned": scanned, "kept": scanned - pruned,
        "active": active, "eligible": eligible, "pruned": pruned, "errors": errors,
    }
