"""Offline matched/raw budget regressions for the read-only library audit."""

from contextlib import nullcontext
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'apps/server/src'))
sys.path.insert(0, str(ROOT / 'tools'))

import library_source_audit as audit_tool
from quark_vod.engine.search import search
from quark_vod.engine.matching import source_selection
from quark_vod.engine.transfer import library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.drives.catalogue import canonical_share
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.engine.matching.source_identity import WorkContext


class LibraryAuditTicketATests(unittest.TestCase):
    def test_unmatched_and_errors_use_raw_budget_without_spending_matched_budget(self):
        budget = audit_tool.CandidateBudget()
        for status in ('unmatched', 'error', 'empty', 'dead', 'skipped', 'unmatched', 'unmatched'):
            budget.record(status)
        self.assertTrue(budget.can_check())
        self.assertEqual(budget.matched, 0)
        self.assertEqual(budget.raw, 6)
        for _ in range(audit_tool.MAX_RAW_TOTAL - budget.raw):
            budget.record('unmatched')
        self.assertFalse(budget.can_check())
        self.assertEqual(budget.raw, 18)

    def test_eighth_package_matches_after_seven_zero_match_video_packages(self):
        fast = [self.candidate(f'unmatched{i:03d}') for i in range(7)]
        fast.append(self.candidate('matched008'))
        result, checked = self.audit_fixture(fast)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['matched_episodes'], [1])
        self.assertEqual(result['candidate_budget']['matched'], 1)
        self.assertEqual(result['candidate_budget']['raw'], 8)
        self.assertEqual(checked, [row.share_url for row in fast])

    def test_fast_pass_reserves_budget_and_deep_round_prioritizes_new_candidates(self):
        fast = [self.candidate(f'unmatched{i:03d}') for i in range(18)]
        good = self.candidate('matcheddeep')
        result, checked = self.audit_fixture(fast, [*fast, good])
        self.assertEqual(result['status'], 'complete')
        self.assertTrue(result['deep_triggered'])
        self.assertEqual(result['candidate_budget']['raw'], 13)
        self.assertEqual(checked, [row.share_url for row in fast[:12]] + [good.share_url])

    @staticmethod
    def candidate(code):
        return search.SearchResult(
            'panshare', 'fixture', '目标剧 (2024)', '', '', [],
            share_url=f'https://pan.quark.cn/s/{code}',
        )

    def audit_fixture(self, fast, deep=None):
        context = WorkContext('目标剧 (2024)', 1, 1)
        unit = {
            'unit_id': '剧集/目标剧 (2024)/01', 'cat': '剧集', 'title': context.title,
            'season': 1, 'episodes': [1], 'total_episodes': 1,
        }
        checked = []
        all_rows = {audit_tool._share_key(row.share_url, canonical_share): row for row in [*fast, *(deep or [])]}
        cache = Mock()
        cache.get_report.return_value = None

        def inventory(share_hash, *, season):
            row = all_rows[share_hash]
            checked.append(row.share_url)
            title = '目标剧' if '/matched' in row.share_url else '其他作品'
            name = f'{title}.S01E01.2160p.mkv'
            return ([{
                'fid': row.share_url.rsplit('/', 1)[-1], 'file_name': name,
                'relative_path': f'{title}/{name}', 'size': 2 * 1024**3,
            }], True, 'ok')

        cache.get_inventory.side_effect = inventory
        first_report = {'results': fast, 'configured': True, 'partial': False}
        deep_report = {'results': deep or [], 'configured': True, 'partial': False, 'deep_triggered': True}
        driver = Mock(side_effect=AssertionError('cached fixture must not access a drive'))
        modules = (
            search, strm_manager, source_selection, parse_share, canonical_share,
            driver, lambda service: nullcontext(),
        )
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'state.db'
            with sqlite3.connect(database):
                pass
            with patch.object(search, 'search_report', return_value=first_report), \
                    patch.object(search, 'deep_search_allowed', return_value=deep is not None), \
                    patch.object(search, 'search_report_with_deep', return_value=deep_report), \
                    patch.object(source_selection, 'ranked', side_effect=lambda report, *args: report['results']), \
                    patch.object(strm_manager, 'library_search_identity', return_value=(context.title, ())), \
                    patch.object(library_context, 'library_work_context', return_value=context), \
                    patch('quark_vod.engine.matching.source_bindings.get_bindings', return_value={}):
                result = audit_tool._audit_one(
                    unit, root=Path(directory), cache=cache, offline_only=False,
                    deep_search=deep is not None, config_fingerprint='fixture',
                    modules=modules, state_db_uri=database.as_uri() + '?mode=ro',
                )
        driver.assert_not_called()
        return result, checked


if __name__ == '__main__':
    unittest.main()
