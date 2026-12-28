"""Process-local cinema handles, drive generations and public operation errors."""

import re
import secrets
import threading
import time
from collections import OrderedDict


class CinemaOperationError(ValueError):
    """Only stable public codes and explicitly selected headers cross the API."""

    def __init__(self, code, status, headers=None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.headers = dict(headers or {})


class InspectionBusy(CinemaOperationError):
    def __init__(self):
        super().__init__("cinema_inspect_busy", 429, {"Retry-After": "2"})


class CandidatesExpired(CinemaOperationError):
    def __init__(self):
        super().__init__("cinema_candidates_expired", 409)


class SavedEntryNoFiles(CinemaOperationError):
    def __init__(self):
        super().__init__("cinema_saved_entry_no_files", 400)


def valid_handle(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value) is not None


def valid_inspection_batch(payload):
    if not isinstance(payload, dict) or set(payload) - {"tokens", "force"}:
        return False
    handles = payload.get("tokens")
    return (
        isinstance(handles, list)
        and 1 <= len(handles) <= 8
        and all(valid_handle(handle) for handle in handles)
        and type(payload.get("force", False)) is bool
    )


class _HandleStore(OrderedDict):
    """Each kind owns its eviction budget. Children extend lookup only."""

    def __init__(self, *, capacity, ttl, children=None):
        super().__init__()
        self.capacity = capacity
        self.ttl = ttl
        self.children = children

    def issue(self, value):
        token = secrets.token_urlsafe(18)
        _remember(self, token, value)
        return token

    def resolve(self, token, *, parent_only=False):
        with _lock:
            value = _lookup(self, token)
            if value is None and not parent_only and self.children is not None:
                return _lookup(self.children, token)
            return value


_lock = threading.RLock()
_file_candidates = _HandleStore(capacity=2048, ttl=600)
_candidates = _HandleStore(capacity=1024, ttl=1200, children=_file_candidates)
_raw_candidates = _HandleStore(capacity=320, ttl=1200)
_details = OrderedDict()
_identity_options = OrderedDict()
_identity_previews = OrderedDict()
_identity_tasks = OrderedDict()


def _bind_drive(value):
    if not isinstance(value, dict) or "_drive_epoch" in value:
        return
    url = getattr(value.get("candidate"), "share_url", "")
    if not url:
        return
    from quark_vod.infrastructure.drives.runtime import fingerprint
    from quark_vod.domain.shares import DriveError
    from quark_vod.infrastructure.drives.catalogue import parse_share

    try:
        ident = parse_share(url).drive_id
    except DriveError:
        return
    value["_drive_epoch"] = (ident, fingerprint(ident))


def _remember(cache, key, value, ttl=None, limit=128):
    # Wishlist and other callers can still supply their own opaque handle.
    if isinstance(cache, _HandleStore):
        limit = cache.capacity
        if ttl is None:
            ttl = cache.ttl
        _bind_drive(value)
    with _lock:
        cache[key] = (time.monotonic() + (900 if ttl is None else ttl), value)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def drive_current(value):
    """Check the generation both at handle lookup and after queued admission."""
    epoch = value.get("_drive_epoch") if isinstance(value, dict) else None
    if not epoch:
        return True
    from quark_vod.infrastructure.drives.runtime import fingerprint, require_active

    ident, generation = epoch
    if fingerprint(ident) != generation:
        return False
    require_active(ident)
    return True


def _lookup(cache, key):
    hit = cache.get(key)
    if hit is None:
        return None
    expires, value = hit
    if expires <= time.monotonic() or not drive_current(value):
        del cache[key]
        return None
    return value


def _recall(cache, key):
    if isinstance(cache, _HandleStore):
        return cache.resolve(key)
    with _lock:
        return _lookup(cache, key)
