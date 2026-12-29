"""Offline regressions: synthetic bytes, temporary SQLite, no production startup."""
import asyncio
import io
import os
from pathlib import Path
import sys
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
from contextlib import ExitStack
from unittest.mock import Mock, patch

TMP = tempfile.TemporaryDirectory(prefix='vod-regression-')
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_DATA_DIR=TMP.name + '/data',
                  VOD_CINEMA2_DIR=TMP.name + '/cinema2', AI_PARSE_ENABLED='0', VOD_JELLYFIN_ENABLED='1', VOD_MAINTENANCE_ENABLED='1', OPENLIST_PUBLIC='http://fixture.invalid')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.transfer import strm_activation
from quark_vod.integrations.strm import strm_manager
from quark_vod.integrations.openlist.openlist_client import OpenListClient, OpenListError
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod import main
from quark_vod.api.admin import transfer_admin_api
from starlette.requests import Request


class Upstream(io.BytesIO):
    def __init__(self, body, status, headers):
        super().__init__(body)
        self.status = status
        self.headers = headers


def request(range_value='', method='GET'):
    headers = [(b'range', range_value.encode())] if range_value else []
    return Request({'type': 'http', 'method': method, 'path': '/pending',
                    'raw_path': b'/pending', 'query_string': b'',
                    'scheme': 'http', 'server': ('fixture.invalid', 80),
                    'client': ('127.0.0.1', 1), 'headers': headers})


def response_bytes(response):
    if hasattr(response, 'sync_body'):
        return b''.join(response.sync_body)
    async def read():
        if not hasattr(response, 'body_iterator'):
            return response.body
        return b''.join([chunk async for chunk in response.body_iterator])
    return asyncio.run(read())


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())

    def test_media_disconnect_releases_slot_even_when_send_raises(self):
        slot=Mock()
        chunks=iter([b'first'])
        # Real generators support close; the response must call it on failure.
        def data():yield from chunks
        response=main.media_api.MediaResponse(data(),release=slot.release,headers={'Content-Length':'5'})
        async def fail(*args):raise OSError('disconnected')
        with patch.object(main.media_api.StreamingResponse,'__call__',side_effect=fail):
            with self.assertRaises(OSError):asyncio.run(response({},None,None))
        slot.release.assert_called_once()

    def test_health_responds_while_worker_pool_is_saturated(self):
        import anyio
        import httpx
        async def saturated_health():
            limiter = anyio.to_thread.current_default_thread_limiter()
            original = limiter.total_tokens
            limiter.total_tokens = 1
            started = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()
            def block_worker():
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=5)
            try:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(anyio.to_thread.run_sync, block_worker)
                    await started.wait()
                    try:
                        with anyio.fail_after(1):
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=main.create_app()),
                                base_url="http://fixture.invalid",
                            ) as client:
                                response = await client.get("/health")
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(response.json()["status"], "ok")
                    finally:
                        release.set()
            finally:
                limiter.total_tokens = original
        asyncio.run(saturated_health())

    def test_clean_slot_limit_rejects_before_opening_upstream(self):
        slots = Mock()
        slots.acquire.return_value = False
        with patch.object(self.runtime.media, "stream_slots", slots), \
             patch.object(main.media_api.cleaner, "open_clean_stream") as opened:
            result = main.media_api.clean_stream(request(), "http://fixture.invalid/d/video", 8, playback=self.runtime)
        self.assertEqual(result.status_code, 503)
        opened.assert_not_called()
        slots.release.assert_not_called()

    def test_clean_open_error_releases_slot(self):
        slots = Mock()
        slots.acquire.return_value = True
        with patch.object(self.runtime.media, "stream_slots", slots), \
             patch.object(main.media_api.cleaner, "open_clean_stream", side_effect=OSError("offline")):
            result = main.media_api.clean_stream(request(), "http://fixture.invalid/d/video", 8, playback=self.runtime)
        self.assertEqual(result.status_code, 502)
        slots.release.assert_called_once()

    def test_clean_disconnect_closes_upstream_and_releases_slot(self):
        upstream = Upstream(b"0123456789", 206, {
            "Content-Length": "10", "Content-Range": "bytes 8-17/18"
        })
        slots = Mock()
        slots.acquire.return_value = True
        async def fail(*args): raise OSError("disconnected")
        with patch.object(self.runtime.media, "stream_slots", slots), \
             patch.object(main.media_api.download_http, "urlopen", return_value=upstream), \
             patch.object(main.media_api.StreamingResponse, "__call__", side_effect=fail):
            result = main.media_api.clean_stream(request(), "http://fixture.invalid/d/video", 8, playback=self.runtime)
            with self.assertRaises(OSError):
                asyncio.run(result({}, None, None))
        self.assertTrue(upstream.closed)
        slots.release.assert_called_once()

    def invoke(self, body, code, headers, rng='', method='GET'):
        upstream = Upstream(body, code, headers)
        def capture_stream(body, *, release, close_stream=None, **kwargs):
            response = main.media_api.Response(**kwargs)
            response.sync_body = body
            response.sync_close = close_stream
            response.release = release
            return response
        slots = Mock()
        slots.acquire.return_value = True
        with patch.object(self.runtime.media, 'stream_slots', slots), \
             patch.object(main.media_api, 'MediaResponse', side_effect=capture_stream), \
             patch.object(main.media_api.download_http, 'urlopen', return_value=upstream) as opened:
            result = main.media_api.clean_stream(request(rng, method), 'http://fixture.invalid/d/video', 8, playback=self.runtime)
            actual = response_bytes(result)
            if getattr(result, 'sync_close', None):
                result.sync_close()
                result.release()
        slots.release.assert_called_once()
        return result, actual, opened.call_args.args[0], upstream

    def test_closed_range(self):
        r, body, req, upstream = self.invoke(b'234', 206, {'Content-Length': '3', 'Content-Range': 'bytes 10-12/18'}, 'bytes=2-4')
        self.assertEqual((r.status_code, body, r.headers.get('content-range')), (206, b'234', 'bytes 2-4/10'))
        self.assertEqual(req.get_header('Range'), 'bytes=10-12')
        self.assertTrue(upstream.closed)

    def test_suffix_range(self):
        r, body, req, _ = self.invoke(b'789', 206, {'Content-Length': '3', 'Content-Range': 'bytes 15-17/18'}, 'bytes=-3')
        self.assertEqual(req.get_header('Range'), 'bytes=-3')
        self.assertEqual((r.status_code, body, r.headers['content-range']), (206, b'789', 'bytes 7-9/10'))

    def test_long_suffix_never_leaks_prefix(self):
        r, body, _, _ = self.invoke(b'PNGFAKE!0123456789', 206, {'Content-Length': '18', 'Content-Range': 'bytes 0-17/18'}, 'bytes=-99')
        self.assertEqual(body, b'0123456789')
        self.assertEqual(r.headers['content-range'], 'bytes 0-9/10')
        self.assertEqual(r.headers['content-length'], '10')

    def test_full_response_is_200(self):
        r, body, _, _ = self.invoke(b'0123456789', 206, {'Content-Length': '10', 'Content-Range': 'bytes 8-17/18'})
        self.assertEqual((r.status_code, body), (200, b'0123456789'))
        self.assertNotIn('content-range', r.headers)

    def test_range_ignored_by_upstream(self):
        r, body, _, _ = self.invoke(b'PNGFAKE!0123456789', 200, {'Content-Length': '18'}, 'bytes=2-4')
        self.assertEqual((r.status_code, body, r.headers['content-length']), (206, b'234', '3'))
        self.assertEqual(r.headers['content-range'], 'bytes 2-4/10')

    def test_full_ignored_range(self):
        r, body, _, _ = self.invoke(b'PNGFAKE!0123456789', 200, {'Content-Length': '18'})
        self.assertEqual((r.status_code, body), (200, b'0123456789'))
        self.assertEqual(r.headers['content-length'], '10')

    def test_head_closes_stream(self):
        r, body, _, upstream = self.invoke(b'0123456789', 206, {'Content-Length': '10', 'Content-Range': 'bytes 8-17/18'}, method='HEAD')
        self.assertEqual((r.status_code, body), (200, b''))
        self.assertTrue(upstream.closed)

    def test_multipart_range_is_ignored_safely(self):
        r, body, req, _ = self.invoke(b'0123456789', 206, {'Content-Length': '10', 'Content-Range': 'bytes 8-17/18'}, 'bytes=0-1,4-5')
        self.assertEqual((r.status_code, body), (200, b'0123456789'))
        self.assertEqual(req.get_header('Range'), 'bytes=8-')

    def test_unsatisfiable_range_no_heal(self):
        error = urllib.error.HTTPError('http://fixture.invalid', 416, 'range', {'Content-Range': 'bytes */18'}, io.BytesIO())
        with patch.object(main.media_api.download_http, 'urlopen', side_effect=error), patch.object(self.runtime.media, 'request_repair') as heal:
            r = main.media_api.clean_stream(request('bytes=100-'), 'http://fixture.invalid/d/video', 8, playback=self.runtime)
        self.assertEqual(r.status_code, 416)
        self.assertEqual(r.headers['content-range'], 'bytes */10')
        heal.assert_not_called()

    def test_negative_skip_rejected(self):
        with patch.object(main.media_api.download_http, 'urlopen') as opened:
            r = main.media_api.clean_stream(request(), 'http://fixture.invalid/d/video', -1, playback=self.runtime)
        self.assertEqual(r.status_code, 400)
        opened.assert_not_called()


