"""Bounded, drive-scoped handles and shared request locks."""

import threading
import time
from collections import OrderedDict

_lock = threading.RLock()
_details = OrderedDict()
_candidates = OrderedDict()
_raw_candidates = OrderedDict()
_identity_options = OrderedDict()
_identity_previews = OrderedDict()
_identity_tasks = OrderedDict()


def _remember(cache, key, value, ttl=900, limit=128):
    if isinstance(value, dict) and value.get("candidate") is not None:
        from quark_vod.drive_plugins import fingerprint
        from quark_vod.drives import DriveError, parse_share

        url = getattr(value["candidate"], "share_url", "")
        if url:
            try:
                ident = parse_share(url).drive_id
                value["_drive_epoch"] = (ident, fingerprint(ident))
            except DriveError:
                pass
    with _lock:
        cache[key] = (time.monotonic() + ttl, value)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _recall(cache, key):
    with _lock:
        hit = cache.get(key)
        if hit and hit[0] > time.monotonic():
            epoch = hit[1].get("_drive_epoch") if isinstance(hit[1], dict) else None
            if epoch:
                from quark_vod.drive_plugins import fingerprint, require_active

                require_active(epoch[0])
                if fingerprint(epoch[0]) != epoch[1]:
                    cache.pop(key, None)
                    return None
            return hit[1]
        cache.pop(key, None)
    return None
