"""N01–N10 regressions: temporary state, synthetic accounts and no cloud I/O."""

from contextlib import ExitStack
import email.message
import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
from urllib.response import addinfourl

INSTALLED = os.environ.get('QV_TEST_INSTALLED') == '1'
if not INSTALLED:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quark_vod.application.playback import coordinator
from quark_vod.application.playback import backend as playback_backend
from quark_vod.application.playback import media as media_links
from quark_vod.infrastructure.http import api_http
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.cache import media_cache
from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.engine.drives.providers import quark_drive
from quark_vod.engine.transfer import replacement
from quark_vod.workers.maintenance import selfheal
from quark_vod.integrations.strm import strm_manager
from quark_vod.application.library import workbench_calendar as calendar
from quark_vod.domain.identity import Work
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.application.automation import vod_automation as va
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.api.admin import transfer_admin_api


class PostFixAuditTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='vod-post-fix-'))
        root = Path(self.temp)
        db.close()
        values = {
            'DATA_DIR': str(root / 'data'), 'STATE_DB': str(root / 'state.db'),
            'CINEMA2_DIR': str(root / 'cinema'), 'COOKIE_OVERRIDE_FILE': str(root / 'cookie'),
            'OPENLIST_DB_PATH': '', 'QUARK_COOKIE_STATE_FILE': '', 'QUARK_SCOUT_COOKIES': (),
            'VOD_JELLYFIN_ENABLED': True, 'VOD_MAINTENANCE_ENABLED': True,
        }
        for key, value in values.items():
            self.stack.enter_context(patch.object(config, key, value))
        self.stack.enter_context(patch.object(config, 'get_quark_cookie', return_value='main=synthetic'))
        self.stack.enter_context(patch.object(config, 'saved_runtime', return_value=None))
        self.stack.enter_context(patch.object(coordination, 'ensure_idle'))
        self.stack.enter_context(patch.object(cleanup, 'get_protected_titles', return_value=set()))
        self.stack.enter_context(patch.object(va, 'notify'))
        self.stack.enter_context(patch('quark_vod.infrastructure.logging.operational_events.emit'))
        self.stack.enter_context(patch.object(quark_accounts, 'pool', quark_accounts.AccountPool()))
        self.stack.enter_context(patch.object(_request_context, 'deadline', None, create=True))
        self.stack.enter_context(patch.object(_request_context, 'read_cookie', None, create=True))
        self.stack.enter_context(patch.object(_request_context, 'read_generation', None, create=True))
        db.init_db()
        self.stack.callback(db.close)

    def saved(self, title='Fixture (2026)', slot='fixture', size=100):
        from quark_vod.engine.drives import drive_owners
        remote = config.QUARK_VOD_ROOT + '/vod_' + slot + '/video.mkv'
        tid = history.saved('movie', title, 0, 0, remote, size, db.now() + 86400)
        service = TransferService(QuarkDrive())
        drive_owners.bind(tid, service)
        drive_owners.remember_file(tid, service, remote, {'fid': 'original-target', 'size': size})
        work = Work('movie', title, 0, 0)
        path = Path(strm_manager.strm_path_for(*work.args))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config.PENDING_BASE_URL + '/pending?cat=movie&t=Fixture&s=0&e=0\n')
        strm_manager.write_live(str(path), config.OPENLIST_PUBLIC + '/d' + config.play_path(remote), force=True)
        db.save_strm_map(*work.args, str(path))
        return tid, remote, path

    def backend(self, entries):
        transfer = TransferService(QuarkDrive(Mock()))
        transfer.list_remote = Mock(return_value=[{'fid': 'original-target', **entry} for entry in entries])
        transfer.delete_remote = Mock(return_value=True)
        self.stack.enter_context(patch.object(transfer_admin_api.TransferService, 'for_row', return_value=transfer))
        self.stack.enter_context(patch.object(self.runtime.backend, 'get_transfer', return_value=transfer))
        self.stack.enter_context(patch.object(self.runtime.backend, 'get_openlist', return_value=None))
        return transfer

    def test_native_invalid_inventory_preserves_live_state(self):
        tid, remote, path = self.saved()
        transfer = TransferService(QuarkDrive(Mock()))
        transfer.drive.folder_id = Mock(return_value='folder')
        before = path.read_bytes()
        invalid = (None, {}, {'list': [], '_total': -1}, {'list': [], '_total': True},
                   {'list': []}, {'list': [], '_total': 0, 'total': 1})
        for data in invalid:
            with self.subTest(data=data), patch.object(transfer.drive, '_request', return_value={'code': 0, 'data': data}):
                with self.assertRaises(TransferFailed):
                    transfer.remote_exists(remote)
                result = selfheal._restore_missing_batch(
                    transfer, {remote: [str(path)]}, rows_by_remote={remote: [db.get_transfer_by_id(tid)]},
                )
                self.assertEqual(result, (0, 0))
                self.assertEqual(db.get_transfer_by_id(tid)['status'], 'done')
                self.assertEqual(path.read_bytes(), before)

    @staticmethod
    def native_entry(fid='one', name='one.mkv', **fields):
        return {'fid': fid, 'file_name': name, 'dir': False, 'size': 100, **fields}

    def test_native_duplicate_changed_total_and_malformed_identity_fail(self):
        first = self.native_entry()
        bad = [dict(first, fid=''), dict(first, dir=None), dict(first, size=True),
               dict(first, file_name='../escape'), {key: value for key, value in first.items() if key != 'dir'}]
        transfer = TransferService(QuarkDrive())
        for entry in bad:
            with self.subTest(entry=entry), patch.object(transfer.drive, '_request', return_value={
                'code': 0, 'data': {'list': [entry], '_total': 1},
            }):
                with self.assertRaises(TransferFailed):
                    transfer.drive.list_folder('folder')
        for second in ({'list': [first], '_total': 2},
                       {'list': [self.native_entry('two', 'two.mkv')], '_total': 3}):
            with self.subTest(second=second), patch.object(transfer.drive, '_request', side_effect=[
                {'code': 0, 'data': {'list': [first], '_total': 2}}, {'code': 0, 'data': second},
            ]):
                with self.assertRaises(TransferFailed):
                    transfer.drive.list_folder('folder', size=1)

    def test_native_valid_empty_and_pagination_still_work(self):
        transfer = TransferService(QuarkDrive())
        with patch.object(transfer.drive, '_request', return_value={'code': 0, 'data': {'list': [], '_total': 0}}):
            self.assertEqual(transfer.drive.list_folder('folder'), [])
        with patch.object(transfer.drive, '_request', side_effect=[
            {'code': 0, 'data': {'list': [self.native_entry()], '_total': '2'}},
            {'code': 0, 'data': {'list': [self.native_entry('two', 'two.mkv')], '_total': 2}},
        ]):
            self.assertEqual(len(transfer.drive.list_folder('folder', size=1)), 2)

    def test_share_duplicate_pages_never_prove_complete(self):
        transfer = TransferService(QuarkDrive())
        with patch.object(transfer.drive, '_request', return_value={
            'code': 0, 'data': {'list': [self.native_entry()], '_total': 2},
        }):
            with self.assertRaises(TransferFailed):
                transfer.drive.list_share_children('synthetic-token', 'share', '0')

    def test_force_directory_or_changed_size_keeps_state_and_entry(self):
        tid, remote, path = self.saved()
        before = path.read_bytes()
        for entry in ({'name': 'video.mkv', 'is_dir': True, 'size': 100},
                      {'name': 'video.mkv', 'is_dir': False, 'size': 999}):
            with self.subTest(entry=entry):
                service = self.backend([entry])
                result = transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime)
                self.assertEqual(result.status_code, 409)
                service.delete_remote.assert_not_called()
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(db.get_transfer_by_id(tid)['status'], 'done')

    def test_force_exact_unprotected_file_can_be_deleted(self):
        tid, remote, path = self.saved()
        service = self.backend([{'name': 'video.mkv', 'is_dir': False, 'size': 100}])
        self.assertTrue(transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime)['ok'])
        service.delete_remote.assert_called_once_with(remote)
        self.assertEqual(db.get_transfer_by_id(tid)['status'], 'cleaned')
        self.assertTrue(strm_manager.is_pending(path.read_text()))

    def test_force_rechecks_identity_after_entry_restore(self):
        tid, remote, path = self.saved()
        service = self.backend([])
        service.list_remote.side_effect = [
            [{'name': 'video.mkv', 'is_dir': False, 'size': 100, 'fid': 'original-target'}],
            [{'name': 'video.mkv', 'is_dir': True, 'size': 100}],
        ]
        self.assertEqual(transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime).status_code, 503)
        service.delete_remote.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(tid)['status'], 'done')

    def test_force_preserves_changed_persistent_target_fid(self):
        tid, remote, path = self.saved()
        with db._conn() as con:
            con.execute('UPDATE transfers SET save_file_fid=? WHERE id=?', ('original-target',tid))
        service = self.backend([{'name':'video.mkv', 'is_dir':False, 'size':100, 'fid':'replacement'}])
        before = path.read_bytes()
        self.assertEqual(transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime).status_code,409)
        service.delete_remote.assert_not_called()
        self.assertEqual(path.read_bytes(),before)

    def test_replacement_changed_size_is_not_retired(self):
        old, remote, path = self.saved()
        new = history.insert('movie', 'Fixture (2026)', 0, 0)
        history.saved('movie', 'Fixture (2026)', 0, 0,
            config.QUARK_VOD_ROOT + '/vod_new/video.mkv', 200, db.now() + 86400, row_id=new)
        service = self.backend([{'name': 'video.mkv', 'is_dir': False, 'size': 999}])
        with patch.object(config, 'VOD_JELLYFIN_ENABLED', False), patch.object(
                replacement, '_service_for_row', return_value=service):
            state = {"old_id": old, "candidate_id": new, "strm": [], "phase": "activating"}
            self.assertFalse(replacement._retire_old(state, service))
            with db._conn() as con:
                con.execute("INSERT INTO replacement_commits VALUES (?, ?, ?)", (new, old, db.now()))
            state["phase"] = "committed"
            self.assertFalse(replacement._retire_old(state, service))
            service.list_remote.assert_called_once_with(remote.rsplit("/", 1)[0])
        service.delete_remote.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(old)['status'], 'done')

    def test_history_reset_preserves_successor_entry_and_audit(self):
        for status in ('done', 'cleaned'):
            with self.subTest(status=status):
                title = 'History ' + status + ' (2026)'
                old, remote, path = self.saved(title, 'old_' + status)
                if status == 'cleaned':
                    with db._conn() as con:
                        con.execute("UPDATE transfers SET status='cleaned',remote_path=NULL WHERE id=?", (old,))
                new = history.insert('movie', title, 0, 0)
                new_remote = config.QUARK_VOD_ROOT + '/vod_new_' + status + '/video.mkv'
                history.saved('movie', title, 0, 0, new_remote, 200, db.now() + 86400, row_id=new)
                strm_manager.write_live(str(path), config.OPENLIST_PUBLIC + '/d' + config.play_path(new_remote), force=True)
                db.save_source_audit('movie', title, 0, 0, True, True)
                before = path.read_bytes()
                self.assertTrue(transfer_admin_api.admin_reset_transfer(old, playback=self.runtime)['ok'])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(db.get_transfer_by_id(new)['status'], 'done')
                self.assertIsNotNone(db.get_source_audit('movie', title))

    def test_force_history_reset_only_deletes_old_object(self):
        old, remote, path = self.saved()
        new = history.insert('movie', 'Fixture (2026)', 0, 0)
        new_remote = config.QUARK_VOD_ROOT + '/vod_new/video.mkv'
        history.saved('movie', 'Fixture (2026)', 0, 0, new_remote, 200, db.now() + 86400, row_id=new)
        strm_manager.write_live(str(path), config.OPENLIST_PUBLIC + '/d' + config.play_path(new_remote), force=True)
        db.save_source_audit('movie', 'Fixture (2026)', 0, 0, True, True)
        before = path.read_bytes()
        service = self.backend([{'name': 'video.mkv', 'is_dir': False, 'size': 100}])
        self.assertTrue(transfer_admin_api.admin_reset_transfer(old, force=1, playback=self.runtime)['ok'])
        service.delete_remote.assert_called_once_with(remote)
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNotNone(db.get_source_audit('movie', 'Fixture (2026)'))

    def test_history_without_done_successor_keeps_pending_entry_and_audit(self):
        old, remote, path = self.saved()
        new = history.insert('movie','Fixture (2026)',0,0)
        strm_manager.restore_pending(str(path),'movie','Fixture (2026)',0,0)
        db.save_source_audit('movie','Fixture (2026)',0,0,True,True)
        before = path.read_bytes()
        self.assertTrue(transfer_admin_api.admin_reset_transfer(old, playback=self.runtime)['ok'])
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(db.get_transfer_by_id(new)['status'],'pending')
        self.assertIsNotNone(db.get_source_audit('movie','Fixture (2026)'))

    def test_pending_successor_does_not_leave_deleted_old_object_in_live_entry(self):
        old,remote,path=self.saved()
        candidate=history.insert('movie','Fixture (2026)',0,0)
        service=self.backend([{'name':'video.mkv','is_dir':False,'size':100}])
        self.assertTrue(transfer_admin_api.admin_reset_transfer(old,force=1, playback=self.runtime)['ok'])
        service.delete_remote.assert_called_once_with(remote)
        self.assertTrue(strm_manager.is_pending(path.read_text()))
        self.assertEqual(db.get_transfer_by_id(candidate)['status'],'pending')

    def test_local_reset_check_needs_no_jellyfin_db_when_external_guard_is_stubbed(self):
        tid, remote, path = self.saved()
        path.unlink()
        with patch.object(config,'VOD_JELLYFIN_ENABLED',False), patch.object(
                cleanup,'get_protected_titles',side_effect=AssertionError('not configured')):
            self.assertTrue(transfer_admin_api.admin_reset_transfer(tid, playback=self.runtime)['ok'])

    def test_missing_integrated_entry_preserves_state(self):
        tid, remote, path = self.saved()
        path.unlink()
        self.assertEqual(transfer_admin_api.admin_reset_transfer(tid, playback=self.runtime).status_code,409)
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'done')

    def test_current_reset_preserves_audit_for_a_different_share(self):
        tid,remote,path=self.saved()
        with db._conn() as con:
            con.execute('UPDATE transfers SET share_url=? WHERE id=?',('https://pan.quark.cn/s/old',tid))
        db.save_source_audit('movie','Fixture (2026)',0,0,True,True,'https://pan.quark.cn/s/new')
        self.assertTrue(transfer_admin_api.admin_reset_transfer(tid, playback=self.runtime)['ok'])
        self.assertEqual(db.get_source_audit('movie','Fixture (2026)')['best_share_url'],
                         'https://pan.quark.cn/s/new')

    def test_pin_recent_and_unknown_protection_all_stop_reset(self):
        tid, remote, path = self.saved()
        service = self.backend([{'name': 'video.mkv', 'is_dir': False, 'size': 100}])
        before = path.read_bytes()
        for key, target in (('pin', 'is_pinned'), ('recent', 'recently_accessed')):
            with self.subTest(key=key), patch.object(db, target, return_value=True):
                self.assertEqual(transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime).status_code, 409)
        with patch.object(cleanup, 'get_protected_titles', side_effect=RuntimeError('unavailable')):
            self.assertEqual(transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime).status_code, 409)
        with patch.object(cleanup, 'get_protected_titles', return_value={'Fixture'}):
            self.assertEqual(transfer_admin_api.admin_reset_transfer(tid, force=1, playback=self.runtime).status_code, 409)
        service.delete_remote.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

    def test_cookie_replacement_clear_and_late_response(self):
        pool = quark_accounts.AccountPool()
        pool.main('session=old')
        pool.rolling('session=old', ['session=rolled'], 'session=old')
        pool.remember_token('token', 'session=rolled')
        self.assertEqual(pool.main('session=new'), 'session=new')
        pool.rolling('session=rolled', ['session=late'], 'session=new')
        self.assertEqual(pool.main('session=new'), 'session=new')
        with self.assertRaises(TransferNotReady):
            pool.token_cookie('token', 'session=new')
        self.assertEqual(pool.main(''), '')

    def test_persistent_rolling_state_is_bound_to_explicit_source(self):
        state = str(Path(self.temp) / 'cookie-state.json')
        with patch.object(config, 'QUARK_COOKIE_STATE_FILE', state):
            config.get_quark_cookie.return_value = 'session=old'
            pool = quark_accounts.AccountPool()
            pool.main('session=old')
            pool.rolling('session=old', ['session=rolled'], 'session=old')
            restored = quark_accounts.AccountPool()
            self.assertEqual(restored.main('session=old'), 'session=rolled')
            config.get_quark_cookie.return_value = 'session=new'
            self.assertEqual(restored.main('session=new'), 'session=new')
            config.get_quark_cookie.return_value = ''
            self.assertEqual(quark_accounts.AccountPool().main(''), '')
            config.get_quark_cookie.return_value = 'session=old'
            self.assertEqual(quark_accounts.AccountPool().main('session=old'),'session=old')
            self.assertEqual(Path(state).stat().st_mode & 0o777, 0o600)

    def test_first_cookie_sync_cannot_replace_a_newer_source_with_a_stale_request(self):
        target = Path(self.temp) / "cookie-state.json"
        with patch.object(config, "QUARK_COOKIE_STATE_FILE", str(target)):
            stale = quark_accounts.AccountPool()
            current = quark_accounts.AccountPool()
            source = config.get_quark_cookie()
            current.main(source)
            current.rolling(source, ["main=rotated"], source)
            before = target.read_bytes()
            with self.assertRaises(private.StateError):
                stale.main("main=old")
            self.assertEqual(target.read_bytes(), before)
            self.assertEqual(stale.main(source), "main=rotated")

    def test_late_rolling_cookie_does_not_overwrite_another_process_or_corrupt_state(self):
        target = Path(self.temp) / "cookie-state.json"
        with patch.object(config, "QUARK_COOKIE_STATE_FILE", str(target)):
            first, second = quark_accounts.AccountPool(), quark_accounts.AccountPool()
            source = "session=initial"
            first.main(source)
            second.main(source)
            first.rolling(source, ["session=current"], source)
            self.assertEqual(second.rolling(source, ["session=late"], source), "session=current")
            self.assertEqual(quark_accounts.AccountPool().main(source), "session=current")
            target.write_bytes(b'{"schema":2,"schema":1}')
            with self.assertRaises(ValueError):
                first.rolling("session=current", ["session=ignored"], source)
            self.assertEqual(target.read_bytes(), b'{"schema":2,"schema":1}')

    def test_cookie_change_invalidates_cached_directory_before_lookup(self):
        transfer = TransferService(QuarkDrive())
        transfer.drive.get_cookie()
        transfer.drive._path_fids[config.QUARK_VOD_ROOT] = (time.monotonic()+300,'old-folder')
        transfer.drive._vod_fid = 'old-folder'
        transfer.drive._vod_fid_at = time.monotonic()
        with patch.object(config,'get_quark_cookie',return_value='main=replaced'), patch.object(
                transfer.drive, 'list_folder',return_value=[{'name':'点播','is_dir':True,'fid':'new-folder'}]):
            self.assertEqual(transfer.drive.folder_id(config.QUARK_VOD_ROOT),'new-folder')
        self.assertIsNone(transfer.drive._vod_fid)

    def test_late_directory_response_after_cookie_switch_is_rejected(self):
        response = io.BytesIO(b'{"code":0,"data":{"list":[],"_total":0}}')
        def transport(*args, **kwargs):
            config.get_quark_cookie.return_value='main=new'
            return response
        with patch.object(api_http,'urlopen',side_effect=transport), patch.object(
                quark_accounts.bucket,'acquire',return_value=True):
            with self.assertRaises(TransferFailed):
                TransferService(QuarkDrive()).drive.list_folder('old-folder')

    def test_cookie_switch_during_request_setup_sends_no_old_credentials(self):
        transfer=TransferService(QuarkDrive())
        def cookie():
            config.get_quark_cookie.return_value='main=new'
            return 'main=old'
        with patch.object(transfer.drive, 'get_cookie',side_effect=cookie), patch.object(api_http,'urlopen') as transport:
            with self.assertRaises(TransferNotReady):
                transfer.drive._request(transfer.drive.QUARK_FILE_SORT)
        transport.assert_not_called()

    def test_redirect_transport_never_reaches_second_host(self):
        seen = []
        class SyntheticHTTP(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
            handler_order = 100

            def http_open(self, request):
                seen.append(request.full_url)
                headers = email.message.Message()
                headers['Location'] = 'http://synthetic-sink.invalid/redirected'
                response = addinfourl(io.BytesIO(b''), headers, request.full_url, 302)
                response.msg = 'Found'
                return response
            https_open = http_open
        original = api_http.direct_opener
        def fixture(*handlers):
            opener = original(*handlers)
            opener.add_handler(SyntheticHTTP())
            return opener

        with patch.object(api_http, 'direct_opener', side_effect=fixture), patch.object(
                quark_accounts.bucket, 'acquire', return_value=True):
            with self.assertRaises(TransferFailed):
                TransferService(QuarkDrive()).drive._request(quark_drive.QUARK_SHARE_TOKEN, {'pwd_id': 'synthetic'}, 'POST')
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith('https://drive.quark.cn/'))

    def test_non_quark_control_url_is_rejected_before_transport(self):
        with patch.object(api_http, 'urlopen') as transport:
            for url in ('http://drive.quark.cn/test', 'https://synthetic-sink.invalid/test'):
                with self.assertRaises(TransferFailed):
                    TransferService(QuarkDrive()).drive._request(url)
        transport.assert_not_called()

    def chase(self, detail, result):
        row = {'revision':0, 'tmdb_id': 100, 'season': 1, 'cat': 'series', 'title': 'Fixture',
               'metadata': {'item': {'id': 100}}}
        with ExitStack() as stack:
            stack.enter_context(patch.object(db, 'list_airing_calendar', return_value=[row]))
            stack.enter_context(patch.object(db, 'record_airing_attempt', return_value=1))
            stack.enter_context(patch.object(tm, 'read_tmdb_key', return_value='synthetic'))
            stack.enter_context(patch.object(tm, 'tmdb_object', return_value=detail))
            stack.enter_context(patch.object(va, 'stage'))
            publish = stack.enter_context(patch.object(va, 'publish_staged', return_value=result))
            update = stack.enter_context(patch.object(db, 'update_airing_calendar'))
            seed = stack.enter_context(patch.object(va, 'seed_calendar'))
            stats = va.airing_chase()
            publish.assert_called_once()
            self.assertEqual(publish.call_args.kwargs['only_season'], 1)
            return stats, update.call_args_list, seed.call_args_list

    def test_ended_and_future_season_stay_retryable_until_complete(self):
        for detail in (
            {'status': 'Ended', 'seasons': [{'season_number': 1}]},
            {'status': 'Returning Series', 'seasons': [
                {'season_number': 1}, {'season_number': 2, 'air_date': '2099-01-01'}]},
        ):
            with self.subTest(detail=detail):
                stats, updates, seeds = self.chase(detail, {'published': 0, 'partial': False, 'season_complete': False})
                self.assertTrue(stats['partial'])
                self.assertEqual(updates, [])
                self.assertEqual(seeds, [])

    def test_ended_season_can_retire_after_completion_receipt(self):
        stats, updates, seeds = self.chase(
            {'status': 'Ended', 'seasons': [{'season_number': 1}]},
            {'published': 0, 'partial': False, 'season_complete': True},
        )
        self.assertFalse(stats['partial'])
        self.assertEqual(updates[0].kwargs['next_air_date'], '9999-12-31')

    def test_publish_receipt_requires_all_aired_and_exact_local_entries(self):
        item = {'id':100,'name':'Fixture','first_air_date':'2026-01-01'}
        detail = {'seasons':[{'season_number':1,'episode_count':2}]}
        body = {'episodes':[{'episode_number':1},{'episode_number':2}]}
        row = {'tmdb_id':100,'cat':'series','title':'Fixture (2026)','media_type':'tv',
               'metadata':{'item':item,'detail':detail}}
        for ep in (1,2):
            path=Path(strm_manager.strm_path_for('series','Fixture (2026)',1,ep))
            path.parent.mkdir(parents=True,exist_ok=True)
            tm.add_pending_strm(str(path),'series','Fixture (2026)',1,ep)
            db.save_strm_map('series','Fixture (2026)',1,ep,str(path))
            path.with_suffix('.nfo').write_text(
                f'<episodedetails><season>1</season><episode>{ep}</episode></episodedetails>')
        with patch.object(tm,'read_tmdb_key',return_value='synthetic'), patch.object(
                tm,'tmdb_object',return_value=body), patch.object(
                tm,'is_episode_aired',return_value=True), patch.object(va,'gate_media',return_value=({1:set()},True)):
            self.assertTrue(va.publish_staged(row,only_season=1)['season_complete'])
            path.write_text(config.PENDING_BASE_URL+'/pending?cat=series&t=Other&s=1&e=2')
            self.assertFalse(va.publish_staged(row,only_season=1)['season_complete'])
            path.unlink()
            self.assertFalse(va.publish_staged(row,only_season=1)['season_complete'])
        with patch.object(tm,'read_tmdb_key',return_value='synthetic'), patch.object(
                tm,'tmdb_object',return_value=body), patch.object(
                tm,'is_episode_aired',side_effect=lambda ep,*args:ep['episode_number']==1), patch.object(
                va,'gate_media',return_value=({1:set()},True)):
            self.assertFalse(va.publish_staged(row,only_season=1)['season_complete'])

    def test_budget_reaches_real_refresh_transport_and_restores_parent(self):
        client = object.__new__(OpenListClient)
        client.base, client.token = 'http://synthetic.invalid', ''
        timeouts = []
        def timeout(request, timeout):
            timeouts.append(timeout)
            raise TimeoutError('synthetic slow backend')
        _request_context.deadline = time.monotonic() + 0.01
        parent = _request_context.deadline
        with patch('quark_vod.integrations.openlist.openlist_client._api_urlopen', side_effect=timeout), patch.object(
                self.runtime.backend, 'get_openlist', return_value=client), patch.object(playback_backend.download_http, 'urlopen') as probe:
            self.runtime.backend.wait_direct_url_ready('https://synthetic.invalid/video', '/one/two/video.mkv', max_wait=10)
        self.assertTrue(timeouts)
        self.assertTrue(all(0 < value <= 0.01 for value in timeouts))
        self.assertEqual(_request_context.deadline, parent)

    def test_expired_refresh_never_runs_a_late_probe(self):
        clock = [100.0]
        transfer = SimpleNamespace(drive=SimpleNamespace(
            paths=SimpleNamespace(play=lambda path: path),
            refresh_playback=lambda path: clock.__setitem__(0, 101.0),
        ))
        with patch.object(playback_backend.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(
                playback_backend.download_http, 'urlopen') as probe:
            self.assertFalse(self.runtime.backend.wait_direct_url_ready('https://synthetic.invalid/video', '/one', .1, transfer))
        probe.assert_not_called()

    def test_readiness_budget_also_bounds_wait_for_cached_client_lock(self):
        entered,release=threading.Event(),threading.Event()
        def hold():
            with self.runtime.backend._lock:
                entered.set()
                release.wait(2)
        thread=threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            started=time.monotonic()
            with patch.object(playback_backend.download_http,'urlopen') as probe:
                self.assertFalse(self.runtime.backend.wait_direct_url_ready('https://synthetic.invalid/video',
                    '/one/two/video.mkv',max_wait=.02))
                probe.assert_not_called()
            self.assertLess(time.monotonic()-started,.2)
        finally:
            release.set()
            thread.join(2)

    def test_backend_configuration_changes_media_version(self):
        row = {'id': 99, 'pan_type': 'quark', 'remote_path': '/fixture/video.mp4', 'file_size': 32}
        old = media_links.version(row)
        with patch.object(config, 'OPENLIST_PUBLIC', 'https://other.invalid'):
            self.assertNotEqual(media_links.version(row), old)
        with patch.object(config, 'saved_runtime', return_value={'openlist_admin_user':'other-account'}):
            self.assertNotEqual(media_links.version(row), old)
        with patch.object(config,'saved_runtime',return_value={'revision':2}):
            before=media_links.version(row)
        with patch.object(config,'saved_runtime',return_value={'revision':3}):
            self.assertEqual(media_links.version(row),before)

    def test_cached_blocks_do_not_mix_source_urls(self):
        cache = media_cache.RangeCache(block_size=16, max_bytes=64, prefetch_blocks=0)
        self.addCleanup(cache.close)
        def upstream(url, skip, selected, **kwargs):
            start, end = map(int, selected[6:].split('-'))
            data = (b'A' if 'old.invalid' in url else b'B') * (end - start + 1)
            return cleaner.CleanStream(io.BytesIO(data), 206, {'Content-Range': f'bytes {start}-{end}/32'}, 0, len(data))
        with patch.object(cleaner, 'open_clean_stream', side_effect=upstream):
            _, _, chunks = cache.open('same', 'https://old.invalid/video', 0, 'bytes=0-3')
            self.assertEqual(b''.join(chunks), b'AAAA')
            _, _, chunks = cache.open('same', 'https://new.invalid/video', 0, 'bytes=0-3')
            self.assertEqual(b''.join(chunks), b'BBBB')

    def test_invalidated_inflight_read_does_not_repopulate_cache(self):
        cache = media_cache.RangeCache(block_size=16, max_bytes=64, prefetch_blocks=0)
        self.addCleanup(cache.close)
        entered, release = threading.Event(), threading.Event()
        def upstream(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise TimeoutError('fixture not released')
            return cleaner.CleanStream(io.BytesIO(b'A' * 16), 206, {'Content-Range': 'bytes 0-15/32'}, 0, 16)
        with patch.object(cleaner, 'open_clean_stream', side_effect=upstream):
            errors = []

            def fetch():
                try:
                    cache.block('same', 'https://old.invalid/video', 0, 0)
                except cleaner.CleanStreamError as exc:
                    errors.append(exc.status)

            thread = threading.Thread(target=fetch)
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                cache.invalidate()
            finally:
                release.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [409])
            self.assertEqual(cache._bytes, 0)
            self.assertEqual(cache._entries, {})

    def test_stream_opened_before_invalidation_cannot_refill_later_blocks(self):
        cache=media_cache.RangeCache(block_size=16,max_bytes=64,prefetch_blocks=0)
        self.addCleanup(cache.close)
        def upstream(url,skip,selected,**kwargs):
            start,end=map(int,selected[6:].split('-'))
            return cleaner.CleanStream(io.BytesIO(b'A'*16),206,
                {'Content-Range':f'bytes {start}-{end}/32'},0,16)
        with patch.object(cleaner,'open_clean_stream',side_effect=upstream) as transport:
            _,_,chunks=cache.open('same','https://old.invalid/video',0,'bytes=0-31')
            cache.invalidate()
            self.assertEqual(next(chunks),b'A'*16)
            with self.assertRaises(cleaner.CleanStreamError):next(chunks)
            self.assertEqual(transport.call_count,1)
            self.assertEqual(cache._entries,{})

    def test_calendar_can_continue_past_500_existing_seasons(self):
        rows = [{'key': format(i, '032x'), 'season': 1} for i in range(501)]
        observed = []
        def resolve(key):
            index = int(key, 16)
            observed.append(index)
            return [{'cat': 'series', 'title': str(index), 'season': 1}]
        with ExitStack() as stack:
            stack.enter_context(patch.object(calendar, '_key', return_value='synthetic'))
            stack.enter_context(patch.object(calendar, 'work_groups', side_effect=lambda **kwargs: iter(rows)))
            stack.enter_context(patch.object(calendar, 'work_key', side_effect=lambda row: row['key']))
            stack.enter_context(patch.object(calendar, 'resolve', side_effect=resolve))
            stack.enter_context(patch.object(calendar, '_identity', side_effect=lambda found, season: (int(found[0]['title']), found, {})))
            stack.enter_context(patch.object(calendar, '_existing', side_effect=lambda con, tmdb, season: tmdb < 500))
            stack.enter_context(patch.object(calendar, '_api', return_value={}))
            stack.enter_context(patch.object(calendar, '_calendar_row', return_value={
                'title': '500', 'tmdb_id': 500, 'season': 1, 'next_air_date': '2099-01-01',
            }))
            first = calendar.prepare('calendar_backfill', {'kind': 'global'}, {'limit': 10}, [])
            self.assertFalse(first['executable'])
            self.assertIn('500', first['warnings'][0])
            observed.clear()
            second = calendar.prepare('calendar_backfill', {'kind': 'global'}, {'limit': 10, 'start_index': 500}, [])
            self.assertTrue(second['executable'])
            self.assertEqual(set(observed), {500})


if __name__ == '__main__':
    unittest.main()