class StateTests(unittest.TestCase):
    def confirm_owner(self, tid, fid='video.mkv'):
        from quark_vod.engine.drives import drive_owners
        self.enterContext(patch.object(config, 'get_quark_cookie', return_value='__uid=fixture'))
        row = db.get_transfer_by_id(tid)
        service = TransferService(QuarkDrive())
        drive_owners.bind(tid, service)
        drive_owners.remember_file(tid, service, row['remote_path'], {'fid': fid, 'size': row['file_size']})

    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        cinema = self.enterContext(tempfile.TemporaryDirectory(dir=TMP.name))
        self.enterContext(patch.object(config, 'CINEMA2_DIR', cinema))
        # Business fixtures have no running Jellyfin; the actual session guard
        # is exercised separately rather than bypassed by a missing DB.
        idle = patch.object(coordination, 'ensure_idle')
        idle.start()
        self.addCleanup(idle.stop)
        for table in ('transfers', 'strm_map', 'plays', 'cleanup_queue', 'user_pinned', 'playback_access'):
            db._conn().execute('DELETE FROM ' + table)
        db._conn().commit()
        self.path = Path(config.CINEMA2_DIR)/'电影'/'样例 (2026)'/'样例.strm'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text('http://127.0.0.1:5244/d/夸克/点播/样例/video.mkv\n')
        self.tid = history.seed('电影', '样例 (2026)', 0, 0, status='done', remote_path='/夸克网盘/点播/样例/video.mkv',file_size=1024)
        db.save_strm_map('电影', '样例 (2026)', 0, 0, str(self.path))
        history.expiry(self.tid, '/夸克网盘/点播/样例/video.mkv', 1)
        def list_remote(path):
            if path == '/夸克网盘/点播':
                return [{'name':'样例','size':0,'is_dir':True}]
            if path == '/夸克网盘/点播/样例':
                return [{'name':'video.mkv','size':1024,'is_dir':False,'fid':'video.mkv'}]
            return []
        listing=patch.object(DriveSession,'list_remote',side_effect=list_remote)
        listing.start();self.addCleanup(listing.stop)

    def quota_case(self, size, root='/夸克网盘/点播/样例'):
        """A complete inventory and matching durable size for one owned leaf."""
        remote=root+'/video.mkv'
        db._conn().execute('UPDATE transfers SET file_size=? WHERE remote_path=?',(size,remote))
        db._conn().commit()
        tid = db._conn().execute('SELECT id FROM transfers WHERE remote_path=?', (remote,)).fetchone()[0]
        self.confirm_owner(tid)
        self.enterContext(patch.object(DriveSession, 'list_remote', return_value=[
            {'name':'video.mkv','size':size,'is_dir':False,'fid':'video.mkv'}]))
        item={'name':root.rsplit('/',1)[1], 'remote_path':root, 'size':size,
              'is_dir':True, 'files':[{'remote_path':remote,'size':size}], 'file_count':1}
        ol=Mock()
        ol.list.return_value=[{'name':'video.mkv','is_dir':False,'size':size}]
        ol.remove.return_value=True
        return item,ol

    def test_admin_reset_restore_failure_preserves_done(self):
        with patch.object(strm_manager, 'restore_pending', side_effect=OSError('fixture read-only')):
            r = transfer_admin_api.admin_reset_transfer(self.tid, playback=self.runtime)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')

    def test_old_access_session_does_not_create_permanent_expiry_protection(self):
        self.confirm_owner(self.tid)
        with patch.object(db, 'now', return_value=1):
            db.record_access(self.tid)
        with patch.object(cleanup, 'OpenListClient', return_value=Mock()), patch.object(cleanup, 'get_protected_titles', return_value=set()):
            cleanup.OpenListClient.return_value.remove.return_value = True
            preview = cleanup.run_cleanup(dry_run=True, verbose=False)
            self.assertEqual(preview.released_bytes, 0)
            result = cleanup.run_cleanup(verbose=False)
            self.assertEqual(result, (1, 0, 0))
            self.assertEqual(result.released_bytes, 1024)
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'cleaned')

    def test_expiry_restore_failure_preserves_done(self):
        self.confirm_owner(self.tid)
        with patch.object(cleanup, 'OpenListClient', return_value=Mock()) as factory, patch.object(cleanup, 'get_protected_titles', return_value=set()), patch.object(strm_manager, 'restore_pending', side_effect=OSError('fixture read-only')):
            result = cleanup.run_cleanup(verbose=False)
            factory.return_value.remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')
        self.assertEqual(result, (0, 1, 0))
        self.assertEqual(len(db.transfers().due()), 1)

    def test_expiry_remove_failure_not_success(self):
        self.confirm_owner(self.tid)
        before = self.path.read_text()
        ol = Mock()
        ol.remove.side_effect = OpenListError('fixture failed')
        with patch.object(cleanup, 'OpenListClient', return_value=ol), patch.object(cleanup, 'get_protected_titles', return_value=set()):
            result = cleanup.run_cleanup(verbose=False)
        self.assertEqual(result, (0, 1, 0))
        self.assertEqual(len(db.transfers().due()), 1)
        self.assertEqual(self.path.read_text(), before)

    def test_mkdir_checks_application_error(self):
        ol = OpenListClient.__new__(OpenListClient)
        ol._login_lock = threading.Lock()
        ol._request = Mock(return_value={'code': 500, 'message': 'fixture failure'})
        ol.list = Mock(return_value=[])
        with self.assertRaises(OpenListError):
            ol.mkdir('/fixture')

    def test_openlist_json_401_reauth_once(self):
        ol = OpenListClient.__new__(OpenListClient)
        ol._login_lock = threading.Lock()
        ol.base = 'http://fixture.invalid'
        ol.token = 'synthetic-old'
        ol._login = Mock(side_effect=lambda: setattr(ol, 'token', 'synthetic-new'))
        first = Upstream(b'{"code":401}', 200, {})
        second = Upstream(b'{"code":200,"data":{}}', 200, {})
        with patch('quark_vod.integrations.openlist.openlist_client._api_urlopen', side_effect=[first, second]) as opened:
            self.assertEqual(ol._request('/api/fs/list', {})['code'], 200)
        ol._login.assert_called_once()
        self.assertEqual(opened.call_count, 2)

    def test_write_probe_cleanup_on_failed_readback(self):
        ol = OpenListClient.__new__(OpenListClient)
        ol._login_lock = threading.Lock()
        ol._write_probe_lock = threading.Lock()
        ol._write_probe_cache = None
        ol._request = Mock(side_effect=[{'code':200},{'code':200,'data':{'content':[]}}])
        ol.remove = Mock()
        self.assertFalse(ol.check_write_capable()[0])
        ol.remove.assert_called_once()
        created = ol._request.call_args_list[0].args[1]['path']
        self.assertEqual(ol.remove.call_args.args[0],created)
        self.assertIn('/vod_write_probe_',created)

    def test_4k_debug_does_not_use_hdr_alone(self):
        from quark_vod.engine.search.search import SearchResult
        item=SearchResult(engine='panshare',source='fixture',name='样例 HDR 1080p',year='',poster='',episodes=[],share_url='https://fixture.invalid/s/id',pan_type='quark')
        with patch.object(main.operations_api.search_mod,'search_report',return_value={'results':[item], 'configured':True, 'partial':False}), patch.object(main.operations_api.search_mod,'score_search_result',return_value=90), patch.object(db,'get_locked_4k_share',return_value=(None,False,'')):
            result=main.operations_api.admin_search_debug('样例','电影',0,0)
        self.assertFalse(result['candidates'][0]['is_4k_hint'])

    def test_pending_done_redirect_records_access_without_watch_event(self):
        with patch.object(self.runtime.backend,'remote_still_exists',return_value=True), patch.object(self.runtime.backend,'wait_direct_url_ready',return_value=True), patch.object(self.runtime.backend.probes,'clean_url_if_obfuscated',side_effect=lambda u:u), patch.object(strm_manager,'trigger_jellyfin_refresh_item'), patch.object(self.runtime.backend,'get_transfer') as transfer:
            result=main.media_api.pending(request(), '电影', '样例 (2026)', 0, 0, playback=self.runtime)
        self.assertEqual(result.status_code,302)
        self.assertIn('/d/',result.headers['location'])
        transfer.assert_not_called()
        self.assertEqual(db.stats()['playback_access_sessions'],1)
        self.assertEqual(db._conn().execute('SELECT SUM(finished) FROM plays').fetchone()[0],0)
        self.assertTrue(db.recently_accessed(self.tid))

    def test_fastapi_redirect_encodes_unicode_location(self):
        result=playback_outcome.PlaybackResult('http://fixture.invalid/d/影片/样例.mp4',self.tid,'/夸克网盘/点播/影片/样例.mp4')
        with patch.object(self.runtime,'resolve_playback',return_value=result):
            response=main.media_api.pending(request(),'电影','样例 (2026)',0,0, playback=self.runtime)
        location=response.headers['location']
        self.assertEqual(response.status_code,302)
        self.assertNotRegex(location,r'[^\x00-\x7f]')
        self.assertIn('%E5',location)

    def test_write_path_is_bounded_and_idempotent(self):
        for original, expected in [('/夸克/点播/a', '/夸克网盘/点播/a'), ('/夸克网盘/点播/a', '/夸克网盘/点播/a'), ('/夸克other/a', '/夸克other/a')]:
            self.assertEqual(config.write_path(original), expected)
            self.assertEqual(config.write_path(expected), expected)

    def test_cookie_reads_latest_committed_wal(self):
        path = Path(config.BASE_DIR)/'openlist/data/data.db'
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('PRAGMA wal_autocheckpoint=0')
            writer.execute('CREATE TABLE IF NOT EXISTS x_storages(mount_path TEXT,addition TEXT)')
            writer.commit()
            writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            writer.execute('DELETE FROM x_storages')
            writer.execute('INSERT INTO x_storages VALUES (?,?)', (config.QUARK_MOUNT, '{"cookie":"synthetic-current"}'))
            writer.commit()
            with patch.object(config,'OPENLIST_DB_PATH',str(path)), patch.dict(os.environ, {'QUARK_COOKIE':''}):
                self.assertEqual(config.get_quark_cookie(), 'synthetic-current')
        writer.close()

    def test_admin_selfheal_uses_existing_function(self):
        with patch.object(main.selfheal, 'scan_and_heal', return_value=(1, 0, 0, 0)) as scan:
            self.assertTrue(main.operations_api.admin_trigger_selfheal()['ok'])
        scan.assert_called_once()

    def test_path_lookup_pages_and_propagates_errors(self):
        tr = TransferService(QuarkDrive(None))
        with patch.object(tr.drive, '_request', side_effect=[
            {'code':0,'data':{'_total':2,'list':[{'file_name':'other','fid':'1','dir':True}]}},
            {'code':0,'data':{'_total':2,'list':[{'file_name':'点播','fid':'2','dir':True}]}},
        ]) as called:
            self.assertEqual(tr.drive.folder_id('/夸克网盘/点播'), '2')
            self.assertEqual(called.call_count, 2)
        # Force a cache miss so the injected network failure reaches the API.
        tr.drive._path_fids.clear()
        with patch.object(tr.drive, '_request', side_effect=TransferFailed('network unavailable')) as called:
            with self.assertRaisesRegex(TransferFailed, 'network unavailable'):
                tr.drive.folder_id('/夸克网盘/点播')
            called.assert_called_once()

    def test_path_root_fid_cache_reuses_result_within_five_minutes(self):
        tr = TransferService(QuarkDrive(None))
        response = {'code': 0, 'data': {'_total': 1, 'list': [
            {'file_name': '点播', 'fid': 'cached-root', 'dir': True}
        ]}}
        with patch('quark_vod.engine.transfer.transfer.time.monotonic', return_value=100), \
             patch.object(tr.drive, '_request', return_value=response) as called:
            self.assertEqual(tr.drive.folder_id('/夸克网盘/点播'), 'cached-root')
            called.assert_called_once()
            self.assertIn('pdir_fid=0', called.call_args.args[0])
        with patch('quark_vod.engine.transfer.transfer.time.monotonic', return_value=399), \
             patch.object(tr.drive, '_request') as called:
            self.assertEqual(tr.drive.folder_id('/夸克网盘/点播'), 'cached-root')
            called.assert_not_called()
        # The five-minute boundary must resume authoritative directory lookup.
        with patch('quark_vod.engine.transfer.transfer.time.monotonic', return_value=400), \
             patch.object(tr.drive, '_request', return_value=response) as called:
            self.assertEqual(tr.drive.folder_id('/夸克网盘/点播'), 'cached-root')
            called.assert_called_once()
            self.assertIn('pdir_fid=0', called.call_args.args[0])

    def test_path_root_fid_404_invalidates_cache_and_requeries_official_directory(self):
        tr = TransferService(QuarkDrive(None))
        old_root = {'code': 0, 'data': {'_total': 1, 'list': [
            {'file_name': '点播', 'fid': 'old-root', 'dir': True}
        ]}}
        new_root = {'code': 0, 'data': {'_total': 1, 'list': [
            {'file_name': '点播', 'fid': 'new-root', 'dir': True}
        ]}}
        empty_directory = {'code': 0, 'data': {'_total': 0, 'list': []}}
        with patch('quark_vod.engine.transfer.transfer.time.monotonic', return_value=100), \
             patch.object(tr.drive, '_request', return_value=old_root):
            self.assertEqual(tr.drive.folder_id('/夸克网盘/点播'), 'old-root')
        with patch('quark_vod.engine.transfer.transfer.time.monotonic', return_value=101), \
             patch.object(tr.drive, '_request', side_effect=TransferFailed('夸克 HTTP 404')) as called:
            with self.assertRaisesRegex(TransferFailed, '404'):
                tr.drive.list_path('/夸克网盘/点播')
            called.assert_called_once()
            self.assertIn('pdir_fid=old-root', called.call_args.args[0])
        self.assertNotIn('/夸克网盘/点播', tr.drive._path_fids)
        with patch('quark_vod.engine.transfer.transfer.time.monotonic', return_value=102), \
             patch.object(tr.drive, '_request', side_effect=[new_root, empty_directory]) as called:
            self.assertEqual(tr.drive.list_path('/夸克网盘/点播'), [])
            self.assertEqual(called.call_count, 2)
            urls = [call.args[0] for call in called.call_args_list]
            self.assertTrue(all(url.startswith(tr.drive.QUARK_FILE_SORT) for url in urls))
            self.assertIn('pdir_fid=0', urls[0])
            self.assertIn('pdir_fid=new-root', urls[1])
        self.assertEqual(tr.drive._path_fids['/夸克网盘/点播'][1], 'new-root')

    def test_partial_listing_not_treated_as_complete(self):
        tr = TransferService(QuarkDrive(None))
        with patch.object(tr.drive, '_request', return_value={'code':0,'data':{'_total':10,'list':[]}}):
            with self.assertRaises(TransferFailed):
                tr.drive.list_folder('0')

    def test_recursive_usage_enforces_entry_limit(self):
        ol = Mock()
        ol.list.return_value = [{'name': 'd'+str(i), 'is_dir': True, 'size': 0} for i in range(5)]
        with self.assertRaises(OpenListError):
            cleanup.get_vod_disk_usage(ol, max_entries=7)
        self.assertLessEqual(ol.list.call_count, 8)

    def test_usage_invalid_entries_stop_instead_of_becoming_empty(self):
        for entry in ({'name':'../escape','is_dir':False,'size':1},
                      {'name':'folder','size':1},
                      {'name':'negative','is_dir':False,'size':-1},
                      {'name':'invalid','is_dir':False,'size':True}):
            with self.subTest(entry=entry):
                ol=Mock()
                ol.list.return_value=[entry]
                with self.assertRaises(OpenListError):
                    cleanup.get_vod_disk_usage(ol)

    def test_expiry_preserves_directory_with_unresolved_save_target(self):
        db._conn().execute('UPDATE cleanup_queue SET remote_path=?',('/夸克网盘/点播/样例',))
        db._conn().commit()
        history.seed('电视剧','另一作品 (2025)',1,1,status='failed',
            save_target='/夸克网盘/点播/样例/inflight.mkv',save_started_at=1,
            save_file_fid='fixture-fid')
        with patch.object(cleanup,'OpenListClient',return_value=Mock()) as factory,patch.object(cleanup,'get_protected_titles',return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False),(0,0,1))
        factory.return_value.remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'done')

    def test_mismatch_preserves_directory_with_unresolved_save_target(self):
        history.seed('电影','样例 (2026)',0,0,status='done',
            remote_path='/夸克网盘/点播/短剧包/main.mkv')
        history.seed('电视剧','另一作品 (2025)',1,1,status='saving',
            save_target='/夸克网盘/点播/短剧包/inflight.mkv',save_started_at=1,
            save_file_fid='fixture-fid')
        with patch.object(cleanup,'OpenListClient',return_value=Mock()),patch.object(cleanup,'get_protected_titles',return_value=set()),patch.object(DriveSession,'delete_remote') as remove:
            self.assertEqual(cleanup.clean_mismatched_short_dramas(verbose=False),0)
        remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'done')

    def test_quota_preserves_directory_with_nonterminal_intent(self):
        item,ol=self.quota_case(300*1024**3)
        items=[item]
        for status in ('failed','saving'):
            other=history.seed('电视剧','不同作品 (2025)',1,1,status=status,
                save_target='/夸克网盘/点播/样例/pending.mkv',save_started_at=1,
                save_file_fid='fixture-fid')
            with patch.object(cleanup,'get_vod_disk_usage',return_value=(300*1024**3,items)),patch.object(cleanup,'resolve_quotas',return_value=(1,1,0,0)),patch.object(cleanup,'get_protected_titles',return_value=set()):
                self.assertEqual(cleanup.enforce_vod_quota(ol=ol,verbose=False)[:2],(0,0))
                ol.remove.assert_not_called()
            db._conn().execute('DELETE FROM transfers WHERE id=?',(other,))
            db._conn().commit()

    def test_default_usage_limit_accepts_more_than_two_hundred_saved_files(self):
        ol = Mock()
        ol.list.return_value = [
            {'name': f'vod_{i:024x}', 'is_dir': False, 'size': i}
            for i in range(401)
        ]
        total, items = cleanup.get_vod_disk_usage(ol)
        self.assertEqual(len(items), 401)
        self.assertEqual(total, sum(range(401)))

    def test_expiry_already_pending_completes(self):
        self.confirm_owner(self.tid)
        strm_manager.restore_pending(str(self.path), '电影', '样例 (2026)', 0, 0)
        ol = Mock(remove=Mock(return_value=True))
        with patch.object(cleanup, 'OpenListClient', return_value=ol), patch.object(cleanup, 'get_protected_titles', return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False), (1,0,0))
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'cleaned')

    def test_old_expiry_cannot_invalidate_new_transfer(self):
        new_path='/夸克网盘/点播/new/video.mkv'
        history.seed('电影','样例 (2026)',0,0,status='done',remote_path=new_path)
        with patch.object(cleanup,'OpenListClient',return_value=Mock()) as factory, patch.object(cleanup,'get_protected_titles',return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False),(0,0,1))
            factory.return_value.remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'done')

    def directory_fixture(self):
        db._conn().execute('UPDATE cleanup_queue SET remote_path=?', ('/夸克网盘/点播/样例',))
        db._conn().commit()
        sibling = Path(config.CINEMA2_DIR)/'剧集'/'另一个作品'/'Season 01'/'另一个作品 - S01E02.strm'
        sibling.parent.mkdir(parents=True, exist_ok=True)
        sibling.write_text('http://127.0.0.1:5244/d/夸克/点播/样例/sibling.mkv')
        tid = history.seed('剧集', '另一个作品', 1, 2, status='done', remote_path='/夸克网盘/点播/样例/sibling.mkv')
        db.save_strm_map('剧集', '另一个作品', 1, 2, str(sibling))
        db._conn().execute('UPDATE transfers SET file_size=1024 WHERE id IN (?,?)',(tid,self.tid))
        db._conn().commit()
        def list_remote(path):
            if path == '/夸克网盘/点播':
                return [{'name':'样例','size':0,'is_dir':True}]
            return [{'name':'video.mkv','size':1024,'is_dir':False,'fid':'video.mkv'},
                    {'name':'sibling.mkv','size':1024,'is_dir':False,'fid':'sibling.mkv'}]
        self.confirm_owner(self.tid)
        self.confirm_owner(tid, 'sibling.mkv')
        listing=patch.object(DriveSession,'list_remote',side_effect=list_remote)
        listing.start();self.addCleanup(listing.stop)
        return tid, sibling

    def test_expiry_directory_restores_all_siblings(self):
        tid, sibling = self.directory_fixture()
        ol = Mock(remove=Mock(return_value=True))
        with patch.object(cleanup, 'OpenListClient', return_value=ol) as factory, patch.object(cleanup, 'get_protected_titles', return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False), (1, 0, 0))
            factory.return_value.remove.assert_called_once_with('/夸克网盘/点播/样例')
        for transfer_id in (tid, self.tid):
            self.assertEqual(db.get_transfer_by_id(transfer_id)['status'], 'cleaned')
        for path in (self.path, sibling):
            self.assertTrue(strm_manager.is_pending(path.read_text().strip()))

    def test_expiry_directory_and_leaf_queue_release_each_byte_once(self):
        tid, sibling = self.directory_fixture()
        history.expiry(tid, db.get_transfer_by_id(tid)["remote_path"], 1)
        client = Mock()

        def remove(path):
            self.assertTrue(all(strm_manager.is_pending(p.read_text().strip()) for p in (sibling, self.path)))
            self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
            return True

        client.remove.side_effect = remove
        with patch.object(cleanup, "OpenListClient", return_value=client), \
                patch.object(cleanup, "get_protected_titles", return_value=set()):
            result = cleanup.run_cleanup(verbose=False)
        self.assertEqual(result[0], 1)
        self.assertEqual(result.released_bytes, 2048)
        client.remove.assert_called_once_with(config.QUARK_VOD_ROOT + "/样例")
        self.assertEqual(db.transfers().due(), [])
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "cleaned")

    def test_new_access_during_restore_cancels_expiry_and_restores_verified_live(self):
        self.confirm_owner(self.tid)
        client = Mock()
        restore = strm_manager.restore_pending
        before = self.path.read_text().strip()

        def accessed(*args, **kwargs):
            result = restore(*args, **kwargs)
            self.assertTrue(strm_manager.is_pending(self.path.read_text().strip()))
            db.record_access(self.tid)
            return result

        with patch.object(cleanup, "OpenListClient", return_value=client), \
                patch.object(cleanup, "get_protected_titles", return_value=set()), \
                patch.object(strm_manager, "restore_pending", side_effect=accessed):
            result = cleanup.run_cleanup(verbose=False)
        self.assertEqual(result.reasons, {"recent": 1})
        self.assertEqual(result.released_bytes, 0)
        self.assertEqual(self.path.read_text().strip(), before)
        self.assertEqual(db.get_transfer_by_id(self.tid)["status"], "done")
        client.remove.assert_not_called()

    def test_late_intent_for_sibling_blocks_entire_directory(self):
        tid, sibling = self.directory_fixture()
        client = Mock()
        restore = strm_manager.restore_pending

        def late(*args, **kwargs):
            changed = restore(*args, **kwargs)
            history.seed("电影", "Late", 0, 0, status="failed", save_started_at=1,
                               save_target=config.QUARK_VOD_ROOT + "/样例/incoming.mkv")
            return changed

        with patch.object(cleanup, "OpenListClient", return_value=client), \
                patch.object(cleanup, "get_protected_titles", return_value=set()), \
                patch.object(strm_manager, "restore_pending", side_effect=late):
            result = cleanup.run_cleanup(verbose=False)
        self.assertEqual(result.reasons, {"overlap": 1})
        self.assertEqual(result.released_bytes, 0)
        self.assertTrue(strm_manager.is_live(sibling.read_text().strip()))
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
        client.remove.assert_not_called()

    def test_late_favorite_blocks_quota_and_new_deadline_blocks_expiry(self):
        size = 300 * 1024**3
        item, client = self.quota_case(size)
        with patch.object(cleanup, "get_vod_disk_usage", return_value=(size, [item])), \
                patch.object(cleanup, "resolve_quotas", return_value=(1, 1, 0, 0)), \
                patch.object(cleanup, "get_protected_titles", side_effect=[set(), {"样例"}]):
            result = cleanup.enforce_vod_quota(ol=client, verbose=False)
        self.assertEqual(result, (0, 0, size))
        client.remove.assert_not_called()
        restore = strm_manager.restore_pending

        def extend(*args, **kwargs):
            result = restore(*args, **kwargs)
            history.expiry(self.tid, db.get_transfer_by_id(self.tid)["remote_path"], db.now() + 86400)
            return result

        with patch.object(cleanup, "OpenListClient", return_value=client), \
                patch.object(cleanup, "get_protected_titles", return_value=set()), \
                patch.object(strm_manager, "restore_pending", side_effect=extend):
            expiry = cleanup.run_cleanup(verbose=False)
        self.assertEqual(expiry.reasons, {"extended": 1})
        self.assertEqual(expiry.released_bytes, 0)
        self.assertEqual(db.get_transfer_by_id(self.tid)["status"], "done")
        client.remove.assert_not_called()

    def test_mismatch_without_owner_or_with_corrupted_object_never_removes(self):
        from quark_vod.engine.drives import drive_owners
        remote = config.QUARK_VOD_ROOT + "/短剧包/video.mkv"
        history.seed("电影", "样例 (2026)", 0, 0, remote_path=remote)
        with db._conn() as con:
            con.execute("UPDATE cleanup_queue SET remote_path=?", (remote,))
        self.path.write_text(config.OPENLIST_PUBLIC + "/d" + config.play_path(remote))
        client = Mock(remove=Mock(return_value=True))
        listing = [{"name": "video.mkv", "size": 1024, "is_dir": False, "fid": "video.mkv"}]
        with patch.object(DriveSession, "list_remote", return_value=listing), \
                patch.object(cleanup, "OpenListClient", return_value=client), \
                patch.object(cleanup, "get_protected_titles", return_value=set()):
            self.assertEqual(cleanup.clean_mismatched_short_dramas(verbose=False), 0)
            self.confirm_owner(self.tid)
            directory, name = drive_owners._location(self.tid)
            owner = Path(directory) / name
            owner.write_text("[]")
            result = cleanup.clean_mismatched_short_dramas(verbose=False)
        self.assertEqual((int(result), result.released_bytes), (0, 0))
        self.assertTrue(strm_manager.is_live(self.path.read_text()))
        self.assertEqual(db.get_transfer_by_id(self.tid)["status"], "done")
        client.remove.assert_not_called()

    def test_recreated_parent_during_restore_neither_deletes_nor_revives_old_url(self):
        from quark_vod.engine.drives import drive_owners
        service = TransferService(QuarkDrive())
        self.enterContext(patch.object(config, "get_quark_cookie", return_value="__uid=fixture"))
        row = dict(db.get_transfer_by_id(self.tid))
        parent = row["remote_path"].rsplit("/", 1)[0]
        drive_owners.bind(self.tid, service)
        drive_owners.bind_destination(row, service, parent, "old")
        self.confirm_owner(self.tid)
        folder = self.enterContext(patch.object(QuarkDrive, "folder_id", return_value="old"))
        client = Mock()
        restore = strm_manager.restore_pending

        def replace(*args, **kwargs):
            changed = restore(*args, **kwargs)
            folder.return_value = "new"
            return changed

        with patch.object(cleanup, "OpenListClient", return_value=client), \
                patch.object(cleanup, "get_protected_titles", return_value=set()), \
                patch.object(strm_manager, "restore_pending", side_effect=replace):
            result = cleanup.run_cleanup(verbose=False)
        self.assertTrue(strm_manager.is_pending(self.path.read_text()))
        self.assertEqual(result.released_bytes, 0)
        self.assertEqual(dict(db.get_transfer_by_id(self.tid)), row)
        client.remove.assert_not_called()
        with patch.object(self.runtime.backend, "get_openlist", return_value=client), \
                self.assertRaises(playback_outcome.PlaybackUnavailable):
            self.runtime.backend.remote_still_exists(row)
        with patch.object(main.selfheal, "_remote_exists_batch", return_value={row["remote_path"]: False}):
            self.assertEqual(main.selfheal.scan_and_heal(verbose=False)[3], 1)
        self.assertEqual(dict(db.get_transfer_by_id(self.tid)), row)

    def test_selfheal_never_replaces_a_newer_unrecognized_entry(self):
        remote = db.get_transfer_by_id(self.tid)["remote_path"]
        self.path.write_text("newer local entry")
        with patch.object(main.selfheal, "_remote_exists_batch", return_value={remote: False}), \
                patch.object(main.selfheal, "_iter_live_strms", return_value=[(str(self.path), remote)]):
            self.assertEqual(main.selfheal.scan_and_heal(verbose=False), (1, 1, 0, 1))
        self.assertEqual(self.path.read_text(), "newer local entry")
        self.assertEqual(db.get_transfer_by_id(self.tid)["status"], "done")

    def test_openlist_delete_does_not_replay_after_expired_login(self):
        with patch.object(OpenListClient, "_login"):
            client = OpenListClient()
        with patch("quark_vod.integrations.openlist.openlist_client._api_urlopen", return_value=io.BytesIO(b'{"code":401}')) as send, \
                patch.object(client, "_refresh_login") as refresh, self.assertRaises(OpenListError):
            client.remove("/fixture/file.mkv")
        send.assert_called_once()
        refresh.assert_not_called()

    def test_expiry_directory_protected_sibling_blocks_delete(self):
        self.directory_fixture()
        with patch.object(cleanup, 'OpenListClient', return_value=Mock()) as factory, patch.object(cleanup, 'get_protected_titles', return_value={'另一个作品'}):
            self.assertEqual(cleanup.run_cleanup(verbose=False), (0, 0, 1))
            factory.return_value.remove.assert_not_called()

    def test_expiry_directory_newer_retention_blocks_delete(self):
        tid, _ = self.directory_fixture()
        history.expiry(tid, '/夸克网盘/点播/样例', db.now() + 86400)
        with patch.object(cleanup, 'OpenListClient', return_value=Mock()) as factory, patch.object(cleanup, 'get_protected_titles', return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False), (0, 0, 1))
            factory.return_value.remove.assert_not_called()

    def test_pending_unready_returns_503_without_play_or_activation(self):
        with patch.object(self.runtime.backend, 'remote_still_exists', return_value=True), patch.object(self.runtime.backend, 'wait_direct_url_ready', return_value=False), patch.object(strm_activation, 'activate') as activate:
            result = main.media_api.pending(request(), '电影', '样例 (2026)', 0, 0, playback=self.runtime)
        self.assertEqual(result.status_code, 503)
        activate.assert_not_called()
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM plays').fetchone()[0], 0)

    def test_pending_missing_remote_restore_failure_preserves_done(self):
        with patch.object(self.runtime.backend, 'remote_still_exists', return_value=False), patch.object(strm_manager, 'restore_pending', side_effect=OSError('fixture read-only')), patch.object(self.runtime.backend, 'get_transfer') as transfer:
            result = main.media_api.pending(request(), '电影', '样例 (2026)', 0, 0, playback=self.runtime)
        self.assertEqual(result.status_code, 503)
        transfer.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')
        self.assertFalse(strm_manager.is_pending(self.path.read_text().strip()))

    def transfer_fixture(self):
        tr = TransferService(QuarkDrive(Mock()))
        tr.drive.ensure_ready = Mock()
        tr.drive.ensure_root = Mock(return_value='fixture-root')
        tr.drive.check_capacity = Mock(return_value=(True, 10**12))
        tr.drive.folder_id = Mock(return_value='target-dir')
        item = {'fid':'selected', 'share_fid_token':'synthetic', 'file_name':'Fixture.mkv',
                'size':1024**3, 'dir':False, 'parent_fid':'nested', 'relative_path':'Fixture.mkv'}
        tr.drive.resolve_share = Mock(return_value=('synthetic', 'fixture', [item]))
        tr.drive.list_share_children = Mock(return_value=[item])
        tr.drive.ol.mkdir.return_value = True
        tr.share_files = Mock(return_value=[item])
        tr.drive._request = Mock(return_value={'code':0,'data':{'task_id':'task'}})
        tr.drive.wait_task = Mock()
        saved = [{'name': 'Fixture.mkv', 'size': 1024**3, 'is_dir': False, 'fid': 'saved'}]
        tr.drive.list_folder = Mock(side_effect=[[], [], saved, saved])
        tr.prefetch_episodes = Mock(return_value={})
        return tr,item

    def test_cached_quark_selection_rechecks_exact_parent_before_saving(self):
        for change in ({"fid": "another"}, {"size": 1}, {"file_name": "Other.mkv"}, {"dir": True}):
            with self.subTest(change=change):
                tr, cached = self.transfer_fixture()
                tr.drive.list_share_children.return_value = [dict(cached, **change)]
                with self.assertRaises(TransferFailed):
                    tr._do_transfer('电影', 'Fixture (2026)', 0, 0, 'https://pan.quark.cn/s/fixture')
                tr.drive.list_share_children.assert_called_once_with('synthetic', 'fixture', 'nested')
                tr.drive.ol.mkdir.assert_not_called()
                tr.drive._request.assert_not_called()
                row = db.get_transfer('电影', 'Fixture (2026)', 0, 0)
                self.assertIsNone(row['save_started_at'])
                self.assertIsNone(row['save_target'])

    def test_destination_directory_named_like_video_never_triggers_save(self):
        tr, item = self.transfer_fixture()
        tr.drive.list_folder = Mock(return_value=[
            {"fid": "directory", "name": item["file_name"], "is_dir": True, "size": item["size"]}
        ])
        with self.assertRaisesRegex(TransferFailed, "同名对象"):
            tr._do_transfer('电影', 'Fixture (2026)', 0, 0, 'https://pan.quark.cn/s/fixture')
        tr.drive._request.assert_not_called()
        tr.drive.wait_task.assert_not_called()
        row = db.get_transfer('电影', 'Fixture (2026)', 0, 0)
        self.assertIsNone(row["save_started_at"])
        self.assertIsNone(row["remote_path"])

    def test_transfer_saves_only_selected_file_and_exact_queue(self):
        tr, item = self.transfer_fixture()
        refreshed = dict(item)
        refreshed['share_fid_token'] = 'refreshed-fixture'
        tr.drive.list_share_children.return_value = [refreshed]
        tid, remote = tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        self.assertTrue(remote.startswith(config.QUARK_VOD_ROOT+'/vod_'))
        self.assertTrue(remote.endswith('/Fixture.mkv'))
        payload=tr.drive._request.call_args.kwargs['payload']
        self.assertEqual(payload['fid_list'],['selected'])
        self.assertEqual(payload['fid_token_list'], ['refreshed-fixture'])
        self.assertEqual(payload['pdir_fid'],'nested')
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'done')
        self.assertIsNone(db.get_transfer_by_id(tid)['save_task_id'])
        self.assertEqual(db._conn().execute('SELECT remote_path FROM cleanup_queue WHERE transfer_id=?',(tid,)).fetchone()[0],remote)

    def test_transfer_timeout_reuses_original_task_without_second_save(self):
        tr, item = self.transfer_fixture()
        tr.drive.wait_task.side_effect = TransferFailed('task temporarily unavailable')
        with self.assertRaises(TransferFailed):tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        failed=db.get_transfer('电影','Fixture (2026)',0,0)
        self.assertEqual(failed['status'],'failed')
        self.assertEqual(failed['save_task_id'],'task')
        tr.drive.wait_task.side_effect=None
        saved = [{'name': 'Fixture.mkv', 'size': 1024**3, 'is_dir': False, 'fid': 'saved'}]
        tr.drive.list_folder.side_effect = [[], saved, saved]
        tid,remote=tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        self.assertEqual(tr.drive._request.call_count,1)
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'done')

    def test_save_connection_loss_does_not_blindly_resubmit(self):
        from quark_vod.domain.transfer_errors import TransferNotReady
        tr,item=self.transfer_fixture()
        tr.drive._request.side_effect=TransferFailed('socket lost after submission')
        with self.assertRaises(TransferFailed):tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        tr.drive.list_folder.side_effect=[[]]
        with self.assertRaises(TransferNotReady):tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        self.assertEqual(tr.drive._request.call_count,1)

    def test_existing_selected_file_is_not_saved_again(self):
        tr,item=self.transfer_fixture()
        tr.drive.list_folder.side_effect = [[{'name':'Fixture.mkv','size':1024**3,'is_dir':False,'fid':'saved'}]] * 2
        tid,remote=tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        tr.drive._request.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'done')

    def test_recovery_works_after_source_share_disappears(self):
        tr,item=self.transfer_fixture()
        tr.drive.wait_task.side_effect=TransferFailed('temporary')
        with self.assertRaises(TransferFailed):tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        tr.drive.resolve_share.side_effect=TransferFailed('share removed')
        tr.drive.list_folder.side_effect = [[{'name':'Fixture.mkv','size':1024**3,'is_dir':False,'fid':'saved'}]] * 2
        tid,remote=tr._do_transfer('电影','Fixture (2026)',0,0,'https://pan.quark.cn/s/fixture')
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'done')
        self.assertEqual(tr.drive.resolve_share.call_count,1)

    def test_parent_season_prevents_wrong_episode(self):
        tr=TransferService(QuarkDrive(Mock()))
        files=[{'file_name':'01.mkv','relative_path':'Season 02/01.mkv','size':1024**3}]
        self.assertIsNone(tr.select_share_video(files,'fixture',1,1))

    def test_multi_movie_package_does_not_pick_largest_unrelated_feature(self):
        tr=TransferService(QuarkDrive(Mock()))
        files=[{'file_name':name,'relative_path':name,'size':1024**3} for name in ('无关片甲.mkv','无关片乙.mkv')]
        with self.assertRaises(TransferFailed):tr.select_share_video(files,'目标影片 (2026)',0,0)

    def test_recent_resolution_protects_cloud_cleanup(self):
        db.record_access(self.tid)
        with patch.object(cleanup,'OpenListClient',return_value=Mock()) as factory,patch.object(cleanup,'get_protected_titles',return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False),(0,0,1))
            factory.return_value.remove.assert_not_called()

    def test_quota_lru_uses_latest_playback_access(self):
        recent = history.seed('电影', '近期访问', 0, 0, status='done',
                                    remote_path='/夸克网盘/点播/recent/video.mkv')
        history.seed('电影', '从未访问', 0, 0, status='done',
                           remote_path='/夸克网盘/点播/never/video.mkv')
        db.record_access(recent)
        first,ol=self.quota_case(300*1024**3,'/夸克网盘/点播/recent')
        second,_=self.quota_case(300*1024**3,'/夸克网盘/点播/never')
        items=[first,second]
        import contextlib
        import io
        output=io.StringIO()
        with patch.object(cleanup,'get_vod_disk_usage',return_value=(600*1024**3,items)), \
             patch.object(cleanup,'resolve_quotas',return_value=(1,1,0,0)), \
             patch.object(cleanup,'get_protected_titles',return_value=set()), \
             patch.object(cleanup.db,'recently_accessed',return_value=False), \
             contextlib.redirect_stdout(output):
            cleanup.enforce_vod_quota(ol=ol,dry_run=True,verbose=False)
        text=output.getvalue()
        self.assertLess(text.index('/夸克网盘/点播/never'), text.index('/夸克网盘/点播/recent'))

    def test_share_pagination_and_parent_fid(self):
        tr=TransferService(QuarkDrive(Mock()))
        pages=[{'code':0,'data':{'_total':101,'list':[{'file_name':f'S01E{i:02}.mkv','fid':str(i),'dir':False,'size':1024**3} for i in range(1,101)]}},
               {'code':0,'data':{'_total':101,'list':[{'file_name':'S01E101.mkv','fid':'101','dir':False,'size':1024**3}]}}]
        tr.drive._request=Mock(side_effect=pages)
        files=tr.share_files('token','share',[{'file_name':'season','fid':'nested','dir':True}])
        self.assertEqual(len(files),101)
        self.assertTrue(all(f['parent_fid']=='nested' for f in files))

    def test_leaf_deleted_is_detected_without_deleting_healthy_sibling(self):
        tr=TransferService(QuarkDrive())
        tr.drive.folder_id=Mock(return_value='show')
        tr.drive.list_folder=Mock(return_value=[{'name':'E02.mkv','is_dir':False}])
        root=config.QUARK_VOD_ROOT+'/show/'
        self.assertEqual(main.selfheal._remote_exists_batch(tr,[root+'E01.mkv',root+'E02.mkv']),{root+'E01.mkv':False,root+'E02.mkv':True})
        tr.drive.list_folder.assert_called_once_with("show")

    def test_leaf_check_network_failure_preserves_state(self):
        tr=TransferService(QuarkDrive())
        tr.drive.folder_id=Mock(side_effect=TransferFailed('authentication temporarily failed'))
        root=config.QUARK_VOD_ROOT+'/show/E01.mkv'
        self.assertEqual(main.selfheal._remote_exists_batch(tr,[root]),{root:True})

    def test_activation_does_not_revive_unrelated_or_empty_remote(self):
        other = history.seed('其他电影', '样例 (2026)', 0, 0, status='cleaned', remote_path=None)
        conflicting = history.seed('另一区', '样例 (2026)', 0, 0, status='cleaned', remote_path='/夸克网盘/点播/different/video.mkv')
        staged = history.insert('电影', '样例 (2026)', 0, 0)
        history.seed('电影', '样例 (2026)', 0, 0, row_id=staged, status='found',
                           remote_path='/夸克网盘/点播/样例/video.mkv')
        with patch.object(strm_manager, 'trigger_jellyfin_refresh_item'):
            strm_activation.activate('电影', '样例 (2026)', 0, 0,
                                  config.OPENLIST_PUBLIC + '/d/夸克/点播/样例/video.mkv')
        self.assertEqual(db.get_transfer_by_id(staged)['status'], 'found')
        for tid in (other, conflicting):
            self.assertEqual(db.get_transfer_by_id(tid)['status'], 'cleaned')

    def test_quota_failed_delete_does_not_report_freed_bytes(self):
        size=300*1024**3
        item,ol=self.quota_case(size)
        ol.remove.side_effect=OpenListError('synthetic delete failure')
        with patch.object(cleanup,'get_vod_disk_usage',return_value=(size,[item])), patch.object(cleanup,'resolve_quotas',return_value=(1,1,0,0)), patch.object(cleanup,'get_protected_titles',return_value=set()):
            self.assertEqual(cleanup.enforce_vod_quota(ol=ol,verbose=False),(0,0,size))
        ol.remove.assert_called_once()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'done')

    def test_quota_remove_false_preserves_state_and_can_retry(self):
        size = 300*1024**3
        remote = db.get_transfer_by_id(self.tid)['remote_path']
        item,ol=self.quota_case(size)
        ol.remove.side_effect = [False, True]
        with patch.object(cleanup, 'get_vod_disk_usage', return_value=(size,[item])), \
                patch.object(cleanup, 'resolve_quotas', return_value=(1,1,0,0)), \
                patch.object(cleanup, 'get_protected_titles', return_value=set()):
            self.assertEqual(cleanup.enforce_vod_quota(ol=ol, verbose=False), (0,0,size))
            row = db.get_transfer_by_id(self.tid)
            self.assertEqual((row['status'], row['remote_path']), ('done', remote))
            self.assertEqual(len(db.transfers().due()), 1)
            self.assertEqual(cleanup.enforce_vod_quota(ol=ol, verbose=False), (1,size,0))
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'cleaned')

    def test_expiry_remove_false_keeps_queue_and_can_retry(self):
        self.confirm_owner(self.tid)
        remote = db.get_transfer_by_id(self.tid)['remote_path']
        ol = Mock()
        ol.remove.side_effect = [False, True]
        with patch.object(cleanup, 'OpenListClient', return_value=ol), \
                patch.object(cleanup, 'get_protected_titles', return_value=set()):
            self.assertEqual(cleanup.run_cleanup(verbose=False), (0,1,0))
            row = db.get_transfer_by_id(self.tid)
            self.assertEqual((row['status'], row['remote_path']), ('done', remote))
            due = db.transfers().due()
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]['remote_path'], remote)
            self.assertEqual(cleanup.run_cleanup(verbose=False), (1,0,0))
        self.assertEqual(len(db.transfers().due()), 0)
        row = db.get_transfer_by_id(self.tid)
        self.assertEqual((row['status'], row['remote_path']), ('cleaned', None))

    def test_mismatch_remove_false_keeps_evidence_and_can_retry(self):
        remote = '/夸克网盘/点播/短剧包/video.mkv'
        history.seed('电影', '样例 (2026)', 0, 0, status='done', remote_path=remote,file_size=1024)
        db._conn().execute('UPDATE cleanup_queue SET remote_path=? WHERE transfer_id=?',
                           (remote, self.tid))
        db._conn().commit()
        self.path.write_text('http://fixture.invalid/d/夸克/点播/短剧包/video.mkv\n')
        self.confirm_owner(self.tid)
        ol = Mock()
        ol.remove.side_effect = [False, True]
        with patch.object(DriveSession,'list_remote',return_value=[{'name':'video.mkv','size':1024,'is_dir':False,'fid':'video.mkv'}]), \
                patch.object(cleanup, 'OpenListClient', return_value=ol), \
                patch.object(cleanup, 'get_protected_titles', return_value=set()):
            failure = cleanup.clean_mismatched_short_dramas(verbose=False)
            self.assertEqual(failure, 0)
            self.assertEqual((failure.failed, failure.released_bytes), (1, 0))
            row = db.get_transfer_by_id(self.tid)
            self.assertEqual((row['status'], row['remote_path']), ('done', remote))
            due = db.transfers().due()
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]['remote_path'], remote)
            success = cleanup.clean_mismatched_short_dramas(verbose=False)
            self.assertEqual(success, 1)
            self.assertEqual(success.released_bytes, 1024)
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'cleaned')

    def test_quota_path_boundary_does_not_clean_similar_title(self):
        size=300*1024**3
        other=history.seed('电影','另一个作品',0,0,status='done',remote_path='/夸克网盘/点播/样例续集/video.mkv')
        item,ol=self.quota_case(size)
        with patch.object(cleanup,'get_vod_disk_usage',return_value=(size,[item])), patch.object(cleanup,'resolve_quotas',return_value=(1,1,0,0)), patch.object(cleanup,'get_protected_titles',return_value=set()):
            self.assertEqual(cleanup.enforce_vod_quota(ol=ol,verbose=False)[0],1)
        self.assertEqual(db.get_transfer_by_id(other)['status'],'done')
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'cleaned')

    def test_quota_restore_failure_preserves_remote_and_database(self):
        size = 300*1024**3
        item,ol=self.quota_case(size)
        with patch.object(cleanup, 'get_vod_disk_usage', return_value=(size,[item])), patch.object(cleanup, 'resolve_quotas', return_value=(1,1,0,0)), patch.object(cleanup, 'get_protected_titles', return_value=set()), patch.object(strm_manager, 'restore_pending', side_effect=OSError('synthetic read-only')):
            self.assertEqual(cleanup.enforce_vod_quota(ol=ol, verbose=False), (0,0,size))
        ol.remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')

    def test_protection_database_failure_aborts_cleanup(self):
        with (patch.object(cleanup.os.path, 'isfile', return_value=True),
              patch.object(cleanup.sqlite3, 'connect', side_effect=sqlite3.OperationalError('fixture unavailable')) as connect):
            with self.assertRaisesRegex(RuntimeError, '无法读取 Jellyfin 保护状态'):
                cleanup.get_protected_titles()
        connect.assert_called_once()

    def test_missing_protection_database_aborts_cleanup_and_dry_run(self):
        missing = Path(TMP.name)/'missing-protection'/ 'jellyfin.db'
        original = self.path.read_text()
        for dry in (False, True):
            with self.subTest(dry_run=dry), patch.object(cleanup, 'JF_DB', str(missing)), \
                 patch.object(cleanup, 'OpenListClient') as factory:
                with self.assertRaises(RuntimeError):
                    cleanup.run_cleanup(dry_run=dry, verbose=False)
                factory.return_value.remove.assert_not_called()
                self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')
                self.assertEqual(self.path.read_text(), original)
                self.assertFalse(missing.exists())

    def test_protection_query_maps_episode_progress_to_series(self):
        protected_db=Path(TMP.name)/'protected-jellyfin.db'
        with sqlite3.connect(protected_db) as con:
            con.executescript('''
                CREATE TABLE BaseItems (Id TEXT, Name TEXT, SeriesName TEXT, Type TEXT);
                CREATE TABLE UserData (ItemId TEXT, IsFavorite INTEGER, Played INTEGER,
                    PlayCount INTEGER, PlaybackPositionTicks INTEGER);
            ''')
            con.execute('INSERT INTO BaseItems VALUES (?,?,?,?)', ('episode','第一集','样例剧','MediaBrowser.Controller.Entities.TV.Episode'))
            con.execute('INSERT INTO UserData VALUES (?,?,?,?,?)', ('episode',1,0,0,0))
            con.execute('INSERT INTO BaseItems VALUES (?,?,?,?)', ('movie','已看电影','','MediaBrowser.Controller.Entities.Movies.Movie'))
            con.execute('INSERT INTO UserData VALUES (?,?,?,?,?)', ('movie',0,1,2,0))
            con.execute('INSERT INTO BaseItems VALUES (?,?,?,?)', ('in-progress','在看电影','','MediaBrowser.Controller.Entities.Movies.Movie'))
            con.execute('INSERT INTO UserData VALUES (?,?,?,?,?)', ('in-progress',0,0,1,1200))
        with patch.object(cleanup,'JF_DB',str(protected_db)), \
             patch.object(cleanup.db,'get_all_pinned_titles',return_value=set()):
            protected=cleanup.get_protected_titles()
        self.assertNotIn('第一集',protected)
        self.assertIn('样例剧',protected)
        self.assertNotIn('已看电影',protected)
        self.assertIn('在看电影',protected)

    def test_automatic_pins_do_not_become_permanent_retention_protection(self):
        db.pin_item('电影', '预热项', reason='preheated')
        db.pin_item('电影', '门户入库', reason='manual_add')
        db.pin_item('电影', '播放历史', reason='played')
        db.pin_item('电影', '显式收藏', reason='favorited')
        db.pin_item('电影', '显式置顶', reason='manual')
        self.assertEqual(db.get_all_pinned_titles(), {'显式收藏', '显式置顶'})

    def test_protection_query_fails_closed_for_episode_without_series(self):
        protected_db=Path(TMP.name)/'protected-episode-without-series.db'
        with sqlite3.connect(protected_db) as con:
            con.executescript('''
                CREATE TABLE BaseItems (Id TEXT, Name TEXT, SeriesName TEXT, Type TEXT);
                CREATE TABLE UserData (ItemId TEXT, IsFavorite INTEGER, Played INTEGER,
                    PlayCount INTEGER, PlaybackPositionTicks INTEGER);
            ''')
            con.execute('INSERT INTO BaseItems VALUES (?,?,?,?)', ('episode','第一集','','MediaBrowser.Controller.Entities.TV.Episode'))
            con.execute('INSERT INTO UserData VALUES (?,?,?,?,?)', ('episode',1,0,0,0))
        with patch.object(cleanup,'JF_DB',str(protected_db)), \
             patch.object(cleanup.db,'get_all_pinned_titles',return_value=set()):
            with self.assertRaisesRegex(RuntimeError,'无法读取 Jellyfin'):
                cleanup.get_protected_titles()

    def test_mismatch_cleanup_preserves_directory_used_by_valid_series(self):
        remote = '/夸克网盘/点播/短剧包'
        history.seed('电影', '样例 (2026)', 0, 0, status='done', remote_path=remote+'/S01E01.mkv')
        history.seed('剧集', '合法剧集', 1, 2, status='done', remote_path=remote+'/S01E02.mkv')
        with patch.object(cleanup, 'get_protected_titles', return_value=set()), patch.object(cleanup, 'OpenListClient', return_value=Mock()) as factory:
            self.assertEqual(cleanup.clean_mismatched_short_dramas(verbose=False), 0)
            factory.return_value.remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')

    def test_mismatch_cleanup_respects_protection(self):
        history.seed('电影', '样例 (2026)', 0, 0, status='done', remote_path='/夸克网盘/点播/短剧包/video.mkv')
        with patch.object(cleanup, 'get_protected_titles', return_value={'样例 (2026)'}), patch.object(cleanup, 'OpenListClient', return_value=Mock()) as factory:
            self.assertEqual(cleanup.clean_mismatched_short_dramas(verbose=False), 0)
            factory.return_value.remove.assert_not_called()

    def test_selfheal_restore_noop_cannot_invalidate_live_strm(self):
        heal = main.selfheal
        remote = '/夸克网盘/点播/样例/video.mkv'
        with (
            patch.object(heal, '_remote_exists_batch', return_value={remote: False}),
            patch.object(heal, '_iter_live_strms', return_value=[(str(self.path), remote)]),
            patch.object(strm_manager, 'restore_pending', return_value=False),
        ):
            self.assertEqual(heal.heal_remote(remote), 0)
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'], 'done')

    def test_selfheal_missing_root_never_creates_it(self):
        tr = TransferService(QuarkDrive())
        tr.drive.folder_id = Mock(return_value=None)
        tr.drive.ensure_root = Mock()
        remote = '/夸克网盘/点播/样例/video.mkv'
        self.assertEqual(main.selfheal._remote_exists_batch(tr,[remote]), {remote:False})
        tr.drive.ensure_root.assert_not_called()

    def test_selfheal_reconciles_missing_done_without_live_map(self):
        heal=main.selfheal
        remote=db.get_transfer_by_id(self.tid)['remote_path']
        with patch.object(heal,'_iter_live_strms',return_value=[]),patch.object(heal,'_remote_exists_batch',return_value={remote:False}):
            result=heal.scan_and_heal(verbose=False)
        self.assertEqual(result,(1,1,0,0))
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'cleaned')
        self.assertIsNone(db.get_transfer_by_id(self.tid)['remote_path'])

    def test_selfheal_corrects_done_without_path_without_changing_library(self):
        history.seed('电影','样例 (2026)',0,0,status='done',remote_path=None)
        original=self.path.read_text()
        with patch.object(main.selfheal,'_iter_live_strms',return_value=[]):
            main.selfheal.scan_and_heal(verbose=False)
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'failed')
        self.assertEqual(self.path.read_text(),original)

    def test_selfheal_preserves_file_reappearing_before_mutation(self):
        heal=main.selfheal
        remote=db.get_transfer_by_id(self.tid)['remote_path']
        with patch.object(heal,'_iter_live_strms',return_value=[]),patch.object(heal,'_remote_exists_batch',side_effect=[{remote:False},{remote:True}]):
            heal.scan_and_heal(verbose=False)
        self.assertEqual(db.get_transfer_by_id(self.tid)['status'],'done')

    def test_share_task_timeout_is_not_reported_as_success(self):
        tr = TransferService(QuarkDrive(Mock()))
        tr.drive._request = Mock()
        with patch.object(config, 'TRANSFER_TIMEOUT', 0):
            from quark_vod.domain.transfer_errors import TransferNotReady
            with self.assertRaises(TransferNotReady):
                tr.drive.wait_task("synthetic-task")
        tr.drive._request.assert_not_called()


