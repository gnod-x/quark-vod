"""Bounded Range cache for MP4-family files and optionally Matroska.

The cache never downloads a complete movie. It retains at most 24 MiB for five
minutes, coalesces identical block reads, pipelines bounded sequential read-ahead
across multiple blocks and reserves upstream slots for immediate foreground seeks.
The HTTP adapter accepts a saved transfer ID and version, never an arbitrary URL.
"""
import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from quark_vod.workers.cleanup import cleaner
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.http import download_http

BLOCK_SIZE = 2 * 1024 * 1024
MAX_BYTES = 24 * 1024**2
TTL = 300
PREFETCH_BLOCKS = 3
PREFETCH_WORKERS = 3
FETCH_SLOTS = 5
CHUNK_SIZE = 128 * 1024
SUSTAINED_READ = 512 * 1024


def version(row):
    from quark_vod.engine.drives.drive_plugins import fingerprint
    from quark_vod.engine.drives.drives import persisted_drive_id

    drive_id = persisted_drive_id(row)
    identity = "\0".join((drive_id, str(row["id"]), row["remote_path"], str(row["file_size"])))
    generation = fingerprint(drive_id)
    if generation:
        identity += "\0" + generation
    settings = config._saved_runtime_doc()
    if settings == 'unavailable':
        raise cleaner.CleanStreamError(503, "playback configuration unavailable")
    backend = (
        config.OPENLIST_API, config.OPENLIST_PUBLIC, config.VOD_OPENLIST_INTERNAL_DOWNLOADS,
        config.OPENLIST_ADMIN_USER, config.OPENLIST_ADMIN_PASS,
        config.QUARK_MOUNT, config.QUARK_VOD_ROOT,
        config.QUARK_PLAY_MOUNT, config.QUARK_PLAY_ROOT,
    )
    if isinstance(settings, dict):
        fields = (
            'openlist_api', 'openlist_public', 'openlist_admin_user',
            'openlist_admin_pass', 'quark_mount', 'quark_vod_root',
            'quark_play_mount', 'quark_play_root',
        )
        backend += tuple(settings.get(key) for key in fields)
    identity += '\0backend:' + hashlib.sha256(json.dumps(backend).encode()).hexdigest()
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
        query = parsed.query + ("&" if parsed.query else "") + urlencode({
            "transfer_id": row["id"], "v": version(row),
        })
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))
    return url


@dataclass(frozen=True)
class _Block:
    data: bytes
    total: int
    expires_at: float


class _BlockStore:
    """Byte-bounded LRU. The cache mutex protects both entries and accounting."""

    def __init__(self, max_bytes, ttl):
        self.entries = OrderedDict()
        self.size = 0
        self.max_bytes = max_bytes
        self.ttl = ttl

    def clear(self):
        self.entries.clear()
        self.size = 0

    def _remove(self, key):
        self.size -= len(self.entries.pop(key).data)

    def discard_mismatched(self, scope, total):
        """Discard only conflicting blocks of this media, including read-ahead."""
        for key, block in list(self.entries.items()):
            if key[:-1] == scope and block.total != total:
                self._remove(key)

    def discard_scope(self, scope):
        """Discard every cached block belonging to one media scope."""
        for key in list(self.entries):
            if key[:-1] == scope:
                self._remove(key)

    def get(self, key, *, touch=True):
        block = self.entries.get(key)
        if block is None:
            return None
        if block.expires_at <= time.monotonic():
            self._remove(key)
            return None
        if touch:
            self.entries.move_to_end(key)
        return block.data, block.total

    def put(self, key, data, total):
        if len(data) > self.max_bytes:
            return
        now = time.monotonic()
        for old in list(self.entries):
            if self.entries[old].expires_at <= now:
                self._remove(old)
        while self.size + len(data) > self.max_bytes:
            self._remove(next(iter(self.entries)))
        self.entries[key] = _Block(data, total, now + self.ttl)
        self.size += len(data)


