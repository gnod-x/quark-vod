"""Schema, history and private evidence on a disposable, offline database."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_owners
from quark_vod.application.automation import season_queue
from quark_vod.api.admin import transfer_admin_api as api
from quark_vod.engine.transfer import transfer_audit
from quark_vod.application.cinema import jobs
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, "DATA_DIR", str(self.root)))
        self.enterContext(patch.object(config, "STATE_DB", str(self.root / "state.db")))
        self.enterContext(patch.object(config, "get_quark_cookie", return_value="__uid=fixture"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.con = db.init_db()
        self.addCleanup(db.close)
        self.path = "/夸克网盘/点播/样例/video.mkv"
        self.tid = history.seed(
            "电影", "样例", 0, 0, status="done", remote_path=self.path, file_size=12345
        )
        history.expiry(self.tid, self.path, 100)

    def test_summary_is_read_only_and_distinguishes_superseded_intents(self):
        for i in (2, 3):
            history.seed("电影", f"old{i}", 0, 0, status="failed", save_started_at=1)
        with self.con:
            self.con.execute("INSERT INTO replacement_commits VALUES(1,2,1)")
        before = self.con.total_changes
        result = api.admin_lifecycle()
        stats = result["summary"]
        self.assertEqual((stats["saved_bytes"], stats["queued_bytes"], stats["due"]), (12345, 12345, 1))
        self.assertEqual((stats["unresolved"], stats["replaced"]), (2, 1))
        self.assertEqual([r["successor"] for r in result["unresolved"]], [None, 1])
        self.assertEqual(stats["owners"], {"missing": 1})
        self.assertEqual(self.con.total_changes, before)
        self.assertFalse((self.root / "drive-owners").exists())
        self.assertNotIn("remote_path", str(result))

    def test_missing_start_time_never_causes_a_second_submission(self):
        from quark_vod.domain.transfer_errors import TransferNeedsReview

        job = history.seed("电影", "未确认", 0, 0, status="failed", save_target="/pending/target")
        with self.con:
            self.con.execute("UPDATE transfers SET save_file_fid='verified' WHERE id=?", (self.tid,))
        view = api.admin_lifecycle()
        self.assertEqual([item["id"] for item in view["unresolved"]], [job])
        self.assertNotIn("/pending/target", str(view))
        records = api.admin_transfers(page=1, size=30)["items"]
        self.assertNotIn("/pending/target", str(records))
        self.assertNotIn("save_file_fid", str(records))
        manual = [record for record in records if record["manual_review"]]
        self.assertEqual([record["id"] for record in manual], [job])
        self.assertFalse(manual[0]["recovery_available"])
        self.assertEqual(api._force_reset(job, playback=self.runtime).status_code, 409)
        drive = TransferService(QuarkDrive())
        with patch.object(drive.drive, 'ensure_ready') as prepare, self.assertRaises(TransferNeedsReview):
            drive._do_transfer("电影", "未确认", 0, 0, "https://pan.quark.cn/s/example")
        prepare.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(job)["save_target"], "/pending/target")

    def test_only_complete_local_quark_evidence_matches(self):
        drive = TransferService(QuarkDrive())
        drive_owners.bind(self.tid, drive)

        def current():
            return api.admin_lifecycle()["queue"][0]["owner"]

        self.assertEqual(current(), "incomplete")
        drive_owners.remember_file(self.tid, drive, self.path, dict(fid="fixture", size=12345))
        self.assertEqual(current(), "matched")
        with patch.object(config, "get_quark_cookie", return_value="__uid=different"):
            self.assertEqual(current(), "mismatch")
        root, name = drive_owners._location(self.tid)
        original = Path(root, name)
        original.write_text("{")
        self.assertEqual(current(), "unreadable")
        original.unlink()
        original.symlink_to(self.root / "not-an-owner")
        self.assertEqual(current(), "unreadable")

    def test_local_status_never_mounts_a_drive_or_writes_cookie_state(self):
        drive = TransferService(QuarkDrive())
        drive_owners.bind(self.tid, drive)
        drive_owners.remember_file(self.tid, drive, self.path, dict(fid="fixture", size=12345))
        target = self.root / "credentials" / "cookies.json"
        db.pin_item("电影", "样例", reason="manual")
        before = self.con.total_changes
        with patch.object(config, "QUARK_COOKIE_STATE_FILE", str(target)), \
             patch.object(QuarkDrive, "__init__", side_effect=AssertionError("no adapter")):
            item = api.admin_lifecycle()["queue"][0]
            self.assertEqual(item["owner"], "matched")
            self.assertIn("pinned", item["protections"])
            self.assertFalse(target.parent.exists())
            target.parent.mkdir()
            target.write_bytes(b'{"schema":2,"cookies":{}}')
            target.chmod(0o600)
            self.assertEqual(api.admin_lifecycle()["queue"][0]["owner"], "unreadable")
            self.assertEqual(list(target.parent.iterdir()), [target])
            self.assertEqual(target.read_bytes(), b'{"schema":2,"cookies":{}}')
        self.assertEqual(self.con.total_changes, before)
        self.assertFalse((self.root / "drive-runtime").exists())

    def test_legacy_quark_playback_does_not_create_evidence_or_adopt_corruption(self):
        from quark_vod.domain.transfer_errors import TransferNotReady

        row = db.get_transfer_by_id(self.tid)
        service = TransferService.for_row(row, capability="playback")
        root, name = drive_owners._location(self.tid)
        owner = Path(root, name)
        self.assertTrue(service.playback_url(self.path).startswith(config.OPENLIST_PUBLIC))
        self.assertEqual(drive_owners.local_status(row), "missing")
        with self.assertRaises(TransferNotReady):
            drive_owners.deletion_fid(row, service)
        self.assertFalse(owner.exists())
        drive_owners.bind(self.tid, service)
        drive_owners.remember_file(self.tid, service, self.path, {"fid": "file", "size": 12345})
        original = owner.read_bytes()
        legacy = json.loads(original)
        self.assertNotIn("destination", legacy)
        self.assertEqual(drive_owners.require(row, service), legacy)
        self.assertEqual(drive_owners.local_status(row), "matched")
        self.assertEqual(owner.read_bytes(), original)
        for corrupt in (dict(legacy, destination="invalid"), dict(legacy, object=None),
                        dict(legacy, object=dict(legacy["object"], size=12345.0)),
                        dict(legacy, object=dict(legacy["object"], path_hash="0" * 64))):
            with self.subTest(keys=tuple(corrupt)):
                owner.write_text(json.dumps(corrupt))
                with self.assertRaises(TransferNotReady):
                    TransferService.for_row(row, capability="playback")
                self.assertNotEqual(drive_owners.local_status(row), "matched")
                with self.assertRaises(TransferNotReady):
                    drive_owners.deletion_fid(row, service)

    def test_public_diagnostics_are_projected_and_fail_closed(self):
        self.assertTrue(
            transfer_audit.record(self.tid, "query_task", outcome="accepted", error_type="not-public")
        )
        with self.con:
            self.con.execute("UPDATE transfers SET error='not-public',share_url='not-public'")
        row = api.admin_transfers(page=1, size=30)["items"][0]
        self.assertNotIn("not-public", str(row))
        self.assertEqual(set(row["audit"]), {"phase", "outcome", "at"})
        path = self.root / "transfer_audits" / "1.json"
        for bad in [
            "x" * 65537,
            "{}",
            '[{"phase":[]}]',
            json.dumps([row["audit"]] * 17),
            '[{"at":1,"phase":"not-public","outcome":"saved"}]',
        ]:
            path.write_text(bad)
            self.assertIsNone(transfer_audit.latest(1))
        path.unlink()
        path.symlink_to(self.root / "state.db")
        self.assertIsNone(transfer_audit.latest(1))

    def test_expiry_remains_unique_and_never_shortens_an_extension(self):
        future = db.now() + 20 * 86400
        history.expiry(1, self.path, future)
        history.expiry(1, self.path, 2)
        db.transfers().defer(1, 1)
        with self.assertRaises(ValueError):
            history.expiry(1, "/another", future + 10)
        self.assertEqual(
            [
                tuple(x)
                for x in self.con.execute(
                    "SELECT remote_path,due_at FROM cleanup_queue WHERE cleaned=0"
                )
            ],
            [(self.path, future)],
        )
        with self.con:
            self.con.execute("UPDATE transfers SET status='cleaned' WHERE id=1")
        self.assertFalse(self.con.execute("SELECT 1 FROM cleanup_queue WHERE cleaned=0").fetchall())
        for action in ("unpin", "extend"):
            self.assertEqual(
                api.admin_lifecycle_update(
                    api.LifecycleRequest(action=action, id=1, title="unknown")
                ).status_code,
                409,
            )

    def test_runtime_rejects_missing_retirement_trigger(self):
        self.con.execute("DROP TRIGGER expire_retired_transfer")
        db.close()
        with self.assertRaises(db.DatabaseUpgradeError):
            db.init_db()

    def test_runtime_rejects_incorrect_partial_index(self):
        self.con.execute("DROP INDEX idx_cleanup_one_active_per_transfer")
        self.con.execute(
            "CREATE UNIQUE INDEX idx_cleanup_one_active_per_transfer ON cleanup_queue(transfer_id) WHERE cleaned=1"
        )
        db.close()
        with self.assertRaises(db.DatabaseUpgradeError):
            db.init_db()

    def test_stale_calendar_callbacks_cannot_overwrite_a_subscription(self):
        row = db.upsert_airing_calendar(52, "剧集", "A", 1, "2020-01-01")
        attempt = db.record_airing_attempt(row)
        db.upsert_airing_calendar(52, "剧集", "A", 1, "2030-02-03", is_user_watching=True)
        season_queue.defer_source(self.con, row, "source_missing", attempt, 1)
        with self.assertRaises(ValueError):
            db.update_airing_delivery(
                52, 1, attempted_at=attempt, revision=row["revision"], refresh_pending=True
            )
        self.assertFalse(
            db.update_airing_calendar(
                52,
                1,
                attempted_at=attempt,
                revision=row["revision"],
                next_air_date="9999-12-31",
                metadata={},
            )
        )
        updated = db.list_airing_calendar()[0]
        self.assertEqual((updated["next_air_date"], updated["retry_after"]), ("2030-02-03", 0))

    def test_delivery_ignores_source_delay_and_clears_retry_state_on_success(self):
        row = db.upsert_airing_calendar(52, "剧集", "A", 1, "2099-01-01", is_user_watching=True)
        attempt = db.record_airing_attempt(row)
        season_queue.defer_source(self.con, row, "source_missing", attempt, db.now())
        db.update_airing_delivery(52, 1, attempted_at=attempt, revision=0, preheat_episode=4)
        row = db.list_airing_calendar("2026-01-01", fair=True)[0]
        self.assertEqual(row["preheat_episode"], 4)
        self.assertEqual(season_queue.staging_snapshot(self.con, db.now())[0]["eligible"], 1)
        attempt = db.record_airing_attempt(row)
        db.update_airing_delivery(52, 1, attempted_at=attempt, revision=0, preheat_episode=None)
        self.assertTrue(
            db.update_airing_calendar(
                52, 1, attempted_at=attempt, revision=0, next_air_date="2099-01-01", metadata={}
            )
        )
        updated = db.list_airing_calendar()[0]
        self.assertEqual(
            (updated["source_failures"], updated["retry_after"], updated["last_issue"]), (0, 0, None)
        )

    def test_new_add_never_joins_replacement_or_stale_ready_receipt(self):
        selected = {"work": {"item": {"cat": "电影"}, "folder": "样例", "season": 0, "episode": 0}}
        self.enterContext(patch.object(jobs, "_selected", return_value=selected))
        self.enterContext(patch.object(jobs, "_slots"))
        submit = self.enterContext(patch.object(jobs, "_submit_job"))
        for stage, replacement in [("ready", False), ("saving", True), ("queued", False)]:
            job = {"key": ("电影", "样例", 0, 0), "stage": stage, "replace": replacement}
            with patch.object(jobs, "_jobs", {"old": (time.monotonic() + 60, job)}):
                result = jobs.add_to_library({})
                self.assertEqual(result["job"] == "old", stage == "queued")
        self.assertEqual(submit.call_count, 2)


if __name__ == "__main__":
    unittest.main()
