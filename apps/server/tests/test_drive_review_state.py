"""Review regressions for per-record ownership and unwritten candidate fallback."""
from contextlib import nullcontext
import json
import os
import subprocess
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
import test_native_drive_lifecycle as native
import test_multi_drive_service as common
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.drives import drive_owners
from quark_vod.workers.maintenance import selfheal
from quark_vod.workers.cleanup import cleanup
from quark_vod.engine.drives.providers.baidu_drive import BaiduDrive
from quark_vod.engine.transfer.transfer import TransferService, TransferFailed, TransferNotReady


class SelfhealOwnerTests(unittest.TestCase):
    def setUp(self):
        native.NativeDriveLifecycleTests.setUp(self)
        self.stack.enter_context(patch.object(
            selfheal, "maintenance_window", side_effect=nullcontext))
        self.stack.enter_context(patch.object(
            coordination, "maintenance_window", side_effect=nullcontext))
    clear_caches = staticmethod(native.NativeDriveLifecycleTests.clear_caches)
    configure = native.NativeDriveLifecycleTests.configure

    def rows(self, *, same_path=False):
        service, transport, url = self.configure("baidu")
        good_id, remote = service.transfer(*self.work.args, url)
        old_remote = remote if same_path else service.paths.root + "/vod_old/video.mkv"
        old_id = db.upsert_transfer("电影", "Old account (2026)", 0, 0,
                                   status="done", remote_path=old_remote, pan_type="baidu")
        other = TransferService(BaiduDrive(
            settings=dict(service.drive.settings, account_id="old-owner")))
        drive_owners.bind(old_id, other)
        return service, transport, good_id, old_id, old_remote

    def test_scan_never_uses_one_valid_row_to_reconcile_another_owner(self):
        service, transport, good_id, old_id, remote = self.rows()
        old = dict(db.get_transfer_by_id(old_id))
        with self.assertRaises(TransferNotReady):
            selfheal.driver_for_row(old, capability="playback")
        with patch.object(selfheal, "_iter_live_strms", return_value=[]):
            selfheal.scan_and_heal(verbose=False)
        self.assertEqual(dict(db.get_transfer_by_id(old_id)), old)
        self.assertEqual(db.get_transfer_by_id(good_id)["status"], "done")

    def test_single_remote_heal_keeps_wrong_owner_and_missing_sidecar(self):
        service, transport, good_id, old_id, remote = self.rows()
        path, name = drive_owners._location(old_id)
        sidecar = Path(path) / name
        before = dict(db.get_transfer_by_id(old_id))
        for damage in ("mismatch", "missing", "corrupt"):
            with self.subTest(damage=damage):
                if damage == "missing":
                    sidecar.unlink()
                elif damage == "corrupt":
                    sidecar.write_text("{bad")
                with patch.object(selfheal, "_iter_live_strms", return_value=[]):
                    self.assertEqual(selfheal.heal_remote(remote), 0)
                self.assertEqual(dict(db.get_transfer_by_id(old_id)), before)

    def test_restore_revalidates_every_row_after_readonly_probe(self):
        service, transport, good_id, old_id, remote = self.rows()
        old = dict(db.get_transfer_by_id(old_id))
        with patch.object(selfheal, "_iter_live_strms", return_value=[]), \
             patch.object(selfheal, "_remote_exists_batch", wraps=selfheal._remote_exists_batch) as probe:
            result = selfheal._restore_missing_batch(
                service, {remote: []}, rows_by_remote={remote: [old]})
        probe.assert_not_called()
        self.assertEqual(result[0], 0)
        self.assertGreater(result[1], 0)
        self.assertEqual(dict(db.get_transfer_by_id(old_id)), old)

    def test_shared_leaf_with_unverified_owner_blocks_all_reconciliation(self):
        service, transport, good_id, old_id, remote = self.rows(same_path=True)
        before = {ident: dict(db.get_transfer_by_id(ident)) for ident in (good_id, old_id)}
        transport.folders["/Films"].clear()
        with patch.object(selfheal, "_iter_live_strms", return_value=[]):
            selfheal.scan_and_heal(verbose=False)
        self.assertEqual({ident: dict(db.get_transfer_by_id(ident)) for ident in before}, before)

    def test_cleanup_shared_leaf_requires_all_affected_owners(self):
        service, transport, good_id, old_id, remote = self.rows(same_path=True)
        db._conn().execute("UPDATE cleanup_queue SET due_at=0")
        db._conn().commit()
        rows = {ident: dict(db.get_transfer_by_id(ident)) for ident in (good_id, old_id)}
        with patch.object(cleanup, "OpenListClient", return_value=self.openlist), \
             patch.object(cleanup, "get_protected_titles", return_value=set()), \
             patch.object(config, "RESTORE_STRM_AFTER_CLEAN", False):
            result = cleanup.run_cleanup(verbose=False)
        self.assertEqual({ident: dict(db.get_transfer_by_id(ident)) for ident in rows}, rows)
        self.assertEqual(db._conn().execute(
            "SELECT cleaned FROM cleanup_queue WHERE transfer_id=?", (good_id,)).fetchone()[0], 0)
        self.assertTrue(service.remote_exists(remote))


