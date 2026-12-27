"""Admission and future lifecycle for the bounded playback job registry."""
from concurrent.futures import Future
import unittest

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback.playback_jobs import PlaybackJobRegistry
from quark_vod.application.playback.server import PlaybackUnavailable


class ManualExecutor:
    def __init__(self):
        self.calls = []

    def submit(self, function, *args):
        future = Future()
        self.calls.append((future, function, args))
        return future

    def run(self, index=0):
        future, function, args = self.calls[index]
        try:
            future.set_result(function(*args))
        except BaseException as exc:
            future.set_exception(exc)


class PlaybackJobRegistryTests(unittest.TestCase):
    def setUp(self):
        self.executor = ManualExecutor()
        self.registry = PlaybackJobRegistry(
            max_pending=2, executor=self.executor)

    def test_same_key_joins_existing_job_and_runs_once(self):
        work = object()
        runner = lambda value: ('done', value)

        future, started = self.registry.submit('episode-1', work, runner, PlaybackUnavailable)
        joined, joined_started = self.registry.submit('episode-1', work, runner, PlaybackUnavailable)

        self.assertTrue(started)
        self.assertFalse(joined_started)
        self.assertIs(joined, future)
        self.assertEqual(len(self.executor.calls), 1)
        self.executor.run()
        self.assertEqual(future.result(), ('done', work))
        self.assertNotIn('episode-1', self.registry.in_flight)

    def test_retry_before_failed_future_callback_does_not_join_completed_failure(self):
        old = Future()
        old.set_exception(PlaybackUnavailable("transient"))
        self.registry.in_flight["episode"] = old
        future, started = self.registry.submit("episode", 1, lambda value: value, PlaybackUnavailable)
        self.assertTrue(started)
        self.assertIsNot(future, old)
        self.assertIs(self.registry.in_flight["episode"], future)
        self.executor.run()
        self.assertEqual(future.result(), 1)
        self.assertFalse(self.registry.in_flight)

    def test_capacity_rejects_new_work_without_evicting_running_jobs(self):
        self.registry.submit('episode-1', object(), lambda _: None, PlaybackUnavailable)
        self.registry.submit('episode-2', object(), lambda _: None, PlaybackUnavailable)

        with self.assertRaises(PlaybackUnavailable) as raised:
            self.registry.submit('episode-3', object(), lambda _: None, PlaybackUnavailable)

        self.assertEqual(raised.exception.code, 'busy')
        self.assertEqual(set(self.registry.in_flight), {'episode-1', 'episode-2'})
        self.assertEqual(len(self.executor.calls), 2)

    def test_old_completion_cannot_remove_replacement_future(self):
        old, _ = self.registry.submit('episode-1', object(), lambda _: None, PlaybackUnavailable)
        replacement = Future()
        self.registry.in_flight['episode-1'] = replacement

        self.executor.run()

        self.assertIs(self.registry.in_flight['episode-1'], replacement)
        replacement.cancel()
        self.assertIsNot(old, replacement)


if __name__ == '__main__':
    unittest.main()
