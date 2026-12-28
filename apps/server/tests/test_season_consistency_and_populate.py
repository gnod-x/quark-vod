"""Offline regression tests for sticky season sources and zero-cloud-write entries."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BOOT = tempfile.TemporaryDirectory(prefix='vod-season-suite-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + '/data',
                  VOD_CINEMA2_DIR=BOOT.name + '/cinema2', AI_PARSE_ENABLED='0',
                  VOD_JELLYFIN_ENABLED='0', QUARK_COOKIE='')
sys.path.insert(0, str(ROOT / 'src'))

from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.transfer import replacement
from quark_vod.application.automation import season_preferences
from quark_vod.engine.quality import share_profile
from quark_vod.integrations.strm import strm_manager
from quark_vod.domain.identity import Work
from quark_vod.application.cinema import library as portal, catalog, sources
from quark_vod.engine.quality.quality import video_quality_hint
from quark_vod.engine.search.search import SearchResult
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService


class SeasonConsistencyTests(unittest.TestCase):
    URL_A = 'https://pan.quark.cn/s/SeasonSourceA'
    URL_B = 'https://pan.quark.cn/s/SeasonSourceB'
    URL_C = 'https://pan.quark.cn/s/SeasonSourceC'
    TITLE = '单身即地狱 (2021)'

    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.temp = tempfile.TemporaryDirectory(prefix='season-case-', dir=BOOT.name)
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / 'data'
        self.cinema = Path(self.temp.name) / 'cinema2'
        self.patches = [patch.object(config, 'DATA_DIR', str(self.data)),
                        patch.object(config, 'CINEMA2_DIR', str(self.cinema)),
                        patch.object(portal, 'CINEMA2', str(self.cinema)), patch.object(catalog, 'CINEMA2', str(self.cinema))]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.data.mkdir(parents=True)
        db.close()
        db.init_db()
        with db._conn() as con:
            for table in ('transfers', 'strm_map', 'plays', 'cleanup_queue', 'source_audits',
                          'dead_sources', 'user_pinned', 'playback_access'):
                con.execute('DELETE FROM ' + table)
        pref_file = self.data / 'season_preferences.json'
        pref_file.unlink(missing_ok=True)
        (self.data / '.season_preferences.lock').unlink(missing_ok=True)
        self.addCleanup(db.close)
        self.tr = TransferService(QuarkDrive(None))

    def file(self, path, fid=None, width=3840, height=2160):
        name = path.rsplit('/', 1)[-1]
        return {'file_name': name, 'relative_path': path, 'fid': fid or name,
                'size': 1024**3, 'video_width': width, 'video_height': height}

    def episodes(self, title=None, season=1, numbers=range(1, 5), tier='4K'):
        title = title or self.TITLE.split(' (')[0]
        return [self.file(f'{title}/S{season:02d}/{tier}/{title}.S{season:02d}E{ep:02d}.mkv',
                          width=3840 if tier == '4K' else 1920,
                          height=2160 if tier == '4K' else 1080) for ep in numbers]

    def portal_work(self, count=3):
        title = '单身即地狱'
        detail = {'id': 88, 'media_type': 'tv', 'name': title, 'first_air_date': '2021-01-01',
                  'seasons': [{'season_number': 1, 'episode_count': count}]}
        episodes = [{'episode_number': ep, 'name': f'Episode {ep}', 'air_date': '2021-01-01'}
                    for ep in range(1, count + 1)]
        item = {'id': 88, 'media_type': 'tv', 'title': title, 'cat': '韩国综艺', 'year': '2021'}
        return {'item': item, 'detail': detail, 'folder': self.TITLE, 'season': 1,
                'episode': 1, 'variant': '', 'seasons': [{'number': 1}], 'episode_data': episodes[0]}, episodes

    def catalogue_for(self, work, episodes):
        with patch.object(catalog, '_tmdb', side_effect=[work['detail'], {'episodes': episodes}]), \
             patch.object(catalog, '_summary', return_value=work['item']), \
             patch.object(catalog, '_library_folder', return_value=self.cinema / '韩国综艺' / self.TITLE):
            return catalog.catalogue({'id': 88, 'media_type': 'tv', 'season': 1})

    def test_mixed_pack_manual_hd_selection_and_equivalent_saved_url(self):
        work, episodes = self.portal_work()
        portal._remember(portal._details, ('tv', 88, 1), {'episodes': episodes})
        files = self.episodes(numbers=[1, 2, 3]) + self.episodes(numbers=[1, 2, 3], tier='1080P')
        for index, file in enumerate(files):
            file['fid'] = f'file-{index}'
        url = self.URL_A + '?pwd=abcd'
        candidate = SimpleNamespace(name='season mixed pack', share_url=url)
        history.seed('韩国综艺', self.TITLE, 1, 2, status='done', share_url=self.URL_A + '#pwd=abcd')
        result = portal._sync_season_entries(self.cinema / '韩国综艺' / self.TITLE, work, candidate,
            selected_video=files[3], profile={'status': 'ok', 'files': files})
        self.assertEqual(result['preferred_tier'], '1080p')
        self.assertEqual(result['dir_prefix'], '单身即地狱/S01/1080P')
        self.assertEqual(result['locked_count'], 3)
        for episode in (1, 2, 3):
            self.assertFalse(db.get_source_audit('韩国综艺', self.TITLE, 1, episode)['is_4k'])

    def test_auto_fallback_keeps_live_higher_tier_but_allows_dead_same_source_and_upgrade(self):
        for source, tier, dead, expected in (
                (self.URL_B, '1080p', False, self.URL_A),
                (self.URL_A + '?pwd=abcd', '1080p', False, self.URL_A + '#pwd=abcd'),
                (self.URL_B, '4k', False, self.URL_B),
                (self.URL_B, '1080p', True, self.URL_B)):
            with self.subTest(source=source, tier=tier, dead=dead):
                season_preferences.save_season_preference(cat='韩国综艺', title=self.TITLE, season=1,
                    share_url=self.URL_A + '#pwd=abcd', preferred_tier='4k', source='manual')
                # Start with an automatic preference without weakening manual protection.
                path = self.data / season_preferences.FILE
                fixture = json.loads(path.read_bytes())
                for row in fixture["items"]:
                    row["source"] = "auto"
                path.write_text(json.dumps(fixture))
                if dead:
                    db.mark_dead_source(self.URL_A + '#pwd=abcd')
                season_preferences.save_season_preference(cat='韩国综艺', title=self.TITLE, season=1,
                    share_url=source, preferred_tier=tier, source='auto')
                saved = season_preferences.get_season_preference('韩国综艺', self.TITLE, 1)
                from quark_vod.infrastructure.drives.catalogue import canonical_share
                self.assertEqual(saved['share_url'], canonical_share(expected))
                self.assertEqual(saved['preferred_tier'], '4k' if expected == self.URL_A else tier)

    def test_catalogue_legacy_audits_dead_preference_and_precise_tier(self):
        work, episodes = self.portal_work(38)
        db.save_source_audit_batch('韩国综艺', self.TITLE, 1, [
            {'episode': ep, 'has_quark_source': 1, 'is_4k': 0, 'best_share_url': self.URL_A + '?pwd=abcd',
             'best_share_title': '历史整季', 'check_status': 'selected_file'} for ep in range(1, 39)])
        data = self.catalogue_for(work, episodes)
        self.assertTrue(data['season_lock']['has_lock'])
        self.assertEqual(data['season_lock']['source'], 'audit')
        self.assertEqual(data['season_lock']['locked_episodes'], 38)
        season_preferences.save_season_preference(cat='韩国综艺', title=self.TITLE, season=1,
            share_url=self.URL_B, preferred_tier='4k', source='manual')
        db.mark_dead_source(self.URL_B)
        self.assertEqual(self.catalogue_for(work, episodes)['season_lock']['source'], 'audit')
        season_preferences.save_season_preference(cat='韩国综艺', title=self.TITLE, season=1,
            share_url=self.URL_A + '#pwd=abcd', preferred_tier='1080p', source='manual')
        self.assertEqual(self.catalogue_for(work, episodes)['episodes'][0]['locked_tier'], '1080p')
        db.mark_dead_source(self.URL_A)
        self.assertFalse(self.catalogue_for(work, episodes)['season_lock']['has_lock'])

    def test_manual_audit_same_source_refresh_not_found_unlock_and_no_source_protection(self):
        db.save_source_audit('韩国综艺', self.TITLE, 1, 1, 1, 1, self.URL_A + '#pwd=abcd', 'manual', 'selected_file')
        previous = db.get_source_audit('韩国综艺', self.TITLE, 1, 1)['checked_at']
        with patch.object(db, 'now', return_value=previous + 20):
            self.assertEqual(db.save_source_audit_batch('韩国综艺', self.TITLE, 1, [
                {'episode': 1, 'has_quark_source': 1, 'best_share_url': self.URL_A + '?pwd=abcd',
                 'is_4k': 0, 'check_status': 'valid_hd'}], preserve_manual=True), 1)
        refreshed = db.get_source_audit('韩国综艺', self.TITLE, 1, 1)
        self.assertEqual(refreshed['check_status'], 'selected_file')
        self.assertEqual(refreshed['checked_at'], previous + 20)
        self.assertFalse(refreshed['is_4k'])
        self.assertEqual(db.save_source_audit_batch('韩国综艺', self.TITLE, 1, [
            {'episode': 1, 'has_quark_source': 0, 'check_status': 'no_source'}], preserve_manual=True), 0)
        self.assertEqual(db.save_source_audit_batch('韩国综艺', self.TITLE, 1, [
            {'episode': 1, 'has_quark_source': 0, 'check_status': 'not_found'}], preserve_manual=True), 1)
        self.assertEqual(db.get_source_audit('韩国综艺', self.TITLE, 1, 1)['check_status'], 'not_found')

    def test_rejected_season_lock_sorts_after_matching_candidate(self):
        work, _ = self.portal_work()
        work['episode'] = 7
        season_preferences.save_season_preference(cat='韩国综艺', title=self.TITLE, season=1,
            share_url=self.URL_A, share_title='缺集季锁源', preferred_tier='4k', source='manual')
        candidate = SearchResult('fixture', 'fixture', '单身即地狱 S01', '', '', [], share_url=self.URL_B, pan_type='quark')
        def evidence(row, _work):
            return {'inspection_state': 'missing' if row.share_url == self.URL_A else 'matched',
                    'summary': {'truncated': False}, 'quality': {'tier': '4k'}}
        with patch.object(sources, '_work', return_value=work), \
             patch.object(sources, '_cached_evidence', side_effect=evidence), \
             patch.object(sources.search, 'search_report', return_value={'results': [candidate], 'queries': [],
                 'nodes': [], 'partial': False, 'cached': False}), \
             patch.object(sources.search, 'matches_kind', return_value=True), \
             patch.object(sources.search, 'score_search_result', return_value=90), \
             patch.object(sources.search_ai, 'is_available', return_value=False):
            rows = sources.source_search({})['candidates']
        self.assertEqual([row['share_url'] for row in rows], [self.URL_B, self.URL_A])
        self.assertTrue(rows[1]['season_locked'])

    def test_replacement_enumerates_real_episode_union_with_limit(self):
        work = Work('韩国综艺', self.TITLE, 1, 1)
        files = self.episodes(numbers=[1, 7, 650]) + [self.file('Extras/no_episode.txt')]
        checked = self.tr.match_share_videos(files, self.TITLE, 1, 1)[0]
        req = SimpleNamespace(share_url=self.URL_A, selected_fid='')
        for mapped, expected_count in (({9: '/pending'}, 4), ({ep: '/pending' for ep in range(1, 600)}, 500)):
            with self.subTest(count=expected_count), \
                 patch.object(share_profile, 'get_cached_profile', return_value={'status': 'ok', 'files': files}), \
                 patch.object(db, 'list_season_strm_episodes', return_value=mapped), \
                 patch.object(strm_manager, 'library_search_identity', return_value=('单身即地狱', ())), \
                 patch.object(self.tr, 'match_share_videos', wraps=self.tr.match_share_videos) as selector:
                replacement._apply_season_hint(work, req, self.tr, checked, video_quality_hint(files[0]))
            numbers = [call.args[3] for call in selector.call_args_list]
            self.assertEqual(len(numbers), expected_count)
            self.assertEqual(numbers, [1, 7, 9, 650] if expected_count == 4 else list(range(1, 501)))

    def test_preference_file_security_read_only_and_year_isolation(self):
        missing = self.data / 'season_preferences.json'
        self.assertIsNone(season_preferences.get_season_preference('综艺', '单身即地狱', 5))
        self.assertFalse(missing.exists())
        self.assertFalse((self.data / '.season_preferences.lock').exists())
        season_preferences.save_season_preference(cat='综艺', title='同名剧 (2020)', season=1,
            share_url=self.URL_A, preferred_tier='4k', source='manual')
        season_preferences.save_season_preference(cat='综艺', title='同名剧 (2022)', season=1,
            share_url=self.URL_B, preferred_tier='1080p', source='manual')
        self.assertIsNone(season_preferences.get_season_preference('综艺', '同名剧', 1))
        self.assertEqual(season_preferences.get_season_preference('综艺', '同名剧 (2020)', 1)['share_url'], self.URL_A)
        self.assertEqual(stat.S_IMODE(missing.stat().st_mode), 0o600)
        link = self.data / 'linked.json'
        link.symlink_to(missing)
        with patch.object(season_preferences, 'FILE', link.name):
            with self.assertRaises(OSError):
                season_preferences.get_season_preference('综艺', '同名剧 (2020)', 1)
        root_link = Path(self.temp.name) / 'linked-data'
        root_link.symlink_to(self.data, target_is_directory=True)
        with patch.object(config, 'DATA_DIR', str(root_link)):
            with self.assertRaises(OSError):
                season_preferences.save_season_preference(cat='综艺', title='X', season=1,
                    share_url=self.URL_A)

    def test_manual_preference_auto_protection_dead_override_and_lru(self):
        season_preferences.save_season_preference(cat='综艺', title='剧名 (2020)', season=1,
            share_url=self.URL_A, preferred_tier='4k', source='manual')
        season_preferences.save_season_preference(cat='综艺', title='剧名 (2020)', season=1,
            share_url=self.URL_B, preferred_tier='1080p', source='auto')
        self.assertEqual(season_preferences.get_season_preference('综艺', '剧名 (2020)', 1)['share_url'], self.URL_A)
        db.mark_dead_source(self.URL_A)
        season_preferences.save_season_preference(cat='综艺', title='剧名 (2020)', season=1,
            share_url=self.URL_B, preferred_tier='1080p', source='auto')
        self.assertEqual(season_preferences.get_season_preference('综艺', '剧名 (2020)', 1)['share_url'], self.URL_B)
        path = self.data / season_preferences.FILE
        rows = {}
        for index in range(2000):
            row = {'cat': '综艺', 'title': f'旧剧{index}', 'season': 1,
                   'variant': '', 'share_url': self.URL_A, 'updated_at': index}
            rows[f'old-{index}'] = row
        path.write_text(json.dumps({"version": 1, "items": list(rows.values())}))
        season_preferences.save_season_preference(cat='综艺', title='新剧', season=1,
            share_url=self.URL_C, source='auto')
        document = json.loads(path.read_text())
        self.assertEqual(len(document['items']), 2000)
        self.assertNotIn('旧剧0', {row['title'] for row in document['items']})

    def test_track_ranking_is_applied_only_after_strict_identity(self):
        title = '单身即地狱'
        files = self.episodes(title, 5, [2], '4K') + self.episodes(title, 5, [2], '1080P')
        best = self.tr.select_share_video(files, title, 5, 2, preferred_dir='S05/4K', preferred_tier='4k')
        self.assertIn('/4K/', best['path'])
        best = self.tr.select_share_video(files, title, 5, 2,
            preferred_dir='S05/1080P', preferred_tier='1080p')
        self.assertIn('/1080P/', best['path'])
        only_hd = self.episodes(title, 5, [3], '1080P')
        self.assertEqual(self.tr.select_share_video(only_hd, title, 5, 3,
            preferred_dir='S05/4K', preferred_tier='4k')['path'], only_hd[0]['relative_path'])
        conflict = self.file('单身即地狱/S05/4K/其他作品.S05E02.mkv')
        self.assertIsNone(self.tr.select_share_video([conflict], title, 5, 2,
            preferred_dir='S05/4K', preferred_tier='4k', aliases=()))
        self.assertGreater(season_preferences.tier_preference_key('1080p', '1080p'),
                           season_preferences.tier_preference_key('4k', '1080p'))

    def test_season_sticky_source_prevents_search_and_locks_following_episode(self):
        work = Work('韩国综艺', self.TITLE, 1, 2)
        season_preferences.save_season_preference(cat=work.cat, title=work.title, season=1,
            share_url=self.URL_A, share_title='season pack', dir_prefix='S01/4K',
            preferred_tier='4k', source='manual', locked_episodes=[1])
        calls = []
        class FakeTransfer(TransferService):

            def is_ready(self): return True
            def inspect_share_video(self, *args, **kwargs):
                raise AssertionError('cached inventory should avoid another preview')
            def transfer(self, *args, **kwargs):
                calls.append((args, kwargs))
                return 9, '/saved/season-4k.mkv'
        playback = playback_outcome.PlaybackResult('https://media', 9, '/saved/season-4k.mkv')
        with patch.object(self.runtime.backend, 'get_transfer', return_value=FakeTransfer(QuarkDrive())), \
             patch.object(db, 'find_done_transfer', return_value=None), \
             patch.object(db, 'get_locked_4k_share', return_value=(None, False, '')), \
             patch.object(self.runtime, 'finish', return_value=playback), \
             patch('quark_vod.engine.search.search.search_report', side_effect=AssertionError('must stay on season source')):
            result = playback_resolution.resolve_once(self.runtime._plan(), work)
        self.assertEqual(result, playback)
        self.assertEqual(calls[0][0][-1], self.URL_A)
        self.assertEqual(calls[0][1]['preferred_dir'], 'S01/4K')
        self.assertEqual(calls[0][1]['preferred_tier'], '4k')

    def test_cross_source_quality_prefers_same_tier_then_keeps_manual_fallback(self):
        work = Work('韩国综艺', self.TITLE, 1, 7)
        season_preferences.save_season_preference(cat=work.cat, title=work.title, season=1,
            share_url=self.URL_A, share_title='manual source', preferred_tier='4k', source='manual')
        candidate_b = SearchResult('fixture', 'fixture', '4K season', '', '', [], share_url=self.URL_B, pan_type='quark')
        candidate_c = SearchResult('fixture', 'fixture', 'HD season', '', '', [], share_url=self.URL_C, pan_type='quark')
        profile_b = {'status': 'ok', 'truncated': False, 'files': self.episodes('单身即地狱', 1, [7], '4K')}
        profile_c = {'status': 'ok', 'truncated': False, 'files': self.episodes('单身即地狱', 1, [7], '1080P')}
        attempted = []
        class FakeTransfer(TransferService):

            def is_ready(self): return True
            def inspect_share_video(self, *args, **kwargs):
                raise AssertionError('cached inventory should avoid another preview')
            def transfer(self, *args, **kwargs):
                attempted.append(args[-1])
                if args[-1] == self.URL_A:
                    raise RuntimeError('same season source lacks episode')
                return 12, '/saved/1080p.mkv'
        fake = FakeTransfer(QuarkDrive())
        fake.URL_A = self.URL_A
        playback = playback_outcome.PlaybackResult('https://media', 12, '/saved/1080p.mkv')
        with patch.object(self.runtime.backend, 'get_transfer', return_value=fake), \
             patch.object(db, 'find_done_transfer', return_value=None), \
             patch.object(db, 'get_locked_4k_share', return_value=(None, False, '')), \
             patch.object(self.runtime, 'finish', return_value=playback), \
             patch.object(self.runtime.backend, 'remote_still_exists', return_value=True), \
             patch('quark_vod.engine.search.search.search_report', return_value={'results': [candidate_c, candidate_b],
                   'partial': False, 'configured': True, 'queries': [], 'nodes': []}), \
             patch('quark_vod.engine.search.search.rank_candidates', return_value=[candidate_c, candidate_b]), \
             patch.object(share_profile, 'get_cached_profile', side_effect=lambda url:
                   profile_b if url == self.URL_B else profile_c if url == self.URL_C else None), \
             patch.object(strm_manager, 'library_search_identity', return_value=('单身即地狱', ())):
            result = playback_resolution.resolve_once(self.runtime._plan(), work)
        self.assertEqual(result, playback)
        self.assertEqual(attempted, [self.URL_A, self.URL_B])
        saved = season_preferences.get_season_preference(work.cat, work.title, 1)
        self.assertEqual(saved['source'], 'manual')
        self.assertEqual(saved['preferred_tier'], '4k')

    def test_unassisted_playback_records_auto_lock_and_reuses_it_next_episode(self):
        work1 = Work('韩国综艺', self.TITLE, 1, 1)
        candidate = SearchResult('fixture', 'fixture', 'season pack', '', '', [],
                                 share_url=self.URL_A, pan_type='quark')
        files = self.episodes('单身即地狱', 1, [1, 2], '4K')
        profile = {'status': 'ok', 'truncated': False, 'files': files}
        calls = []
        transfer = self.tr
        transfer.is_ready = lambda: True
        def save(cat, title, season, episode, url, *, preferred_dir='', preferred_tier='', **kwargs):
            calls.append((episode, url, preferred_dir, preferred_tier))
            selected = transfer.select_share_video(files, '单身即地狱', season, episode,
                preferred_dir=preferred_dir, preferred_tier=preferred_tier, share_title=candidate.name)
            from quark_vod.infrastructure.http.request_context import request_context as _request_context
            _request_context.last_selected_video = selected
            return 34 + episode, f'/saved/Show-S01E{episode:02d}-4K.mkv'
        transfer.transfer = save
        playback = lambda work, tid, remote: playback_outcome.PlaybackResult('https://media', tid, remote)
        report = {'results': [candidate], 'partial': False, 'configured': True, 'queries': [], 'nodes': []}
        with patch.object(self.runtime.backend, 'get_transfer', return_value=transfer), \
             patch.object(self.runtime, 'finish', side_effect=playback), \
             patch.object(db, 'find_done_transfer', return_value=None), \
             patch.object(db, 'get_locked_4k_share', return_value=(None, False, '')), \
             patch.object(share_profile, 'get_cached_profile', return_value=profile), \
             patch.object(strm_manager, 'library_search_identity', return_value=('单身即地狱', ())), \
             patch('quark_vod.engine.search.search.search_report', return_value=report) as search_report, \
             patch('quark_vod.engine.search.search.rank_candidates', return_value=[candidate]):
            first = playback_resolution.resolve_once(self.runtime._plan(), work1)
            pref = season_preferences.get_season_preference(work1.cat, work1.title, 1)
            self.assertEqual(pref['source'], 'auto')
            self.assertEqual(pref['share_url'], self.URL_A)
            self.assertEqual(pref['preferred_tier'], '4k')
            second = playback_resolution.resolve_once(self.runtime._plan(), Work(work1.cat, work1.title, 1, 2))
        self.assertEqual(first.transfer_id, 35)
        self.assertEqual(second.transfer_id, 36)
        self.assertEqual([call[1] for call in calls], [self.URL_A, self.URL_A])
        self.assertEqual(calls[1][2:], ('单身即地狱/S01/4K', '4k'))
        search_report.assert_called_once()

    def test_exact_saved_hd_path_wins_over_mixed_profile_first_match(self):
        work = Work('韩国综艺', self.TITLE, 1, 1)
        candidate = SearchResult('fixture', 'fixture', 'season pack', '', '', [], share_url=self.URL_A, pan_type='quark')
        files = self.episodes(numbers=[1]) + self.episodes(numbers=[1], tier='1080P')
        selected = self.tr.match_share_videos(files, '单身即地狱', 1, 1, preferred_tier='1080p')[0]
        transfer = self.tr
        transfer.is_ready = lambda: True
        def save(*args, **kwargs):
            from quark_vod.infrastructure.http.request_context import request_context as _request_context
            _request_context.last_selected_video = selected
            return 20, '/saved/1080p.mkv'
        transfer.transfer = save
        with patch.object(self.runtime.backend, 'get_transfer', return_value=transfer), \
             patch.object(self.runtime, 'finish', return_value=playback_outcome.PlaybackResult('/play', 20, '/saved/1080p.mkv')), \
             patch.object(db, 'find_done_transfer', return_value=None), \
             patch.object(db, 'get_locked_4k_share', return_value=(None, False, '')), \
             patch.object(strm_manager, 'library_search_identity', return_value=('单身即地狱', ())), \
             patch.object(share_profile, 'get_cached_profile', return_value={'status': 'ok', 'files': files}), \
             patch('quark_vod.engine.search.search.search_report', return_value={'results': [candidate], 'partial': False}), \
             patch('quark_vod.engine.search.search.rank_candidates', return_value=[candidate]):
            playback_resolution.resolve_once(self.runtime._plan(), work)
        pref = season_preferences.get_season_preference(work.cat, work.title, 1)
        self.assertEqual(pref['preferred_tier'], '1080p')
        self.assertEqual(pref['dir_prefix'], '单身即地狱/S01/1080P')

    def test_cross_source_mixed_preview_and_transfer_respect_tier(self):
        work = Work('韩国综艺', self.TITLE, 1, 7)
        candidate_b = SearchResult('fixture', 'fixture', 'mixed season', '', '', [], share_url=self.URL_B, pan_type='quark')
        candidate_c = SearchResult('fixture', 'fixture', '2K season', '', '', [], share_url=self.URL_C, pan_type='quark')
        mixed = self.episodes(numbers=[7]) + self.episodes(numbers=[7], tier='1080P')
        middle = [self.file('单身即地狱/S01/2K/单身即地狱.S01E07.mkv', width=2560, height=1440)]
        profiles = {self.URL_B: {'status': 'ok', 'truncated': False, 'files': mixed},
                    self.URL_C: {'status': 'ok', 'truncated': False, 'files': middle}}
        for cached in (True, False):
            with self.subTest(cached=cached):
                season_preferences.save_season_preference(cat=work.cat, title=work.title, season=1,
                    share_url=self.URL_A, preferred_tier='1080p', source='manual')
                calls = []
                transfer = TransferService(QuarkDrive(None))
                transfer.is_ready = lambda: True
                def save(*args, **kwargs):
                    calls.append((args[-1], kwargs))
                    if args[-1] == self.URL_A:
                        raise RuntimeError('missing episode')
                    from quark_vod.infrastructure.http.request_context import request_context as _request_context
                    _request_context.last_selected_video = transfer.match_share_videos(mixed,
                        '单身即地狱', 1, 7, preferred_tier=kwargs.get('preferred_tier', ''))[0]
                    return 21, '/saved/1080p.mkv'
                transfer.transfer = save
                with patch.object(self.runtime.backend, 'get_transfer', return_value=transfer), \
                     patch.object(self.runtime, 'finish', return_value=playback_outcome.PlaybackResult('/play', 21, '/saved/1080p.mkv')), \
                     patch.object(db, 'find_done_transfer', return_value=None), \
                     patch.object(db, 'get_locked_4k_share', return_value=(None, False, '')), \
                     patch.object(strm_manager, 'library_search_identity', return_value=('单身即地狱', ())), \
                     patch.object(share_profile, 'get_cached_profile', side_effect=lambda url: profiles.get(url) if cached else None), \
                     patch.object(share_profile, 'inspect_share_profile', side_effect=lambda tr, url, **kwargs: profiles[url]), \
                     patch('quark_vod.engine.search.search.search_report', return_value={'results': [candidate_c, candidate_b], 'partial': False}), \
                     patch('quark_vod.engine.search.search.rank_candidates', return_value=[candidate_c, candidate_b]):
                    playback_resolution.resolve_once(self.runtime._plan(), work)
                self.assertEqual([url for url, _ in calls], [self.URL_A, self.URL_B])
                self.assertEqual(calls[-1][1]['preferred_tier'], '1080p')

    def test_populate_sync_only_aired_matches_and_preserves_existing_live(self):
        title = '单身即地狱'
        item = {'id': 88, 'media_type': 'tv', 'cat': '韩国综艺', 'title': title,
                'original_title': 'Single Inferno', 'year': '2021'}
        detail = {'id': 88, 'media_type': 'tv', 'name': title, 'first_air_date': '2021-01-01',
                  'seasons': [{'season_number': 1, 'name': 'Season 1'}]}
        eps = [{'episode_number': ep, 'name': f'Episode {ep}',
                'air_date': '2030-01-01' if ep > 10 else '2021-01-01'} for ep in range(1, 13)]
        portal._remember(portal._details, ('tv', 88, 1), {'episodes': eps})
        work = {'item': item, 'detail': detail, 'folder': title + ' (2021)', 'season': 1,
                'episode': 1, 'episode_data': eps[0], 'variant': ''}
        candidate = SimpleNamespace(name='season pack 4K', share_url=self.URL_A)
        profile = {'status': 'ok', 'truncated': False,
                   'files': self.episodes(title, 1, range(1, 13), '4K')}
        root = self.cinema / item['cat'] / work['folder']
        season_dir = root / 'Season 01'
        season_dir.mkdir(parents=True)
        live1 = season_dir / f'{title} - S01E01.strm'
        live1.write_text('http://localhost:8099/play?existing=episode-1')
        live3 = season_dir / f'{title} - S01E03.strm'
        live3.write_text('http://localhost:8099/play?existing=episode-3')
        before3 = live3.read_bytes()
        result = portal._sync_season_entries(root, work, candidate,
            selected_video=profile['files'][0], profile=profile)
        self.assertEqual(result['matched_episodes'], list(range(1, 11)))
        self.assertEqual(len(list(season_dir.glob('*.strm'))), 10)
        self.assertEqual(live1.read_bytes(), b'http://localhost:8099/play?existing=episode-1')
        self.assertEqual(live3.read_bytes(), before3)
        for ep in range(1, 11):
            path = season_dir / f'{title} - S01E{ep:02d}.strm'
            self.assertTrue(path.is_file())
            self.assertTrue(path.with_suffix('.nfo').is_file())
            self.assertIsNotNone(db.get_strm_path(item['cat'], work['folder'], 1, ep))
            self.assertEqual(db.get_source_audit(item['cat'], work['folder'], 1, ep)['check_status'], 'selected_file')
        for ep in (11, 12):
            self.assertFalse((season_dir / f'{title} - S01E{ep:02d}.strm').exists())
            self.assertIsNone(db.get_source_audit(item['cat'], work['folder'], 1, ep))
        self.assertEqual(season_preferences.get_season_preference(item['cat'], work['folder'], 1)['source'], 'manual')
        preheated = []
        with patch.object(self.runtime, 'trigger_preheat_task', side_effect=lambda *args, **kwargs: preheated.append((args, kwargs))):
            self.assertTrue(coordinator.db.get_strm_path(item['cat'], work['folder'], 1, 2))
            from quark_vod.application.playback.prefetch import SmartPrefetcher
            prefetch = SmartPrefetcher(self.runtime.trigger_preheat_task)
            self.assertTrue(prefetch._submit(Work(item['cat'], work['folder'], 1, 1)))
        self.assertEqual(preheated[0][0][-1], 2)

    def test_catalogue_exposes_library_states_and_lock_summary(self):
        title = '单身即地狱'
        work_title = title + ' (2021)'
        root = self.cinema / '韩国综艺' / work_title / 'Season 01'
        root.mkdir(parents=True)
        pending = root / f'{work_title} - S01E02.strm'
        pending.write_text(strm_manager.pending_prefix() + '?cat=x&t=y&s=1&e=2')
        db.save_strm_map('韩国综艺', work_title, 1, 2, str(pending))
        db.save_source_audit('韩国综艺', work_title, 1, 2, 1, 1, self.URL_A, '4k', 'selected_file')
        season_preferences.save_season_preference(cat='韩国综艺', title=work_title, season=1,
            share_url=self.URL_A, share_title='4K season', preferred_tier='4k',
            source='manual', locked_episodes=[1, 2])
        detail = {'id': 88, 'media_type': 'tv', 'name': title, 'first_air_date': '2021-01-01',
                  'seasons': [{'season_number': 1, 'name': 'Season 1', 'episode_count': 2}]}
        with patch.object(catalog, '_tmdb', side_effect=[detail, {'episodes': [
                {'episode_number': 1, 'name': 'One', 'air_date': '2021-01-01'},
                {'episode_number': 2, 'name': 'Two', 'air_date': '2021-01-01'}]}]), \
             patch.object(catalog, '_summary', return_value={'id': 88, 'media_type': 'tv', 'title': title,
                'cat': '韩国综艺', 'year': '2021'}), \
             patch.object(catalog, '_library_folder', return_value=Path(self.cinema/'韩国综艺'/work_title)):
            data = catalog.catalogue({'id': 88, 'media_type': 'tv', 'season': 1})
        row = data['episodes'][1]
        self.assertTrue(row['in_library'])
        self.assertEqual(row['strm_state'], 'pending')
        self.assertEqual(row['locked_tier'], '4k')
        self.assertTrue(data['season_lock']['has_lock'])
        self.assertEqual(data['season_lock']['locked_episodes'], 2)

    def test_population_endpoint_registration_and_empty_result_are_safe(self):
        from quark_vod.api.admin import cinema_api
        self.assertIn('populate-season', cinema_api._OPERATIONS)
        self.assertTrue(cinema_api._valid_payload('populate-season', {'token': 'A' * 16}))
        self.assertFalse(cinema_api._valid_payload('populate-season', {'token': 'A' * 15}))
        self.assertTrue(cinema_api._valid_payload('replace', {'token': 'A' * 16, 'apply_season': True}))
        self.assertFalse(cinema_api._valid_payload('replace', {'token': 'A' * 16, 'apply_season': 1}))
        token = 'A' * 24
        work = {'item': {'id': 88, 'media_type': 'tv', 'cat': '韩国综艺', 'title': '剧名'},
                'detail': {'seasons': [{'season_number': 1}]}, 'folder': '剧名', 'season': 1,
                'episode': 1, 'variant': ''}
        selected = {'work': work, 'candidate': SimpleNamespace(share_url=self.URL_A, name='share')}
        with patch.object(portal, '_selected', return_value=selected), \
             patch.object(portal, '_sync_season_entries', return_value={'matched_episodes': [],
                 'populated_count': 0, 'populated_episodes': [], 'locked_count': 0,
                 'library_count': 0, 'preferred_tier': 'unknown', 'quality_label': '', 'dir_prefix': ''}) as sync, \
             patch.object(db, 'pin_item') as pin, patch.object(portal, '_refresh_work') as refresh:
            with self.assertRaisesRegex(ValueError, '该分享中未找到本季已播出的匹配剧集'):
                portal.populate_season({'token': token})
        sync.assert_called_once()
        pin.assert_not_called()
        refresh.assert_not_called()

    def test_source_audit_batch_preserves_manual_lock_and_schema_three(self):
        self.assertEqual(db.SCHEMA_VERSION, 4)
        self.assertEqual(db._conn().execute('PRAGMA user_version').fetchone()[0], 4)
        db.save_source_audit('综艺', self.TITLE, 1, 2, 1, 1, self.URL_A, 'manual', 'selected_file')
        changed = db.save_source_audit_batch('综艺', self.TITLE, 1, [
            {'episode': 2, 'has_quark_source': 1, 'is_4k': 0,
             'best_share_url': self.URL_B, 'best_share_title': 'auto', 'check_status': 'valid_hd'},
            {'episode': 3, 'has_quark_source': 1, 'is_4k': 0,
             'best_share_url': self.URL_B, 'best_share_title': 'auto', 'check_status': 'valid_hd'}],
            preserve_manual=True)
        self.assertEqual(changed, 1)
        self.assertEqual(db.get_source_audit('综艺', self.TITLE, 1, 2)['best_share_url'], self.URL_A)
        self.assertEqual(db.get_source_audit('综艺', self.TITLE, 1, 3)['best_share_url'], self.URL_B)


if __name__ == '__main__':
    unittest.main(verbosity=2)
