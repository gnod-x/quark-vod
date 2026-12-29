"""One bounded, low-priority queue; prefetch only after verified viewing progress."""

import json
import os
import threading
import time
import urllib.request
import uuid
from collections import OrderedDict
from pathlib import Path

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.http import api_http
from quark_vod.integrations.strm import strm_manager


class SmartPrefetcher:
    def __init__(self, preheat, *, delay=30):
        self.preheat = preheat
        self.delay = delay
        self.pending = OrderedDict()
        self.lock = threading.Lock()
        self.wakeup = threading.Event()
        self.stop_event = threading.Event()
        self.thread = None

    def schedule(self, work, *, generation=None):
        if work.episode <= 0 or work.season < 0:
            return False
        key = (work.cat, work.title, work.season, work.episode, getattr(work, "variant", ""))
        with self.lock:
            if self.stop_event.is_set():
                return False
            if key not in self.pending:
                now = time.monotonic()
                self.pending[key] = (now + self.delay, now + 4 * 3600, work, generation)
            while len(self.pending) > 32:
                self.pending.popitem(last=False)
        self.wakeup.set()
        return True

    def _watching(self, work):
        settings = config.playback_settings()
        if not settings.jellyfin_enabled:
            return False
        key = config.get_jellyfin2_key(expected_api=settings.jellyfin_api)
        if not key or settings != config.playback_settings():
            return False
        req = urllib.request.Request(
            settings.jellyfin_api + "/Sessions", headers={"Authorization": 'MediaBrowser Token="' + key + '"'}
        )
        with api_http.urlopen(req, timeout=5) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                return False
            sessions = json.loads(raw)
        if not isinstance(sessions, list):
            return False
        mapped = db.get_strm_path(*work.args, **work.options)
        if not mapped:
            return False
        try:
            if mapped not in strm_manager.activation_paths(*work.args, **work.options):
                return False
        except (OSError, ValueError):
            return False
        library = Path(config.CINEMA2_DIR).resolve()
        expected = Path(mapped).resolve()
        if not expected.is_relative_to(library):
            return False
        relative = expected.relative_to(library)
        allowed = {str(expected), str(Path("/cinema2") / relative)}
        for session in sessions:
            item = session.get("NowPlayingItem") or {}
            state = session.get("PlayState") or {}
            if item.get("ParentIndexNumber") != work.season or item.get("IndexNumber") != work.episode:
                continue
            # SeriesName normally omits the year. The mapped STRM, including
            # its version suffix, is stronger identity evidence than that label.
            sources = item.get("MediaSources") or []
            source_id = state.get("MediaSourceId") or session.get("MediaSourceId")
            if source_id:
                matches = [source for source in sources if source.get("Id") == source_id]
                if len(matches) > 1 or (sources and not matches):
                    continue
                actual = matches[0].get("Path", "") if matches else ""
                if not actual or actual.startswith(("http://", "https://")):
                    # Real Sessions DTOs omit MediaSources. For STRM playback,
                    # PlaybackInfo may instead expose its remote media URL.
                    # Only the selected source's exact item id permits using
                    # the library item's local STRM path; another version or
                    # an unknown/non-item source remains unconfirmed.
                    try:
                        same_item = uuid.UUID(str(source_id)) == uuid.UUID(str(item.get("Id", "")))
                    except (ValueError, TypeError, AttributeError):
                        same_item = False
                    if not same_item:
                        continue
                    actual = item.get("Path") or ""
            elif len(sources) > 1:
                continue  # Multiple versions without a selected source are unknown.
            else:
                actual = item.get("Path") or (sources[0].get("Path", "") if sources else "")
            if os.path.normpath(actual) not in allowed:
                continue
            runtime = item.get("RunTimeTicks") or 0
            position = state.get("PositionTicks") or 0
            if runtime > 0 and position / runtime >= 0.45 and not state.get("IsPaused", False):
                return True
        return False

    def _submit(self, work, *, key=None, reservation=None):
        options = {"variant": work.variant} if getattr(work, "variant", "") else {}
        path = db.get_strm_path(work.cat, work.title, work.season, work.episode + 1, **options)
        if not path:
            return False
        with self.lock:
            if self.stop_event.is_set() or (key is not None and self.pending.get(key) is not reservation):
                return False
        if reservation is not None and reservation[3] is not None:
            options["stamp"] = reservation[3]
        self.preheat(work.cat, work.title, work.season, work.episode + 1, **options)
        return True

    def reset(self):
        with self.lock:
            if not self.stop_event.is_set():
                self.pending.clear()

    def tick(self):
        now = time.monotonic()
        with self.lock:
            due = [(key, value) for key, value in self.pending.items() if value[0] <= now]
        for key, reservation in due:
            if self.stop_event.is_set():
                break
            _, expires, work, generation = reservation
            with self.lock:
                if self.pending.get(key) is not reservation:
                    continue
                if expires <= now:
                    self.pending.pop(key)
                    continue
            try:
                watching = self._watching(work)
                with self.lock:
                    if self.pending.get(key) is not reservation:
                        continue
                complete = watching and self._submit(work, key=key, reservation=reservation)
            except Exception:
                complete = False
            with self.lock:
                if self.pending.get(key) is not reservation:
                    continue
                if complete:
                    self.pending.pop(key)
                else:
                    self.pending[key] = (now + 30, expires, work, generation)

    def _loop(self):
        try:
            while not self.stop_event.is_set():
                self.wakeup.wait(30)
                self.wakeup.clear()
                if not self.stop_event.is_set():
                    self.tick()
        finally:
            db.close()

    def start(self):
        with self.lock:
            if self.stop_event.is_set():
                raise RuntimeError("prefetch is closed")
            if self.thread is None:
                worker = threading.Thread(target=self._loop, name="smart-prefetch", daemon=True)
                worker.start()
                self.thread = worker

    def stop(self):
        with self.lock:
            self.stop_event.set()
            self.pending.clear()
        self.wakeup.set()

    def close(self):
        self.stop()
        worker = self.thread
        if worker is not None:
            worker.join()
