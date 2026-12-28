"""Real SQLite transactions, cross-connection conflicts and transfer invariants."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.library import workbench_operations
from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_state import (
    TargetReadback, TransferConflict, incomplete_save, pending_save,
)
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.application.library.storage_status import _pending
from quark_vod.infrastructure.database.transfer_ledger import TransferLedger


class TransferLedgerTests(unittest.TestCase):
    def setUp(self):
        db.close()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config, "STATE_DB", str(Path(directory) / "state.db")))
        self.enterContext(patch.object(db, "now", return_value=100))
        self.con = db.init_db()
        self.addCleanup(db.close)
        self.ledger = db.transfers()
        self.peer = self.enterContext(closing(sqlite3.connect(config.STATE_DB)))
        self.peer.row_factory = sqlite3.Row
        self.other = TransferLedger(self.peer, db.now)
        self.work = Work("剧集", "样例 (2026)", 1, 1)
        self.source = "https://pan.quark.cn/s/fixture"
        self.path = "/root/vod_slot/video.mkv"
        self.target = TargetReadback(self.path, 123, "destination")

    def begin(self, work=None):
        return self.ledger.begin_search(
            work or self.work, None, drive_id="quark", share_url=self.source
        )

    def start(self, row, *, work=None, path=None):
        return self.ledger.start_save(
            work or self.work, row, path or self.path, 123,
            play_path="/read/vod_slot/video.mkv", preserved_id=None,
        )

    def saved(self):
        return self.ledger.confirm(self.work, self.begin(), self.target, 300, staged=False)

    def read(self, row):
        return dict(self.peer.execute("SELECT * FROM transfers WHERE id=?", (row["id"],)).fetchone())

    def test_intent_visible_before_return_and_unknown_failure_survives_restart(self):
        saving = self.start(self.begin())
        self.assertEqual(self.read(saving), saving)
        self.assertEqual((saving["status"], saving["save_target"], saving["file_size"]),
                         ("saving", self.path, 123))
        failed = self.ledger.record_failure(self.work, saving, "timeout")
        db.close()
        ledger = db.transfers()
        ledger.interrupt_stale_searches(max_age=0)
        self.assertEqual(self.read(saving), failed)
        self.assertTrue(pending_save(failed))
        with self.assertRaises(TransferConflict):
            ledger.begin_search(self.work, failed, drive_id="quark", share_url=self.source)
        with self.assertRaises(TransferConflict):
            ledger.reset(failed, clear_audit=True, removed_path=self.path)
        with self.assertRaises(TransferConflict):
            ledger.retire_deleted([failed])
        self.assertEqual(self.read(saving), failed)

    def test_same_second_late_writer_and_incomplete_snapshot_both_rejected(self):
        saving = self.start(self.begin())
        accepted = self.other.accept_task(self.work, saving, "remote-task")
        self.assertEqual(accepted["updated_at"], saving["updated_at"])
        partial = dict(accepted)
        del partial["share_pwd"]
        for stale in (saving, partial):
            with self.assertRaises(TransferConflict):
                self.ledger.record_failure(self.work, stale, "late")
            self.assertFalse(self.con.in_transaction)
        for task in ("different", "0", ""):
            with self.assertRaises(TransferConflict):
                self.ledger.accept_task(self.work, accepted, task)
        with self.assertRaises(TransferConflict):
            self.ledger.reset(accepted, clear_audit=False, removed_path=self.path, terminal_task="wrong")
        for task in (None, "wrong"):
            with self.assertRaises(TransferConflict):
                self.ledger.reject_save(self.work, accepted, failed_task=task)
        self.assertEqual(self.read(saving), accepted)
        rejected = self.ledger.reject_save(self.work, accepted, failed_task="remote-task")
        self.assertFalse(pending_save(rejected))
        self.assertEqual(self.read(saving)["status"], "failed")

    def test_save_rechecks_other_slots_and_drive_aliases_under_write_lock(self):
        searching = self.begin()
        other = Work("剧集", "另一部 (2026)", 1, 1)
        self.start(self.begin(other), work=other, path="/read/vod_slot/video.mkv")
        with self.assertRaises(TransferConflict):
            self.start(searching)
        with self.peer:
            self.peer.execute(
                "UPDATE transfers SET title=?,save_target='/unrelated' WHERE id<>?",
                (self.work.title, searching["id"]),
            )
        with self.assertRaises(TransferConflict):
            self.start(searching)
        self.assertEqual(self.read(searching), searching)

    def test_exact_readback_only_allows_same_fid_format_repair(self):
        saving = self.start(self.begin(), path="/root/vod_slot/video.dat")
        observed = self.ledger.identify_file(self.work, saving, "destination")
        with self.assertRaises(TransferConflict):
            self.ledger.reject_save(self.work, observed)
        for target in (
            TargetReadback(self.path, 123, "other"),
            TargetReadback(self.path, 124, "destination"),
            TargetReadback("/root/other/video.mkv", 123, "destination"),
            TargetReadback("/root/vod_slot/other.mkv", 123, "destination"),
            TargetReadback("/root/vod_slot/video.zip", 123, "destination"),
        ):
            with self.subTest(target=target), self.assertRaises(TransferConflict):
                self.ledger.confirm(self.work, observed, target, 300, staged=False)
            self.assertEqual(self.read(saving), observed)
            self.assertEqual(self.con.execute("SELECT count(*) FROM cleanup_queue").fetchone()[0], 0)
        saved = self.ledger.confirm(self.work, observed, self.target, 300, staged=False)
        self.assertEqual(saved["status"], "done")
        self.assertFalse(pending_save(saved))
        self.assertEqual(tuple(self.peer.execute(
            "SELECT transfer_id,remote_path,due_at FROM cleanup_queue"
        ).fetchone()), (saved["id"], self.path, 300))
        self.assertNotIn(self.path, repr(self.target))
        self.assertNotIn("destination", repr(self.target))

    def test_orphan_close_and_defer_cannot_override_extension(self):
        row = self.saved()
        queue = self.con.execute("SELECT * FROM cleanup_queue").fetchone()
        self.assertTrue(self.other.extend(queue["id"], 90))
        self.ledger.close_orphan(queue)
        self.ledger.defer(queue["id"], 10)
        self.assertEqual(tuple(self.peer.execute(
            "SELECT due_at,cleaned FROM cleanup_queue"
        ).fetchone()), (390, 0))
        self.ledger.retire_deleted([row])
        self.assertFalse(self.other.extend(queue["id"], 100))
        self.assertEqual(self.peer.execute("SELECT cleaned FROM cleanup_queue").fetchone()[0], 1)

    def test_retirement_is_all_or_nothing_including_triggered_expiry(self):
        first = self.saved()
        second_work = Work(*self.work.args, variant="hdr")
        second = self.ledger.confirm(
            second_work, self.begin(second_work), self.target, 400, staged=False
        )
        with self.peer:
            self.peer.execute("UPDATE transfers SET error='peer' WHERE id=?", (second["id"],))
        with self.assertRaises(TransferConflict):
            self.ledger.retire_deleted([first, second])
        self.assertFalse(self.con.in_transaction)
        self.assertEqual(self.read(first), first)
        self.assertEqual(self.read(second)["error"], "peer")
        self.assertEqual(self.peer.execute("SELECT sum(cleaned) FROM cleanup_queue").fetchone()[0], 0)
        self.ledger.retire_deleted([first, self.read(second)])
        self.assertEqual(self.peer.execute("SELECT sum(cleaned) FROM cleanup_queue").fetchone()[0], 2)

    def test_new_unresolved_reference_after_cloud_probe_prevents_selfheal(self):
        row = self.saved()
        other = Work(*self.work.args, variant="hdr")
        self.start(self.begin(other), work=other)
        with self.assertRaises(TransferConflict):
            self.ledger.retire_missing([row], drive_id="quark", paths=(self.path,), references=[])
        self.assertEqual(self.read(row), row)

    def test_no_nested_commit_and_journal_exception_rolls_back_candidate(self):
        original = self.saved()
        self.con.execute("BEGIN IMMEDIATE")
        with self.assertRaises(sqlite3.OperationalError):
            self.ledger.retire_deleted([original])
        self.assertTrue(self.con.in_transaction)
        self.con.rollback()
        with self.assertRaises(OSError):
            with self.ledger.reserve_candidate(
                self.work, original, drive_id="quark", share_url="https://pan.quark.cn/s/new"
            ) as candidate:
                self.assertNotEqual(candidate, original["id"])
                self.assertIsNone(db.get_transfer_by_id(candidate, connection=self.peer))
                raise OSError("journal write failed")
        self.assertFalse(self.con.in_transaction)
        self.assertEqual(self.con.execute("SELECT count(*) FROM transfers").fetchone()[0], 1)
        self.assertEqual(self.read(original), original)

    def test_publication_commit_failure_rolls_back_receipt_audit_and_ban(self):
        old = self.saved()
        new_source = "https://pan.quark.cn/s/new"
        with self.ledger.reserve_candidate(self.work, old, drive_id="quark", share_url=new_source) as tid:
            pass
        new = self.ledger.begin_search(
            self.work, db.get_transfer_by_id(tid), drive_id="quark", share_url=new_source, candidate=True
        )
        staged = self.ledger.confirm(
            self.work, new, TargetReadback("/root/other/video.mkv", 456, "new"), 500, staged=True
        )
        self.assertEqual(self.read(staged)["status"], "found")
        self.con.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TEMP TABLE parent(id INTEGER PRIMARY KEY);
            CREATE TEMP TABLE fault(id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TEMP TRIGGER fail_at_commit AFTER INSERT ON dead_sources
            BEGIN INSERT INTO fault VALUES(1); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.publish(self.work, staged, old,
                                share_title="fixture", is_4k=True, ban_reason="replace")
        self.assertFalse(self.con.in_transaction)
        self.assertEqual(self.read(old), old)
        self.assertEqual(self.read(staged), staged)
        for table in ("source_audits", "replacement_commits", "dead_sources"):
            self.assertEqual(self.peer.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_broken_evidence_is_visible_and_blocks_workbench_writes(self):
        row = self.begin()
        for started, fid in ((0, None), (None, "destination")):
            with self.peer:
                self.peer.execute(
                    "UPDATE transfers SET status='failed',save_started_at=?,save_file_fid=? WHERE id=?",
                    (started, fid, row["id"]),
                )
            current = self.read(row)
            self.assertTrue(incomplete_save(current))
            self.assertEqual(_pending(self.con)[1], 1)
            with self.assertRaises(coordination.Busy):
                workbench_operations._protected([current])
            with self.assertRaises(TransferConflict):
                self.ledger.reset(current, clear_audit=True)
        self.assertFalse(pending_save({"status": "done", "save_file_fid": "destination"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
