"""The live capability catalog exposes its execution contract without secrets."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quark_vod.application.library import workbench_features as features
from quark_vod.infrastructure.config import workbench_settings


class WorkbenchFeatureCatalogTests(unittest.TestCase):
    def catalog(self):
        with patch.object(features, '_settings', return_value={}):
            with patch.object(workbench_settings, 'execution_snapshot', return_value={'integrations': {}}):
                return features.catalog()['features']

    def test_every_feature_and_operation_exposes_dependencies_and_configuration(self):
        items = self.catalog()
        self.assertEqual(len(items), 28)
        self.assertEqual(len({item['id'] for item in items}), len(items))
        for item in items:
            with self.subTest(feature=item['id']):
                self.assertTrue(item['group'])
                self.assertIn(item['status'], {'available', 'disabled', 'unconfigured', 'unsupported', 'retired'})
                self.assertIs(type(item['available']), bool)
                self.assertIs(type(item['enabled']), bool)
                self.assertIsInstance(item['reason'], str)
                self.assertIsInstance(item['dependencies'], list)
                self.assertTrue(item['configuration']['instructions'])
                self.assertTrue(item['verification'])
                for dependency in item['dependencies']:
                    self.assertEqual(set(dependency), {'id', 'title'})
                    self.assertTrue(dependency['id'] and dependency['title'])
                for operation in item['operations']:
                    self.assertIsInstance(operation['dependencies'], list)
                    self.assertTrue(operation['configuration']['instructions'])
                    self.assertIs(type(operation['available']), bool)
                    if operation['status'] in {'unsupported', 'retired'}:
                        self.assertFalse(operation['available'])
                    for dependency in operation['dependencies']:
                        self.assertEqual(set(dependency), {'id', 'title'})

    def test_directory_reports_concrete_dependencies_and_retired_boundaries(self):
        items = {item['id']: item for item in self.catalog()}
        extract = items['subtitle_extract']
        self.assertEqual(
            {item['id'] for item in extract['dependencies']},
            {'mapped_library', 'openlist_source_mount', 'mkv_adapter'},
        )
        auto_sync = items['auto_sync']
        self.assertEqual(auto_sync['status'], 'retired')
        self.assertFalse(auto_sync['available'])
        self.assertFalse(auto_sync['enabled'])

    def test_operation_dependencies_follow_the_actual_adapter(self):
        items = {item['id']: item for item in self.catalog()}
        operations = {
            operation['id']: operation
            for item in items.values()
            for operation in item['operations']
        }
        self.assertEqual(
            {item['id'] for item in operations['subtitle_clean']['dependencies']},
            {'mapped_library'},
        )
        self.assertEqual(
            {item['id'] for item in operations['night_subtitle_ai']['dependencies']},
            {'mapped_library', 'jellyfin2', 'night_maintenance', 'ai_provider'},
        )
        self.assertEqual(
            {item['id'] for item in operations['metadata_orphan_cleanup']['dependencies']},
            {'jellyfin_metadata', 'scan_state', 'maintenance_gate'},
        )


if __name__ == '__main__':
    unittest.main()
