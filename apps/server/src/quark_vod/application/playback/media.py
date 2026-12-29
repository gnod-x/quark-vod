"""Versioned player links and per-application stream admission."""

import hashlib
import json
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from quark_vod.domain.transfer_state import persisted_drive_id
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.infrastructure.cache.media_cache import RangeCache
from quark_vod.infrastructure.config import config, runtime_document
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.http import cleaner
from quark_vod.integrations.strm import strm_manager


def version(row):
    drive_id = persisted_drive_id(row)
    identity = "\0".join((drive_id, str(row["id"]), row["remote_path"], str(row["file_size"])))
    generation = drive_runtime.fingerprint(drive_id)
    if generation:
        identity += "\0" + generation
    try:
        settings = config.saved_runtime()
    except runtime_document.RuntimeSettingsError:
        raise cleaner.CleanStreamError(503, "playback configuration unavailable") from None
    current = config.playback_settings()
    backend = (
        current.api,
        current.public,
        current.internal_downloads,
        current.user,
        current.password,
        current.mount,
        current.root,
        current.play_mount,
        current.play_root,
    )
    if isinstance(settings, dict):
        fields = (
            "openlist_api",
            "openlist_public",
            "openlist_admin_user",
            "openlist_admin_pass",
            "quark_mount",
            "quark_vod_root",
            "quark_play_mount",
            "quark_play_root",
        )
        backend += tuple(settings.get(key) for key in fields)
    identity += "\0backend:" + hashlib.sha256(json.dumps(backend).encode()).hexdigest()
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def player_url(row, url):
    """Choose the same versioned route for HEAD, GET and browser playback."""
    path = row["remote_path"].lower()
    cached = path.endswith((".mp4", ".m4v", ".mov", ".mp41"))
    if not cached and not (config.VOD_MKV_RANGE_CACHE and path.endswith(".mkv")):
        return url
    parsed = urlsplit(url)
    skip = int(parse_qs(parsed.query).get("skip", ["0"])[0]) if parsed.path.endswith("/clean") else 0
    return playback_url(row, skip)


def playback_url(row, skip=0):
    return f"{config.PENDING_BASE_URL}/media/{row['id']}?v={version(row)}&skip={skip}"


def bind_clean_url(row, url):
    """Bind newly issued VOD cleaning routes to the saved owner and generation."""
    parsed = urlsplit(url)
    if parsed.path.rstrip("/").endswith("/clean"):
        query = (
            parsed.query
            + ("&" if parsed.query else "")
            + urlencode(
                {
                    "transfer_id": row["id"],
                    "v": version(row),
                }
            )
        )
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))
    return url


@dataclass(frozen=True, slots=True)
class StreamGeneration:
    epoch: int
    settings: config.PlaybackSettings


class MediaStreams:
    """Bound foreground streams, read-ahead and asynchronous 404/5xx repairs."""

    def __init__(self, heal_remote):
        self.stream_slots = threading.BoundedSemaphore(32)
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._recording = set()
        self._access = OrderedDict()
        self._recent = OrderedDict()
        self._heal_remote = heal_remote
        self._repairs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clean-heal")
        self._capacity = threading.BoundedSemaphore(16)
        self._closed = False
        self._epoch = 0
        self._settings = config.playback_settings()
        self.cache = RangeCache(on_unavailable=partial(self.request_repair, epoch=self._epoch))

    def generation(self):
        with self._lock:
            current = config.playback_settings()
            if not self._closed and current != self._settings:
                self._invalidate(current)
            return StreamGeneration(self._epoch, current)

    def require_generation(self, generation):
        with self._lock:
            if self._closed or generation != StreamGeneration(self._epoch, config.playback_settings()):
                raise cleaner.CleanStreamError(409, "playback configuration changed")

    def record_access(self, transfer_id):
        key = config.STATE_DB, transfer_id
        now = time.monotonic()
        with self._lock:
            if self._closed or key in self._recording or now - self._access.get(key, -1e9) < 120:
                return
            self._recording.add(key)
        try:
            db.record_access(transfer_id)
            with self._lock:
                if not self._closed:
                    self._access[key] = now
                    self._access.move_to_end(key)
                    if len(self._access) > 4096:
                        self._access.popitem(last=False)
        finally:
            with self._idle:
                self._recording.remove(key)
                if not self._recording:
                    self._idle.notify_all()

    def reset(self):
        with self._lock:
            if self._closed:
                return
            self._invalidate(config.playback_settings())

    def _invalidate(self, settings):
        self._settings = settings
        self._epoch += 1
        self._recent.clear()
        self.cache.invalidate(on_unavailable=partial(self.request_repair, epoch=self._epoch))

    def _accepts_repair(self, epoch):
        return not self._closed and epoch == self._epoch and self._settings == config.playback_settings()

    def request_repair(self, raw_url, *, epoch):
        if self._heal_remote is None:
            return
        try:
            remote = strm_manager.parse_live_remote_path(raw_url)
            if not remote:
                return
            with self._lock:
                now = time.monotonic()
                if not self._accepts_repair(epoch) or self._recent.get(remote, -1e9) > now - 600:
                    return
                if not self._capacity.acquire(blocking=False):
                    return
                try:
                    self._repairs.submit(self._repair, remote, self._epoch)
                except BaseException:
                    self._capacity.release()
                    raise
                self._recent[remote] = now
                self._recent.move_to_end(remote)
                if len(self._recent) > 500:
                    self._recent.popitem(last=False)
        except Exception:
            # Optional repair must never mask the upstream HTTP error.
            return

    def _repair(self, remote, epoch):
        try:
            with self._lock:
                if not self._accepts_repair(epoch):
                    return
            self._heal_remote(remote)
        except Exception as exc:
            print(f"[{config.SERVICE_NAME}] [clean自愈] 回退失败: {type(exc).__name__}", flush=True)
        finally:
            self._capacity.release()
            db.close()

    def stop(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._settings = None
            self._epoch += 1
            self._recent.clear()
            self._access.clear()
            self.cache.stop()

    def close(self):
        self.stop()
        with self._idle:
            self._idle.wait_for(lambda: not self._recording)
        try:
            self.cache.close()
        finally:
            self._repairs.shutdown(wait=True)
