"""Replacement saga regressions: real SQLite/STRM, mocked cloud and probes only."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock,patch

BOOT=tempfile.TemporaryDirectory(prefix='vod-replacement-boot-')
os.environ.update(VOD_BASE_DIR=BOOT.name,VOD_DATA_DIR=BOOT.name+'/data',
                  VOD_CINEMA2_DIR=BOOT.name+'/cinema2',VOD_JELLYFIN_ENABLED='1',
                  VOD_MAINTENANCE_ENABLED='1',AI_PARSE_ENABLED='0',SELFHEAL_ENABLED='0')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.transfer import replacement, replacement_journal
from quark_vod.engine.transfer import strm_activation
from quark_vod.integrations.strm import strm_manager
from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_state import TargetReadback
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.engine.drives.providers.quark_drive import QUARK_SHARE_SAVE
from quark_vod.engine.drives import drive_owners

class SourceReplacementTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        temporary=tempfile.TemporaryDirectory(prefix='vod-source-replacement-')
        self.addCleanup(temporary.cleanup)
        root=Path(temporary.name)
        settings=patch.multiple(config,STATE_DB=str(root/'data/state.db'),
                                DATA_DIR=str(root/'data'),CINEMA2_DIR=str(root/'cinema2'),
                                VOD_JELLYFIN_ENABLED=True)
        settings.start()
        self.addCleanup(settings.stop)
        self.addCleanup(db.close)
        config.ensure_dirs()
        self.work=Work('欧美剧集','换源剧 (2026)',1,1)
        self.old_share='https://pan.quark.cn/s/old123'
        self.new_share='https://pan.quark.cn/s/new123'
        self.old_remote=config.QUARK_VOD_ROOT+'/vod_old/video.mkv'
        self.old_id=history.saved(*self.work.args,self.old_remote,1024,db.now()+86400)
        history.seed(*self.work.args,share_url=self.old_share)
        self.path=Path(strm_manager.strm_path_for(*self.work.args))
        self.path.parent.mkdir(parents=True)
        self.path.write_text(strm_manager.pending_prefix()+'?cat=欧美剧集&t=换源剧+(2026)&s=1&e=1')
        db.save_strm_map(*self.work.args,str(self.path))
        self.refresh=patch.object(strm_manager,'trigger_jellyfin_refresh_item')
        self.refresh.start();self.addCleanup(self.refresh.stop)
        strm_activation.activate(*self.work.args,self.url(self.old_remote))
        db.save_source_audit(*self.work.args,True,False,self.old_share,'旧片源','valid_hd')
        self.old_row=dict(db.get_transfer_by_id(self.old_id))
        self.old_text=self.path.read_text()
        self.old_audit=dict(db.get_source_audit(*self.work.args))
        self.files=[{'file_name':'换源剧.S01E01.2160p.HDR10.国语.mkv',
                     'relative_path':'换源剧 (2026)/换源剧.S01E01.2160p.HDR10.国语.mkv',
                     'fid':'selected','parent_fid':'0','size':2*1024**3,'share_fid_token':'fixture-token'}]
        self.saved=[]
        self.tr=TransferService(QuarkDrive(Mock()))
        self.enterContext(patch.object(config, "get_quark_cookie", return_value="__uid=fixture"))
        drive_owners.bind(self.old_id, self.tr)
        drive_owners.remember_file(self.old_id, self.tr, self.old_remote,
                                   {"fid": f"old-{self.old_id}", "size": 1024})
        self.tr.drive.ensure_ready=Mock()
        self.tr.drive.ensure_root=Mock()
        self.tr.drive.ol.mkdir.return_value = True
        self.tr.drive.list_share_children = Mock(side_effect=lambda *_: self.files)
        self.tr.drive.resolve_share=Mock(side_effect=lambda url,**kwargs:('fixture-token',QuarkDrive.parse_share(url)[0],self.files))
        self.tr.share_files=Mock(side_effect=lambda *args,**kwargs:self.files)
        self.tr.drive.folder_id=Mock(side_effect=lambda path: path)
        self.tr.drive.list_folder=Mock(side_effect=self.cloud_listing)
        self.tr.drive.check_capacity=Mock(return_value=(True,10**12))
        self.tr.drive.wait_task=Mock()
        self.submit_count=0
        self.mode='success'
        self.tr.drive._request=Mock(side_effect=self.request)
        self.delete_remote = Mock(return_value=True)
        self.tr.delete_remote = self.delete_remote
        self.invalidate=Mock()
        self.req=SimpleNamespace(cat=self.work.cat,title=self.work.title,season=1,episode=1,
                                 variant='',share_url=self.new_share,selected_fid='selected',reason='wrong_audio')
        for target in ('quark_vod.engine.transfer.companions.queue_companions','quark_vod.application.playback.subtitles.SubtitleRecovery.schedule'):
            patched=patch(target);patched.start();self.addCleanup(patched.stop)
        ready=patch.object(self.runtime.backend,'wait_direct_url_ready',return_value=True)
        self.ready=ready.start();self.addCleanup(ready.stop)
        clean=patch.object(self.runtime.backend.probes,'clean_url_if_obfuscated',side_effect=lambda url:url)
        clean.start();self.addCleanup(clean.stop)

    @staticmethod
    def url(remote):
        return config.OPENLIST_PUBLIC+'/d'+config.play_path(remote)

    def cloud_listing(self, path, **kwargs):
        # The replacement must read back the old leaf before deleting it.
        # Candidate listings still model the asynchronous save result.
        old = [dict(fid="old-"+str(row["id"]), name=row["remote_path"].rsplit("/",1)[1],
                    is_dir=False, size=row["file_size"])
               for row in db._conn().execute(
                    "SELECT * FROM transfers WHERE status='done' AND share_url=?", (self.old_share,))
               if row["remote_path"] and row["remote_path"].rsplit("/",1)[0] == path]
        return old or list(self.saved)

    def request(self,url,**kwargs):
        self.assertEqual(url,QUARK_SHARE_SAVE)
        self.submit_count+=1
        if self.mode=='reject':return {'code':400,'message':'fixture rejection'}
        self.saved=[{'fid':'saved-file','name':self.files[0]['file_name'],
                     'is_dir':False,'size':self.files[0]['size']}]
        if self.mode=='unknown':raise TimeoutError('fixture response lost')
        return {'code':0,'data':{'task_id':'fixture-task'}}

    def run_replace(self,finish=None):
        with coordination.playback_lease():
            return replacement.replace(self.req,self.tr,finish or self.runtime.finish,self.invalidate)

    def candidate(self):
        rows=db._conn().execute('SELECT * FROM transfers WHERE id<>? ORDER BY id',(self.old_id,)).fetchall()
        self.assertEqual(len(rows),1)
        return dict(rows[0])

    def assert_old_preserved(self):
        self.assertEqual(dict(db.get_transfer_by_id(self.old_id)),self.old_row)
        self.assertEqual(self.path.read_text(),self.old_text)
        self.assertEqual(dict(db.get_source_audit(*self.work.args)),self.old_audit)
        self.assertFalse(db.is_dead_source(self.old_share))
        self.delete_remote.assert_not_called()

    def test_share_title_reaches_replacement_inspection_and_transfer(self):
        self.req.share_title = '换源剧 S01 (2026)'
        with patch.object(self.tr, 'inspect_share_video', wraps=self.tr.inspect_share_video) as inspect, \
             patch.object(self.tr, 'transfer', wraps=self.tr.transfer) as transfer:
            self.run_replace()
        self.assertEqual(inspect.call_args.kwargs['share_title'], self.req.share_title)
        self.assertEqual(transfer.call_args.kwargs['share_title'], self.req.share_title)

    def test_playback_retry_preserves_automatic_replacement_file_and_parent(self):
        self.req.selected_fid = ""
        self.mode = "reject"
        with self.assertRaises(TransferFailed):
            self.run_replace()
        journal = replacement_journal.read(self.work)
        self.assertEqual(journal["resolved_fid"], self.files[0]["fid"])
        self.assertFalse(self.candidate()["save_started_at"])
        self.mode = "success"
        original = self.files[0]
        for changes in ({"parent_fid": "new-parent"}, {"fid": "different-file"}):
            with self.subTest(changes=changes):
                self.files = [dict(original, **changes)]
                with self.assertRaisesRegex(TransferFailed, "所选文件已变化"):
                    self.tr.transfer(*self.work.args, self.new_share)
                self.assertEqual(self.submit_count, 1)
                self.assert_old_preserved()

    def test_untrusted_or_ambiguous_journal_stops_before_any_submission(self):
        path = replacement_journal.path_for(self.work)
        path.parent.mkdir(mode=0o700)
        existing = {"candidate_id": 2, "old_id": self.old_id, "phase": "preparing",
                    "selected_fid": "", "strm": [], "reason": "test"}
        raw = json.dumps(existing).encode()
        for data, mode in ((raw, 0o644), (b'{"phase":"committed",' + raw[1:], 0o600),
                           (json.dumps(dict(existing, preserve_old=True)).encode(), 0o600)):
            path.write_bytes(data)
            path.chmod(mode)
            with self.assertRaises(replacement_journal.ReplacementUnavailable):
                self.run_replace()
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(self.submit_count, 0)
            self.assert_old_preserved()

    def test_write_and_finish_reject_unsafe_or_corrupt_records_without_mutation(self):
        path = replacement_journal.path_for(self.work)
        path.parent.mkdir(mode=0o700)
        state = {"candidate_id": self.old_id + 1, "old_id": self.old_id, "phase": "preparing",
                 "selected_fid": "selected", "strm": [], "reason": "test"}
        for raw, mode in ((json.dumps(state).encode(), 0o644), (b'{"phase":', 0o600)):
            path.write_bytes(raw)
            path.chmod(mode)
            for operation in (replacement_journal.write, replacement_journal.finish):
                with self.subTest(operation=operation.__name__, mode=mode):
                    with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:
                        operation(self.work, state)
                    self.assertEqual((caught.exception.status, caught.exception.code),
                                     (409, "replacement_unavailable"))
                    self.assertTrue(caught.exception.__suppress_context__)
                    self.assertNotIn(str(path.parent), str(caught.exception))
                    self.assertEqual(path.read_bytes(), raw)
        self.assert_old_preserved()

    def test_finish_unlink_error_returns_conflict_and_retry_keeps_publication(self):
        from quark_vod.api.admin import transfer_admin_api

        path = replacement_journal.path_for(self.work)
        unlink = os.unlink

        def fail_journal_only(name, **options):
            if name == path.name:
                raise OSError(f"synthetic unlink failure at {path}")
            return unlink(name, **options)

        with (
            patch.object(coordination, "ensure_idle"),
            patch.object(self.runtime.backend, "get_transfer", return_value=self.tr),
            patch.object(os, "unlink", side_effect=fail_journal_only),
        ):
            response = transfer_admin_api.admin_replace(self.req, playback=self.runtime)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)["code"], "replacement_unavailable")
        self.assertNotIn(str(path.parent).encode(), response.body)
        state = replacement_journal.read(self.work)
        self.assertEqual(state["phase"], "committed")
        self.assertIsNotNone(replacement_journal.publication_receipt(state))
        self.assertEqual(self.run_replace()["transfer_id"], state["candidate_id"])
        self.assertFalse(path.exists())
        self.assertEqual(self.submit_count, 1)
        self.delete_remote.assert_called_once_with(self.old_remote)

    def test_overlarge_reservation_never_leaves_an_unreadable_intent(self):
        with patch.object(replacement, "_snapshot", return_value=[
                {"path": str(self.path), "content": "x" * (256 * 1024)}]):
            with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:
                self.run_replace()
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(db._conn().in_transaction)
        self.assertEqual(self.submit_count, 0)
        self.assertIsNone(replacement_journal.read(self.work))
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 1)
        self.assert_old_preserved()

    def test_journal_surviving_candidate_rollback_cannot_rebind_an_id_or_submit(self):
        write = replacement_journal.write

        def fail_after_rename(work, state, **options):
            write(work, state, **options)
            raise OSError("directory fsync failed")

        with patch.object(replacement_journal, "write", side_effect=fail_after_rename):
            with self.assertRaises(OSError):
                self.run_replace()
        state = replacement_journal.read(self.work)
        self.assertIsNone(db.get_transfer_by_id(state["candidate_id"]))
        with self.assertRaises(replacement_journal.ReplacementUnavailable):
            self.run_replace()
        with self.assertRaisesRegex(TransferNotReady, "换源日志"):
            self.tr.transfer(*self.work.args, self.new_share)
        self.assertEqual(self.submit_count, 0)
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 1)
        self.assert_old_preserved()

    def test_explicit_candidate_id_does_not_authorize_switching_the_file(self):
        self.mode = "reject"
        with self.assertRaises(TransferFailed):
            self.run_replace()
        candidate = self.candidate()
        with self.assertRaisesRegex(TransferNotReady, "原文件"):
            self.tr.transfer(
                *self.work.args, self.new_share, transfer_id=candidate["id"], selected_fid="other"
            )
        self.assertEqual(self.candidate(), candidate)
        self.assertEqual(self.submit_count, 1)
        self.assert_old_preserved()

    def test_missing_receipt_cannot_archive_a_committed_journal_or_report_ready(self):
        self.delete_remote.return_value = False
        self.assertTrue(self.run_replace()["cleanup_pending"])
        journal = replacement_journal.read(self.work)
        self.assertEqual(journal["phase"], "committed")
        self.delete_remote.reset_mock()
        with db._conn() as con:
            con.execute("DELETE FROM replacement_commits WHERE candidate_id=?", (journal["candidate_id"],))
        for fid in (self.req.selected_fid, "another"):
            self.req.selected_fid = fid
            with self.assertRaisesRegex(replacement_journal.ReplacementUnavailable, "收据"):
                self.run_replace()
            self.assertEqual(replacement_journal.read(self.work), journal)
        self.assertEqual(self.submit_count, 1)
        self.delete_remote.assert_not_called()

    def test_explicit_file_never_falls_back_to_ranked_first_or_duplicate(self):
        a = {"share": {"fid": "hdr"}}
        b = {"share": {"fid": "sdr"}}
        for matches, expected in (([a, b], b), ([a], None), ([a, b, b], None)):
            with patch.object(self.tr, "match_share_videos", return_value=matches):
                choice = self.tr.select_share_video([], self.work.title, 1, 1, selected_fid="sdr")
                self.assertIs(choice, expected)

    def test_empty_activation_paths_rejects_before_cloud_save(self):
        with patch.object(strm_manager,'activation_paths',return_value=[]):
            with self.assertRaises(replacement_journal.ReplacementUnavailable):self.run_replace()
        self.assert_old_preserved()
        self.assertEqual(self.submit_count,0)
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM transfers').fetchone()[0],1)

    def test_selected_fid_rejection_changes_no_old_state_or_candidate(self):
        self.req.selected_fid='not-in-enumeration'
        with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:self.run_replace()
        self.assertEqual(caught.exception.status,422)
        self.assert_old_preserved()
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM transfers').fetchone()[0],1)
        self.assertEqual(self.submit_count,0)

    def test_variety_replacement_uses_formal_episode_context_at_both_gates(self):
        name = '2026.11.24_第6期上_4K.mp4'
        self.files[0].update(file_name=name, relative_path='换源剧 (2026)/Season 01/'+name)
        work_directory = self.path.parent.parent
        (work_directory/'tvshow.nfo').write_text(
            '<tvshow><title>换源剧</title><year>2026</year><tmdbid>42</tmdbid></tvshow>')
        metadata = self.path.with_suffix('.nfo')
        metadata.write_text('<episodedetails><title>第6期上</title><season>1</season>'
                            '<episode>1</episode><aired>2026-11-24</aired></episodedetails>')
        with patch.object(self.tr, 'inspect_share_video', wraps=self.tr.inspect_share_video) as inspect:
            result = self.run_replace()
        self.assertEqual(inspect.call_args.kwargs['work_context'].tmdb_id, 42)
        self.assertEqual(self.submit_count, 1)
        self.assertEqual(self.candidate()['status'], 'done')
        self.assertEqual(result['transfer_id'], self.candidate()['id'])

    def test_save_rejection_keeps_old_and_candidate_is_a_separate_row(self):
        self.mode='reject'
        with self.assertRaises(TransferFailed):self.run_replace()
        self.assert_old_preserved()
        candidate=self.candidate()
        self.assertEqual(candidate['status'],'failed')
        self.assertEqual(candidate['share_url'],self.new_share)
        self.assertNotEqual(candidate['id'],self.old_id)
        self.assertIsNone(candidate['save_started_at'])

    def test_unknown_save_resumes_original_candidate_without_second_submit(self):
        self.mode='unknown'
        with self.assertRaises(TimeoutError):self.run_replace()
        self.assert_old_preserved()
        candidate=self.candidate()
        self.assertIsNotNone(candidate['save_started_at'])
        self.assertIn('/vod_',candidate['save_target'])
        self.assertEqual(self.submit_count,1)
        self.mode='success'
        result=self.run_replace()
        self.assertEqual(result['transfer_id'],candidate['id'])
        self.assertEqual(self.submit_count,1)
        self.assertEqual(self.candidate()['status'],'done')

    def test_magic_unknown_preserves_old_and_exact_candidate_intent(self):
        self.files[0]['file_name']='换源剧.S01E01.2160p.HDR10.国语.dat'
        self.files[0]['relative_path']='换源剧 (2026)/'+self.files[0]['file_name']
        with patch.object(self.tr,'sniff_and_fix_file',return_value=None):
            with self.assertRaises(TransferNotReady):self.run_replace()
        self.assert_old_preserved()
        candidate=self.candidate()
        self.assertEqual(candidate['status'],'failed')
        self.assertIsNotNone(candidate['save_started_at'])
        self.assertEqual(candidate['save_file_fid'],'saved-file')

    def test_readiness_failure_retains_old_and_retry_reuses_saved_candidate(self):
        self.ready.return_value=False
        with self.assertRaises(playback_outcome.PlaybackUnavailable):self.run_replace()
        self.assert_old_preserved()
        candidate=self.candidate()
        self.assertTrue(candidate['remote_path'])
        self.assertEqual(candidate['status'],'failed')
        self.assertEqual(self.submit_count,1)
        self.ready.return_value=True
        result=self.run_replace()
        self.assertEqual(result['transfer_id'],candidate['id'])
        self.assertEqual(self.submit_count,1)

    def test_newer_entry_during_save_is_never_overwritten(self):
        newer = self.url(config.QUARK_VOD_ROOT + "/vod_newer/other.mkv")
        self.tr.drive.wait_task.side_effect = lambda _: self.path.write_text(newer)
        finish = Mock()
        with self.assertRaises(replacement_journal.ReplacementUnavailable):
            self.run_replace(finish)
        finish.assert_not_called()
        self.assertEqual(self.path.read_text(), newer)
        self.assertEqual(self.candidate()["status"], "failed")
        self.assertEqual(db.find_done_transfer(*self.work.args)["id"], self.old_id)
        self.assertEqual(self.submit_count, 1)
        self.delete_remote.assert_not_called()

    def test_original_changed_during_activation_rolls_back_without_retirement(self):
        def changed(work, tid, remote, **options):
            self.runtime.finish(work, tid, remote, **options)
            history.seed(*work.args, row_id=self.old_id, error="concurrent change")

        with self.assertRaises(replacement_journal.ReplacementUnavailable):
            self.run_replace(changed)
        self.assertEqual(db.get_transfer_by_id(self.old_id)["error"], "concurrent change")
        self.assertEqual(self.path.read_text(), self.old_text)
        self.assertIsNone(db._conn().execute("SELECT 1 FROM replacement_commits").fetchone())
        self.delete_remote.assert_not_called()

    def test_same_remote_manual_route_is_neither_publication_nor_rollback_authority(self):
        def changed(work, tid, remote, **options):
            self.runtime.finish(work, tid, remote, **options)
            self.path.write_text(self.path.read_text().strip() + "&manual=1")

        with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:
            self.run_replace(changed)
        self.assertEqual(caught.exception.code, "rollback_failed")
        self.assertTrue(self.path.read_text().endswith("&manual=1"))
        self.assertIsNone(db.replacement_receipt(self.candidate()["id"]))
        self.assertEqual(replacement_journal.read(self.work)["phase"], "activating")
        self.delete_remote.assert_not_called()
        self.assertEqual(self.submit_count, 1)

    def test_activation_failure_after_partial_write_restores_old_entry(self):
        activate=strm_activation.activate
        def partial(*args,**kwargs):
            activate(*args,**kwargs)
            raise OSError('fixture post-write activation failure')
        with patch.object(strm_activation,'activate',side_effect=partial):
            with self.assertRaises(playback_outcome.PlaybackUnavailable):self.run_replace()
        self.assert_old_preserved()
        self.assertEqual(self.candidate()['status'],'failed')
        self.assertEqual(self.submit_count,1)

    def test_success_commits_new_audit_and_strm_before_exact_old_leaf_delete(self):
        observed=[]
        def delete(remote):
            self.assertEqual(remote,self.old_remote)
            self.assertFalse(db.is_dead_source(self.old_share))
            self.assertEqual(db.get_source_audit(*self.work.args)['best_share_url'],self.new_share)
            candidate=self.candidate()
            self.assertEqual(candidate['status'],'done')
            self.assertEqual(strm_manager.parse_live_remote_path(self.path.read_text().strip()),
                             candidate['remote_path'])
            receipt=db._conn().execute(
                'SELECT old_transfer_id,committed_at FROM replacement_commits WHERE candidate_id=?',
                (candidate['id'],)).fetchone()
            self.assertEqual(receipt['old_transfer_id'],self.old_id)
            self.assertGreater(receipt['committed_at'],0)
            observed.append(remote)
            return True
        self.delete_remote.side_effect=delete
        result=self.run_replace()
        self.assertTrue(result['ok'])
        self.assertFalse(result['cleanup_pending'])
        self.assertEqual(observed,[self.old_remote])
        self.assertEqual(db.get_transfer_by_id(self.old_id)['status'],'cleaned')
        self.assertIsNone(db.get_transfer_by_id(self.old_id)['remote_path'])
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM dead_sources').fetchone()[0],0)
        self.assertFalse(replacement_journal.path_for(self.work).exists())

    def test_delete_failure_keeps_new_live_and_retry_only_retires_old(self):
        self.delete_remote.side_effect=OSError('fixture delete unavailable')
        result=self.run_replace()
        self.assertTrue(result['ok'])
        self.assertTrue(result['cleanup_pending'])
        candidate=self.candidate()
        self.assertEqual(candidate['status'],'done')
        self.assertEqual(strm_manager.parse_live_remote_path(self.path.read_text().strip()),candidate['remote_path'])
        self.assertEqual(db.get_transfer_by_id(self.old_id)['remote_path'],self.old_remote)
        self.assertTrue(replacement_journal.path_for(self.work).exists())
        self.delete_remote.side_effect=None
        finish=Mock(side_effect=AssertionError('committed replacement must not reactivate'))
        result=self.run_replace(finish=finish)
        self.assertFalse(result['cleanup_pending'])
        finish.assert_not_called()
        self.assertEqual(self.submit_count,1)
        self.assertEqual(self.delete_remote.call_args_list[0].args,(self.old_remote,))
        self.assertEqual(self.delete_remote.call_args_list[1].args,(self.old_remote,))

    def test_confirmed_delete_then_sqlite_failure_retries_only_retirement(self):
        with patch.object(db.TransferLedger, "retire_deleted", side_effect=sqlite3.OperationalError):
            result = self.run_replace()
        self.assertTrue(result["cleanup_pending"])
        self.assertEqual(db.get_transfer_by_id(self.old_id)["status"], "done")
        state = replacement_journal.read(self.work)
        self.assertEqual(state["deleted_row"], replacement_journal.row_digest(self.old_row))
        self.assertEqual(state["phase"], "committed")
        db.close()
        # An eventually consistent listing may still contain the old object.
        with patch.object(self.tr.drive, "list_folder", side_effect=AssertionError("no cloud retry")):
            self.assertFalse(self.run_replace()["cleanup_pending"])
        self.delete_remote.assert_called_once_with(self.old_remote)
        self.assertEqual(self.submit_count, 1)
        self.assertEqual(db.get_transfer_by_id(self.old_id)["status"], "cleaned")
        self.assertEqual(db.get_transfer(*self.work.args)["id"], result["transfer_id"])
        self.assertEqual(db._conn().execute(
            "SELECT cleaned FROM cleanup_queue WHERE transfer_id=?", (self.old_id,)
        ).fetchone()[0], 1)
        self.assertIsNone(replacement_journal.read(self.work))

    def test_lost_delete_reply_needs_same_parent_and_authoritative_absence(self):
        directory, name = drive_owners._location(self.old_id)
        from quark_vod.engine.drives.drive_protocol import destination_digest
        parent = self.old_remote.rsplit("/", 1)[0]
        binding = Path(directory) / name
        owner = json.loads(binding.read_text())
        owner["destination"] = destination_digest(parent, parent)
        binding.write_text(json.dumps(owner))
        self.delete_remote.side_effect = SystemExit("lost delete reply")
        with self.assertRaises(SystemExit):
            self.run_replace()
        db.close()
        state = replacement_journal.read(self.work)
        self.assertIn("retiring_row", state)
        self.assertNotIn("deleted_row", state)
        self.tr.drive.list_folder.side_effect = lambda *_: []
        with patch.object(self.tr.drive, "folder_id", return_value="other-parent"):
            self.assertTrue(self.run_replace()["cleanup_pending"])
        self.assertEqual(db.get_transfer_by_id(self.old_id)["status"], "done")
        self.assertFalse(self.run_replace()["cleanup_pending"])
        self.assertEqual(db.get_transfer_by_id(self.old_id)["status"], "cleaned")
        self.delete_remote.assert_called_once()
        self.assertEqual(self.submit_count, 1)

    def test_entry_change_during_last_native_listing_blocks_old_leaf_removal(self):
        before = self.old_text
        observations = []

        def change_entry(parent, **kwargs):
            listing = self.cloud_listing(parent, **kwargs)
            if parent == self.old_remote.rsplit("/", 1)[0]:
                observations.append(parent)
                if len(observations) == 2:
                    self.path.write_text(before)
            return listing

        self.tr.drive.list_folder.side_effect = change_entry
        self.assertTrue(self.run_replace()["cleanup_pending"])
        self.assertEqual(len(observations), 2)
        self.assertEqual(self.path.read_text(), before)
        self.delete_remote.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(self.old_id)["status"], "done")

    def test_failed_restore_keeps_activating_and_retries_without_another_save(self):
        activate = strm_activation.activate

        def activated(*args, **kwargs):
            activate(*args, **kwargs)
            raise OSError("after activation")

        with (
            patch.object(strm_activation, "activate", side_effect=activated),
            patch.object(replacement, "_restore_locked", side_effect=OSError("restore failed")),
            self.assertRaisesRegex(OSError, "restore failed"),
        ):
            self.run_replace()
        db.close()
        self.assertEqual(replacement_journal.read(self.work)["phase"], "activating")
        self.assertEqual(db.find_done_transfer(*self.work.args)["id"], self.old_id)
        self.delete_remote.assert_not_called()
        self.assertFalse(self.run_replace()["cleanup_pending"])
        self.assertEqual(self.submit_count, 1)

    def test_probe_runs_without_strm_or_sqlite_write_lock_and_rechecks_entry(self):
        changed = self.url(config.QUARK_VOD_ROOT + "/vod_other/other.mkv")
        observed = []

        def probe(*args, **options):
            observed.append((db._conn().in_transaction,
                             any(key.startswith("strm:") for key in coordination._local.held)))
            self.path.write_text(changed)
            return True

        self.ready.side_effect = probe
        with self.assertRaises(replacement_journal.ReplacementUnavailable):
            self.run_replace()
        self.assertEqual(observed, [(False, False)])
        self.assertEqual(self.path.read_text(), changed)
        self.assertIsNone(db.replacement_receipt(self.candidate()["id"]))
        self.delete_remote.assert_not_called()

    def test_cleaned_replacement_never_resurrects_replaced_old_transfer(self):
        self.delete_remote.side_effect = OSError('fixture delete unavailable')
        self.assertTrue(self.run_replace()['cleanup_pending'])
        candidate = self.candidate()
        self.assertEqual(db.get_transfer_by_id(self.old_id)['status'], 'done')
        with db._conn() as con:
            con.execute("UPDATE transfers SET status='cleaned',remote_path=NULL WHERE id=?", (candidate['id'],))
        self.assertIsNone(db.find_done_transfer(*self.work.args))

    def test_season_replacement_bans_old_share(self):
        self.req.apply_season = True
        with patch.object(replacement, '_apply_season_hint'):
            result = self.run_replace()
        self.assertTrue(result['ok'])
        self.assertTrue(db.is_dead_source(self.old_share))

    def test_quality_upgrade_replacement_never_bans_working_old_share(self):
        self.req.apply_season = True
        self.req.reason = 'quality_upgrade'
        with patch.object(replacement, '_apply_season_hint'):
            result = self.run_replace()
        self.assertTrue(result['ok'])
        self.assertFalse(db.is_dead_source(self.old_share))

    def test_auto_upgrade_rejects_a_stale_saved_id_before_submitting(self):
        self.req.reason = 'quality_upgrade'
        self.req.expected_saved_id = self.old_id + 500
        with self.assertRaisesRegex(replacement_journal.ReplacementUnavailable, '原画质登记已变化'):
            self.run_replace()
        self.assertEqual(self.submit_count, 0)
        self.assertEqual(self.path.read_text(), self.old_text)

    def test_auto_upgrade_rechecks_protection_after_probe_before_publication(self):
        from quark_vod.infrastructure.library import protection

        self.req.reason = 'quality_upgrade'
        self.req.expected_saved_id = self.old_id
        protected = {self.work.title}

        def probe(*args, **kwargs):
            protected.clear()
            return True

        self.ready.side_effect = probe
        with patch.object(protection, 'pruning_titles', return_value=protected):
            with self.assertRaisesRegex(replacement_journal.ReplacementUnavailable, '作品保护或版本偏好已变化'):
                self.run_replace()
        self.assertEqual(self.submit_count, 1)
        self.assertEqual(self.path.read_text(), self.old_text)
        self.assertEqual(db.find_done_transfer(*self.work.args)['id'], self.old_id)
        self.assertIsNone(db.replacement_receipt(self.candidate()['id']))
        self.delete_remote.assert_not_called()

    def test_movie_replacement_still_bans_bad_old_share(self):
        movie_work = Work('电影', '换源电影 (2026)', 0, 0)
        movie_dir = Path(config.CINEMA2_DIR) / movie_work.cat / movie_work.title
        movie_dir.mkdir(parents=True, exist_ok=True)
        movie_strm = movie_dir / f'{movie_work.title}.strm'
        old_remote = f'{config.QUARK_VOD_ROOT}/old/movie.mkv'
        movie_strm.write_text(self.url(old_remote))
        db.save_strm_map(*movie_work.args, str(movie_strm))
        old_id = history.seed(
            *movie_work.args, status='done', remote_path=old_remote,
            file_size=2 * 1024**3, share_url=self.old_share,
        )
        drive_owners.bind(old_id, self.tr)
        drive_owners.remember_file(old_id, self.tr, old_remote,
                                   {'fid': f'old-{old_id}', 'size': 2 * 1024**3})
        self.files = [{'fid': 'movie-new', 'file_name': '换源电影.2026.2160p.mkv',
                       'relative_path': '换源电影 (2026)/换源电影.2026.2160p.mkv',
                       'size': 4 * 1024**3, 'duration': 6000, 'dir': False}]
        self.req = SimpleNamespace(
            cat=movie_work.cat, title=movie_work.title, season=0, episode=0,
            variant='', share_url=self.new_share, selected_fid='movie-new',
            reason='corrupted', apply_season=False,
        )
        result = self.run_replace()
        self.assertTrue(result['ok'])
        self.assertTrue(db.is_dead_source(self.old_share))

    def test_cleanup_retry_retains_old_leaf_if_entry_no_longer_confirms_candidate(self):
        self.delete_remote.side_effect=OSError('fixture delete unavailable')
        first=self.run_replace()
        self.assertTrue(first['cleanup_pending'])
        # A later repair/manual edit removed the new live route. Do not destroy
        # the remaining old recovery object based only on an earlier commit.
        pending=strm_manager.pending_prefix()+'?cat=欧美剧集&t=换源剧+(2026)&s=1&e=1'
        self.path.write_text(pending)
        self.delete_remote.reset_mock(side_effect=True)
        result=self.run_replace()
        self.assertTrue(result['cleanup_pending'])
        self.assertEqual(self.path.read_text(),pending)
        self.assertEqual(db.get_transfer_by_id(self.old_id)['remote_path'],self.old_remote)
        self.delete_remote.assert_not_called()
        self.assertEqual(self.submit_count,1)

    def test_staged_candidate_is_not_a_done_source_before_activation(self):
        def verify_then_finish(work, tid, remote, **options):
            self.assertNotEqual(tid,self.old_id)
            self.assertEqual(db.get_transfer_by_id(tid)['status'],'found')
            self.assertEqual(db.find_done_transfer(*work.args,**work.options)['id'],self.old_id)
            self.assertEqual(self.path.read_text(),self.old_text)
            return self.runtime.finish(work, tid, remote, **options)
        self.assertTrue(self.run_replace(finish=verify_then_finish)['ok'])

    def test_unconfirmed_false_delete_keeps_cleanup_pending(self):
        self.delete_remote.return_value=False
        result=self.run_replace()
        self.assertTrue(result['cleanup_pending'])
        self.assertEqual(db.get_transfer_by_id(self.old_id)['remote_path'],self.old_remote)
        self.assertEqual(self.candidate()['status'],'done')
        self.assertTrue(replacement_journal.path_for(self.work).exists())

    def test_same_share_different_file_switches_without_banning_entire_share(self):
        self.req.share_url=self.old_share
        result=self.run_replace()
        self.assertTrue(result['ok'])
        self.assertFalse(result['cleanup_pending'])
        self.assertFalse(db.is_dead_source(self.old_share))
        self.assertEqual(self.candidate()['share_url'],self.old_share)
        self.delete_remote.assert_called_once_with(self.old_remote)
        self.assertEqual(db.get_source_audit(*self.work.args)['best_share_url'],self.old_share)

    def test_single_episode_replacement_does_not_ban_old_share(self):
        self.req.apply_season = False
        result = self.run_replace()
        self.assertTrue(result['ok'])
        self.assertFalse(db.is_dead_source(self.old_share))
        with self.assertRaises(replacement_journal.ReplacementUnavailable):
            self.run_replace()
        self.assertEqual(self.submit_count,1)

    def test_terminal_empty_failure_can_choose_another_share(self):
        self.mode='reject'
        with self.assertRaises(TransferFailed):self.run_replace()
        failed=self.candidate()
        self.assert_old_preserved()
        self.req.share_url='https://pan.quark.cn/s/third123'
        self.mode='success'
        result=self.run_replace()
        self.assertTrue(result['ok'])
        self.assertNotIn(result['transfer_id'],(self.old_id,failed['id']))
        self.assertEqual(db.get_transfer_by_id(failed['id'])['status'],'failed')
        self.assertEqual(db.get_transfer_by_id(result['transfer_id'])['share_url'],self.req.share_url)
        self.assertEqual(self.submit_count,2)

    def test_unknown_save_cannot_switch_candidates_or_submit_again(self):
        self.mode='unknown'
        with self.assertRaises(TimeoutError):self.run_replace()
        candidate=self.candidate()
        self.req.share_url='https://pan.quark.cn/s/third123'
        with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:self.run_replace()
        self.assertEqual(caught.exception.code,'replacement_in_progress')
        self.assertEqual(self.candidate()['id'],candidate['id'])
        self.assertEqual(self.submit_count,1)
        self.assert_old_preserved()

    def test_process_exit_after_activation_retries_existing_candidate_without_resave(self):
        def interrupted(work, tid, remote, **options):
            self.runtime.finish(work, tid, remote, **options)
            raise SystemExit('fixture process exit before source commit')
        with self.assertRaises(SystemExit):self.run_replace(finish=interrupted)
        candidate=self.candidate()
        self.assertEqual(dict(db.get_source_audit(*self.work.args)),self.old_audit)
        self.assertFalse(db.is_dead_source(self.old_share))
        self.assertEqual(db.get_transfer_by_id(self.old_id)['remote_path'],self.old_remote)
        self.delete_remote.assert_not_called()
        state=json.loads(replacement_journal.path_for(self.work).read_text())
        self.assertEqual(state['phase'],'activating')
        self.assertIsNone(db._conn().execute('SELECT 1 FROM replacement_commits WHERE candidate_id=?',
                                            (candidate['id'],)).fetchone())
        result=self.run_replace()
        self.assertEqual(result['transfer_id'],candidate['id'])
        self.assertFalse(result['cleanup_pending'])
        self.assertEqual(self.submit_count,1)

    def test_same_share_exit_before_commit_does_not_treat_old_audit_as_commit_proof(self):
        self.req.share_url=self.old_share
        def interrupted(work, tid, remote, **options):
            self.runtime.finish(work, tid, remote, **options)
            raise SystemExit('fixture same-share exit before source commit')
        with self.assertRaises(SystemExit):self.run_replace(finish=interrupted)
        candidate=self.candidate()
        self.assertEqual(db.get_source_audit(*self.work.args)['check_status'],'valid_hd')
        result=self.run_replace()
        self.assertEqual(result['transfer_id'],candidate['id'])
        self.assertEqual(db.get_source_audit(*self.work.args)['check_status'],'selected_file')
        self.assertFalse(db.is_dead_source(self.old_share))
        self.assertEqual(self.submit_count,1)

    def test_same_share_previous_selected_file_audit_is_not_this_candidate_commit(self):
        self.req.share_url=self.old_share
        db.save_source_audit(*self.work.args,True,False,self.old_share,'旧手选文件','selected_file')
        def interrupted(work, tid, remote, **options):
            self.runtime.finish(work, tid, remote, **options)
            raise SystemExit('fixture second same-share selection exits before commit')
        with self.assertRaises(SystemExit):self.run_replace(finish=interrupted)
        finish=Mock(wraps=self.runtime.finish)
        result=self.run_replace(finish=finish)
        self.assertTrue(result['ok'])
        finish.assert_called_once()
        self.assertEqual(db.get_source_audit(*self.work.args)['best_share_title'],'')
        self.assertEqual(self.submit_count,1)

    def test_sqlite_publish_failure_rolls_back_receipt_audit_and_restores_strm(self):
        with db._conn() as con:
            # Fail after the staged audit write, inside the real publish transaction.
            con.execute("CREATE TRIGGER reject_replacement_receipt BEFORE INSERT ON replacement_commits "
                        "BEGIN SELECT RAISE(ABORT,'fixture publish failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.run_replace()
        self.assert_old_preserved()
        candidate=self.candidate()
        self.assertEqual(candidate['status'],'failed')
        self.assertIsNone(db._conn().execute('SELECT 1 FROM replacement_commits WHERE candidate_id=?',
                                            (candidate['id'],)).fetchone())
        with db._conn() as con:con.execute('DROP TRIGGER reject_replacement_receipt')
        result=self.run_replace()
        self.assertEqual(result['transfer_id'],candidate['id'])
        self.assertEqual(self.submit_count,1)
        receipt=db._conn().execute('SELECT old_transfer_id FROM replacement_commits WHERE candidate_id=?',
                                  (candidate['id'],)).fetchone()
        self.assertEqual(receipt['old_transfer_id'],self.old_id)
        self.assertFalse(db.is_dead_source(self.old_share))

    def test_entry_lock_exit_failure_after_publish_keeps_new_entry(self):
        entry_locks = replacement._entry_locks
        phases = []

        @contextmanager
        def fail_on_exit(state):
            with entry_locks(state):
                yield
                phases.append(state["phase"])
            raise OSError("entry lock release failed")

        with (
            patch.object(replacement, "_entry_locks", fail_on_exit),
            patch.object(replacement, "_restore", wraps=replacement._restore) as restore,
            patch.object(db.TransferLedger, "record_failure", autospec=True) as fail,
            self.assertRaisesRegex(OSError, "entry lock release failed"),
        ):
            self.run_replace()
        self.assertEqual(phases, ["committed"])
        restore.assert_not_called()
        fail.assert_not_called()
        self.assertEqual(replacement_journal.read(self.work)["phase"], "committed")
        self.assert_published_retry()

    def test_receipt_prevents_rollback_when_publish_raises_after_commit_and_journal_fails(self):
        publish, write = replacement._publish, replacement_journal.write
        phases = []

        def lose_reply(*args):
            publish(*args)
            raise RuntimeError("publish reply lost")

        def fail_committed_write(work, state, **options):
            phases.append(state["phase"])
            if state["phase"] == "committed":
                raise OSError("journal unavailable")
            write(work, state, **options)

        with (
            patch.object(replacement, "_publish", side_effect=lose_reply),
            patch.object(replacement_journal, "write", side_effect=fail_committed_write),
            patch.object(replacement, "_restore", wraps=replacement._restore) as restore,
            patch.object(db.TransferLedger, "record_failure", autospec=True) as fail,
            self.assertRaisesRegex(RuntimeError, "publish reply lost"),
        ):
            self.run_replace()
        restore.assert_not_called()
        fail.assert_not_called()
        self.assertEqual(phases, ["preparing", "activating", "committed"])
        self.assertEqual(replacement_journal.read(self.work)["phase"], "activating")
        self.assert_published_retry()

    def test_process_exit_after_sqlite_commit_recognizes_committed_candidate(self):
        write=replacement_journal.write
        def interrupted(work, state, **options):
            if state['phase']=='committed':
                raise OSError('fixture journal fsync failed after sqlite commit')
            return write(work, state, **options)
        with patch.object(replacement_journal,'write',side_effect=interrupted):
            with self.assertRaises(OSError):self.run_replace()
        self.assert_published_retry()

    def assert_published_retry(self):
        candidate=self.candidate()
        self.assertEqual(candidate['status'],'done')
        self.assertEqual(strm_manager.parse_live_remote_path(self.path.read_text().strip()),
                         candidate["remote_path"])
        self.assertIsNotNone(db._conn().execute('SELECT 1 FROM replacement_commits WHERE candidate_id=?',
                                               (candidate['id'],)).fetchone())
        self.assertEqual(db.get_source_audit(*self.work.args)['best_share_url'],self.new_share)
        self.assertFalse(db.is_dead_source(self.old_share))
        self.assertEqual(db.get_transfer_by_id(self.old_id)['remote_path'],self.old_remote)
        self.delete_remote.assert_not_called()
        finish=Mock(side_effect=AssertionError('committed operation cannot reactivate or resave'))
        result=self.run_replace(finish=finish)
        self.assertEqual(result['transfer_id'],candidate['id'])
        self.assertFalse(result['cleanup_pending'])
        finish.assert_not_called()
        self.assertEqual(self.submit_count,1)

    def test_hdr_replacement_does_not_change_default_or_dubbed(self):
        for variant in ('hdr','dubbed'):
            strm_manager.ensure_variant(*self.work.args,variant)
            remote=config.QUARK_VOD_ROOT+'/vod_old_'+variant+'/video.mkv'
            tid=history.saved(*self.work.args,remote,1024,db.now()+86400,variant=variant)
            drive_owners.bind(tid, self.tr)
            drive_owners.remember_file(tid, self.tr, remote, {"fid": f"old-{tid}", "size": 1024})
            history.seed(*self.work.args,variant=variant,share_url=self.old_share)
            strm_activation.activate(*self.work.args,self.url(remote),variant=variant)
            db.save_source_audit(*self.work.args,True,False,self.old_share,'旧片源','valid_hd',variant=variant)
        dubbed=dict(db.get_transfer(*self.work.args,variant='dubbed'))
        dubbed_path=Path(db.get_strm_path(*self.work.args,variant='dubbed'))
        dubbed_text=dubbed_path.read_text()
        hdr_old=dict(db.get_transfer(*self.work.args,variant='hdr'))
        self.req.variant='hdr'
        result=self.run_replace()
        self.assertTrue(result['ok'])
        self.assertEqual(dict(db.get_transfer_by_id(self.old_id)),self.old_row)
        self.assertEqual(self.path.read_text(),self.old_text)
        self.assertEqual(dict(db.get_source_audit(*self.work.args)),self.old_audit)
        self.assertEqual(dict(db.get_transfer_by_id(dubbed['id'])),dubbed)
        self.assertEqual(dubbed_path.read_text(),dubbed_text)
        self.delete_remote.assert_called_once_with(hdr_old['remote_path'])
        self.assertEqual(db.get_source_audit(*self.work.args,variant='hdr')['best_share_url'],self.new_share)

    def test_fixed_row_updates_reject_another_work_or_variant_and_preserve_old(self):
        candidate=history.insert(*self.work.args,share_url=self.new_share)
        other=Work(self.work.cat,'另一部剧 (2026)',1,1)
        before=dict(db.get_transfer_by_id(candidate))
        with self.assertRaises(ValueError):
            db.transfers().start_save(
                other, before, "/wrong", 1024, play_path="/wrong", preserved_id=None
            )
        with self.assertRaises(ValueError):
            hdr = Work(*self.work.args, variant="hdr")
            db.transfers().confirm(hdr, before, TargetReadback("/wrong", 1024, "fixture"), 99, staged=True)
        with self.assertRaises(ValueError):
            self.tr.transfer(*other.args,self.new_share,transfer_id=candidate)
        self.assertEqual(dict(db.get_transfer_by_id(candidate)),before)
        self.assert_old_preserved()
        self.assertEqual(self.submit_count,0)

def tearDownModule():
    db.close()
    BOOT.cleanup()

if __name__=='__main__':unittest.main(verbosity=2)