class CleanupScheduleTests(unittest.TestCase):
    def test_missing_jellyfin_database_blocks_actual_and_dry_run_work(self):
        missing = str(Path(TMP.name)/'missing-session-guard.db')
        for dry in (False, True):
            with self.subTest(dry_run=dry), patch.object(config, 'JELLYFIN2_DB', missing), \
                 patch.object(cleanup, 'OpenListClient') as factory, \
                 patch.object(cleanup, 'resolve_quotas', return_value=(100, 70, 100, 1)), \
                 patch.object(cleanup, 'get_vod_disk_usage', return_value=(1, [])):
                with self.assertRaises(coordination.Busy):
                    cleanup.enforce_vod_quota(dry_run=dry, verbose=False)
                factory.assert_not_called()

    def test_default_lock_wait_allows_daily_scan_to_finish_after_six(self):
        import fcntl
        elapsed=[0]
        with tempfile.TemporaryDirectory(dir=TMP.name) as directory:
            path=Path(directory)/'maintenance.lock'
            with path.open('a+') as owner, path.open('a+') as waiter:
                fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)

                def sleep(seconds):
                    elapsed[0]+=seconds
                    # Daily scan completed around 06:26; cleanup starts at 06:00.
                    if elapsed[0]>=26*60:
                        fcntl.flock(owner,fcntl.LOCK_UN)

                with patch.object(cleanup.time,'monotonic',side_effect=lambda:elapsed[0]), \
                     patch.object(cleanup.time,'sleep',side_effect=sleep):
                    self.assertTrue(cleanup._wait_maintenance_lock(waiter))
                self.assertEqual(elapsed[0],26*60)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_lock_wait_timeout_is_bounded_and_does_not_acquire_busy_lock(self):
        import fcntl
        elapsed=[0]
        with tempfile.TemporaryDirectory(dir=TMP.name) as directory:
            path=Path(directory)/'maintenance.lock'
            with path.open('a+') as owner, path.open('a+') as waiter:
                fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with patch.object(cleanup.time,'monotonic',side_effect=lambda:elapsed[0]), \
                     patch.object(cleanup.time,'sleep',side_effect=lambda seconds:elapsed.__setitem__(0,elapsed[0]+seconds)):
                    self.assertFalse(cleanup._wait_maintenance_lock(waiter,timeout=10))
                self.assertEqual(elapsed[0],10)

    def test_cleanup_main_timeout_returns_deferred_without_running_work(self):
        names=('OpenListClient','clean_mismatched_short_dramas','enforce_vod_quota','run_cleanup')
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys,'argv',['cleanup']))
            wait=stack.enter_context(patch.object(cleanup,'_wait_maintenance_lock',return_value=False))
            work=[stack.enter_context(patch.object(cleanup,name)) for name in names]
            self.assertEqual(cleanup.main(),75)
        wait.assert_called_once()
        self.assertTrue(wait.call_args.args[0].closed)
        for function in work:function.assert_not_called()

    def test_cleanup_main_runs_after_lock_and_closes_its_descriptor(self):
        names=('OpenListClient','clean_mismatched_short_dramas','enforce_vod_quota','run_cleanup')
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys,'argv',['cleanup']))
            wait=stack.enter_context(patch.object(cleanup,'_wait_maintenance_lock',return_value=True))
            work=[stack.enter_context(patch.object(cleanup,name)) for name in names]
            work[-1].return_value=(0,0,0)
            self.assertEqual(cleanup.main(),0)
        for function in work:function.assert_called_once()
        self.assertTrue(wait.call_args.args[0].closed)

    def test_cleanup_cron_quota_only_does_not_run_expiry_or_images(self):
        with patch.object(sys, 'argv', ['cleanup', '--enforce-quota']), \
             patch.object(cleanup, 'OpenListClient'), \
             patch.object(cleanup, 'clean_mismatched_short_dramas') as mismatch, \
             patch.object(cleanup, 'enforce_vod_quota') as quota, \
             patch.object(cleanup, 'run_cleanup') as expiry:
            self.assertEqual(cleanup.main(), 0)
        mismatch.assert_called_once()
        quota.assert_called_once()
        expiry.assert_not_called()


    def test_cleanup_explicit_expiry_can_extend_quota_only_schedule(self):
        with patch.object(sys, "argv", ["cleanup", "--enforce-quota", "--with-expiry"]), \
             patch.object(cleanup, "OpenListClient"), \
             patch.object(cleanup, "clean_mismatched_short_dramas") as mismatch, \
             patch.object(cleanup, "enforce_vod_quota") as quota, \
             patch.object(cleanup, "run_cleanup", return_value=(0, 0, 0)) as expiry:
            self.assertEqual(cleanup.main(), 0)
        mismatch.assert_called_once()
        quota.assert_called_once()
        expiry.assert_called_once_with(dry_run=False)


def tearDownModule():
    if hasattr(db._local, 'conn'):
        db._local.conn.close()
        del db._local.conn
    TMP.cleanup()


if __name__ == '__main__':
    unittest.main(verbosity=2)
