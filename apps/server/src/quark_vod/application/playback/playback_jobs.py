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
        self._generations = {}
        self._closed = False
        self.executor = (
            executor
            if executor is not None
            else ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        )

    def submit(self, key, work, runner, unavailable, *, generation=None):
        """Return ``(future, started)`` while admitting each key only once."""
        with self.lock:
            if self._closed:
                raise unavailable("点播队列已关闭", "busy")
            future = self.in_flight.get(key)
            if future is not None:
                if not future.done():
                    if self._generations.get(key) != generation:
                        raise unavailable("旧配置的任务仍在执行，请稍后重试", "in_progress")
                    return future, False
                # A waiter can retry before the completion callback acquires this lock.
                self.in_flight.pop(key)
                self._generations.pop(key, None)
            if len(self.in_flight) >= self.max_pending:
                raise unavailable("点播队列已满，请稍后重试", "busy")
            future = self.executor.submit(runner, work)
            self.in_flight[key] = future
            self._generations[key] = generation

        def finished(done):
            with self.lock:
                if self.in_flight.get(key) is done:
                    self.in_flight.pop(key, None)
                    self._generations.pop(key, None)

        future.add_done_callback(finished)
        return future, True

    def close(self):
        with self.lock:
            self._closed = True
        # Admitted work can have a durable save intent. Do not cancel it.
        self.executor.shutdown(wait=True)
