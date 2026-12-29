"""Offline regressions for drive-scoped missing-object reconciliation."""
from contextlib import ExitStack, nullcontext
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.workers.maintenance import selfheal
from quark_vod.engine.drives.drive_protocol import DrivePaths
from quark_vod.domain.shares import UnsupportedDriveError


class SyntheticService:
    def __init__(self, drive_id, root, play_root):
        self.drive_id = drive_id
        self.paths = DrivePaths(root, root, play_root, play_root)
        self.remote_exists = Mock(return_value=True)


class MultiDriveSelfhealTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("CREATE TABLE cleanup_queue (transfer_id INTEGER, cleaned INTEGER)")
        self.connection.execute(
            "CREATE TABLE replacement_commits (candidate_id INTEGER PRIMARY KEY, old_transfer_id INTEGER)"
        )
        self.connection.execute(
            "CREATE TABLE transfers (id INTEGER PRIMARY KEY,pan_type TEXT,"
            "remote_path TEXT,status TEXT,error TEXT,updated_at INTEGER)"
        )
        self.services = {
            "quark": SyntheticService("quark", "/quark/write", "/quark/play"),
            "demo": SyntheticService("demo", "/demo/write", "/demo/play"),
        }
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.addCleanup(self.connection.close)
        self.patches.enter_context(patch.object(selfheal.db, "_conn", return_value=self.connection))
        self.patches.enter_context(patch.object(selfheal.db, "now", return_value=123))
        self.patches.enter_context(patch.object(selfheal, "maintenance_window", side_effect=nullcontext))
        self.patches.enter_context(patch.object(selfheal, "_iter_live_strms", return_value=[]))
        self.patches.enter_context(patch.object(
            selfheal.DriveSession, "for_row", side_effect=self.driver_for_row))

    def driver_for_row(self, row, *_args, **_kwargs):
        drive_id = row["pan_type"] or "quark"
        if drive_id not in self.services:
            raise UnsupportedDriveError("synthetic unsupported owner")
        return self.services[drive_id]

    def row(self, ident, drive_id, path):
        self.connection.execute(
            "INSERT INTO transfers VALUES (?,?,?,'done',NULL,0)",
            (ident, drive_id, path))
        self.connection.commit()

    def status(self, ident):
        return self.connection.execute(
            "SELECT status FROM transfers WHERE id=?", (ident,)).fetchone()["status"]

    def test_missing_done_uses_persisted_drive_and_preserves_healthy_other_drive(self):
        self.row(1, None, "/quark/write/vod_same/video.mkv")
        self.row(2, "demo", "/demo/play/vod_same/video.mkv")
        self.services["demo"].remote_exists.return_value = False
        result = selfheal.scan_and_heal(verbose=False)
        self.assertEqual(result, (2, 1, 0, 0))
        self.assertEqual(self.status(1), "done")
        self.assertEqual(self.status(2), "cleaned")
        self.services["demo"].remote_exists.assert_called_with(
            "/demo/write/vod_same/video.mkv")

    def test_network_failure_is_unknown_and_keeps_done_record(self):
        self.row(1, "demo", "/demo/write/vod_same/video.mkv")
        self.services["demo"].remote_exists.side_effect = TimeoutError("synthetic timeout")
        self.assertEqual(selfheal.scan_and_heal(verbose=False), (1, 0, 0, 0))
        self.assertEqual(self.status(1), "done")

    def test_same_physical_alias_claimed_by_two_drives_is_not_checked_or_changed(self):
        self.services["demo"] = SyntheticService(
            "demo", "/quark/write", "/quark/play")
        remote = "/quark/write/vod_same/video.mkv"
        self.row(1, "quark", remote)
        self.row(2, "demo", remote)
        for service in self.services.values():
            service.remote_exists.return_value = False
        result = selfheal.scan_and_heal(verbose=False)
        self.assertEqual(result[1:3], (0, 0))
        self.assertGreaterEqual(result[3], 2)
        for service in self.services.values():
            service.remote_exists.assert_not_called()
        self.assertEqual((self.status(1), self.status(2)), ("done", "done"))

    def test_unknown_owner_claiming_same_path_blocks_known_drive(self):
        remote = "/quark/write/vod_same/video.mkv"
        self.row(1, "quark", remote)
        self.row(2, "future-drive", remote)
        self.services["quark"].remote_exists.return_value = False
        result = selfheal.scan_and_heal(verbose=False)
        self.assertEqual(result[1:3], (0, 0))
        self.services["quark"].remote_exists.assert_not_called()
        self.assertEqual((self.status(1), self.status(2)), ("done", "done"))
        self.assertEqual(selfheal.heal_remote(remote), 0)

    def test_scope_change_before_exclusive_recheck_preserves_new_owner(self):
        remote = "/demo/write/vod_same/video.mkv"
        self.row(1, "demo", remote)

        def changed(_path):
            self.connection.execute(
                "UPDATE transfers SET pan_type='future-drive' WHERE id=1")
            self.connection.commit()
            return False

        self.services["demo"].remote_exists.side_effect = changed
        result = selfheal.scan_and_heal(verbose=False)
        self.assertEqual(result[1], 1)
        self.assertGreaterEqual(result[3], 1)
        self.assertEqual(self.status(1), "done")

    def test_restore_failure_keeps_missing_done_state(self):
        remote = "/demo/write/vod_same/video.mkv"
        self.row(1, "demo", remote)
        self.services["demo"].remote_exists.return_value = False
        live = "http://fixture.invalid/d/demo/play/vod_same/video.mkv"
        with patch.object(selfheal, "_iter_live_strms",
                          return_value=[("/synthetic/movie.strm", remote)]), \
                patch.object(selfheal.strm_manager, "read_strm", return_value=live), \
                patch.object(selfheal.strm_manager, "parse_live_remote_path", return_value=remote), \
                patch.object(selfheal.strm_manager, "is_live", return_value=True), \
                patch.object(selfheal.strm_manager, "is_pending", return_value=False), \
                patch.object(selfheal.strm_manager, "parse_pending_params",
                             return_value={"cat": "电影", "title": "Synthetic",
                                           "season": 0, "episode": 0}), \
                patch.object(selfheal, "_pending_from_map", return_value="synthetic"), \
                patch.object(selfheal.os.path, "isfile", return_value=True), \
                patch.object(selfheal.strm_manager, "restore_pending", return_value=False):
            self.assertEqual(selfheal.scan_and_heal(verbose=False), (1, 1, 0, 1))
        self.assertEqual(self.status(1), "done")

    def test_invalidation_filters_drive_even_when_transfer_ids_are_supplied(self):
        remote = "/demo/write/vod_same/video.mkv"
        self.row(1, "demo", remote)
        self.row(2, "future-drive", remote)
        from quark_vod.domain.transfer_state import TransferConflict

        expected = self.connection.execute("SELECT * FROM transfers ORDER BY id").fetchall()
        ledger = selfheal.db.transfers()
        with self.assertRaises(TransferConflict):
            ledger.retire_missing(expected, drive_id="demo", paths=(remote,), references=[])
        self.assertEqual((self.status(1), self.status(2)), ("done", "done"))
        ledger.retire_missing(expected[:1], drive_id="demo", paths=(remote,), references=[])
        self.assertEqual((self.status(1), self.status(2)), ("cleaned", "done"))

    def test_unowned_live_path_is_not_assumed_to_be_quark(self):
        with patch.object(selfheal, "_iter_live_strms",
                          return_value=[("/synthetic/movie.strm", "/quark/write/vod_unknown/file.mkv")]):
            result = selfheal.scan_and_heal(verbose=False)
        self.assertEqual(result, (0, 0, 0, 1))
        self.services["quark"].remote_exists.assert_not_called()

    def test_same_name_directory_is_not_proof_of_missing_media(self):
        from quark_vod.engine.drives.drive_common import MountedDrive
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        from quark_vod.engine.transfer.transfer import TransferService
        from quark_vod.domain.transfer_errors import TransferNotReady

        for drive in (QuarkDrive(), MountedDrive({"write_mount": "/demo"})):
            with self.subTest(adapter=type(drive).__name__):
                service = TransferService(drive)
                path = service.paths.root + "/vod_same/video.mkv"
                drive.folder_id = Mock(return_value="parent")
                drive.list_folder = Mock(return_value=[
                    {"name": "video.mkv", "is_dir": True, "fid": "unknown-directory"}
                ])
                with self.assertRaises(TransferNotReady):
                    service.remote_exists(path)
                self.assertEqual(selfheal._remote_exists_batch(service, [path]), {path: True})

    def test_quark_reuses_shared_directory_reads(self):
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        from quark_vod.engine.transfer.transfer import TransferService
        service = TransferService(QuarkDrive())
        service.drive.folder_id = Mock(return_value="same")
        service.drive.list_folder = Mock(return_value=[
            {"name": "present.mkv", "is_dir": False, "fid": "file"}])
        root = config.QUARK_VOD_ROOT + "/vod_same/"
        result = selfheal._remote_exists_batch(
            service, [root + "present.mkv", root + "missing.mkv"])
        self.assertEqual(result, {
            root + "present.mkv": True, root + "missing.mkv": False})
        service.drive.folder_id.assert_called_once_with(root.rstrip("/"))
        service.drive.list_folder.assert_called_once_with("same")


if __name__ == "__main__":
    unittest.main()
