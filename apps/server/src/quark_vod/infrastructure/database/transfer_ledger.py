"""The only runtime writer of transfers, replacement receipts and expiry work.

Every command owns a short SQLite transaction. The caller supplies evidence
collected under the library/work/drive leases. No cloud I/O or driver lookups
occur here. A failed comparison rolls back the entire command.
"""

from collections.abc import Callable
from contextlib import contextmanager
import sqlite3

from quark_vod.domain.identity import Work, same_title
from quark_vod.domain.transfer_state import (
    TargetReadback,
    TransferConflict,
    can_verify_reset,
    incomplete_save,
    pending_save,
    persisted_drive_id,
    require_intent,
    require_predecessor,
    require_saved,
    require_searchable,
    require_work,
    unresolved,
    valid_remote_id,
)


class TransferLedger:
    def __init__(self, connection: sqlite3.Connection, clock: Callable[[], int]):
        self._db = connection
        self._now = clock

    @contextmanager
    def _write(self):
        # BEGIN outside the try: never commit or roll back a caller's transaction.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _read(self, tid):
        row = self._db.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise TransferConflict("转存记录已不存在")
        return dict(row)

    def _expect(self, expected, work=None):
        snapshot = dict(expected)
        # find_done_transfer joins this one projection to the complete row.
        snapshot.pop("identity_strm_path", None)
        current = self._read(snapshot["id"])
        if current != snapshot:
            raise TransferConflict("转存记录已变化，停止写回并保留原提交")
        if work is not None:
            require_work(work, current)
        return current

    def _expect_latest(self, work, expected):
        head = self._db.execute(
            "SELECT id FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? "
            "AND variant=? ORDER BY updated_at DESC,id DESC LIMIT 1",
            (*work.args, work.variant),
        ).fetchone()
        if (head["id"] if head else None) != (expected["id"] if expected else None):
            raise TransferConflict("当前任务已变化，请重新核验")

    def _insert(self, work, drive_id, share_url, share_pwd, status, *, predecessor):
        if not drive_id or not share_url:
            raise ValueError("missing source identity")
        # Slot queries order by (updated_at, id). A clock correction must
        # never put a new reservation behind the predecessor it just verified.
        # Equal timestamps are safe because the new ID wins the tie.
        timestamp = self._now()
        ordered_at = max(timestamp, predecessor["updated_at"]) if predecessor else timestamp
        cursor = self._db.execute(
            "INSERT INTO transfers (cat,title,season,episode,variant,share_url,share_pwd,"
            "pan_type,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (*work.args, work.variant, share_url, share_pwd, drive_id, status, timestamp, ordered_at),
        )
        return cursor.lastrowid

    def begin_search(self, work: Work, observed, *, drive_id, share_url, share_pwd="", candidate=False):
        """A retry may reuse only its own empty registration on the same drive."""
        if not drive_id or not share_url:
            raise ValueError("missing source identity")
        with self._write():
            if not candidate:
                self._expect_latest(work, observed)
            if observed:
                row = self._expect(observed, work)
                require_searchable(row)
                if row["status"] != "cleaned" and persisted_drive_id(row) == drive_id:
                    self._db.execute(
                        "UPDATE transfers SET status='searching',share_url=?,share_pwd=?,"
                        "pan_type=?,error=NULL,updated_at=MAX(updated_at,?) WHERE id=?",
                        (share_url, share_pwd, drive_id, self._now(), row["id"]),
                    )
                    return self._read(row["id"])
            if candidate:
                raise TransferConflict("不能替换已指定的候选记录")
            return self._read(self._insert(
                work, drive_id, share_url, share_pwd, "searching", predecessor=observed,
            ))

    @contextmanager
    def reserve_candidate(self, work: Work, old, *, drive_id, share_url, isolated=False):
        """Only local journal creation belongs inside this reservation."""
        with self._write():
            if old:
                current = self._expect(old)
                require_predecessor(work, current)
                if persisted_drive_id(current) != drive_id:
                    raise TransferConflict("候选和旧记录必须属于同一网盘")
                if not isolated and pending_save(current):
                    raise TransferConflict("保存结果尚未确认，不能换源")
            else:
                self._expect_latest(work, None)
            if isolated:
                if not old:
                    raise TransferConflict("缺少原任务")
                require_work(work, current)
                self._expect_latest(work, current)
                require_intent(current)
                if current["save_task_id"] or current["share_url"] != share_url:
                    raise TransferConflict("原任务可接续或分享已变化，停止隔离恢复")
            yield self._insert(
                work, drive_id, share_url, old["share_pwd"] if isolated else "", "pending", predecessor=old,
            )

    def check_other_intents(self, work: Work, transfer_id, *, preserved_id):
        rows = self._db.execute(
            "SELECT t.* FROM transfers t WHERE cat=? AND season=? AND episode=? "
            "AND variant=? AND id<>? AND NOT EXISTS "
            "(SELECT 1 FROM replacement_commits r WHERE r.old_transfer_id=t.id)",
            (work.cat, work.season, work.episode, work.variant, transfer_id or -1),
        )
        for row in rows:
            if not pending_save(row) or not same_title(row["title"], work.title):
                continue
            if row["id"] == preserved_id and transfer_id and not row["save_task_id"]:
                require_intent(row)
                require_work(work, row)
                continue
            raise TransferConflict("同一作品仍有未确认的保存意图，请先核验原记录")

    def start_save(self, work: Work, expected, target, size, *, play_path, preserved_id):
        """Acquire the right to submit once, only after the intent commits."""
        with self._write():
            row = self._expect(expected, work)
            require_searchable(row)
            if row["status"] != "searching" or not target or type(size) is not int or size <= 0:
                raise TransferConflict("缺少精确选片或目标证据")
            self.check_other_intents(work, row["id"], preserved_id=preserved_id)
            if self._db.execute(
                "SELECT 1 FROM transfers WHERE id<>? AND save_target IN (?,?) LIMIT 1",
                (row["id"], target, play_path),
            ).fetchone():
                raise TransferConflict("目标仍有未决保存引用，禁止重复提交")
            timestamp = self._now()
            self._db.execute(
                "UPDATE transfers SET status='saving',save_target=?,save_started_at=?,"
                "save_task_id=NULL,save_file_fid=NULL,file_size=?,updated_at=MAX(updated_at,?) WHERE id=?",
                (target, timestamp, size, timestamp, row["id"]),
            )
            return self._read(row["id"])

    def accept_task(self, work: Work, expected, task_id):
        with self._write():
            row = self._expect(expected, work)
            require_intent(row)
            if row["save_task_id"] or row["save_file_fid"] or not valid_remote_id(task_id):
                raise TransferConflict("不能替换已确认的任务或文件")
            self._db.execute(
                "UPDATE transfers SET save_task_id=?,updated_at=MAX(updated_at,?) WHERE id=?",
                (task_id, self._now(), row["id"]),
            )
            return self._read(row["id"])

    def identify_file(self, work: Work, expected, fid):
        with self._write():
            row = self._expect(expected, work)
            require_intent(row)
            if row["save_file_fid"] or not valid_remote_id(fid):
                raise TransferConflict("不能替换目标文件标识")
            self._db.execute(
                "UPDATE transfers SET save_file_fid=?,updated_at=MAX(updated_at,?) WHERE id=?",
                (fid, self._now(), row["id"]),
            )
            return self._read(row["id"])

    def record_failure(self, work: Work, expected, error):
        """A timeout is diagnostic only. It never clears evidence."""
        with self._write():
            row = self._expect(expected, work)
            if row["status"] not in {"searching", "saving", "failed", "found"} or incomplete_save(row):
                raise TransferConflict("不能覆盖已发布、已清理或缺少证据的任务")
            self._db.execute(
                "UPDATE transfers SET status='failed',error=?,updated_at=MAX(updated_at,?) WHERE id=?",
                (error, self._now(), row["id"]),
            )
            return self._read(row["id"])

    def reject_save(self, work: Work, expected, *, failed_task=None, removed_fid=None):
        """Only a provider rejection/terminal failure or verified non-video removal."""
        with self._write():
            row = self._expect(expected, work)
            require_intent(row)
            if removed_fid is not None:
                if not valid_remote_id(removed_fid) or row["save_file_fid"] != removed_fid:
                    raise TransferConflict("目标文件身份已变化")
            elif (row["save_file_fid"] is not None or row["save_task_id"] != failed_task
                  or (failed_task is not None and not valid_remote_id(failed_task))):
                raise TransferConflict("尚未确认任务终态或已存在目标文件")
            error = "分享内为非视频伪装文件" if removed_fid else row["error"]
            self._db.execute(
                "UPDATE transfers SET status='failed',save_started_at=NULL,save_target=NULL,"
                "save_task_id=NULL,save_file_fid=NULL,error=?,updated_at=MAX(updated_at,?) WHERE id=?",
                (error, self._now(), row["id"]),
            )
            return self._read(row["id"])

    def confirm(self, work: Work, expected, target: TargetReadback, due_at, *, staged):
        """Commit verified readback and its exact expiry, or preserve the whole intent."""
        with self._write():
            row = self._expect(expected, work)
            target.verify(row)
            self._db.execute(
                "UPDATE transfers SET status=?,remote_path=?,file_size=?,error=NULL,"
                "save_started_at=NULL,save_target=NULL,save_task_id=NULL,save_file_fid=NULL,"
                "updated_at=MAX(updated_at,?) WHERE id=?",
                ("found" if staged else "done", target.path, target.size, self._now(), row["id"]),
            )
            self._schedule(row["id"], target.path, due_at)
            return self._read(row["id"])

    def stage(self, work: Work, expected):
        """Re-arm a verified candidate after a failed activation."""
        with self._write():
            row = self._expect(expected, work)
            require_saved(row)
            if row["status"] == "found":
                return row
            if row["status"] != "failed":
                raise TransferConflict("候选已发布或已退役")
            self._db.execute(
                "UPDATE transfers SET status='found',updated_at=MAX(updated_at,?) WHERE id=?", (self._now(), row["id"])
            )
            return self._read(row["id"])

    def repair_activation(self, work: Work, expected):
        with self._write():
            row = self._expect(expected, work)
            require_saved(row)
            if row["status"] != "failed":
                raise TransferConflict("只允许修复已保存的失败入口")
            self._db.execute(
                "UPDATE transfers SET status='done',error=NULL,updated_at=MAX(updated_at,?) WHERE id=?",
                (self._now(), row["id"]),
            )

    def publish(self, work: Work, staged, old, *, share_title, is_4k, ban_reason):
        with self._write():
            row = self._expect(staged, work)
            require_saved(row)
            if row["status"] != "found":
                raise TransferConflict("只能发布已核验的候选")
            if old:
                original = self._expect(old)
                require_predecessor(work, original)
                if original["id"] == row["id"] or persisted_drive_id(original) != persisted_drive_id(row):
                    raise TransferConflict("换源身份不一致")
            tid, timestamp = row["id"], self._now()
            self._db.execute(
                "UPDATE transfers SET status='done',error=NULL,updated_at=MAX(updated_at,?) WHERE id=?", (timestamp, tid)
            )
            self._db.execute(
                "INSERT INTO replacement_commits(candidate_id,old_transfer_id,committed_at) VALUES(?,?,?)",
                (tid, old["id"] if old else None, timestamp),
            )
            self._db.execute(
                "INSERT OR REPLACE INTO source_audits(cat,title,season,episode,variant,"
                "has_quark_source,is_4k,best_share_url,best_share_title,checked_at,check_status) "
                "VALUES(?,?,?,?,?,1,?,?,?,?,'selected_file')",
                (*work.args, work.variant, int(is_4k), row["share_url"], share_title, timestamp),
            )
            if ban_reason is not None and old:
                self._db.execute(
                    "INSERT OR REPLACE INTO dead_sources(source_url,source_type,reason,created_at,expires_at) "
                    "VALUES(?,'panshare',?,?,?)",
                    (old["share_url"], ban_reason, timestamp, timestamp + 7 * 86400),
                )

    def reset(self, expected, *, clear_audit, removed_path=None, terminal_task=None):
        """Only confirmed deletion after a terminal task can clear a live intent."""
        with self._write():
            row = self._expect(expected)
            if not can_verify_reset(row) or (pending_save(row) and (
                    terminal_task != row["save_task_id"] or removed_path != row["save_target"])):
                raise TransferConflict("未决保存未确认终态")
            if removed_path and removed_path != (row["remote_path"] or row["save_target"]):
                raise TransferConflict("删除目标与原记录不符")
            self._db.execute(
                "UPDATE transfers SET status='cleaned',remote_path=NULL,save_target=NULL,"
                "save_task_id=NULL,save_started_at=NULL,save_file_fid=NULL,error=?,updated_at=MAX(updated_at,?) WHERE id=?",
                ("管理员确认清理" if removed_path else "[管理台手动重置]", self._now(), row["id"]),
            )
            if clear_audit:
                self._db.execute(
                    "DELETE FROM source_audits WHERE cat=? AND title=? AND season=? AND episode=? "
                    "AND variant=? AND best_share_url=?",
                    (row["cat"], row["title"], row["season"], row["episode"], row["variant"], row["share_url"]),
                )

    def _retire(self, row, error):
        require_saved(row)
        if row["status"] != "done":
            raise TransferConflict("只能退役已发布的登记")
        # Schema 4 retires the active queue in the same transaction.
        self._db.execute(
            "UPDATE transfers SET status='cleaned',remote_path=NULL,error=?,updated_at=MAX(updated_at,?) WHERE id=?",
            (error, self._now(), row["id"]),
        )

    def retire_deleted(self, expected, *, mismatch=False):
        with self._write():
            for snapshot in expected:
                row = self._expect(snapshot)
                self._retire(row, "[自动巡检] 清除错配文件" if mismatch else row["error"])

    def retire_missing(self, expected, *, drive_id, paths, references):
        """Recheck the unresolved set without acquiring any drive locks inside SQLite."""
        with self._write():
            current = {r["id"]: dict(r) for r in self._db.execute("SELECT * FROM transfers") if unresolved(r)}
            if current != {r["id"]: dict(r) for r in references}:
                raise TransferConflict("未决引用已变化，停止自愈")
            for snapshot in expected:
                row = self._expect(snapshot)
                if persisted_drive_id(row) != drive_id or row["remote_path"] not in paths:
                    raise TransferConflict("目标所属网盘或路径不一致")
                self._retire(row, "remote file missing")

    def interrupt_stale_searches(self, max_age=3600):
        with self._write():
            now = self._now()
            self._db.execute(
                "UPDATE transfers SET status='failed',error='transfer interrupted',updated_at=MAX(updated_at,?) "
                "WHERE status='searching' AND save_started_at IS NULL AND save_task_id IS NULL "
                "AND save_target IS NULL AND save_file_fid IS NULL AND updated_at<?",
                (now, now - max_age),
            )

    def fail_pathless(self):
        with self._write():
            self._db.execute(
                "UPDATE transfers SET status='failed',error='done record has no saved path',updated_at=MAX(updated_at,?) "
                "WHERE status='done' AND (remote_path IS NULL OR remote_path='') "
                "AND save_started_at IS NULL AND save_task_id IS NULL AND save_target IS NULL "
                "AND save_file_fid IS NULL", (self._now(),),
            )

    def _schedule(self, tid, remote_path, due_at):
        result = self._db.execute("""
            INSERT INTO cleanup_queue (transfer_id,remote_path,due_at) VALUES (?,?,?)
            ON CONFLICT(transfer_id) WHERE cleaned=0 DO UPDATE
            SET due_at=MAX(cleanup_queue.due_at,excluded.due_at)
            WHERE cleanup_queue.remote_path=excluded.remote_path
        """, (tid, remote_path, due_at))
        if result.rowcount != 1:
            raise ValueError("active cleanup target differs from the transfer target")

    def due(self, limit=50):
        return self._db.execute(
            "SELECT * FROM cleanup_queue WHERE cleaned=0 AND due_at<=? ORDER BY due_at,id LIMIT ?",
            (self._now(), limit),
        ).fetchall()

    def defer(self, queue_id, seconds=86400):
        with self._write():
            self._db.execute(
                "UPDATE cleanup_queue SET due_at=MAX(due_at,?) WHERE id=? AND cleaned=0",
                (self._now() + seconds, queue_id),
            )

    def extend(self, queue_id, seconds):
        if type(seconds) is not int or seconds <= 0:
            raise ValueError("extension must be positive")
        with self._write():
            return self._db.execute(
                "UPDATE cleanup_queue SET due_at=MAX(due_at,?)+? WHERE id=? AND cleaned=0",
                (self._now(), seconds, queue_id),
            ).rowcount == 1

    def close_orphan(self, queue):
        with self._write():
            self._db.execute(
                "UPDATE cleanup_queue SET cleaned=1 WHERE id=? AND transfer_id=? AND remote_path=? "
                "AND cleaned=0 AND NOT EXISTS (SELECT 1 FROM transfers WHERE id=? AND status<>'cleaned')",
                (queue["id"], queue["transfer_id"], queue["remote_path"], queue["transfer_id"]),
            )
