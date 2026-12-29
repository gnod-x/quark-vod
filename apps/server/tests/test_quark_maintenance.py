"""Offline ownership, inventory and library maintenance boundaries."""

import fcntl
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_continuous_round1_track_a as fixtures

from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db, lock_maintenance
from quark_vod.engine.drives import drive_owners
from quark_vod.workers.maintenance import quark_owner_backfill as backfill
from quark_vod.domain.transfer_errors import TransferNotReady


class OwnerEvidenceTests(fixtures.QuarkFixture):
    def backup(self, row, fid):
        self.bind(row, fid)
        src = self.owner_path(row)
        root = self.root / "snapshot" / "drive-owners"
        namespace = root / src.parent.name
        namespace.mkdir(parents=True, exist_ok=True)
        src.rename(namespace / src.name)
        return root

    def test_named_and_sized_objects_never_gain_delete_authority(self):
        missing = self.transfer("无账号", self.file("vod_missing", "a"))
        scoped = self.transfer("仅账号", self.file("vod_account", "b"))
        drive_owners.bind(scoped["id"], self.service)
        fid_only = self.transfer("仅编号", self.file("vod_id", "c"), save_file_fid="c")
        before = self.owner_path(scoped).read_bytes()
        for row in (missing, scoped, fid_only):
            history.expiry(row["id"], row["remote_path"], 1)
        for dry in (True, False):
            result = backfill.backfill_quark_owners(dry_run=dry)
            self.assertEqual((result["eligible"], result["rejected"]), (0, 3))
            self.assertEqual(result["reconciliation"]["unowned_done"]["count"], 3)
        self.assertEqual(self.owner_path(scoped).read_bytes(), before)
        for row in (missing, scoped, fid_only):
            with self.assertRaises(TransferNotReady):
                drive_owners.deletion_fid(row, self.service)
        self.mock(coordination, "ensure_idle")
        self.mock(cleanup, "get_protected_titles", set())
        self.mock(cleanup, "OpenListClient")
        self.mock(cleanup.DriveSession, "for_row", self.service)
        result = cleanup.run_cleanup(verbose=False)
        self.assertEqual(result.reasons, {"identity": 3})

    def test_valid_backup_restores_only_its_exact_original_object(self):
        row = self.transfer("可恢复", self.file("vod_recover", "object"))
        backup = self.backup(row, "object")
        args = ("drives", "backfill-quark-owners", "--owner-backup-dir", str(backup), "--json")
        self.assertEqual(self.cli_json(*args)["eligible"], 1)
        self.assertFalse(self.owner_path(row).exists())
        result = self.cli_json(*args, "--apply")
        self.assertEqual((result["applied"], result["rejected"]), (1, 0))
        self.assertEqual(drive_owners.deletion_fid(row, self.service), "object")
        self.assertIn("destination", drive_owners.require(row, self.service))
        self.assertEqual(self.cli_json(*args, "--apply")["already_owned"], 1)

    def test_failed_final_verification_cannot_leave_any_new_deletion_authority(self):
        partial = self.historical("历史", self.file("vod_old", "old"), "old")
        original = self.owner_path(partial).read_bytes()
        missing = self.transfer("原档", self.file("vod_archived", "saved"))
        backup = self.backup(missing, "saved")
        with patch.object(drive_owners, "deletion_fid", side_effect=TransferNotReady("changed")):
            result = backfill.backfill_quark_owners(dry_run=False, owner_backup_dir=backup)
        self.assertEqual((result["applied"], result["rejected"]), (0, 2))
        self.assertEqual(self.owner_path(partial).read_bytes(), original)
        self.assertFalse(self.owner_path(missing).exists())
        for row in (partial, missing):
            with self.assertRaises(TransferNotReady):
                drive_owners.deletion_fid(row, self.service)

    def test_archive_wrong_namespace_or_active_reader_prevents_application(self):
        row = self.transfer("原档", self.file("vod_unavailable", "saved"))
        backup = self.backup(row, "saved")
        args = ("drives", "backfill-quark-owners", "--apply", "--json", "--owner-backup-dir")
        with coordination.playback_lease():
            self.assertFalse(self.cli_json(*args, str(backup), status=1)["ok"])
        next(backup.iterdir()).rename(backup / "another-database")
        self.assertFalse(self.cli_json(*args, str(backup), status=1)["ok"])
        self.assertFalse(self.owner_path(row).exists())

    def test_changed_row_during_last_parent_read_invalidates_the_publication(self):
        row = self.historical("已保存", self.file("vod_race", "target"), "target")
        original = self.owner_path(row).read_bytes()
        verify = drive_owners.deletion_fid

        def during_verification(*args):
            history.seed("电影", "已保存", 0, 0, status="failed")
            return verify(*args)

        with patch.object(drive_owners, "deletion_fid", side_effect=during_verification):
            report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual(report["reasons"], {"verification_failed": 1})
        self.assertEqual(self.owner_path(row).read_bytes(), original)
        self.assertEqual(db.get_transfer_by_id(row["id"])["status"], "failed")

    def test_historical_duplicate_archive_claim_even_with_unavailable_path_is_untouchable(self):
        original = self.transfer("原档", self.file("vod_a", "same"))
        self.backup(original, "same")
        other = self.transfer("冲突", self.file("vod_b", "same"))
        backup = self.backup(other, "same")
        self.tree[self.remote + "/vod_b"].clear()
        report = backfill.backfill_quark_owners(dry_run=False, owner_backup_dir=backup)
        self.assertEqual((report["applied"], report["rejected"]), (0, 2))
        self.assertFalse(self.owner_path(original).exists())
        self.assertFalse(self.owner_path(other).exists())

    def test_intent_for_parent_directory_prevents_deletion_authority(self):
        row = self.historical("已保存", self.file("vod_physical", "target"), "target")
        self.transfer("冲突目录", None, status="saving", save_target=self.remote + "/vod_physical")
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual(report["reasons"], {"conflicting_claim": 1})
        self.assertNotIn("object", drive_owners.require(row, self.service))

    def test_children_of_unresolved_save_directory_are_not_orphan_slots(self):
        slot = "vod_" + "c" * 24
        self.file(slot, "in-progress")
        self.transfer("未决目录", None, status="saving", save_target=self.remote + "/" + slot)
        report = backfill.backfill_quark_owners()["reconciliation"]
        self.assertEqual(report["unresolved_intent_match"]["count"], 1)
        self.assertEqual(report["untracked_orphan"], {"count": 0, "bytes": 0, "slots": []})

    def test_damaged_pending_owner_preserves_candidates_and_reports_without_paths(self):
        candidate = self.historical("独立电影", self.file("vod_candidate", "candidate"), "candidate")
        failed = self.transfer("失败", None, status="failed",
                               save_target=self.file("vod_failed", "reserved"))
        drive_owners.bind(failed["id"], self.service)
        self.owner_path(failed).write_bytes(b"broken private-owner-name")
        result = self.cli_json("drives", "backfill-quark-owners", "--apply", "--json", status=1)
        self.assertEqual(result["reasons"], {"claims_unconfirmed": 1})
        self.assertEqual(result["reconciliation"]["errors"], 1)
        self.assertEqual(result["reconciliation"]["unresolved_intent_match"]["count"], 1)
        self.assertNotIn("object", drive_owners.require(candidate, self.service))
        for private in ("private-owner-name", "candidate", "reserved", self.remote, str(self.root)):
            self.assertNotIn(private, json.dumps(result, ensure_ascii=False))

    def test_renamed_pending_fid_remains_identifiable_in_the_report(self):
        target = self.file("vod_renamed", "durable")
        self.transfer("未决", None, status="failed", save_started_at=5,
                      save_target=target + ".dat", save_file_fid="durable")
        report = backfill.backfill_quark_owners()["reconciliation"]
        self.assertEqual(report["unresolved_intent_match"]["count"], 1)
        self.assertEqual(report["untracked_orphan"]["count"], 0)

    def test_backup_scope_target_parent_and_modes_must_match(self):
        for label in ("account", "fid", "parent", "path", "mode", "symlink"):
            row = self.transfer(label, self.file("vod_" + label, label))
            if label == "parent":
                drive_owners.bind(row["id"], self.service)
                drive_owners.bind_destination(row, self.service, self.remote + "/vod_parent", "old")
            backup = self.backup(row, label)
            path = self.owner_path(row)
            archived = backup / path.parent.name / path.name
            if label == "account":
                saved = json.loads(archived.read_bytes())
                saved["account"] = "another-account"
                archived.write_text(json.dumps(saved))
            elif label == "fid":
                self.tree[self.remote + "/vod_fid"][0]["fid"] = "substituted"
            elif label == "path":
                target = self.file("vod_elsewhere", label)
                history.seed("电影", label, 0, 0, remote_path=target)
            elif label == "mode":
                archived.chmod(0o644)
            elif label == "symlink":
                archived.symlink_to(archived.rename(archived.with_suffix(".moved")))
        result = backfill.backfill_quark_owners(dry_run=False, owner_backup_dir=backup)
        self.assertEqual((result["applied"], result["rejected"]), (0, 6))
        self.assertEqual(result["reasons"], {
            "backup_scope_mismatch": 1, "fid_mismatch": 1,
            "backup_object_mismatch": 1, "owner_unconfirmed": 3,
        })
        self.assertEqual(list(self.owner_path(row).parent.glob("*.json")), [])

    def test_pending_reference_or_changed_binding_blocks_apply(self):
        a = self.historical("未决", self.file("vod_active", "active"), "active", save_started_at=5)
        b = self.historical("迟到冲突", self.file("vod_ok", "valid"), "valid")
        late = self.transfer("并发操作", None, status="saving", save_target=self.remote + "/vod_else/a")
        calls = []

        def listing(path):
            if path.endswith("/vod_ok") and path in calls:
                drive_owners.bind(late["id"], self.service)
                drive_owners.remember_file(late["id"], self.service, late["save_target"],
                                           {"fid": "valid", "size": 100})
            calls.append(path)
            return self.tree[path]

        self.listing.side_effect = listing
        result = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual((result["applied"], result["rejected"]), (0, 2))
        for row in (a, b):
            self.assertNotIn("object", drive_owners.require(row, self.service))

    def test_missing_or_changed_parent_keeps_existing_owner_out_of_verified_inventory(self):
        row = self.transfer("被替换", self.file("vod_swap", "original"))
        drive_owners.bind(row["id"], self.service)
        drive_owners.bind_destination(row, self.service, self.remote + "/vod_swap", "old")
        self.bind(row, "original")
        result = backfill.backfill_quark_owners()
        self.assertEqual((result["already_owned"], result["rejected"]), (0, 1))
        self.assertEqual(result["reconciliation"]["unowned_done"]["count"], 1)

    def test_inventory_does_not_expose_arbitrary_short_slot_strings_or_mislabel_claims(self):
        for index, slot in enumerate(("vod_personalname", "vod_BriefString", "vod_" + "f" * 24)):
            self.file(slot, str(index + 1))
        target = self.file("vod_unpublished", "candidate")
        self.transfer("等待发布", target, status="found")
        report = backfill.backfill_quark_owners()["reconciliation"]
        self.assertEqual(report["untracked_orphan"], {
            "count": 3, "bytes": 300, "slots": ["vod_" + "f" * 24],
        })
        self.assertEqual(report["unresolved_intent_match"]["count"], 1)


