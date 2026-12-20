"""Search availability is explicit; internal failures never leak provider secrets."""
import unittest
from unittest.mock import patch

from quark_vod.integrations.hometheater.cinema import sources


class PortalSearchDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        work = {'item': {'cat': '国产剧集', 'original_title': 'Sample'},
                'season': 1, 'episode': 1, 'folder': '样例 (2026)', 'seasons': [1], 'variant': ''}
        self.enterContext(patch.object(sources, '_work', return_value=work))
        self.enterContext(patch.object(sources, '_aliases', return_value=()))
        self.enterContext(patch.object(sources.source_selection, 'preference', return_value=None))
        self.enterContext(patch.object(sources.source_selection, 'season_candidates', return_value=[]))
        self.enterContext(patch.object(sources.db,'get_locked_4k_share',return_value=(None,False,'')))
        self.enterContext(patch.object(sources.db, 'find_done_transfer', return_value=None))
        self.search = self.enterContext(patch.object(sources.search, 'search_report'))

    def report(self, **extra):
        self.search.return_value = {'results': [], 'queries': ['样例'],
            'nodes': [], 'partial': True, 'cached': False, **extra}
        return sources.source_search({})

    def test_unconfigured_is_distinct_from_a_completed_empty_search(self):
        result = self.report(configured=False, configuration_error='invalid_configuration')
        self.assertFalse(result['configured'])
        self.assertEqual(result['configuration_error'], 'invalid_configuration')
        complete = self.report(configured=True, partial=False, configuration_error=None)
        self.assertTrue(complete['configured'])
        self.assertFalse(complete['partial'])
        self.assertIsNone(complete['configuration_error'])

    def test_unexpected_failure_is_unknown_and_logs_only_exception_type(self):
        self.search.side_effect = RuntimeError('private-cookie-and-signed-url')
        with self.assertLogs(sources.__name__, level='WARNING') as logs:
            result = sources.source_search({})
        self.assertIsNone(result['configured'])
        self.assertTrue(result['partial'])
        self.assertEqual(result['configuration_error'], 'source_search_failed')
        self.assertEqual(result['candidates'], [])
        self.assertIn('RuntimeError', logs.output[0])
        self.assertNotIn('private-cookie', str(result) + str(logs.output))


if __name__ == '__main__':
    unittest.main(verbosity=2)
