"""Short-lived cache of fully resolved playback destinations."""

from collections import OrderedDict
import threading


class PlaybackReadyCache:
    """Thread-safe bounded insertion-order cache with identity-safe removal.

    The cache stores only successful ``PlaybackResult`` objects. Callers remain
    responsible for validating the current transfer row and drive configuration
    before reusing a cached result.
    """

    def __init__(self, *, capacity=64):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self.capacity = capacity
        self.values = OrderedDict()
        self.lock = threading.Lock()

    def clear(self):
        with self.lock:
            self.values.clear()

    def get(self, key, now):
        with self.lock:
            entry = self.values.get(key)
            if entry and entry[0] <= now:
                self.values.pop(key)
                return None
            return entry

    def discard_if_same(self, key, value):
        with self.lock:
            if self.values.get(key) is value:
                self.values.pop(key, None)
                return True
            return False

    def put(self, key, expires_at, result):
        with self.lock:
            self.values[key] = (expires_at, result)
            self.values.move_to_end(key)
            while len(self.values) > self.capacity:
                self.values.popitem(last=False)

    def invalidate_transfer(self, transfer_id):
        with self.lock:
            stale = [
                key for key, (_, result) in self.values.items() if result.transfer_id == transfer_id
            ]
            for key in stale:
                self.values.pop(key, None)
            return len(stale)
