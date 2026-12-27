"""Successful playback-result cache lifecycle and targeted invalidation."""
import unittest
from types import SimpleNamespace

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback.playback_ready import PlaybackReadyCache


class PlaybackReadyCacheTests(unittest.TestCase):
    def test_capacity_evicts_oldest_insertions(self):
        cache = PlaybackReadyCache(capacity=2)
        cache.put('one', 10, SimpleNamespace(transfer_id=1))
        cache.put('two', 10, SimpleNamespace(transfer_id=2))
        cache.put('three', 10, SimpleNamespace(transfer_id=3))

        self.assertNotIn('one', cache.values)
        self.assertIn('two', cache.values)
        self.assertIn('three', cache.values)

    def test_invalidation_removes_only_matching_transfer(self):
        cache = PlaybackReadyCache()
        first = SimpleNamespace(transfer_id=17)
        second = SimpleNamespace(transfer_id=18)
        cache.put('first', 10, first)
        cache.put('alias', 10, first)
        cache.put('other', 10, second)

        self.assertEqual(cache.invalidate_transfer(17), 2)
        self.assertEqual(cache.values, {'other': (10, second)})

    def test_identity_safe_removal_keeps_replacement_value(self):
        cache = PlaybackReadyCache()
        old = (10, SimpleNamespace(transfer_id=1))
        new = (20, SimpleNamespace(transfer_id=2))
        cache.values['work'] = new

        self.assertFalse(cache.discard_if_same('work', old))
        self.assertIs(cache.values['work'], new)


if __name__ == '__main__':
    unittest.main()