@dataclass
class _Flight:
    """Keep the result for current waiters even if the LRU has evicted it."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0
    result: tuple[bytes, int] | None = None


@dataclass(frozen=True)
class _Range:
    start: int
    end: int
    total: int
    partial: bool
    open_ended: bool

    def headers(self, content_type):
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": content_type or "video/mp4",
            "Content-Length": str(self.end - self.start + 1),
            "Cache-Control": "private, no-store",
        }
        if self.partial:
            headers["Content-Range"] = f"bytes {self.start}-{self.end}/{self.total}"
        return headers

    def prefetch_after(self, block_size, first_length):
        """Open probes must consume data before they can start read-ahead."""
        if not self.open_ended:
            return 0
        threshold = SUSTAINED_READ if block_size >= SUSTAINED_READ else max(1, block_size // 4)
        return min(first_length - self.start % block_size, threshold)


class RangeCache:
    """One epoch per configuration, one in-flight fetch per complete block key."""

    def __init__(
        self,
        block_size=BLOCK_SIZE,
        max_bytes=MAX_BYTES,
        ttl=TTL,
        prefetch_blocks=PREFETCH_BLOCKS,
        prefetch_workers=PREFETCH_WORKERS,
        fetch_slots=FETCH_SLOTS,
    ):
        if block_size <= 0:
            raise ValueError("block_size must be positive")
        self.block_size = block_size
        self.prefetch_workers = max(1, int(prefetch_workers))
        slots = max(1, int(fetch_slots))
        # Keep two blocks for audio/video probes, and two upstream slots for seeks.
        prefetch_limit = max(0, slots - 2)
        self.prefetch_blocks = (
            0 if prefetch_limit == 0
            else max(0, min(int(prefetch_blocks), max_bytes // block_size - 2))
        )
        self._fetch_slots = threading.BoundedSemaphore(slots)
        self._prefetch_slots = (
            threading.BoundedSemaphore(prefetch_limit) if prefetch_limit else None
        )
        self._store = _BlockStore(max_bytes, ttl)
        self._lock = threading.RLock()
        self._flights = {}
        self._prefetching = set()
        self._prefetch_pool = None
        self._closed = False
        self._epoch = 0

    @property
    def _bytes(self):
        return self._store.size

    @property
    def _entries(self):
        return self._store.entries

    def invalidate(self):
        """An old in-flight fetch cannot repopulate the current cache epoch."""
        with self._lock:
            self._epoch += 1
            self._store.clear()

    def _check_epoch(self, epoch):
        if epoch != self._epoch:
            raise cleaner.CleanStreamError(409, "playback configuration changed")

    @contextmanager
    def _block_lock(self, key, *, blocking=True):
        """Never hold the cache mutex while waiting for a producer or upstream."""
        with self._lock:
            flight = self._flights.get(key)
            if flight is None:
                flight = self._flights[key] = _Flight()
            flight.users += 1
        acquired = False
        try:
            acquired = flight.lock.acquire(blocking=blocking)
            yield flight if acquired else None
        finally:
            if acquired:
                flight.lock.release()
            with self._lock:
                flight.users -= 1
                if not flight.users:
                    del self._flights[key]

    def _fetch(self, url, skip, index):
        start = index * self.block_size
        end = start + self.block_size - 1
        with closing(cleaner.open_clean_stream(
            url, skip, f"bytes={start}-{end}", opener=download_http.urlopen,
        )) as stream:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", stream.headers.get("Content-Range", ""))
            if stream.status != 206 or not match or stream.discard > 8:
                raise cleaner.CleanStreamError(502, "media source must support bounded byte ranges")
            left, right, total = map(int, match.groups())
            if left != start or right != min(end, total - 1) or right < left:
                raise cleaner.CleanStreamError(502, "invalid media block bounds")
            data = b"".join(stream.chunks())
            if len(data) != right - left + 1:
                raise cleaner.CleanStreamError(502, "invalid media block length")
            return data, total

    def _checked(self, key, result, expected_total):
        """Validate every hit and every producer under the LRU lock before publication."""
        if expected_total is not None and result[1] != expected_total:
            self._store.discard_scope(key[:-1])
            raise cleaner.CleanStreamError(502, "media size mismatch")
        return result

    def block(self, identity, url, skip, index, *, epoch=None, prefetch=False, expected_total=None):
        with self._lock:
            if epoch is None:
                epoch = self._epoch
            self._check_epoch(epoch)
            key = (epoch, identity, url, skip, index)
            cached = self._store.get(key)
            if cached is not None:
                return self._checked(key, cached, expected_total)

        with self._block_lock(key, blocking=not prefetch) as flight:
            if flight is None:
                return None
            with self._lock:
                self._check_epoch(epoch)
                cached = flight.result or self._store.get(key)
                if cached is not None:
                    return self._checked(key, cached, expected_total)

            if not self._fetch_slots.acquire(blocking=not prefetch):
                return None
            try:
                with self._lock:
                    self._check_epoch(epoch)
                fetched = self._fetch(url, skip, index)
            finally:
                self._fetch_slots.release()

            with self._lock:
                self._check_epoch(epoch)
                if expected_total is None:
                    self._store.discard_mismatched(key[:-1], fetched[1])
                flight.result = self._checked(key, fetched, expected_total)
                self._store.put(key, *flight.result)
            return flight.result

    def _prefetch_one(self, identity, url, skip, index, epoch, expected_total=None):
        if self._prefetch_slots is None:
            return
        if not self._prefetch_slots.acquire(blocking=False):
            return
        try:
            self.block(identity, url, skip, index, epoch=epoch, prefetch=True, expected_total=expected_total)
        except (cleaner.CleanStreamError, OSError):
            # A foreground reader can retry. Never cache a failed flight.
            return
        finally:
            self._prefetch_slots.release()

    def _prefetch_finished(self, key, future):
        with self._lock:
            self._prefetching.discard(key)

    def _schedule_prefetch(self, identity, url, skip, start_index, end_index, epoch, expected_total=None):
        stop = min(end_index + 1, start_index + self.prefetch_blocks)
        with self._lock:
            if self._closed or epoch != self._epoch:
                return
            for index in range(start_index, stop):
                if len(self._prefetching) >= self.prefetch_workers * 2:
                    break
                key = (epoch, identity, url, skip, index)
                if key in self._prefetching or key in self._flights:
                    continue
                if self._store.get(key, touch=False) is not None:
                    continue
                if self._prefetch_pool is None:
                    self._prefetch_pool = ThreadPoolExecutor(
                        max_workers=self.prefetch_workers, thread_name_prefix="media-prefetch",
                    )
                try:
                    future = self._prefetch_pool.submit(
                        self._prefetch_one, identity, url, skip, index, epoch, expected_total,
                    )
                except RuntimeError:
                    return
                self._prefetching.add(key)
                future.add_done_callback(partial(self._prefetch_finished, key))

    def start(self):
        with self._lock:
            self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            pool, self._prefetch_pool = self._prefetch_pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def _resolve_range(self, identity, url, skip, selected, known_total, epoch):
        suffix = selected is not None and selected[0] is None
        if type(known_total) is not int or known_total <= 0:
            known_total = None
        # Only an unknown suffix needs block zero to discover the length.
        start = selected[0] if selected and not suffix else 0
        if suffix and known_total is not None:
            start = max(0, known_total - selected[1])
        index = start // self.block_size
        try:
            first, total = self.block(identity, url, skip, index, epoch=epoch, expected_total=known_total)
        except cleaner.CleanStreamError as exc:
            if known_total is not None and start < known_total and exc.status == 416:
                with self._lock:
                    self._store.discard_scope((epoch, identity, url, skip))
                raise cleaner.CleanStreamError(502, "media size mismatch") from None
            raise
        if suffix:
            start = max(0, total - selected[1])
        if start >= total:
            raise cleaner.CleanStreamError(
                416, "range not satisfiable", {"Content-Range": f"bytes */{total}"},
            )
        end = total - 1
        if selected and not suffix and selected[1] is not None:
            end = min(end, selected[1])
        open_ended = selected is not None and selected[1] is None
        return _Range(start, end, total, selected is not None, open_ended), index, first

    def _chunks(self, identity, url, skip, epoch, request, index, first):
        end_block = request.end // self.block_size
        position = request.start
        threshold = request.prefetch_after(self.block_size, len(first))
        while position <= request.end:
            current, offset = divmod(position, self.block_size)
            if current == index:
                data = first
            else:
                data, _ = self.block(identity, url, skip, current, epoch=epoch, expected_total=request.total)

            stop = min(len(data), offset + request.end - position + 1)
            if offset >= stop:
                raise OSError("incomplete media block")
            # Resume after each yield to count only bytes the consumer has taken.
            can_prefetch = current < end_block and self.prefetch_blocks > 0
            while True:
                if can_prefetch and position - request.start >= threshold:
                    self._schedule_prefetch(identity, url, skip, current + 1, end_block, epoch, request.total)
                    can_prefetch = False
                if offset == stop:
                    break
                count = min(CHUNK_SIZE, stop - offset)
                yield data[offset:offset + count]
                offset += count
                position += count

    def open(self, identity, url, skip, range_header="", *, known_total=None, content_type=None):
        with self._lock:
            epoch = self._epoch
        selected = cleaner.parse_range_header(range_header)
        request, index, first = self._resolve_range(identity, url, skip, selected, known_total, epoch)
        chunks = self._chunks(identity, url, skip, epoch, request, index, first)
        return 206 if request.partial else 200, request.headers(content_type), chunks


cache = RangeCache()
# Jellyfin opens parallel video/audio ranges when building a seek index.
stream_slots = threading.BoundedSemaphore(32)
