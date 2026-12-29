"""Offline tests for the narrow remote storage contract."""
import atexit
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
_TEST_BASE = tempfile.TemporaryDirectory(prefix="vod-quark-storage-")
atexit.register(_TEST_BASE.cleanup)
for key in tuple(os.environ):
    if key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_")):
        del os.environ[key]
os.environ.update(
    VOD_BASE_DIR=_TEST_BASE.name,
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    SELFHEAL_ENABLED="0",
    AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady


class FakeStore:
    def __init__(self):
        self.calls = []

    def mkdir(self, path):
        self.calls.append(("mkdir", path))
        return True

    def direct_url(self, path):
        self.calls.append(("direct_url", path))
        return "https://media.example/episode.mp4"

    def refresh_path_tree(self, path):
        self.calls.append(("refresh", path))
        return True

    def remove(self, path):
        self.calls.append(("remove", path))
        return True


class StorageContractTests(unittest.TestCase):
    def test_ambiguous_root_receipt_cannot_authorize_a_slot(self):
        store = FakeStore()
        store.mkdir = Mock(return_value={"accepted": False})
        drive = QuarkDrive(store)
        with patch.object(drive, "folder_id") as lookup, self.assertRaises(TransferFailed):
            drive.ensure_root()
        lookup.assert_not_called()
        self.assertFalse(drive.mkdir(config.QUARK_VOD_ROOT + "/vod_example"))

    def test_ambiguous_readiness_is_not_authorization(self):
        drive = QuarkDrive()
        service = TransferService(drive)
        for response in (None, 1, "yes", {"ready": False}):
            with self.subTest(response=response), patch.object(drive, "is_ready", return_value=response):
                self.assertFalse(service.is_ready())

    def test_quark_adapter_rejects_ambiguous_delete_receipts(self):
        store = FakeStore()
        store.remove = Mock(return_value={"accepted": False})
        service = TransferService(QuarkDrive(store))
        with self.assertRaises(TransferFailed):
            service.delete_remote(config.QUARK_VOD_ROOT + "/slot/video.mp4")

    def test_transfer_uses_injected_store_for_lifecycle_operations(self):
        store = FakeStore()
        transfer = TransferService(QuarkDrive(store))
        with patch.object(transfer.drive, 'folder_id', return_value="fid"):
            self.assertEqual(transfer.drive.ensure_root(), "fid")
        self.assertIn(("mkdir", "/夸克网盘/点播"), store.calls)
        self.assertTrue(transfer.delete_remote("/夸克网盘/点播/episode.mp4"))
        self.assertIn(("remove", "/夸克网盘/点播/episode.mp4"), store.calls)

    def test_missing_backend_fails_closed_for_mutations(self):
        transfer = TransferService(QuarkDrive(None))
        with self.assertRaises(TransferNotReady):
            transfer.drive.ensure_root()
        with self.assertRaises(TransferNotReady):
            transfer.delete_remote("/夸克网盘/点播/episode.mp4")

    def test_root_mkdir_false_stops_before_lookup_and_allows_retry(self):
        store = FakeStore()
        store.mkdir = Mock(side_effect=[False, True])
        transfer = TransferService(QuarkDrive(store))
        with patch.object(transfer.drive, 'folder_id', return_value="fid") as lookup:
            with self.assertRaises(TransferFailed):
                transfer.drive.ensure_root()
            lookup.assert_not_called()
            self.assertIsNone(transfer.drive._vod_fid)
            self.assertEqual(transfer.drive.ensure_root(), "fid")

    def test_remove_false_raises_and_allows_retry(self):
        store = FakeStore()
        store.remove = Mock(side_effect=[False, True])
        transfer = TransferService(QuarkDrive(store))
        with self.assertRaises(TransferFailed):
            transfer.delete_remote("/夸克网盘/点播/episode.mp4")
        self.assertTrue(transfer.delete_remote("/夸克网盘/点播/episode.mp4"))

    def test_slot_mkdir_false_cannot_submit_save_intent_or_request(self):
        store = FakeStore()
        store.mkdir = Mock(side_effect=[True, False])
        transfer = TransferService(QuarkDrive(store))
        transfer.drive.ensure_ready = Mock()
        transfer.drive.folder_id = Mock(return_value="root-fid")
        transfer.drive.resolve_share = Mock(return_value=("token", "share-id", []))
        transfer.share_files = Mock(return_value=[])
        transfer.select_share_video = Mock(return_value={
            "size": 400 * 1024**2,
            "share": {"fid": "source-fid", "file_name": "Fixture.mkv", "size": 400 * 1024**2},
        })
        transfer.share_files.return_value = [transfer.select_share_video.return_value["share"]]
        transfer.drive.list_share_children = Mock(
            return_value=[transfer.select_share_video.return_value["share"]]
        )
        transfer.drive._request = Mock()
        with self.assertRaises(TransferFailed):
            transfer._do_transfer("电影", "Rejected slot (2026)", 0, 0,
                                  "https://pan.quark.cn/s/fixture")
        transfer.drive.folder_id.assert_called_once_with(config.QUARK_VOD_ROOT)
        transfer.drive._request.assert_not_called()
        row = db.get_transfer("电影", "Rejected slot (2026)", 0, 0)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["save_started_at"])
        self.assertIsNone(row["save_target"])
        self.assertIsNone(row["remote_path"])

    def test_selected_transfer_uses_injected_storage_for_create_and_refresh(self):
        store = FakeStore()
        transfer = TransferService(QuarkDrive(store))
        transfer.drive.ensure_ready = Mock()
        transfer.drive.folder_id = Mock(return_value="target-fid")
        transfer.drive.resolve_share = Mock(return_value=("token", "share-id", []))
        transfer.share_files = Mock(return_value=[])
        transfer.select_share_video = Mock(return_value={
            "size": 400 * 1024**2,
            "share": {"fid": "source-fid", "share_fid_token": "synthetic",
                      "file_name": "Fixture.mkv", "size": 400 * 1024**2,
                      "parent_fid": "0"},
        })
        transfer.share_files.return_value = [transfer.select_share_video.return_value["share"]]
        transfer.drive.list_share_children = Mock(
            return_value=[transfer.select_share_video.return_value["share"]]
        )
        saved = [{
            "name": "Fixture.mkv", "size": 400 * 1024**2,
            "is_dir": False, "fid": "saved-fid",
        }]
        transfer.drive.list_folder = Mock(side_effect=[[], [], saved, saved])
        transfer.drive.check_capacity = Mock(return_value=(True, 10**12))
        transfer.drive._request = Mock(return_value={"code": 0, "data": {"task_id": "task"}})
        transfer.drive.wait_task = Mock()

        transfer_id, remote = transfer._do_transfer(
            "电影", "Fixture (2026)", 0, 0, "https://pan.quark.cn/s/fixture")

        self.assertTrue(transfer_id)
        self.assertTrue(remote.endswith("/Fixture.mkv"))
        self.assertIn(("mkdir", config.QUARK_VOD_ROOT), store.calls)
        slot_path = remote.rsplit("/", 1)[0]
        self.assertIn(("mkdir", slot_path), store.calls)
        self.assertIn(("refresh", config.play_path(remote)), store.calls)

    def test_format_sniff_uses_injected_direct_and_refresh(self):
        class Response:
            status = 206
            headers = {
                "Content-Type": "application/octet-stream",
                "Content-Range": f"bytes 0-63/{60 * 1024**2}",
                "Content-Length": "64",
            }

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size):
                return (b"\x1a\x45\xdf\xa3" + b"0" * 60)[:size]

        store = FakeStore()
        transfer = TransferService(QuarkDrive(store))
        item = {"fid": "file-id", "name": "disguised.mp3", "size": 60 * 1024**2}
        with patch("quark_vod.infrastructure.http.download_http.urlopen", return_value=Response()), \
                patch.object(transfer.drive, 'rename_file', return_value=True):
            fixed = transfer.sniff_and_fix_file(item, config.QUARK_VOD_ROOT + "/slot")
        self.assertTrue(fixed["path"].endswith("disguised.mkv"))
        self.assertTrue(any(call[0] == "direct_url" for call in store.calls))
        self.assertTrue(any(call[0] == "refresh" for call in store.calls))

    def test_quark_uses_single_composed_drive(self):
        client = Mock()
        service = TransferService(QuarkDrive(client))
        self.assertIsInstance(service.drive, QuarkDrive)
        self.assertIsNot(service, service.drive)
        self.assertIs(service.drive.ol, client)
        self.assertFalse(hasattr(service, "_request"))
        self.assertFalse(hasattr(service.drive, "save_share"))


if __name__ == "__main__":
    unittest.main()
