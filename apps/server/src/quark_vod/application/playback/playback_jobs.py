"""Bounded in-process playback job coalescing.

The registry owns admission and cleanup only. Resolution policy remains in the
playback coordinator, and callers may continue to join an existing Future.
"""

from concurrent.futures import ThreadPoolExecutor
import threading


class PlaybackJobRegistry:
    def __init__(
        self,
        *,
        max_pending=16,
        max_workers=4,
        thread_name_prefix="vod-resolve",
        executor=None,
    ):
        if type(max_pending) is not int or max_pending < 1:
            raise ValueError("max_pending must be a positive integer")
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self.max_pending = max_pending
        self.lock = threading.Lock()
        self.in_flight = {}
        self.executor = (
            executor
            if executor is not None
            else ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        )

    def submit(self, key, work, runner, unavailable):
        """Return ``(future, started)`` while admitting each key only once."""
        with self.lock:
            future = self.in_flight.get(key)
            if future is not None:
                if not future.done():
                    return future, False
                # A waiter can retry before the completion callback acquires this lock.
                self.in_flight.pop(key)
            if len(self.in_flight) >= self.max_pending:
                raise unavailable("点播队列已满，请稍后重试", "busy")
            future = self.executor.submit(runner, work)
            self.in_flight[key] = future

        def finished(done):
            with self.lock:
                if self.in_flight.get(key) is done:
                    self.in_flight.pop(key, None)

        future.add_done_callback(finished)
        return future, True
