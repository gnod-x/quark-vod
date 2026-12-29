"""Read-only UI metadata additions do not widen mutation or file boundaries."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.api.admin import admin_assets
from quark_vod.workers.scheduler import automation_runner
from quark_vod.application.library import workbench_features
from quark_vod.infrastructure.config import workbench_settings


class WebUIContractTests(unittest.TestCase):
    def test_admin_html_sets_strict_same_origin_policy(self):
        response = admin_assets.page_response()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['referrer-policy'], 'no-referrer')
        policy = response.headers['content-security-policy']
        for directive in ("script-src 'self'", "style-src 'self'", "object-src 'none'", "base-uri 'self'", "frame-ancestors 'self'"):
            self.assertIn(directive, policy)
        self.assertNotIn('unsafe-inline', policy)
        self.assertNotIn('unsafe-eval', policy)

    def test_every_feature_has_an_explicit_domain(self):
        with patch.object(workbench_features, '_settings', return_value={}):
            with patch.object(workbench_settings, 'execution_snapshot', return_value={'integrations':{}}):
                items = workbench_features.catalog()['features']
        self.assertEqual(len(items),28)
        for item in items:
            self.assertIn(item['id'], workbench_features.FEATURE_DOMAINS)
            self.assertEqual(item['domain'],workbench_features.FEATURE_DOMAINS[item['id']])

    def test_scope_summary_is_bounded_and_never_accepts_browser_paths(self):
        label = automation_runner._scope_label({'work_key':'a'*32,'season':2,'episode':7})
        self.assertIn('第 2 季',label)
        self.assertIn('第 7 集',label)
        self.assertEqual(automation_runner._scope_label({'kind':'global'}),'全库')
        for key in ('/private/path','https://secret.test/','Bearer private','a'*161):
            self.assertEqual(automation_runner._scope_label({'work_key':key}),'范围待核验')
        row = {'task':'workbench_operation','work_key':'b'*32,'operation_id':'nfo_identity'}
        view = automation_runner._public_run(row)
        self.assertNotIn('scope_label',row)
        self.assertEqual(view['operation_id'],'nfo_identity')
        self.assertIn('已登记作品',view['scope_label'])


if __name__ == '__main__':
    unittest.main()
