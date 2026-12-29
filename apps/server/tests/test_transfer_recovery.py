"""Recovery contracts using real state/STRM and synthetic cloud responses only."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

BOOT = tempfile.TemporaryDirectory(prefix='vod-recovery-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + '/data',
                  VOD_CINEMA2_DIR=BOOT.name + '/cinema2', VOD_JELLYFIN_ENABLED='1',
                  VOD_MAINTENANCE_ENABLED='1', AI_PARSE_ENABLED='0', SELFHEAL_ENABLED='0',
                  VOD_STARTUP_SCAN='0', VOD_STARTUP_WRITE_PROBE='0')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.transfer import replacement
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.transfer import transfer_recovery as recovery
from quark_vod.engine.transfer.replacement_journal import RecoveryUnavailable
from quark_vod.domain.identity import Work
from quark_vod.engine.drives.providers.quark_official import OfficialQuarkError
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.domain.transfer_errors import SaveRejected
from quark_vod.engine.matching.selection_snapshot import SelectionError


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        # Other test modules may import config before this module's environment
        # setup when a runner reuses one interpreter. Restore the fixture's
        # declared Jellyfin-enabled state explicitly for every recovery case.
        jellyfin = patch.object(config, 'VOD_JELLYFIN_ENABLED', True)
        jellyfin.start()
        self.addCleanup(jellyfin.stop)
        db.close()
        db.init_db()
        with db._conn() as con:
            for name in ('transfers', 'strm_map', 'cleanup_queue', 'replacement_commits', 'source_audits', 'plays', 'playback_access'):
                con.execute('DELETE FROM ' + name)
        for path in (Path(config.DATA_DIR) / 'replacement_intents').glob('*.json'):
            path.unlink()
        recovery._previews.clear()
        self.work = Work('欧美剧集', '恢复剧 (2026)', 1, 1)
        self.name = '恢复剧.2026.S01E01.2160p.mkv'
        self.size = 2 * 1024**3
        self.share = 'https://pan.quark.cn/s/synthetic'
        self.old_target = config.QUARK_VOD_ROOT + '/vod_original/' + self.name
        self.old_id = history.seed(*self.work.args, status='failed', share_url=self.share,
                                         save_started_at=1, save_target=self.old_target,
                                         file_size=self.size, error='TransferFailed: upstream HTTP 403')
        self.old = dict(db.get_transfer_by_id(self.old_id))
        self.path = Path(strm_manager.strm_path_for(*self.work.args))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(strm_manager.pending_prefix() + '?cat=欧美剧集&t=恢复剧+(2026)&s=1&e=1')
        self.old_strm = self.path.read_text()
        db.save_strm_map(*self.work.args, str(self.path))
        self.file = {'file_name': self.name, 'relative_path': '恢复剧 (2026)/' + self.name,
                     'size': self.size, 'fid': 'source-file', 'parent_fid': '0', 'share_fid_token': 'synthetic-cookie-file-token'}
        self.folders = {'original': []}
        self.tr = TransferService(QuarkDrive(Mock()))
        self.tr.drive.ensure_ready = Mock()
        self.tr.drive.ensure_root = Mock()
        self.tr.drive.ol.mkdir.return_value = True
        self.tr.drive.list_share_children = Mock(return_value=[self.file])
        self.tr.drive.resolve_share = Mock(return_value=('synthetic-share-token', 'synthetic', [self.file]))
        self.tr.share_files = Mock(return_value=[self.file])
        self.tr.drive.folder_id = Mock(side_effect=self.folder)
        self.list_folder = Mock(side_effect=lambda fid: list(self.folders.get(fid, [])))
        self.tr.drive.list_folder = self.list_folder
        self.tr.drive.check_capacity = Mock(return_value=(True, 10**12))
        self.wait_task = Mock()
        self.tr.drive.wait_task = self.wait_task
        self.delete_remote = Mock(side_effect=AssertionError('recovery must never delete'))
        self.tr.delete_remote = self.delete_remote
        self.official = Mock()
        self.official.save_as.side_effect = self.save
        self.tr.drive._official_writer = Mock(return_value=self.official)
        self.mode = 'success'
        self.invalidate = Mock()
        for target, kwargs in (
            ('quark_vod.engine.transfer.companions.queue_companions', {}),
            ('quark_vod.application.playback.subtitles.SubtitleRecovery.schedule', {}),
            ('quark_vod.integrations.strm.strm_manager.trigger_jellyfin_refresh_item', {}),
            ('quark_vod.application.playback.backend.PlaybackBackend.wait_direct_url_ready', {'return_value': True}),
            ('quark_vod.infrastructure.http.cleaner.StreamProbes.clean_url_if_obfuscated', {'side_effect': lambda url: url}),
        ):
            item = patch(target, **kwargs)
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(db.close)

    def folder(self, path):
        return 'original' if path == self.old_target.rsplit('/', 1)[0] else path

    def save(self, **kwargs):
        self.assertEqual(kwargs['fid_token'], '')
        self.assertNotEqual(kwargs['to_pdir_fid'], 'original')
        if self.mode == 'rejected':
            raise OfficialQuarkError('synthetic rejection', code=41020)
        if self.mode != 'unknown_empty':
            self.folders[kwargs['to_pdir_fid']] = [self.saved()]
        if self.mode.startswith('unknown'):
            raise OfficialQuarkError('synthetic response lost', uncertain=True)
        return 'synthetic-task', {}

    def saved(self):
        return {'name': self.name, 'size': self.size, 'fid': 'saved-file', 'is_dir': False}

    def request(self, preview=None):
        info = preview or recovery.preview(self.old_id, self.tr)
        return SimpleNamespace(preview_id=info['preview_id'], revision=info['revision'],
                               accept_duplicate_risk=True, idempotency_key='synthetic-recovery-key')

    def execute(self, req):
        with coordination.playback_lease():
            return recovery.execute(self.old_id, req, self.tr, self.runtime.finish, self.invalidate)

    def test_recovery_preview_reuses_formal_variety_episode_context_without_writing(self):
        name = '2026.11.24_第6期上_4K.mp4'
        self.file.update(file_name=name, relative_path='恢复剧 (2026)/Season 01/'+name)
        work_directory = self.path.parent.parent
        show = work_directory/'tvshow.nfo'
        metadata = self.path.with_suffix('.nfo')
        show.write_text('<tvshow><title>恢复剧</title><year>2026</year><tmdbid>42</tmdbid></tvshow>')
        metadata.write_text('<episodedetails><title>第6期上</title><season>1</season>'
                            '<episode>1</episode><aired>2026-11-24</aired></episodedetails>')
        self.addCleanup(show.unlink)
        self.addCleanup(metadata.unlink)
        with patch.object(self.tr, 'inspect_share_video', wraps=self.tr.inspect_share_video) as inspect:
            result = recovery.preview(self.old_id, self.tr)
        self.assertEqual(inspect.call_args.kwargs['work_context'].tmdb_id, 42)
        self.assertEqual(result['action'], 'restart')
        self.official.save_as.assert_not_called()
        self.assertEqual(dict(db.get_transfer_by_id(self.old_id)), self.old)

    def assert_old_untouched(self):
        self.assertEqual(dict(db.get_transfer_by_id(self.old_id)), self.old)
        self.delete_remote.assert_not_called()

    def test_preview_is_read_only_and_freezes_no_credentials_in_response(self):
        preview = recovery.preview(self.old_id, self.tr)
        self.assertEqual(preview['action'], 'restart')
        self.assertTrue(preview['duplicate_risk'])
        self.assertNotIn(self.share, json.dumps(preview))
        self.assertNotIn('synthetic-cookie-file-token', json.dumps(preview))
        self.assertEqual(self.path.read_text(), self.old_strm)
        self.official.save_as.assert_not_called()
        self.assert_old_untouched()

    def test_journal_create_failure_returns_conflict_and_rolls_back_isolated_candidate(self):
        from quark_vod.api.admin import transfer_admin_api
        from quark_vod.engine.transfer import replacement_journal

        request = self.request()
        path = replacement_journal.path_for(self.work)
        with (
            patch.object(coordination, "ensure_idle"),
            patch.object(self.runtime.backend, "get_transfer", return_value=self.tr),
            patch.object(os, "link", side_effect=OSError(f"synthetic publish failure at {path}")) as publish,
        ):
            response = transfer_admin_api.admin_recovery_execute(self.old_id, request, playback=self.runtime)
        self.assertEqual(publish.call_args.args[1], path.name)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)["code"], "replacement_unavailable")
        self.assertNotIn(str(path.parent).encode(), response.body)
        self.assertFalse(db._conn().in_transaction)
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 1)
        self.assertFalse(path.exists())
        self.assertEqual(self.path.read_text(), self.old_strm)
        self.official.save_as.assert_not_called()
        self.assert_old_untouched()

    def test_same_id_changed_parent_after_preview_does_not_start_recovery(self):
        req = self.request()
        self.file["parent_fid"] = "another-directory"
        with self.assertRaises(RecoveryUnavailable):
            self.execute(req)
        self.official.save_as.assert_not_called()
        self.assert_old_untouched()

    def test_expired_missing_consent_and_changed_directory_never_submit(self):
        req = self.request()
        req.accept_duplicate_risk = False
        with self.assertRaises(RecoveryUnavailable):
            self.execute(req)
        req.accept_duplicate_risk = True
        recovery._previews[req.preview_id]['expires_at'] = 0
        with self.assertRaises(RecoveryUnavailable):
            self.execute(req)
        req = self.request()
        self.folders['original'] = [self.saved()]
        with self.assertRaises(RecoveryUnavailable):
            self.execute(req)
        self.official.save_as.assert_not_called()
        self.assert_old_untouched()

    def test_expiry_during_reinspection_cannot_reserve_an_isolated_candidate(self):
        req = self.request()
        inspect = recovery._inspect

        def expired(*args):
            checked = inspect(*args)
            recovery._previews[req.preview_id]["expires_at"] = 0
            return checked

        with patch.object(recovery, "_inspect", side_effect=expired), self.assertRaises(RecoveryUnavailable) as error:
            self.execute(req)
        self.assertEqual(error.exception.code, "recovery_preview_expired")
        self.assertEqual(db._conn().execute("SELECT count(*) FROM transfers").fetchone()[0], 1)
        self.official.save_as.assert_not_called()
        self.assert_old_untouched()

    def test_incomplete_enumeration_and_changed_entry_stop_before_submission(self):
        self.list_folder.side_effect = OSError('synthetic listing failure')
        with self.assertRaises(OSError):
            self.request()
        self.official.save_as.assert_not_called()
        self.list_folder.side_effect = lambda fid: list(self.folders.get(fid, []))
        req = self.request()
        self.path.write_text(self.old_strm + '&changed=1')
        with self.assertRaises(RecoveryUnavailable):
            self.execute(req)
        self.assert_old_untouched()

    def test_success_uses_new_slot_and_retains_original_and_receipt(self):
        req = self.request()
        result = self.execute(req)
        self.assertEqual(result['preserved_transfer_id'], self.old_id)
        candidate = dict(db.get_transfer_by_id(result['transfer_id']))
        normal = repr((*self.work.args, self.work.variant, 'synthetic', self.file['fid'])).encode()
        default_slot = config.QUARK_VOD_ROOT + '/vod_' + hashlib.sha256(normal).hexdigest()[:24]
        self.assertFalse(candidate['remote_path'].startswith(default_slot + '/'))
        self.assertEqual(candidate['status'], 'done')
        self.assertIsNone(candidate['save_started_at'])
        self.assertTrue(db._conn().execute('SELECT 1 FROM replacement_commits WHERE candidate_id=?', (candidate['id'],)).fetchone())
        self.assertEqual(self.execute(req)['transfer_id'], candidate['id'])
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()
        audit = (Path(config.DATA_DIR) / 'transfer_audits' / (str(candidate['id']) + '.json')).read_text()
        self.assertIn('verify_target', audit)
        self.assertNotIn('synthetic-cookie-file-token', audit)

    def test_recreated_empty_original_directory_invalidates_frozen_preview(self):
        request = self.request()
        original = self.old_target.rsplit("/", 1)[0]
        self.tr.drive.folder_id = Mock(side_effect=lambda path: "replacement-parent" if path == original else path)
        with self.assertRaises(RecoveryUnavailable) as caught:
            self.execute(request)
        self.assertEqual(caught.exception.code, "recovery_conflict")
        self.official.save_as.assert_not_called()
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 1)
        self.assert_old_untouched()

    def test_isolated_unknown_save_rejects_wrong_fid_before_publication(self):
        self.mode = "unknown_saved"
        with self.assertRaises(TransferNotReady):
            self.execute(self.request())
        candidate = dict(db.get_transfer(*self.work.args))
        history.seed(*self.work.args, row_id=candidate["id"], save_file_fid="previous-fid")
        with self.assertRaises(TransferNotReady):
            self.execute(self.request())
        current = dict(db.get_transfer_by_id(candidate["id"]))
        self.assertEqual(current["save_file_fid"], "previous-fid")
        self.assertEqual(current["save_target"], candidate["save_target"])
        self.assertIsNone(current["remote_path"])
        self.assertNotEqual(current["save_target"].rsplit("/", 1)[0], self.old_target.rsplit("/", 1)[0])
        self.assertEqual(self.path.read_text(), self.old_strm)
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()

    def test_unknown_candidate_is_resumed_after_restart_without_resubmitting(self):
        req = self.request()
        self.mode = 'unknown_saved'
        with self.assertRaises(TransferNotReady):
            self.execute(req)
        self.assertEqual(self.path.read_text(), self.old_strm)
        recovery._previews.clear()
        new_preview = recovery.preview(self.old_id, self.tr)
        self.assertEqual(new_preview['action'], 'resume_recovery')
        result = self.execute(self.request(new_preview))
        self.assertEqual(result['transfer_id'], new_preview['candidate_id'])
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()

    def test_clock_rollback_keeps_the_exact_pending_candidate_current(self):
        self.mode = "unknown_empty"
        earlier = self.old["updated_at"] - 60
        with patch.object(db, "now", return_value=earlier):
            with self.assertRaises(TransferNotReady):
                self.execute(self.request())
            with self.assertRaises(TransferNotReady):
                self.execute(self.request())
            current = dict(db.get_transfer(*self.work.args))
            self.assertNotEqual(current["id"], self.old_id)
            self.assertEqual(current["save_started_at"], earlier)
            self.assertGreaterEqual(current["updated_at"], self.old["updated_at"])
            self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 2)
            self.official.save_as.assert_called_once()
            self.assert_old_untouched()
        # A different registration is still a conflict, even after a clock change.
        with patch.object(db, "now", return_value=self.old["updated_at"] + 1):
            history.insert(*self.work.args, status="failed", share_url=self.share)
        with self.assertRaises(RecoveryUnavailable) as caught:
            self.request()
        self.assertEqual(caught.exception.code, "recovery_conflict")
        self.official.save_as.assert_called_once()

    def test_unknown_empty_candidate_does_not_spawn_another_candidate(self):
        self.mode = 'unknown_empty'
        with self.assertRaises(TransferNotReady):
            self.execute(self.request())
        with self.assertRaises(TransferNotReady):
            self.execute(self.request())
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM transfers').fetchone()[0], 2)
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()

    def test_explicit_rejection_can_retry_same_candidate_and_stable_slot(self):
        req = self.request()
        self.mode = 'rejected'
        with self.assertRaises(Exception):
            self.execute(req)
        candidate = dict(db.get_transfer(*self.work.args))
        self.assertIsNone(candidate['save_started_at'])
        self.mode = 'success'
        # Normal playback also retains the isolated directory and exact selection.
        tid, _ = self.tr.transfer(*self.work.args, self.share)
        self.assertEqual(tid, candidate['id'])
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "found")
        self.assertIsNone(db.find_done_transfer(*self.work.args))
        self.assertEqual(self.path.read_text(), self.old_strm)
        self.assertEqual(self.execute(req)["transfer_id"], tid)
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
        self.assertEqual(self.official.save_as.call_count, 2)
        slots = [call.kwargs['to_pdir_fid'] for call in self.official.save_as.call_args_list]
        self.assertEqual(slots[0], slots[1])
        self.assert_old_untouched()

    def test_ordinary_retry_rechecks_isolated_source_after_rejection(self):
        self.mode = "rejected"
        with self.assertRaises(SaveRejected):
            self.execute(self.request())
        self.assertFalse(db.get_transfer(*self.work.args)["save_started_at"])
        self.file["parent_fid"] = "new-parent"
        self.mode = "success"
        with self.assertRaisesRegex(SelectionError, "所选文件已变化"):
            self.tr.transfer(*self.work.args, self.share)
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()

    def test_exit_after_cloud_write_can_only_publish_through_the_original_journal(self):
        req = self.request()
        def interrupted(**kwargs):
            self.save(**kwargs)
            raise SystemExit("after submission")

        self.official.save_as.side_effect = interrupted
        with self.assertRaises(SystemExit):
            self.execute(req)
        candidate = dict(db.get_transfer(*self.work.args))
        self.assertTrue(candidate["save_started_at"])
        self.assertIsNone(candidate["save_task_id"])
        db.close()
        tid, remote = self.tr.transfer(*self.work.args, self.share)
        self.assertEqual((tid, remote), (candidate["id"], candidate["save_target"]))
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "found")
        self.assertIsNone(db.find_done_transfer(*self.work.args))
        self.assertEqual(self.execute(req)["transfer_id"], tid)
        self.assertEqual(db.find_done_transfer(*self.work.args)["id"], tid)
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()

    def test_file_found_resumes_original_without_creating_candidate(self):
        self.folders['original'] = [self.saved()]
        preview = recovery.preview(self.old_id, self.tr)
        self.assertEqual(preview['action'], 'resume')
        self.assertFalse(preview['duplicate_risk'])
        result = self.execute(self.request(preview))
        self.assertEqual(result['transfer_id'], self.old_id)
        self.official.save_as.assert_not_called()
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM transfers').fetchone()[0], 1)

    def test_execution_binds_preview_fid_before_the_next_enumeration(self):
        original = self.saved()
        self.folders["original"] = [original]
        req = self.request()
        other = dict(original, fid="different-object")
        self.list_folder.side_effect = [[original], [other], [other]]
        with self.assertRaises(TransferNotReady):
            self.execute(req)
        db.close()
        row = db.get_transfer_by_id(self.old_id)
        self.assertEqual(row["save_file_fid"], original["fid"])
        self.assertIsNone(row["remote_path"])
        self.assertEqual(self.path.read_text(), self.old_strm)
        self.official.save_as.assert_not_called()
        self.delete_remote.assert_not_called()

    def test_changed_row_after_execution_inspection_cannot_enter_fresh_selection(self):
        history.seed(*self.work.args, save_task_id="official:original-task")
        req = self.request()
        inspect = recovery._inspect

        def concurrent_reset(*args):
            result = inspect(*args)
            history.seed(*self.work.args, status="cleaned", save_task_id=None,
                         save_started_at=None, save_target=None)
            return result

        with patch.object(recovery, "_inspect", side_effect=concurrent_reset), self.assertRaises(TransferNotReady):
            self.execute(req)
        self.assertEqual(db.get_transfer_by_id(self.old_id)["status"], "cleaned")
        self.assertEqual(db._conn().execute("SELECT count(*) FROM transfers").fetchone()[0], 1)
        self.tr.drive.resolve_share.assert_not_called()
        self.official.save_as.assert_not_called()

    def test_known_fid_missing_from_directory_cannot_authorize_isolated_save(self):
        history.seed(*self.work.args, save_file_fid="identified")
        with self.assertRaises(RecoveryUnavailable):
            recovery.preview(self.old_id, self.tr)
        self.official.save_as.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.old_id)["save_file_fid"], "identified")

    def test_known_task_never_opens_a_new_submission(self):
        history.seed(*self.work.args, save_task_id='official:original-task')
        preview = recovery.preview(self.old_id, self.tr)
        self.assertEqual(preview['action'], 'resume')
        self.assertFalse(preview['duplicate_risk'])
        def completed(task):
            self.folders['original'] = [self.saved()]
        self.wait_task.side_effect = completed
        self.execute(self.request(preview))
        self.wait_task.assert_called_once_with('official:original-task')
        self.official.save_as.assert_not_called()

    def test_late_original_file_is_preserved_after_recovery(self):
        result = self.execute(self.request())
        self.folders['original'] = [self.saved()]
        self.assertEqual(recovery.recovery_origin(dict(db.get_transfer_by_id(result['transfer_id']))), self.old_id)
        self.execute(self.request())
        self.assertEqual(len(self.folders['original']), 1)
        self.official.save_as.assert_called_once()
        self.assert_old_untouched()

    def test_successful_recovery_does_not_block_a_future_source_replacement(self):
        first = self.execute(self.request())
        req = SimpleNamespace(cat=self.work.cat, title=self.work.title, season=1, episode=1,
                              variant='', share_url='https://pan.quark.cn/s/otherfixture',
                              selected_fid=self.file['fid'], reason='manual source replacement')
        with coordination.playback_lease():
            result = replacement.replace(req, self.tr, self.runtime.finish, self.invalidate)
        self.assertNotEqual(first['transfer_id'], result['transfer_id'])
        self.assertEqual(dict(db.get_transfer_by_id(self.old_id)), self.old)
        self.assertTrue(list((Path(config.DATA_DIR) / 'replacement_intents').glob('*.preserved-*.json')))
        self.assertNotIn(self.old_target, [call.args[0] for call in self.delete_remote.call_args_list])

    def test_authentication_and_maintenance_guard_precede_execution(self):
        from fastapi.testclient import TestClient
        from quark_vod import main
        with TestClient(main.create_app()) as client, patch.object(config, 'get_admin_token', return_value='synthetic-admin'):
            for method in ('get', 'post'):
                self.assertEqual(getattr(client, method)('/api/admin/transfer/1/recovery', **({'json': {}} if method == 'post' else {})).status_code, 401)
            with patch.object(coordination, 'ensure_idle', side_effect=coordination.Busy('synthetic active session')):
                req = vars(self.request())
                response = client.post('/api/admin/transfer/' + str(self.old_id) + '/recovery',
                                       json=req, headers={'Authorization': 'Bearer synthetic-admin'})
                self.assertEqual(response.status_code, 409)
        self.official.save_as.assert_not_called()


if __name__ == '__main__':
    unittest.main()
