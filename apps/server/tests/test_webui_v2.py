"""V2 read-only display metadata and backwards-compatible configuration edits."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
for name in tuple(os.environ):
    if name.startswith(('VOD_', 'QUARK_', 'OPENLIST_', 'JELLYFIN_', 'AI_PARSE_', 'SELFHEAL_')):
        del os.environ[name]
_BASE = tempfile.TemporaryDirectory(prefix="vod-webui-v2-")
os.environ.update(VOD_BASE_DIR=_BASE.name, VOD_STARTUP_SCAN='0', VOD_STARTUP_WRITE_PROBE='0', SELFHEAL_ENABLED='0')

from quark_vod.application.playback import coordinator
from quark_vod.workers.scheduler import automation_runner as runner
from quark_vod.infrastructure.config import automation_settings as settings
from quark_vod.infrastructure.config import config
from quark_vod.engine.search import search_plugins
from quark_vod.application.library import workbench_features, workbench_library as library
from quark_vod.infrastructure.config import workbench_settings


class DisplayMetadata(unittest.TestCase):
    def test_works_sort_before_truncation_and_count_unique_episodes(self):
        # Hash order intentionally disagrees with the user-facing title order.
        records = {
            'a' * 32: [{'cat': '剧集', 'title': 'Zulu (2022)', 'season': 1, 'episode': 1,
                        'variant': '', 'strm_path': '/private/zulu.strm'}],
            'f' * 32: [{'cat': '剧集', 'title': 'alpha (2024)', 'season': 1, 'episode': 1,
                        'variant': '', 'strm_path': '/private/alpha.strm'},
                       {'cat': '剧集', 'title': 'alpha (2024)', 'season': 2, 'episode': 1,
                        'variant': '', 'strm_path': '/private/alpha-2.strm'}],
            'e' * 32: [{'cat': '电影', 'title': 'Alpha (2020)', 'season': 0, 'episode': 0,
                        'variant': 'hdr', 'strm_path': '/private/alpha-movie.strm'}],
        }
        def key(row):
            return next(k for k, values in records.items() if row in values)
        def metadata(rows):
            title, year = library.split_title(rows[0]['title'])
            return {'key': key(rows[0]), 'title': title, 'year': int(year),
                    'variant': rows[0]['variant']}
        def groups(*,query=''):
            values = [rows[0] for rows in records.values()
                      if any(query.casefold() in r['title'].casefold() or query.casefold() in Path(r['strm_path']).name.casefold() for r in rows)]
            return sorted(values,key=lambda row:(library.split_title(row['title'])[0].casefold(),int(library.split_title(row['title'])[1])))
        with patch.object(library, 'work_groups', side_effect=groups) as source, \
                patch.object(library, 'work_key', side_effect=key), \
                patch.object(library, '_group_rows', side_effect=lambda group:records[key(group)]), \
                patch.object(library, 'metadata', side_effect=metadata):
            result = library.works(limit=2)
            source.assert_called_once()
            selected_episode = library.works(query='alpha-2')
            self.assertEqual(selected_episode['total'], 1)
            self.assertEqual(selected_episode['items'][0]['episode_count'], 2)
        self.assertEqual(result['total'], 3)
        self.assertEqual([r['key'] for r in result['items']], ['e' * 32, 'f' * 32])
        self.assertEqual(result['items'][1]['season_count'], 2)
        self.assertEqual(result['items'][1]['episode_count'], 2)
        self.assertEqual(result['items'][0]['episode_count'], 0)
        self.assertNotIn('/private/', json.dumps(result))

    def test_catalog_domains_and_scope_modes_are_explicit(self):
        with patch.object(workbench_features, '_settings', return_value={}), \
                patch.object(workbench_settings, 'execution_snapshot', return_value={'integrations': {}}):
            features = workbench_features.catalog()['features']
        self.assertEqual(len(features), 28)
        allowed = {'subtitles', 'metadata', 'people', 'playback', 'audit', 'cinema', 'tasks', 'storage', 'settings'}
        for feature in features:
            self.assertIn(feature['domain'], allowed)
            self.assertIn(feature['scope_mode'], {'work', 'global', 'mixed', 'external', 'retired'})
        by_id = {item['id']: item for item in features}
        self.assertEqual(by_id['auto_sync']['scope_mode'], 'retired')
        self.assertEqual(by_id['iptv']['scope_mode'], 'external')
        self.assertEqual(by_id['subtitle_clean']['scope_mode'], 'mixed')

    def test_public_summary_uses_safe_title_and_never_mutates_history(self):
        with tempfile.TemporaryDirectory(prefix='vod-v2-summary-') as temporary, ExitStack() as stack:
            stack.enter_context(patch.object(config, 'DATA_DIR', temporary))
            stack.enter_context(patch.object(runner, '_operation_spec', return_value={'cancellable': True, 'timeout_seconds': 10}))
            key = 'b' * 32
            job = runner.enqueue_operation('nfo_identity', {'work_key': key, 'season': 2, 'episode': 7}, {}, 0,
                                           preview_id='synthetic-preview', idempotency_key='synthetic-v2-summary')
            state = Path(temporary) / runner.STATE_FILE
            before = state.read_bytes()
            stack.enter_context(patch.object(runner, '_work_titles', return_value={key: '流浪地球'}))
            view = runner.runs()['runs'][0]
            detail = runner.run_detail(job['run_id'])['run']
            self.assertEqual(view['scope_summary'], '流浪地球 · 第 2 季 · 第 7 集')
            self.assertEqual(view['operation_title'], '校准现有NFO季集身份')
            self.assertEqual(detail['scope_summary'], view['scope_summary'])
            self.assertEqual(state.read_bytes(), before)
            self.assertNotIn('scope_summary', json.loads(before)['runs'][0])

    def test_title_projection_redacts_paths_urls_and_credentials(self):
        records = [{'cat': '电影', 'title': title, 'variant': ''} for title in (
            '正常片名 (2024)', '/private/media/secret (2020)',
            'https://private.invalid/media?token=private (2020)',
            'C:\\private\\media (2020)', 'cookie=private (2020)',
        )]
        with patch.object(library, 'work_groups', return_value=records):
            titles = runner._work_titles()
        self.assertEqual(list(titles.values()), ['正常片名'])
        raw = json.dumps(titles, ensure_ascii=False)
        for secret in ('/private/', 'private.invalid', 'cookie=', 'C:\\'):
            self.assertNotIn(secret, raw)

    def test_legacy_and_scheduled_summaries_have_safe_fallbacks(self):
        with patch.object(runner, '_work_titles', return_value={}):
            old = runner._public_run({'task': runner.OPERATION_TASK, 'work_key': 'b' * 32,
                                      'operation_id': 'nfo_identity', 'scope_label': 'https://private.invalid/?token=private'})
        self.assertEqual(old['scope_summary'], '已登记作品')
        self.assertEqual(runner._public_run({'task': 'digest'})['operation_title'], settings.TASKS['digest'][0])
        self.assertEqual(runner._public_run({'task': runner.OPERATION_TASK, 'work_key': '__global__',
                                           'operation_id': 'nfo_identity'})['scope_summary'], '全库')


class SearchConfigurationRevision(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='vod-v2-search-')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'search.json'
        self.registry = search_plugins.SearchRegistry(self.path)
        self.registry.save({'version': 1, 'nodes': []})

    def node(self, name):
        return {'id': name, 'name': name, 'provider': 'pansou',
                'base': 'http://127.0.0.1:18888', 'enabled': False}

    def test_stale_revision_preserves_new_file_and_old_clients_still_work(self):
        revision = self.registry.snapshot().fingerprint
        first = {'version': 1, 'nodes': [self.node('first')]}
        self.registry.save(first, revision=revision)
        before = self.path.read_bytes()
        with self.assertRaises(search_plugins.PluginConfigError) as cm:
            self.registry.save({'version': 1, 'nodes': []}, revision=revision)
        self.assertEqual(cm.exception.code, 'search_revision_conflict')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(json.loads(before)), {'version', 'nodes'})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.registry.save({'version': 1, 'nodes': []})
        self.assertEqual(self.registry.snapshot().nodes, ())

    def test_concurrent_same_revision_has_one_winner(self):
        revision = self.registry.snapshot().fingerprint
        barrier = threading.Barrier(2)
        outcomes = []
        def save(name):
            barrier.wait(timeout=3)
            try:
                self.registry.save({'version': 1, 'nodes': [self.node(name)]}, revision=revision)
                outcomes.append('saved')
            except search_plugins.PluginConfigError as exc:
                outcomes.append(exc.code)
        threads = [threading.Thread(target=save, args=(name,)) for name in ('first', 'second')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, ['saved', 'search_revision_conflict'])

    def test_malformed_revision_cannot_overwrite(self):
        before = self.path.read_bytes()
        for revision in ('', 7, 'not-a-revision'):
            with self.assertRaises(search_plugins.PluginConfigError):
                self.registry.save({'version': 1, 'nodes': []}, revision=revision)
            self.assertEqual(self.path.read_bytes(), before)


class LegacyErrorCodes(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())

    @classmethod
    def setUpClass(cls):
        from quark_vod.api.admin import operations_api
        from quark_vod.api.admin import transfer_admin_api
        cls.api = operations_api
        cls.transfer_api = transfer_admin_api

    def check_response(self, response, status, error, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(json.loads(response.body), {'error': error, 'code': code})

    def test_legacy_errors_keep_text_and_add_machine_code(self):
        api = self.api
        with patch.object(self.runtime.backend, 'get_openlist', return_value=None):
            self.check_response(api.admin_check_quota(playback=self.runtime), 503, 'OpenList 未就绪', 'openlist_not_ready')
        with patch.object(api.db, 'get_transfer_by_id', return_value=None):
            self.check_response(self.transfer_api._force_reset(42, playback=self.runtime), 404, '记录不存在', 'transfer_not_found')
        with patch.object(api.db, '_conn', return_value=MagicMock()):
            self.check_response(self.transfer_api.admin_lifecycle_update(self.transfer_api.LifecycleRequest(action='invalid')), 422, '未知操作', 'invalid_lifecycle_action')
        registry = MagicMock()
        registry.path = None
        registry.snapshot.return_value.nodes = []
        with patch.object(api.search_plugins, 'get_registry', return_value=registry):
            self.check_response(api.admin_save_plugin_config({'version': 1, 'nodes': []}), 409,
                                '搜索配置文件未设置', 'search_config_not_set')
            self.check_response(api.admin_test_node({'id': 'missing'}), 404, '搜索节点不存在', 'plugin_node_not_found')

    def test_source_api_revision_is_additive_and_rejects_conflict(self):
        with tempfile.TemporaryDirectory(prefix='vod-v2-search-api-') as temporary:
            registry = search_plugins.SearchRegistry(Path(temporary) / 'search.json')
            registry.save({'version': 1, 'nodes': []})
            with patch.object(self.api.search_plugins, 'get_registry', return_value=registry):
                original = self.api.admin_plugin_config()
                self.assertEqual(original['version'], 1)
                self.assertEqual(len(original['revision']), 64)
                registry.save({'version': 1, 'nodes': [{'id': 'first', 'name': 'first', 'provider': 'pansou',
                                                       'base': 'http://127.0.0.1:18888', 'enabled': False}]})
                response = self.api.admin_save_plugin_config(original)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(json.loads(response.body)['code'], 'search_revision_conflict')


if __name__ == '__main__':
    unittest.main()