class LockTests(fixtures.IsolatedState):
    def test_unrecognized_lock_names_are_preserved(self):
        root = self.root / "locks"
        root.mkdir()
        unknown = root / "another-service.lock"
        unknown.touch()
        result = lock_maintenance.prune_lock_files(dry_run=False, writers_stopped=True)
        self.assertEqual(result["pruned"], 0)
        self.assertTrue(unknown.exists())

    def test_exclusive_lock_without_idle_check_is_not_maintenance(self):
        idle = self.mock(coordination, "ensure_idle", side_effect=coordination.Busy())
        with coordination.file_lock("library"), self.assertRaises(coordination.Busy):
            with coordination.maintenance_window():
                self.fail("raw file lock skipped the idle guard")
        idle.assert_called_once()

    def test_malformed_or_ambiguous_session_must_not_authorize_maintenance(self):
        self.jellyfin.touch()
        self.enterContext(patch.multiple(config, VOD_MAINTENANCE_ENABLED=True, VOD_JELLYFIN_ENABLED=True))
        self.mock(config, "get_jellyfin2_key", "fixture")
        for response in (b"[0]", b'[{"NowPlayingItem":{}}]', b"[]" + b" " * (2 * 1024**2)):
            with self.subTest(size=len(response)), patch.object(
                    coordination.api_http, "urlopen", return_value=io.BytesIO(response)):
                with self.assertRaises(coordination.Busy):
                    coordination.ensure_idle()

    def test_library_lock_must_still_name_the_acquired_inode(self):
        lock = self.root / "locks" / coordination._lock_filename("library")
        flock = fcntl.flock

        def replace(fd, mode):
            flock(fd, mode)
            if mode & fcntl.LOCK_NB:
                lock.rename(lock.with_suffix(".replaced"))
                lock.touch()

        with patch.object(fcntl, "flock", side_effect=replace), self.assertRaises(coordination.Busy):
            lock_maintenance.prune_lock_files(dry_run=False, writers_stopped=True)

    def test_replaced_directory_invalidates_the_library_lock(self):
        directory = self.root / "locks"
        flock = fcntl.flock

        def replace(fd, mode):
            flock(fd, mode)
            if mode & fcntl.LOCK_NB:
                directory.rename(self.root / "retired")
                directory.mkdir()

        with patch.object(fcntl, "flock", side_effect=replace), self.assertRaises(coordination.Busy):
            lock_maintenance.prune_lock_files(dry_run=False, writers_stopped=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