class RuntimeImportTests(unittest.TestCase):
    setUp = native.NativeDriveLifecycleTests.setUp
    clear_caches = staticmethod(native.NativeDriveLifecycleTests.clear_caches)

    def test_invalid_runtime_does_not_prevent_authenticated_status_diagnostics(self):
        root = Path(self.temporary) / "import-runtime"
        runtime = root / "data" / "drive-runtime"
        runtime.mkdir(parents=True)
        (runtime / "plugins.json").write_text("{bad")
        (runtime / "plugins.json").chmod(0o600)
        script = """
from unittest.mock import patch
from fastapi.testclient import TestClient
with patch("httpx.Client.request", side_effect=AssertionError("external network forbidden")):
    from quark_vod import main
from quark_vod.infrastructure.config import config
with patch.object(config, "get_admin_token", return_value="synthetic-review"):
    client = TestClient(main.app)
    try:
        response = client.get("/api/admin/drive-plugins",
            headers={"Authorization":"Bearer synthetic-review"})
        assert response.status_code == 503, response.status_code
        assert response.json()["code"] == "drive_plugin_invalid"
    finally:
        client.close()
print("bad runtime diagnostic available")
"""
        env = dict(os.environ, VOD_BASE_DIR=str(root), VOD_DATA_DIR=str(root / "data"),
                   VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0",
                   SELFHEAL_ENABLED="0", VOD_JELLYFIN_ENABLED="0")
        result = subprocess.run([sys.executable, "-B", "-c", script],
            cwd=ROOT / "src", env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("bad runtime diagnostic available", result.stdout)


class CandidateFallbackTests(unittest.TestCase):
    setUp = common.MultiDriveServiceTests.setUp
    clear_inventory_cache = staticmethod(common.MultiDriveServiceTests.clear_inventory_cache)

    def test_unwritten_failure_can_try_other_drive_using_a_distinct_record(self):
        self.drive_a.resolve_share = Mock(side_effect=TransferFailed("fixture source expired"))
        with self.assertRaises(TransferFailed):
            self.service_a.transfer(*self.work.args, self.url_a)
        first = dict(db.get_transfer(*self.work.args))
        second_id, remote = self.service_b.transfer(*self.work.args, self.url_b)
        self.assertNotEqual(first["id"], second_id)
        self.assertEqual(dict(db.get_transfer_by_id(first["id"])), first)
        self.assertEqual(db.get_transfer_by_id(second_id)["status"], "done")
        self.assertEqual(self.drive_b.submit_count, 1)

    def test_unconfirmed_intent_still_prevents_cross_drive_fallback(self):
        self.drive_a.mode = "unknown_empty"
        with self.assertRaises(TransferNotReady):
            self.service_a.transfer(*self.work.args, self.url_a)
        first = dict(db.get_transfer(*self.work.args))
        with self.assertRaises(TransferFailed):
            self.service_b.transfer(*self.work.args, self.url_b)
        self.assertEqual(self.drive_b.submit_count, 0)
        self.assertEqual(dict(db.get_transfer_by_id(first["id"])), first)
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 1)

    def test_explicit_candidate_id_cannot_change_drive_even_without_cloud_intent(self):
        ident = db.create_transfer(*self.work.args, pan_type="fixture_a")
        with self.assertRaises(TransferFailed):
            self.service_b.transfer(*self.work.args, self.url_b, transfer_id=ident)
        self.assertEqual(db.get_transfer_by_id(ident)["pan_type"], "fixture_a")
        self.assertEqual(self.drive_b.submit_count, 0)


if __name__ == "__main__":
    unittest.main()
