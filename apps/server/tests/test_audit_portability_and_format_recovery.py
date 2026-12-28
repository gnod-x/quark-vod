"""Regression tests for portable mount lookup and post-save media repair."""
import json
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

TMP = tempfile.TemporaryDirectory(prefix="vod-audit-portability-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_DATA_DIR=str(Path(TMP.name) / "data"),
                  VOD_CINEMA2_DIR=str(Path(TMP.name) / "cinema2"), AI_PARSE_ENABLED="0",
                  VOD_JELLYFIN_ENABLED="0", VOD_MAINTENANCE_ENABLED="1",
                  OPENLIST_PUBLIC="https://openlist.example/base")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.integrations.strm import strm_manager
from quark_vod.domain.identity import Work
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady


class AuditPortabilityAndRepairTests(unittest.TestCase):
    def test_quark_fid_uses_configured_mount_root(self):
        transfer = TransferService(QuarkDrive(None))
        transfer.drive.list_folder = Mock(side_effect=[
            [{"name": "vod", "fid": "vod-id", "is_dir": True}],
            [{"name": "work", "fid": "work-id", "is_dir": True}],
        ])
        with patch.object(config, "QUARK_MOUNT", "/cloud-drive"), \
             patch.object(config, "QUARK_VOD_ROOT", "/cloud-drive/vod"):
            self.assertEqual(transfer.drive.folder_id("/cloud-drive/vod/work"), "work-id")
            self.assertIsNone(transfer.drive.folder_id("/another-drive/vod/work"))
        self.assertEqual(transfer.drive.list_folder.call_count, 2)
        self.assertEqual(transfer.drive.list_folder.call_args_list[0].args, ("0",))

    def test_sniff_refreshes_parent_before_openlist_direct_url(self):
        storage = Mock()
        sequence = Mock()
        sequence.attach_mock(storage.refresh_path_tree, "refresh")
        sequence.attach_mock(storage.direct_url, "direct")
        storage.direct_url.return_value = "https://openlist.example/base/d/file"
        response = MagicMock()
        size = 60 * 1024 * 1024
        response.__enter__.return_value.status = 206
        response.__enter__.return_value.headers = {
            "Content-Type": "application/octet-stream",
            "Content-Range": f"bytes 0-63/{size}",
            "Content-Length": "64",
            "Content-Encoding": "identity",
        }
        response.__enter__.return_value.read.return_value = b"\x1aE\xdf\xa3" + b"0" * 60
        transfer = TransferService(QuarkDrive(storage))
        transfer.drive.rename_file = Mock(return_value=True)
        with patch("quark_vod.infrastructure.http.download_http.urlopen", return_value=response):
            fixed = transfer.sniff_and_fix_file(
                {"fid": "file-id", "name": "Fixture.mp3", "size": size},
                config.QUARK_VOD_ROOT + "/vod_fixture",
            )
        self.assertTrue(fixed["name"].endswith(".mkv"))
        calls = sequence.mock_calls
        self.assertLess(next(i for i, c in enumerate(calls) if c[0] == "refresh"),
                        next(i for i, c in enumerate(calls) if c[0] == "direct"))

    def test_resume_save_repairs_disguised_video_before_marking_done(self):
        transfer = TransferService(QuarkDrive(Mock()))
        transfer.drive.folder_id = Mock(return_value="slot-id")
        size = 80 * 1024 * 1024
        transfer.drive.list_folder = Mock(side_effect=[
            [{"name": "Fixture.mp3", "size": size, "is_dir": False, "fid": "saved-id"}],
            [{"name": "Fixture.mkv", "size": size, "is_dir": False, "fid": "saved-id"}],
        ])
        original = config.QUARK_VOD_ROOT + "/vod_fixture/Fixture.mp3"
        repaired = config.QUARK_VOD_ROOT + "/vod_fixture/Fixture.mkv"
        transfer.sniff_and_fix_file = Mock(return_value={
            "path": repaired, "name": "Fixture.mkv", "size": size, "fid": "saved-id"
        })
        work = Work("电影", "Fixture (2026)", 0, 0)
        original_id = history.seed(*work.args, status="saving", save_started_at=db.now(),
                                         save_target=original, file_size=size)
        tid, remote = transfer._resume_save(work, dict(db.get_transfer_by_id(original_id)))
        self.assertEqual(tid, original_id)
        transfer.sniff_and_fix_file.assert_called_once()
        self.assertEqual(transfer.drive.list_folder.call_count, 2)
        self.assertEqual(remote, repaired)
        row = db.get_transfer_by_id(tid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["remote_path"], repaired)
        self.assertIsNone(row["save_started_at"])

    def test_failed_sqlite_commit_after_rename_resumes_by_target_id_once(self):
        from quark_vod.engine.drives import drive_owners

        service = TransferService(QuarkDrive(Mock()))
        work = Work("电影", "Rename (2026)")
        slot = config.QUARK_VOD_ROOT + "/vod_repair"
        size = 1024 ** 3
        tid = history.seed(*work.args, status="saving", save_started_at=db.now(),
                                 save_target=slot + "/movie.dat", file_size=size)
        before = dict(db.get_transfer_by_id(tid))
        drive_owners.bind(tid, service)
        drive_owners.bind_destination(before, service, slot, "slot")
        service.drive.folder_id = Mock(return_value="slot")
        entry = dict(name="movie.dat", fid="destination", size=size, is_dir=False)
        service.drive.list_folder = Mock(side_effect=lambda _: [entry.copy()])
        service.drive.submit_save = Mock(side_effect=AssertionError("must not submit"))

        def rename(item, parent):
            entry["name"] = "movie.mkv"
            return dict(entry, path=parent + "/movie.mkv")

        service.sniff_and_fix_file = Mock(side_effect=rename)
        with db._conn() as con:
            con.execute("CREATE TRIGGER reject_expiry BEFORE INSERT ON cleanup_queue "
                        "BEGIN SELECT RAISE(ABORT,'fixture expiry failure'); END")
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                service._resume_save(work, before)
        finally:
            with db._conn() as con:
                con.execute("DROP TRIGGER reject_expiry")
        db.close()
        resume = dict(db.get_transfer_by_id(tid))
        self.assertEqual(resume["save_file_fid"], "destination")
        self.assertEqual(resume["save_target"], before["save_target"])
        self.assertEqual(service._resume_save(work, resume), (tid, slot + "/movie.mkv"))
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
        service.sniff_and_fix_file.assert_called_once()
        service.drive.submit_save.assert_not_called()
        self.assertEqual(db._conn().execute(
            "SELECT count(*) FROM cleanup_queue WHERE transfer_id=?", (tid,)).fetchone()[0], 1)

    def test_rename_receipt_cannot_publish_a_replaced_file(self):
        transfer = TransferService(QuarkDrive(Mock()))
        work = Work("电影", "Replaced (2026)", 0, 0)
        parent = config.QUARK_VOD_ROOT + "/vod_changed"
        item = {"name": "Film.mp3", "size": 80 * 1024**2, "fid": "first", "is_dir": False}
        target = parent + "/" + item["name"]
        tid = history.seed(*work.args, status="saving", save_started_at=db.now(),
                                 save_target=target, file_size=item["size"])
        transfer.drive.folder_id = Mock(return_value="original-parent")
        transfer.drive.list_folder = Mock(side_effect=[
            [item], [dict(item, name="Film.mkv", fid="different")],
        ])
        transfer.sniff_and_fix_file = Mock(return_value=dict(
            item, name="Film.mkv", path=parent + "/Film.mkv"))
        transfer.drive.submit_save = Mock(side_effect=AssertionError("resubmission"))
        with self.assertRaises(TransferNotReady):
            transfer._resume_save(work, dict(db.get_transfer_by_id(tid)))
        transfer.sniff_and_fix_file.assert_called_once()
        transfer.drive.submit_save.assert_not_called()
        row = db.get_transfer_by_id(tid)
        self.assertEqual((row["status"], row["save_target"], row["save_file_fid"]),
                         ("saving", target, "first"))
        self.assertIsNone(row["remote_path"])
        self.assertIsNone(db._conn().execute(
            "SELECT id FROM cleanup_queue WHERE transfer_id=?", (tid,)).fetchone())

    def test_openlist_strm_detection_uses_configured_origin_and_path(self):
        with patch.object(config, "OPENLIST_PUBLIC", "https://files.example:8443/openlist"), \
             patch.object(config, "OPENLIST_API", "http://api.example:5244"):
            self.assertTrue(strm_manager._is_configured_openlist_download(
                "https://files.example:8443/openlist/d/movie.mkv"))
            self.assertTrue(strm_manager._is_configured_openlist_download(
                "http://api.example:5244/d/movie.mkv"))
            self.assertFalse(strm_manager._is_configured_openlist_download(
                "https://files.example:8443/openlist-other/d/movie.mkv"))
            self.assertFalse(strm_manager._is_configured_openlist_download(
                "https://files.example:8444/openlist/d/movie.mkv"))

    def test_reasoning_effort_is_opt_in_for_compatible_endpoints(self):
        from quark_vod.engine.matching import name_parser
        class Reply:
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def read(self):
                return json.dumps({"choices": [{"message": {"content": json.dumps([
                    {"i": 0, "file_name": "S01E01.mkv", "episode": 1, "same": True, "confidence": 1}
                ])}}]}).encode()
        captured = []
        def capture(req, timeout):
            captured.append(json.loads(req.data))
            return Reply()
        for call in (lambda: name_parser._ask_model(["S01E01.mkv"], 1),):
            with patch.object(config, "AI_PARSE_BASE_URL", "https://model.example/v1"), \
                 patch.object(config, "AI_PARSE_MODEL", "test-model"), \
                 patch.object(config, "AI_PARSE_REASONING_EFFORT", ""), \
                 patch.object(config, "load_cliproxy_token", return_value=""), \
                 patch("quark_vod.infrastructure.http.api_http.urlopen", side_effect=capture):
                call()
        self.assertTrue(all("reasoning_effort" not in payload for payload in captured))


def tearDownModule():
    if hasattr(db._local, "conn"):
        db._local.conn.close()
        del db._local.conn
    TMP.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
