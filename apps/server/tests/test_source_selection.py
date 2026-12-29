"""Shared deterministic ordering for inspected playback candidates."""
import unittest
from types import SimpleNamespace
from contextlib import nullcontext
from unittest.mock import patch

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.engine.transfer import library_context
from quark_vod.engine.matching.source_selection import order_ranked_candidates
from quark_vod.engine.matching import source_selection
from quark_vod.engine.matching.source_identity import WorkContext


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

    def test_upgrade_cannot_treat_unreadable_season_preferences_as_no_preference(self):
        with patch.object(source_selection.season_preferences, "get_season_preference") as read:
            read.side_effect = OSError("unavailable")
            self.assertTrue(source_selection.allows_4k_upgrade("电影", "样例", 0, ""))
            read.assert_not_called()
            with self.assertRaises(OSError):
                source_selection.allows_4k_upgrade("剧集", "样例", 1, "hdr")
            read.assert_called_once_with("剧集", "样例", 1, variant="hdr")
            read.side_effect = None
            for source in ("manual", "replace"):
                read.return_value = {"source": source, "preferred_tier": "1080p"}
                self.assertFalse(source_selection.allows_4k_upgrade("剧集", "样例", 1, "hdr"))
            read.return_value = None
            self.assertTrue(source_selection.allows_4k_upgrade("剧集", "样例", 1, "hdr"))

    def test_dead_shares_do_not_consume_window_and_unmatched_shares_do_not_stop_it(self):
        rows = [
            SimpleNamespace(share_url=f'https://pan.quark.cn/s/dead{i:03d}', name='目标剧')
            for i in range(12)
        ] + [
            SimpleNamespace(share_url=f'https://pan.quark.cn/s/unmatched{i:03d}', name='目标剧')
            for i in range(7)
        ] + [SimpleNamespace(share_url='https://pan.quark.cn/s/matched008', name='目标剧')]
        service = SimpleNamespace()
        selected = {'name': '目标剧.S01E01.2160p.mkv', 'size': 2 * 1024**3}

        def inspect_file(_service, files, context, url, **kwargs):
            if url == rows[-1].share_url:
                return selected, 'matched'
            return None, 'conflict'

        with patch.object(source_selection, 'ranked', return_value=rows), \
                patch.object(source_selection, 'preference', return_value=None), \
                patch.object(source_selection, 'season_candidates', return_value=[]), \
                patch.object(source_selection.db, 'is_dead_source', side_effect=lambda url: '/dead' in url), \
                patch('quark_vod.engine.transfer.share_inspection.ShareInspection.for_share', return_value=service), \
                patch.object(source_selection, 'operation', side_effect=lambda service: nullcontext()), \
                patch.object(source_selection, 'share_inventory', return_value=[]) as inventory, \
                patch.object(library_context, 'library_work_context', return_value=None), \
                patch.object(source_selection, 'work_context', return_value=WorkContext('目标剧', 1, 1)), \
                patch.object(source_selection, 'select_file', side_effect=inspect_file), \
                patch.object(source_selection._request_context, 'deadline', None, create=True):
            result = source_selection.inspect_candidates(
                '剧集', '目标剧', 1, [1], (), {'configured': True}, factory=lambda: None
            )
        self.assertTrue(result['covered'])
        self.assertEqual(result['found'][1]['share_url'], rows[-1].share_url)
        self.assertEqual(result['inspected'], 8)
        self.assertEqual(inventory.call_count, 8)
        self.assertEqual(source_selection.INSPECTION_LIMIT, 12)


if __name__ == '__main__':
    unittest.main()
