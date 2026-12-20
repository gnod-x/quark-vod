"""Shared deterministic ordering for inspected playback candidates."""
import unittest
from types import SimpleNamespace

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from quark_vod.source_selection import order_ranked_candidates


class CandidateOrderingTests(unittest.TestCase):
    def setUp(self):
        self.low = SimpleNamespace(share_url='low')
        self.high = SimpleNamespace(share_url='high')
        self.unchecked = SimpleNamespace(share_url='unchecked')

    def test_tied_ranks_follow_search_order_even_when_futures_finish_in_reverse(self):
        ordered = order_ranked_candidates(
            [self.low, self.high],
            [('4k', 100, self.high), ('4k', 100, self.low)],
        )
        self.assertEqual(ordered, [self.low, self.high])

    def test_verified_file_rank_precedes_unchecked_fallbacks(self):
        result = order_ranked_candidates(
            [self.low, self.high, self.unchecked],
            [('1080p', 10, self.low), ('4k', 20, self.high)],
        )
        self.assertEqual(result, [self.high, self.low, self.unchecked])

    def test_season_quality_preference_affects_tier_order(self):
        result = order_ranked_candidates(
            [self.low, self.high, self.unchecked],
            [('1080p', 20, self.low), ('4k', 10, self.high)],
            {'preferred_tier': '1080p'},
        )
        self.assertEqual(result, [self.low, self.high, self.unchecked])

    def test_empty_preview_keeps_original_candidate_order(self):
        result = order_ranked_candidates([self.low, self.high], [], None)
        self.assertEqual(result, [self.low, self.high])


if __name__ == '__main__':
    unittest.main()
