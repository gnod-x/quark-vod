"""Regression coverage for the December integrity repair set."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix="vod-integrity-repairs-")
os.environ.update(
    VOD_BASE_DIR=BOOT.name,
    VOD_DATA_DIR=str(Path(BOOT.name) / "data"),
    VOD_CINEMA2_DIR=str(Path(BOOT.name) / "cinema2"),
    VOD_STATE_DB=str(Path(BOOT.name) / "data" / "state.db"),
    VOD_ENV_FILE="",
    AI_PARSE_ENABLED="0",
    SELFHEAL_ENABLED="0",
)
if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.engine.drives.providers.quark_official import OfficialQuarkApi
from quark_vod.infrastructure.library import protection
from quark_vod.application.automation import vod_automation
from quark_vod.application.cinema import jobs as portal, sources
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.database import coordination
from quark_vod.engine.drives import drive_owners
from quark_vod.engine.transfer import library_context
from quark_vod.integrations.strm import strm_manager


class IntegrityRepairTests(unittest.TestCase):
    def setUp(self):
        db.close()
        db.init_db()
        with db._conn() as con:
            for table in ("transfers", "strm_map", "cleanup_queue", "source_audits",
                          "airing_calendar", "staging_media", "user_pinned"):
                con.execute("DELETE FROM " + table)
        self.addCleanup(db.close)

    def test_yearless_library_reuses_only_exact_confirmed_episode_and_metadata(self):
        from dataclasses import replace
        from quark_vod.engine.matching import source_bindings as bindings

        cat, title = '剧集', '合成回放'
        season = Path(config.CINEMA2_DIR) / cat / title / 'Season 01'
        season.mkdir(parents=True, exist_ok=True)
        nfo = season.parent / 'tvshow.nfo'
        body = ('<tvshow><title>合成回放</title><tmdbid>742</tmdbid><year>2025</year>'
                '<aka>Official Name</aka><aka>Local Name</aka></tvshow>')
        nfo.write_text(body)
        (season / 'E01.nfo').write_text(
            '<episodedetails><season>1</season><episode>1</episode>'
            '<title>开篇</title><aired>2025-06-01</aired></episodedetails>')
        detail = {'id': 742, 'name': title, 'first_air_date': '2025-06-01',
                  'alternative_titles': {'results': [
                      {'iso_3166_1': 'US', 'title': 'Official Name'},
                      {'iso_3166_1': 'TH', 'title': 'Local Name'}]}}
        db.upsert_staging_media(742, cat, title, '2025', 'tv', status='live',
                                metadata={'item': detail, 'detail': detail})
        web = sources._source_context({
            'folder': title, 'item': {'id': 742, 'media_type': 'tv', 'title': title, 'year': '2025'},
            'season': 1, 'episode': 1, 'detail': detail, 'episode_table': ((1, '开篇', '2025-06-01'),),
        })
        url = 'https://pan.quark.cn/s/confirmedfixture'
        files = [{'relative_path': '未知分享/E01.mp4', 'file_name': 'E01.mp4',
                  'fid': 'a', 'parent_fid': 'root', 'size': 1024**3}]
        revision, _ = bindings.binding_status(url, web, files)
        mapping = [{'signature': bindings.signature(files[0]), 'episode': 1}]
        bindings.confirm(url, web, files, '未知分享', mapping, revision)
        memory = Path(config.DATA_DIR) / 'source-bindings.json'
        before = memory.read_bytes()

        def local():
            return library_context.library_work_context(cat, title, 1, 1)

        ctx = local()
        self.assertEqual(ctx.title, '合成回放 (2025)')
        self.assertEqual(len(bindings.get_bindings(url, ctx, files)), 1)
        selected = TransferService(QuarkDrive()).select_share_video(
            files, ctx.title, 1, 1, share_url=url, work_context=ctx)
        self.assertEqual(selected['share']['fid'], 'a')
        for other in (replace(ctx, season=2), replace(ctx, variant='hdr'),
                      replace(ctx, tmdb_id=743), replace(ctx, title='合成回放 (2024)'),
                      replace(ctx, aliases=ctx.aliases + ('未知别名',)),
                      replace(ctx, aired='20250602'), replace(ctx, episode_title='已改名')):
            with self.subTest(context=other):
                self.assertFalse(bindings.get_bindings(url, other, files))
        self.assertFalse(bindings.get_bindings(url, ctx, [dict(files[0], fid='b')]))
        nfo.write_text(body.replace('2025', '2024'))
        self.assertFalse(bindings.get_bindings(url, local(), files))
        nfo.write_text(body)
        db.update_staging_media(742, 'tv', year='2024')
        self.assertFalse(bindings.get_bindings(url, local(), files))
        self.assertEqual(before, memory.read_bytes())

    def test_gap_repair_rechecks_tmdb_and_publishes_only_confirmed_missing_episodes(self):
        title = 'Gap fixture'
        directory = Path(config.CINEMA2_DIR) / '剧集' / title
        season = directory / 'Season 01'
        season.mkdir(parents=True, exist_ok=True)
        (directory / 'tvshow.nfo').write_text('<tvshow><tmdbid>301</tmdbid></tvshow>')
        (season / 'season.nfo').write_text('<season><seasonnumber>1</seasonnumber></season>')
        item = {'id': 301, 'name': title}
        detail = {**item, 'status': 'Ended', 'seasons': [{'season_number': 1, 'episode_count': 3}]}
        db.upsert_staging_media(301, '剧集', title, '2026', 'tv', status='live',
            metadata={'item': item, 'detail': detail}, next_check_at=1)
        path = tm.episode_strm_path(str(season), title, 1, 1)
        tm.add_pending_strm(path, '剧集', title, 1, 1)
        db.save_strm_map('剧集', title, 1, 1, path)
        Path(path).with_suffix('.nfo').write_text(
            '<episodedetails><season>1</season><episode>1</episode></episodedetails>')
        before = Path(path).read_bytes()
        body = {'season_number': 1, 'episodes': [
            {'episode_number': n, 'season_number': 1, 'air_date': '2020-01-01'} for n in (1, 2, 3)]}
        self.enterContext(patch.object(tm, 'read_tmdb_key', return_value='fixture'))
        self.enterContext(patch.object(tm, 'tmdb_object', side_effect=[detail, body, detail, body]))
        self.enterContext(patch.object(vod_automation, 'notify'))
        lookup = self.enterContext(patch.object(vod_automation, 'source_evidence', side_effect=[
            {'found': {2: {}}, 'complete': False}, {'found': {3: {}}, 'complete': False}]))
        first = vod_automation.run_staging(limit=1)
        self.assertEqual((first['published'], first['errors']), (1, 1))
        self.assertEqual(lookup.call_args.args[3], [2, 3])
        self.assertIsNone(db.get_strm_path('剧集', title, 1, 3))
        db.update_staging_media(301, 'tv', next_check_at=1)
        second = vod_automation.run_staging(limit=1)
        self.assertEqual((second['published'], second['errors']), (1, 0))
        self.assertEqual(lookup.call_args.args[3], [3])
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertEqual(db.partial_finished_series(2**31, 10), [])
        self.assertEqual(db.list_airing_calendar(), [])

    def test_refresh_and_preheat_retry_preserves_actual_episode_after_reopen(self):
        item = {'id': 71, 'name': 'Watched'}
        detail = {**item, 'status': 'Returning Series', 'seasons': [{'season_number': 1}]}
        db.upsert_airing_calendar(71, '剧集', 'Watched', 1, '2020-01-01',
                                  is_user_watching=True, metadata={'item': item})
        self.enterContext(patch.object(tm, 'read_tmdb_key', return_value='fixture'))
        self.enterContext(patch.object(tm, 'tmdb_object', return_value=detail))
        self.enterContext(patch.object(vod_automation, 'notify'))
        self.enterContext(patch.object(vod_automation, 'publish_staged', side_effect=[
            {'published': 1, 'partial': False, 'created_episodes': [2]},
            {'published': 0, 'partial': False}]))
        refresh = self.enterContext(patch.object(vod_automation, 'refresh_series',
                                                 side_effect=[coordination.Busy(), 'ok']))
        resolve = self.enterContext(patch.object(coordinator.Playback, 'resolve_playback'))
        self.assertTrue(vod_automation.airing_chase()['partial'])
        db.close()
        self.assertFalse(vod_automation.airing_chase()['partial'])
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(resolve.call_args.args[0].episode, 2)
        self.assertFalse(db.list_airing_calendar()[0]['refresh_pending'])
        self.assertIsNone(db.list_airing_calendar()[0]['preheat_episode'])

    def test_live_ended_season_queue_requires_a_real_missing_mapping(self):
        item = {"id": 301, "name": "Finished fixture"}
        detail = {"status": "Ended", "seasons": [
            {"season_number": 1, "episode_count": 3},
        ]}
        db.upsert_staging_media(
            301, "剧集", item["name"], "2025", "tv", status="live",
            metadata={"item": item, "detail": detail}, next_check_at=1,
        )
        for episode in (1, 2):
            db.save_strm_map("剧集", item["name"], 1, episode,
                             f"/fixture/Season 01/{episode}.strm")
        queued = db.partial_finished_series(100, 10)
        self.assertEqual([(row["tmdb_id"], row["partial_season"]) for row in queued], [(301, 1)])

        db.save_strm_map("剧集", item["name"], 1, 3, "/fixture/Season 01/3.strm")
        self.assertEqual(db.partial_finished_series(100, 10), [])

    def test_watching_calendar_row_gets_a_reserved_batch_slot(self):
        for index in range(30):
            db.upsert_airing_calendar(
                1000 + index, "剧集", f"Series {index}", 1, "2026-12-01",
                is_user_watching=index == 29,
                metadata={"item": {"id": 1000 + index}},
            )
            db.record_airing_attempt(next(row for row in db.list_airing_calendar() if row['tmdb_id']==1000+index))
        rows = db.list_airing_calendar("2026-12-13", limit=20, fair=True)
        self.assertEqual(len(rows), 20)
        self.assertIn(1029, {row["tmdb_id"] for row in rows})

    def test_partial_staging_update_keeps_retry_state(self):
        item = {"id": 77, "name": "Staged fixture"}
        db.upsert_staging_media(
            77, "电影", item["name"], "2026", "movie", status="pending",
            metadata={"item": item, "refresh_pending": True}, next_check_at=12345,
        )
        db.update_staging_media(77, "movie", status="pending", retry_count=4,
                                next_check_at=54321)
        refreshed = {**item, "overview": "updated"}
        db.upsert_staging_media(
            77, "电影", item["name"], "2026", "movie", status="live",
            metadata={"item": refreshed, "detail": {"id": 77}}, next_check_at=99999,
            preserve_progress=True,
        )
        row = db.list_staging_media(status="pending")[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["next_check_at"], 54321)
        self.assertEqual(row["retry_count"], 4)
        self.assertTrue(row["metadata"]["refresh_pending"])
        self.assertEqual(row["metadata"]["item"]["overview"], "updated")

    def test_selected_file_audit_survives_automatic_discovery(self):
        db.save_source_audit("电影", "Manual fixture", 0, 0, True, False,
                             "https://pan.quark.cn/s/manualfixture", "manual", "selected_file")
        db.save_source_audit("电影", "Manual fixture", 0, 0, True, True,
                             "https://pan.quark.cn/s/automaticfixture", "automatic",
                             "valid_4k", preserve_manual=True)
        row = db.get_source_audit("电影", "Manual fixture")
        self.assertEqual(row["check_status"], "selected_file")
        self.assertEqual(row["best_share_url"], "https://pan.quark.cn/s/manualfixture")

    def test_movie_batch_records_rechecks_without_overwriting_a_manual_share(self):
        evidence = {'episode': 0, 'has_quark_source': 1, 'is_4k': 0,
                    'best_share_url': 'https://pan.quark.cn/s/testentry', 'check_status': 'valid_hd'}
        work = ('电影', 'Movie fixture', 0)
        self.assertEqual(db.save_source_audit_batch(*work, [evidence], preserve_manual=True), 1)
        self.assertEqual(db.get_source_audit(*work)['best_share_url'], evidence['best_share_url'])
        db.save_source_audit(*work, 0, True, True, 'https://pan.quark.cn/s/manualmovie',
                             check_status='selected_file')
        self.assertEqual(db.save_source_audit_batch(*work, [evidence], preserve_manual=True), 0)
        self.assertEqual(db.get_source_audit(*work)['check_status'], 'selected_file')

    def test_exact_target_coverage_can_finish_a_partial_search(self):
        candidates = [
            search.SearchResult("panshare", "fixture", "Fixture", "", "", [],
                                share_url=f"https://pan.quark.cn/s/candidate{index}")
            for index in range(13)
        ]
        selected = {
            "name": "Fixture.2160p.mkv",
            "size": 2 * 1024**3,
            "share": {"fid": "saved-source", "file_name": "Fixture.2160p.mkv",
                      "size": 2 * 1024**3},
        }
        service = TransferService(QuarkDrive())
        service.drive.resolve_share = lambda _url: ("token", "share", [])
        service.share_files = lambda *_args: [selected["share"]]
        service.select_share_video = lambda *_args, **_kwargs: selected
        report = {"configured": True, "partial": False, "results": candidates}
        with patch.object(vod_automation.search, "search_report", return_value=report), \
             patch("quark_vod.engine.search.ranking.rank_candidates", return_value=candidates), \
             patch.object(vod_automation, "OpenListClient", return_value=None), \
             patch("quark_vod.engine.transfer.share_inspection.ShareInspection.for_share", return_value=service), \
             patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *_args: nullcontext()):
            result = vod_automation.source_evidence("电影", "Fixture", 0, [0])
        self.assertIn(0, result["found"])
        self.assertTrue(result["covered"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["errors"], 0)

    def test_paused_and_mismatched_tasks_do_not_release_the_original_intent(self):
        service = TransferService(QuarkDrive())
        api = OfficialQuarkApi("synthetic")
        self.enterContext(patch.object(service.drive, '_official_writer', return_value=api))
        self.enterContext(patch.object(service.drive, 'folder_id', return_value='dir'))
        self.enterContext(patch.object(service.drive, 'list_folder', return_value=[]))
        self.enterContext(patch.object(service.drive, 'ensure_ready'))
        submit = self.enterContext(patch.object(service.drive, 'submit_save'))
        response = self.enterContext(patch.object(api, '_request'))
        cookie_response = self.enterContext(patch.object(service.drive, '_request'))
        key = ('电影', 'Uncertain fixture', 0, 0)
        target = config.QUARK_VOD_ROOT + '/vod_paused/film.mkv'
        for task_id, reply in (
            ('official:expected', {'status': 0, 'data': {'status': 4}}),
            ('official:expected', {'status': 0, 'task_id': 'other', 'data': {'status': 3}}),
            ('expected', {'code': 0, 'data': {'task_id': 'other', 'status': 3}}),
        ):
            with self.subTest(reply=reply):
                response.return_value = cookie_response.return_value = reply
                tid = history.seed(*key, status='failed', save_started_at=db.now(),
                                         save_target=target, save_task_id=task_id)
                with self.assertRaises(TransferNotReady):
                    service._do_transfer(*key, 'https://pan.quark.cn/s/fixture')
                self.assertEqual(db.get_transfer_by_id(tid)['save_task_id'], task_id)
                self.assertEqual(db.get_transfer_by_id(tid)['save_target'], target)
                submit.assert_not_called()

    def test_cookie_save_distinguishes_sync_readback_from_conflicting_task_ids(self):
        service = TransferService(QuarkDrive())
        self.enterContext(patch.object(service.drive, '_official_writer', return_value=None))
        request = self.enterContext(patch.object(service.drive, '_request'))
        args = ('fixture', 'share', {'fid': 'file'}, 'directory')
        request.return_value = {'code': 0, 'data': {}}
        self.assertIsNone(service.drive.submit_save(*args))
        for reply in ({'code': 0, 'data': {'task_id': False}},
                      {'code': 0, 'task_id': 'other', 'data': {'task_id': 'expected'}},
                      {'code': 0, 'data': {'task_id': 'official:other'}}):
            request.return_value = reply
            with self.assertRaises(TransferNotReady):
                service.drive.submit_save(*args)

    def test_cached_ready_job_hides_obsolete_links_after_entry_changes(self):
        key = ('电影', 'Cached fixture', 0, 0)
        ident = 'cached-ready-fixture'
        path = Path(strm_manager.strm_path_for(*key))
        path.parent.mkdir(parents=True, exist_ok=True)
        target = config.QUARK_VOD_ROOT + '/vod_cache/video.mkv'
        path.write_text(config.OPENLIST_PUBLIC + '/d' + target)
        db.save_strm_map(*key, str(path))
        history.saved(*key, target, 1024, db.now() + 600)
        self.addCleanup(portal._jobs.clear)
        job = {'id': ident, 'key': key, 'stage': 'ready', 'refresh_ok': True,
               'links': {'play_url': '/play', 'jellyfin_item_id': 'old'}}
        portal._remember(portal._jobs, ident, job)
        self.assertEqual(portal.job_status(ident)['state'], 'ready')
        path.write_text(config.OPENLIST_PUBLIC + '/d' + target + '.different')
        result = portal.job_status(ident)
        self.assertEqual(result['state'], 'failed')
        self.assertFalse(result['play_url'])
        self.assertIsNone(result['jellyfin_item_id'])

    def test_durable_job_receipt_survives_in_memory_eviction(self):
        ident = "synthetic-job-identifier"
        job = {
            "id": ident, "key": ("电影", "Receipt fixture (2026)", 0, 0),
            "stage": "ready", "message": "ready", "refresh_ok": True,
            "refresh_attempted": True, "cleanup_pending": False,
            "work": {"folder": "Receipt fixture (2026)",
                     "item": {"cat": "电影", "id": 9001, "name": "private fields omitted"}},
        }
        self.assertTrue(portal._job_receipt(ident, job))
        portal._jobs.clear()
        saved = portal._job_receipt(ident)
        self.assertIsNotNone(saved)
        self.assertEqual(saved["stage"], "ready")
        self.assertEqual(saved["key"], job["key"])
        self.assertNotIn("cookie", repr(saved).lower())

        with patch.object(portal, 'playback_links') as links:
            self.assertEqual(portal.job_status(ident)['state'], 'failed')
            links.assert_not_called()
            target = config.QUARK_VOD_ROOT + '/vod_receipt/x.mkv'
            history.saved(*job['key'], target, 100, db.now() + 600)
            path = Path(strm_manager.strm_path_for(*job['key']))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(config.OPENLIST_PUBLIC + '/d' + target)
            db.save_strm_map(*job['key'], str(path))
            links.return_value = {'play_url': '/play'}
            self.assertEqual(portal.job_status(ident)['state'], 'ready')
            path.write_text(config.OPENLIST_PUBLIC + '/d' + target + '.changed')
            self.assertEqual(portal.job_status(ident)['state'], 'failed')

    def test_expiry_requires_bound_owner_fid_and_a_restorable_entry(self):
        from unittest.mock import Mock
        item = {'name': 'x.mkv', 'size': 1024, 'is_dir': False, 'fid': 'saved-fid'}
        client = Mock()
        client.remove.return_value = True
        self.enterContext(patch.object(config, 'VOD_JELLYFIN_ENABLED', True))
        self.enterContext(patch.object(config, 'RESTORE_STRM_AFTER_CLEAN', True))
        self.enterContext(patch.object(cleanup, 'OpenListClient', return_value=client))
        self.enterContext(patch.object(coordination, 'ensure_idle'))
        self.enterContext(patch.object(cleanup, 'get_protected_titles', return_value=set()))
        cookie = self.enterContext(patch.object(config, 'get_quark_cookie', return_value='__uid=fixtureA'))
        self.enterContext(patch.object(DriveSession, 'list_remote', return_value=[item]))
        key = ('电影', 'Bound fixture', 0, 0)
        target = config.QUARK_VOD_ROOT + '/vod_owner/x.mkv'
        tid = history.saved(*key, target, 1024, db.now() - 1)
        path = Path(strm_manager.strm_path_for(*key))
        path.parent.mkdir(parents=True, exist_ok=True)
        original = config.OPENLIST_PUBLIC + '/d' + target
        path.write_text(original)
        db.save_strm_map(*key, str(path))

        def check_retained():
            with db._conn() as con:
                con.execute('UPDATE cleanup_queue SET due_at=1 WHERE transfer_id=?', (tid,))
            self.assertEqual(cleanup.run_cleanup(verbose=False)[0], 0)
            self.assertEqual(db.get_transfer_by_id(tid)['status'], 'done')
            client.remove.assert_not_called()

        check_retained()
        service = TransferService(QuarkDrive())
        drive_owners.bind(tid, service)
        drive_owners.remember_file(tid, service, target, item)
        cookie.return_value = '__uid=fixtureB'
        check_retained()
        cookie.return_value = '__uid=fixtureA'
        item['fid'] = 'different-fid'
        check_retained()
        self.assertEqual(path.read_text(), original)
        item['fid'] = 'saved-fid'
        client.remove.return_value = False
        with db._conn() as con:
            con.execute('UPDATE cleanup_queue SET due_at=1 WHERE transfer_id=?', (tid,))
        self.assertEqual(cleanup.run_cleanup(verbose=False), (0, 1, 0))
        client.remove.assert_called_once_with(target)
        self.assertEqual(db.get_transfer_by_id(tid)['status'], 'done')
        self.assertEqual(path.read_text().strip(), original)
        client.remove.reset_mock()
        client.remove.return_value = True
        path.unlink()
        check_retained()
        with patch.object(config, 'RESTORE_STRM_AFTER_CLEAN', False):
            check_retained()

    def test_upgrade_finds_saved_title_after_hundreds_of_unrelated_audits(self):
        for index in range(501):
            title = "Upgrade target (2026)" if index == 500 else f"Noise {index:03}"
            db.save_source_audit("电影", title, 0, 0, 1, 0,
                                 best_share_url=f"https://pan.quark.cn/s/source{index}",
                                 check_status="valid_hd")
        with db._conn() as con:
            con.execute("UPDATE source_audits SET checked_at=rowid")
        work = ("电影", "Upgrade target (2026)", 0, 0)
        history.seed(*work, status="done", share_url="https://pan.quark.cn/s/source500",
                           remote_path=config.QUARK_VOD_ROOT + "/vod_upgrade/Upgrade.1080p.mkv",
                           file_size=2 * 1024**3)
        with patch.object(vod_automation, "maintenance_window", side_effect=nullcontext), \
             patch.object(protection, "pruning_titles", return_value={work[1]}), \
             patch.object(search, "search_report", return_value={"partial": False, "results": []}) as query:
            first = vod_automation.quality_upgrade(limit=1)
        self.assertEqual(first["checked"], 1)
        self.assertEqual(query.call_args.args[0], work[1])


if __name__ == "__main__":
    unittest.main()
