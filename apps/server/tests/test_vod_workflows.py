"""Cross-entrypoint regressions using the real selector and an isolated library."""
import os
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

ROOT = tempfile.TemporaryDirectory(prefix="workflow-")
os.environ.update(
    VOD_BASE_DIR=ROOT.name, VOD_DATA_DIR=ROOT.name + "/data",
    VOD_STATE_DB=ROOT.name + "/data/state.db", VOD_CINEMA2_DIR=ROOT.name + "/library",
    AI_PARSE_ENABLED="0", VOD_ENV_FILE="", SELFHEAL_ENABLED="0",
)
if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient
from quark_vod.application.playback import coordinator
from quark_vod import main
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.config import config
from quark_vod.engine.search import search
from quark_vod.engine.transfer import library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.application.automation import season_queue
from quark_vod.application.automation import vod_automation as jobs
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.application.cinema import sources as portal
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.api.admin import cinema_api
from quark_vod.engine.matching import programme_labels
from quark_vod.engine.matching import variety
from quark_vod.engine.quality import share_profile
from quark_vod.application.automation import season_preferences
from quark_vod.application.cinema import catalog
from quark_vod.application.automation import programme_updates
from quark_vod.engine.matching.source_identity import WorkContext

TITLE = '偏爱样例 (2025)'
URL = 'https://pan.quark.cn/s/fixture'
EP = {'episode_number': 11, 'season_number': 2, 'name': '第6期上：分集名', 'air_date': '2025-11-24'}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        db.close()
        scratch = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT.name))
        for key, part in [('DATA_DIR', 'data'), ('STATE_DB', 'data/db'), ('CINEMA2_DIR', 'library')]:
            self.enterContext(patch.object(config, key, str(Path(scratch) / part)))
        config.ensure_dirs()
        db.init_db()
        self.addCleanup(db.close)
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('offline')))
        self.enterContext(patch.object(jobs, 'notify'))
        self.enterContext(patch.object(tm, 'download_poster'))
        self.enterContext(patch.object(tm, 'download_fanart'))
        self.enterContext(patch.object(tm, 'read_tmdb_key', return_value='fixture'))

    def seed(self, ident=1, watched=False, status='pending'):
        item = {'id': ident, 'name': '偏爱样例', 'first_air_date': '2025-11-01'}
        detail = {**item, 'seasons': [{'season_number': 2, 'episode_count': 1}], 'status': 'Returning Series'}
        title = TITLE if ident == 1 else f'Series {ident}'
        metadata = {'item': item, 'detail': detail}
        row = db.upsert_staging_media(ident, '综艺', title, '2025', 'tv', status=status,
                                      metadata=metadata, next_check_at=1)
        db.upsert_airing_calendar(ident, '综艺', title, 2, '2020-01-01',
                                  is_user_watching=watched, metadata=metadata)
        return row

    def candidates(self, files, *, partial=False):
        service = TransferService(QuarkDrive(None))
        service.drive.resolve_share = lambda url: ('fixture', 'share', [])
        service.share_files = lambda *_args: files
        self.enterContext(patch('quark_vod.engine.transfer.share_inspection.ShareInspection.for_share', return_value=service))
        self.enterContext(patch('quark_vod.infrastructure.drives.runtime.operation', side_effect=lambda *_: nullcontext()))
        self.enterContext(patch.object(jobs, 'OpenListClient', return_value=None))
        candidate = search.SearchResult('panshare', 'fixture', TITLE, '', '', [], share_url=URL)
        self.enterContext(patch.object(search, 'search_report', return_value={
            'configured': True, 'partial': partial, 'results': [candidate]}))
        self.enterContext(patch("quark_vod.engine.search.ranking.rank_candidates", return_value=[candidate]))
        return service

    def programme(self):
        detail = {'id': 1, 'name': '偏爱样例', 'first_air_date': '2025-11-01',
                  'genres': [{'id': 10764}], 'media_type': 'tv',
                  'status': 'Returning Series', 'seasons': [
                      {'season_number': 1, 'episode_count': 1},
                      {'season_number': 2, 'episode_count': 1}]}

        def lookup(path, **kw):
            if path == 'search/multi':
                return {'results': [detail] if kw['query'] == detail['name'] else []}
            if path == 'tv/1':
                return dict(detail)
            if path == 'tv/1/season/2':
                return {'episodes': [EP], 'season_number': 2}
            raise AssertionError(path)

        self.enterContext(patch.object(catalog, '_tmdb', side_effect=lookup))
        self.enterContext(patch.object(catalog, 'CINEMA2', config.CINEMA2_DIR))
        self.enterContext(patch.object(catalog, '_details', type(catalog._details)()))
        return detail

    def test_query_keeps_explicit_verified_season_and_preserves_numbered_movies(self):
        self.programme()
        for query in ['偏爱样例2', '偏爱样例第二季', '偏爱样例 S02', '偏爱样例第2季']:
            self.assertEqual([(r['id'], r['season']) for r in catalog.search_all(query)], [(1, 2)])
        self.assertEqual(catalog.search_all('偏爱样例第三季'), [])
        self.assertEqual(catalog._season_matches('偏爱样例2', [{'title': '偏爱样例2'}]), [])
        self.assertIsNone(variety.split_season_query('纪实2026'))
        self.assertIsNone(variety.split_season_query('节目0'))

    def test_catalogue_keeps_watched_season_and_follow_scope(self):
        self.programme()
        self.seed(watched=True)
        db.upsert_airing_calendar(1, '综艺', TITLE, 1, '2020-01-01', is_user_watching=True)
        db.save_strm_map('综艺', TITLE, 2, 11, '/fixture')
        request = {'id': 1, 'media_type': 'tv'}
        result = catalog.catalogue(request)
        self.assertEqual(result['season'], 2)
        self.assertEqual(result['episodes'][0]['issue'], 6)
        self.assertEqual(result['episodes'][0]['part'], '上')
        self.assertEqual(result['programme']['follow'], 'main')
        body = dict(request, season=2, episode=11, follow='bonus')
        self.assertTrue(cinema_api._valid_payload('subscribe', body))
        self.assertFalse(cinema_api._valid_payload('subscribe', dict(body, follow='bad')))
        self.assertFalse(cinema_api._valid_payload('sources', body))
        self.assertFalse(cinema_api._valid_payload('catalogue', dict(request, refresh_variety=1)))
        catalog.subscribe_season(body)
        self.assertEqual(catalog.catalogue(request)['programme']['follow'], 'bonus')
        with self.assertRaises(ValueError):
            catalog._work(dict(request, season=2, episode=12))

    def test_verified_directory_discovery_is_separate_from_official_targets(self):
        rows = []
        for i, name in enumerate(['2025.11.24_第6期上_4K.mp4', '2025.11.25_第6期下_4K.mp4',
                                  '2025.11.25_第6期下加更.mp4', '2025.11.25_拍摄花絮.mp4',
                                  '2025.11.25_幕后日记.mp4', '2025.11.25_预告.mp4',
                                  '2025.11.25_第12期上_4K.mp4', '2099.11.25_第7期下_4K.mp4',
                                  '2025.11.25_第8期下_4K.mp4']):
            parent = '偏爱样例/S01/' if i == 6 else '偏爱样例/S02/'
            rows.append({'file_name': name, 'relative_path': parent + name,
                         'fid': str(i), 'size': 1024**3, 'ban': i == 8})
        context = WorkContext(TITLE, 2, episode_table=((11, EP['name'], EP['air_date']),))
        profile = {'status': 'ok', 'files': rows}
        result = variety.discoveries(profile, context, TITLE)
        self.assertEqual([r['kind'] for r in result], ['main', 'bonus', 'behind', 'behind', 'preview'])
        self.assertEqual(len(set(map(variety.programme_key, result))), 5)
        self.assertEqual(variety.discoveries(dict(profile, truncated=True), context, TITLE), [])
        self.assertEqual(variety.discoveries(dict(profile, files=rows[1:]), context, TITLE), [])
        self.assertEqual(programme_labels.segment('第6期上：特别篇幕后故事', 2)['kind'], 'main')
        self.assertTrue(all('fid' not in r and 'relative_path' not in r for r in result))
        self.assertEqual([sum(variety.follows(r['kind'], k) for r in result)
                          for k in ('main', 'bonus', 'all')], [1, 2, 5])
        snapshot = {'status': 'uncached', 'pending': []}
        variety.merge_tracked(snapshot, {'programme_checked_at': db.now(), 'programme_tracked': result},
                              [result[0]])
        self.assertEqual(len(snapshot['pending']), 4)
        self.assertTrue(all(r['tracked'] for r in snapshot['pending']))

    def test_active_programme_runs_again_today_but_discovery_never_creates_media(self):
        detail = self.programme()
        self.seed(watched=True, status='live')
        detail['next_episode_to_air'] = {'season_number': 2, 'air_date': '2099-01-01'}
        pending = [{'issue': 7, 'part': '上', 'kind': 'main', 'air_date': '2025-12-01'},
                   {'issue': None, 'part': '', 'kind': 'behind', 'air_date': '2025-12-01'}]
        with patch.object(tm, 'tmdb_object', side_effect=[detail, {'episodes': [EP]}]), \
             patch.object(jobs, '_present_entry', return_value=True), \
             patch.object(jobs, 'publish_staged', return_value={
                 'published': 0, 'partial': False,
                 'observed': {'status': 'ok', 'pending': pending},
             }), \
             patch.object(jobs.programme_updates, 'reconcile',
                          return_value={'added': 0, 'corrected': 0}):
            stats = jobs.airing_chase()
        self.assertEqual((stats['added'], stats['errors']), (0, 0))
        row = db.list_airing_calendar(jobs.dt.date.today().isoformat(), fair=True)[0]
        self.assertFalse(list(Path(config.CINEMA2_DIR).rglob('*.strm')))
        self.assertFalse(db._conn().execute('SELECT * FROM transfers').fetchall())

    def test_verified_new_issue_creates_only_pending_local_entry(self):
        self.programme()
        self.seed(watched=True)
        row = next(r for r in db.list_airing_calendar()
                   if r['tmdb_id'] == 1 and r['season'] == 2)
        attempted = db.record_airing_attempt(row)
        row = next(r for r in db.list_airing_calendar()
                   if r['tmdb_id'] == 1 and r['season'] == 2)
        row = dict(row, attempted_at=attempted)
        root = Path(config.CINEMA2_DIR) / '综艺' / TITLE
        season = root / 'Season 02'
        season.mkdir(parents=True)
        info = {'episode_number': 11, 'season_number': 2,
                'name': '第6期上：分集名', 'air_date': '2025-11-24'}
        episode = programme_updates._segment(11, info['name'], info['air_date'])
        path = Path(tm.episode_strm_path(str(season), tm.sanitize(TITLE), 2, 11))
        preference = {'share_url': URL, 'share_title': '样例锁定分享',
                      'preferred_tier': '4k'}
        candidate = {'quality': {'level': '4k'}}
        programme_updates._publish(row, 2, path, episode, preference, candidate)
        self.assertTrue(strm_manager.is_pending(path.read_text()))
        nfo = ET.parse(path.with_suffix('.nfo')).getroot()
        self.assertTrue(programme_updates.marked(nfo, 1))
        self.assertEqual(db.get_strm_path('综艺', TITLE, 2, 11), str(path))
        self.assertEqual(db.get_source_audit('综艺', TITLE, 2, 11)['check_status'],
                         'verified_programme')
        self.assertIsNone(db.find_done_transfer('综艺', TITLE, 2, 11))
        self.assertEqual(db._conn().execute('SELECT count(*) FROM transfers').fetchone()[0], 0)
        programme_updates._publish(row, 2, path, episode, preference, candidate)
        self.assertEqual(db._conn().execute('SELECT count(*) FROM transfers').fetchone()[0], 0)

    def test_airing_chase_publishes_and_calibrates_provisional_variety_episode(self):
        today = jobs.dt.date.today()
        item = {'id': 1, 'name': '偏爱样例', 'first_air_date': '2025-11-01'}
        title = TITLE
        detail_item = {
            **item,
            'genres': [{'id': 10764}],
            'status': 'Returning Series',
            'seasons': [{'season_number': 2, 'episode_count': 6}],
            'next_episode_to_air': {
                'season_number': 2, 'episode_number': 17,
                'air_date': today.isoformat(),
            },
        }
        official = []
        profile_files = []
        number = 11
        for issue, start in ((6, today - jobs.dt.timedelta(days=21)),
                             (7, today - jobs.dt.timedelta(days=14)),
                             (8, today - jobs.dt.timedelta(days=7))):
            for offset, part in enumerate(('上', '下')):
                aired = start + jobs.dt.timedelta(days=offset)
                info = {
                    'episode_number': number,
                    'season_number': 2,
                    'name': f'第{issue}期{part}：合成分集标题',
                    'air_date': aired.isoformat(),
                    'overview': f'官方简介 {number}',
                    'vote_average': 7.5,
                }
                official.append(info)
                filename = f'{aired:%Y.%m.%d}_第{issue}期{part}_4K.mp4'
                profile_files.append({
                    'file_name': filename,
                    'relative_path': '偏爱样例/S02/' + filename,
                    'fid': f'fid-{number}',
                    'size': 1024**3,
                    'video_duration': 3600,
                })
                number += 1

        for offset, part in enumerate(('上', '下')):
            aired = today + jobs.dt.timedelta(days=offset)
            filename = f'{aired:%Y.%m.%d}_第9期{part}_4K.mp4'
            profile_files.append({
                'file_name': filename,
                'relative_path': '偏爱样例/S02/' + filename,
                'fid': f'fid-{17 + offset}',
                'size': 1024**3,
                'video_duration': 3600,
            })

        self.seed(watched=True)
        detail = dict(detail_item, id=1)
        library = Path(config.CINEMA2_DIR) / '综艺' / title
        season_dir = library / 'Season 02'
        season_dir.mkdir(parents=True)
        tm.gen_tv_nfo(str(library), item, detail)
        tm.gen_season_nfo(str(season_dir), item, detail, detail['seasons'][0])
        for info in official:
            path = Path(tm.episode_strm_path(
                str(season_dir), tm.sanitize(tm.fmt_title(item)), 2, info['episode_number']))
            tm.gen_episode_nfo(str(path.with_suffix('.nfo')), info['name'], 2,
                               info['episode_number'], info)
            self.assertIs(tm.add_pending_strm(str(path), '综艺', title, 2,
                                              info['episode_number']), tm.PendingWrite.CREATED)
            db.save_strm_map('综艺', title, 2, info['episode_number'], str(path))
            db.save_source_audit(
                '综艺', title, 2, info['episode_number'], 1, 1,
                best_share_url=URL, best_share_title='样例锁定分享',
                check_status='verified_programme',
            )

        season_preferences.save_season_preference(
            cat='综艺', title=title, season=2, share_url=URL,
            share_title='样例锁定分享', dir_prefix='偏爱样例/S02',
            preferred_tier='4k', source='manual', locked_episodes=list(range(11, 17)),
        )
        cached = share_profile._empty('ok')
        cached.update(files=profile_files, checked_at=time.time())
        share_profile._store_profile(URL, cached)
        self.assertEqual(share_profile.get_cached_profile(URL)['status'], 'ok')

        official_with_new = list(official)
        refreshed_detail = dict(detail_item)
        refreshed_detail['seasons'] = [{'season_number': 2, 'episode_count': 7}]
        refreshed_detail['next_episode_to_air'] = {
            'season_number': 2, 'episode_number': 18,
            'air_date': (today + jobs.dt.timedelta(days=1)).isoformat(),
        }
        official_ep17 = {
            'episode_number': 17,
            'season_number': 2,
            'name': '第9期上：TMDB 官方标题',
            'air_date': today.isoformat(),
            'overview': 'TMDB 补录的正式官方简介。',
            'vote_average': 8.2,
        }
        official_with_new.append(official_ep17)
        def tmdb_response(url, _list_field=None):
            if '/season/2?' in url:
                episodes = official if not refreshed else official_with_new
                return {'season_number': 2, 'episodes': episodes}
            if '/tv/1?' in url:
                return refreshed_detail if refreshed else detail_item
            raise AssertionError(f'unexpected TMDB endpoint: {url}')

        refreshed = False
        with patch.object(tm, 'tmdb_object', side_effect=tmdb_response), \
             patch.object(share_profile, 'inspect_share_profile', return_value=cached) as inspect, \
             patch.object(jobs, 'refresh_series') as refresh, \
             patch.object(coordinator.Playback, 'resolve_playback') as playback, \
             patch.object(tm, 'gen_episode_nfo', wraps=tm.gen_episode_nfo) as generate:
            stats = jobs.airing_chase()
            self.assertEqual((stats['added'], stats['errors']), (1, 0))
            path17 = Path(tm.episode_strm_path(
                str(season_dir), tm.sanitize(tm.fmt_title(item)), 2, 17))
            self.assertEqual(path17.name, '偏爱样例 - S02E17.strm')
            self.assertNotEqual(path17.name, '偏爱样例 - S02E02.strm')
            self.assertTrue(path17.is_file())
            self.assertTrue(strm_manager.is_pending(path17.read_text()))
            first_nfo = ET.parse(path17.with_suffix('.nfo')).getroot()
            self.assertTrue(programme_updates.marked(first_nfo, 1))
            self.assertEqual(first_nfo.findtext('episode'), '17')
            self.assertEqual(db.get_strm_path('综艺', title, 2, 17), str(path17))
            self.assertEqual(db._conn().execute('SELECT count(*) FROM transfers').fetchone()[0], 0)
            playback.assert_not_called()
            refresh.assert_called_once_with(1, title, '综艺')
            calendar = next(r for r in db.list_airing_calendar() if r['tmdb_id'] == 1)
            self.assertFalse(calendar['refresh_pending'])
            self.assertIsNone(calendar['preheat_episode'])
            self.assertGreaterEqual(inspect.call_count, 1)

            refresh.reset_mock()
            generate.reset_mock()
            refreshed = True
            stats = jobs.airing_chase()
            self.assertEqual((stats['added'], stats['errors']), (0, 0))
            second_nfo = ET.parse(path17.with_suffix('.nfo')).getroot()
            self.assertEqual(second_nfo.findtext('title'), official_ep17['name'])
            self.assertEqual(second_nfo.findtext('plot'), official_ep17['overview'])
            self.assertEqual(second_nfo.findtext('aired'), today.isoformat())
            self.assertIsNone(second_nfo.find('qvprovisional'))
            refresh.assert_called_once_with(1, title, '综艺')
            generate.assert_called_once()
            calendar = next(r for r in db.list_airing_calendar() if r['tmdb_id'] == 1)
            self.assertFalse(calendar['refresh_pending'])
            playback.assert_not_called()
            self.assertEqual(db._conn().execute('SELECT count(*) FROM transfers').fetchone()[0], 0)

            nfo_bytes = path17.with_suffix('.nfo').read_bytes()
            refresh.reset_mock()
            generate.reset_mock()
            stats = jobs.airing_chase()
            self.assertEqual((stats['added'], stats['errors']), (0, 0))
            self.assertEqual(path17.with_suffix('.nfo').read_bytes(), nfo_bytes)
            generate.assert_not_called()
            refresh.assert_not_called()
            playback.assert_not_called()
            calendar = next(r for r in db.list_airing_calendar() if r['tmdb_id'] == 1)
            self.assertFalse(calendar['refresh_pending'])
            self.assertEqual(db._conn().execute('SELECT count(*) FROM transfers').fetchone()[0], 0)

    def test_pending_entry_with_foreign_query_or_host_is_not_existing_media(self):
        row = self.seed(watched=True)
        root = Path(config.CINEMA2_DIR) / '综艺' / TITLE / 'Season 02'
        root.mkdir(parents=True)
        path = root / '偏爱样例 - S02E11.strm'
        db.save_strm_map('综艺', TITLE, 2, 11, str(path))
        path.write_text(config.PENDING_BASE_URL +
                        '/pending?cat=%E7%BB%BC%E8%89%BA&t=%E5%81%8F%E7%88%B1%E6%A0%B7%E4%BE%8B%20%282025%29&s=2&e=11&extra=1')
        self.assertFalse(jobs._present_entry(path, '综艺', TITLE, 2, 11))
        path.write_text('http://foreign.invalid/pending?cat=x&t=y&s=2&e=11')
        self.assertFalse(jobs._present_entry(path, '综艺', TITLE, 2, 11))

    def test_staged_publish_does_not_replace_mapping_to_existing_activated_entry(self):
        row = self.seed(watched=True)
        root = Path(config.CINEMA2_DIR) / '综艺' / TITLE / 'Season 02'
        root.mkdir(parents=True)
        existing = root / 'manual - S02E11.strm'
        remote = '/夸克网盘/manual/episode.mkv'
        existing.write_text(config.OPENLIST_PUBLIC + '/d' + config.play_path(remote))
        db.save_strm_map('综艺', TITLE, 2, 11, str(existing))
        history.seed('综艺', TITLE, 2, 11, status='done',
                           share_url=URL, remote_path=remote, file_size=100)
        item = {'id': 1, 'name': '偏爱样例', 'first_air_date': '2025-11-01'}
        detail = {**item, 'seasons': [{'season_number': 2, 'episode_count': 1}],
                  'status': 'Returning Series'}
        row = dict(row, metadata={'item': item, 'detail': detail})
        with patch.object(jobs, 'gate_media', return_value=({2: {11}}, True)), \
             patch.object(tm, 'tmdb_object', return_value={'episodes': [EP], 'season_number': 2}):
            result = jobs.publish_staged(row, only_season=2)
        self.assertEqual(result['published'], 0)
        self.assertEqual(db.get_strm_path('综艺', TITLE, 2, 11), str(existing))
        self.assertEqual(existing.read_text().splitlines()[0],
                         config.OPENLIST_PUBLIC + '/d' + config.play_path(remote))

    def test_variety_before_first_nfo_uses_same_file_as_manual(self):
        row = self.seed()
        self.enterContext(patch.object(tm, 'tmdb_object', return_value={'episodes': [EP]}))
        files = []
        for part in ('下', '上'):
            name = f'2025.11.24_第6期{part}_4K.mp4'
            files.append({'file_name': name, 'relative_path': '偏爱样例/S02/' + name,
                          'fid': part, 'size': 1024**3, 'video_duration': 3600})
        service = self.candidates(files, partial=True)
        context = portal._source_context({'item': {'media_type': 'tv', 'id': 1, 'title': '偏爱样例'},
            'folder': TITLE, 'season': 2, 'episode': 11, 'detail': row['metadata']['detail'],
            'episode_data': EP, 'episode_table': ((11, EP['name'], EP['air_date']),)})
        manual = service.select_share_video(files, TITLE, 2, 11, work_context=context)
        self.assertEqual(manual['share']['fid'], '上')
        self.assertFalse(library_context.episode_metadata('综艺', TITLE, 2, 11))
        with patch.object(service, 'select_share_video', wraps=service.select_share_video) as select:
            result = jobs.publish_staged(row)
        self.assertEqual(result['published'], 1)
        self.assertFalse(result['partial'])
        auto = select.call_args.kwargs['work_context']
        self.assertEqual(service.select_share_video(files, TITLE, 2, 11, work_context=auto)['share']['fid'], '上')
        self.assertEqual(auto.tmdb_id, 1)
        self.assertTrue(Path(db.get_strm_path('综艺', TITLE, 2, 11)).is_file())
        self.assertEqual(db._conn().execute("SELECT * FROM transfers").fetchall(), [])

    def test_discovery_does_not_take_chase_slots_or_lose_subscriptions(self):
        self.seed()
        self.seed(2, watched=True)
        self.seed(3, status='live')
        self.seed(4)
        db.save_strm_map('综艺', 'Series 4', 2, 1, '/fixture')
        self.seed(5)
        db.update_airing_delivery(5, 2, attempted_at=None, revision=0, refresh_pending=True)
        rows = db.list_airing_calendar('2026-12-13', limit=20, fair=True)
        self.assertEqual([row['tmdb_id'] for row in rows], [2, 3, 4, 5])
        self.assertEqual(len(db.list_airing_calendar()), 5)
        self.assertNotIn('last_attempt_at', db.list_staging_media(status='pending')[0]['metadata'])

    def test_incomplete_source_scan_is_backed_off_without_recording_no_source(self):
        self.seed(status='live')
        detail = {'id': 1, 'status': 'Returning Series', 'seasons': [
            {'season_number': 2, 'episode_count': 1}],
            'last_episode_to_air': {'season_number': 2, 'episode_number': 1}}
        with patch.object(tm, 'read_tmdb_key', return_value='fixture'), \
             patch.object(tm, 'tmdb_object', return_value=detail), \
             patch.object(jobs, 'publish_staged', return_value={
                 'published': 0, 'partial': True, 'season_complete': False,
                 'reasons': ['source_inventory_partial']}):
            stats = jobs.airing_chase(limit=1)
        self.assertEqual(stats['error_counts'], {'source_inventory_partial': 1})
        self.assertEqual(db._conn().execute(
            "SELECT count(*) FROM source_audits WHERE check_status='no_source'"
        ).fetchone()[0], 0)
        row = db.list_airing_calendar()[0]
        self.assertGreater(row['retry_after'], db.now())
        self.assertEqual(row['last_issue'], 'source_inventory_partial')
        self.assertEqual(db.list_airing_calendar('2026-12-13', fair=True), [])

    def test_scheduler_snapshot_counts_independent_discovery_and_backoff_lanes(self):
        self.seed()
        self.seed(2, watched=True)
        totals, rows = season_queue.staging_snapshot(db._conn(), db.now())
        self.assertEqual(totals['discovery'], 1)
        self.assertEqual(totals['watching'], 1)
        self.assertEqual(totals['pending'], 2)
        self.assertEqual({row['lane'] for row in rows}, {'discovery', 'watching'})

    def test_staging_endpoint_exposes_safe_scheduler_summary(self):
        self.seed()
        with patch.object(config, 'get_admin_token', return_value='fixture-only'):
            client = TestClient(main.create_app())
            self.addCleanup(client.close)
            response = client.get('/api/admin/staging', headers={
                'Authorization': 'Bearer fixture-only'})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['schedule']['discovery'], 1)
        row = next(row for row in payload['calendar'] if row['tmdb_id'] == 1)
        self.assertEqual(row['lane'], 'discovery')
        self.assertNotIn('share_url', row)

    def test_preheat_keeps_variant_to_reservation(self):
        client = self.enterContext(TestClient(main.create_app()))
        with patch.object(config, 'get_admin_token', return_value='fixture-only'), \
             patch.object(client.app.state.playback, '_submit', return_value=(None, False)) as submit:
            params = dict(cat='剧集', t='Example', s=1, e=1, variant='hdr')
            headers = {'Authorization': 'Bearer ' + 'fixture-only'}
            self.assertEqual(client.get('/preheat', params=params, headers=headers).status_code, 202)
            self.assertEqual(submit.call_args.args[0].variant, 'hdr')
            params['variant'] = 'bogus'
            self.assertEqual(client.get('/preheat', params=params, headers=headers).status_code, 400)
            submit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
