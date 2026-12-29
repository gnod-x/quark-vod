"""The single submission and readback path for TransferService.

Only an empty, newly prepared destination can enter submit_save. Resuming an
intent has no access to source credentials or a submit callback.
"""

import os
import time

from quark_vod.domain.transfer_state import (
    VIDEO_EXTS, TargetReadback, TransferConflict,
    pending_save, persisted_drive_id, poll_save_action, require_intent, valid_remote_id, verified_target,
)
from quark_vod.engine.transfer import replacement_journal
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_protocol, drive_owners
from quark_vod.engine.transfer import transfer_audit
from quark_vod.domain.drive_paths import safe_name
from quark_vod.domain.transfer_errors import (
    ConfirmedNonVideo,
    SaveRejected,
    TransferFailed,
    TransferNeedsReview,
    TransferNotReady,
    TransferTaskFailed,
)


def source_identity(selected):
    name, size = selected.get("file_name"), selected.get("size")
    if (not safe_name(name) or not valid_remote_id(selected.get("fid"))
            or selected.get("dir", False) is not False or type(size) is not int or not 0 < size < 2**63):
        raise TransferFailed("分享文件身份不完整")
    return str(selected["fid"]), str(selected.get("parent_fid", "0")), name, size


def guard_other_intents(work, transfer_id):
    """Do not let a newer empty row hide an earlier unknown submission."""
    state = replacement_journal.read(work) if transfer_id else None
    preserved_id = None
    if (state and state.get("preserve_old") is True and state.get("duplicate_risk_accepted") is True
            and state.get("candidate_id") == transfer_id and state.get("old_id") != transfer_id):
        preserved_id = state.get("old_id")
    try:
        db.transfers().check_other_intents(work, transfer_id, preserved_id=preserved_id)
    except TransferConflict as exc:
        raise TransferNeedsReview(str(exc)) from exc
    return preserved_id


class SaveConfirmation:
    """One work-locked attempt, pinned to one transfer row through publication."""

    def __init__(self, service, work, row, *, staged):
        self.service = service
        self.drive = service.drive
        self.work = work
        self.row = dict(row)
        self.staged = staged
        self.ledger = db.transfers()
        self.phase = "inspect_source"

    def fail(self, exc):
        transfer_audit.record(self.row["id"], self.phase, outcome="failed",
                              code=getattr(exc, "code", None), error_type=type(exc).__name__,
                              diagnostic=getattr(exc, "diagnostic", None))
        # A stale observer must not write an error over a newer receipt.
        try:
            self.row = self.ledger.record_failure(
                self.work, self.row, type(exc).__name__ + ": " + str(exc)[:180]
            )
        except TransferConflict:
            pass  # The newer row wins. Propagate the original operation error.

    def _submit(self, target, size, folder, identity, prepared):
        self.drive.check_write_ready()
        ok, _ = self.drive.check_capacity(size)
        if ok is not True:
            raise TransferFailed("网盘剩余空间不足以保存所选视频")
        if (self.drive.folder_id(target.rsplit("/", 1)[0]) != folder
                or drive_owners.folder_identity(self.drive, folder) != identity):
            raise TransferNotReady("转存目标目录已变化")
        if pending_save(self.row) or self.row["remote_path"]:
            raise TransferNeedsReview("已有云端记录，停止重复提交")
        preserved_id = guard_other_intents(self.work, self.row["id"])
        aliases = self.service.paths.aliases(target)
        binding = drive_owners.bind_destination(
            self.row, self.service, target.rsplit("/", 1)[0], identity)
        # The first empty listing may predate a slow quota check or an owner write.
        if self.drive.list_folder(folder) != []:
            raise TransferNeedsReview("目标目录在提交前已变化，停止保存")
        self.row = self.ledger.start_save(
            self.work, self.row, target, size,
            play_path=self.service.paths.play(target), preserved_id=preserved_id, aliases=aliases,
        )
        self.phase = "submit_save"
        transfer_audit.record(self.row["id"], self.phase, outcome="started")
        if (self.drive.folder_id(target.rsplit("/", 1)[0]) != folder
                or drive_owners.folder_identity(self.drive, folder) != identity
                or drive_owners.require(self.row, self.service) != binding
                or dict(db.get_transfer_by_id(self.row["id"]) or {}) != self.row):
            raise TransferNotReady("提交前记录或账号已变化，停止保存")
        try:
            task = self.drive.submit_save(*prepared, folder)
        except SaveRejected:
            self.row = self.ledger.reject_save(self.work, self.row)
            raise
        if task is not None:
            if not valid_remote_id(task):
                raise TransferNotReady("远端任务标识无效，保留原提交")
            self.row = self.ledger.accept_task(self.work, self.row, str(task))
            transfer_audit.record(self.row["id"], "query_task", outcome="accepted")

        return binding

    def _poll(self, lookup, submitted):
        task = self.row["save_task_id"]
        action = poll_save_action(task, submitted=submitted)
        if action == "invalid_task":
            raise TransferNeedsReview("任务标识损坏，请先核验原任务")
        if action == "query_task":
            self.phase = "query_task"
            try:
                self.drive.wait_task(task)
            except TransferTaskFailed:
                self.row = self.ledger.reject_save(self.work, self.row, failed_task=task)
                raise
        elif action == "manual_review":
            raise TransferNeedsReview("原提交缺少任务 ID 且目标文件不存在，请在转存任务页核验并人工恢复")
        self.phase = "verify_target"
        deadline = time.monotonic() + min(30, config.PROBE_VERIFY_TIMEOUT)
        while True:
            item = lookup()
            if item:
                return item
            if time.monotonic() >= deadline:
                raise TransferNotReady("任务已提交，目标视频尚未可见；稍后重试将只核对原任务")
            time.sleep(1)

    def confirm(self, target, size, *, prepared=None):
        """Reconcile first. Only a fresh selection supplies a prepared source."""
        self.phase = "prepare_target" if prepared else "verify_target"
        service = self.service
        if (persisted_drive_id(self.row) != service.drive_id
                or not service.paths.leaf_parts(target) or service.paths.write(target) != target
                or service.paths.write(service.paths.play(target)) != target):
            raise TransferNotReady("转存目标记录无效，停止自动重试")
        if prepared is None:
            require_intent(self.row)
        self.ledger.check_target(self.row["id"], service.drive_id, service.paths.aliases(target))
        parent, name = target.rsplit("/", 1)
        binding = drive_owners.require(self.row, service)
        if prepared:
            if not binding:
                raise TransferNotReady("提交前缺少账号绑定")
            self.drive.ensure_root()
            if self.drive.mkdir(parent) is not True:
                raise TransferFailed("远程存储后端未确认创建转存目录")
        elif not self.row["save_started_at"] or self.row["save_target"] != target:
            raise TransferNeedsReview("保存意图不完整，停止自动重试")
        folder = self.drive.folder_id(parent)
        if not valid_remote_id(folder):
            raise TransferNotReady("无法确认原转存目录")

        identity = drive_owners.folder_identity(self.drive, folder)
        if not prepared:
            drive_protocol.verify_destination(binding, parent, identity)

        def lookup():
            entries = self.drive.list_folder(folder)
            item = verified_target(entries, name, size, self.row["save_file_fid"])
            if prepared and not pending_save(self.row) and not item and entries:
                raise TransferNeedsReview("目标目录含未确认对象，停止保存")
            return item

        item = lookup()
        submitted = prepared is not None and item is None
        if submitted:
            binding = self._submit(target, size, folder, identity, prepared)
        if item is None:
            item = self._poll(lookup, submitted)
        self.phase = "verify_target"
        if (self.drive.folder_id(parent) != folder
                or drive_owners.folder_identity(self.drive, folder) != identity):
            raise TransferNotReady("目标父目录身份已变化")
        owned = submitted or prepared is None
        if owned and not self.row["save_file_fid"]:
            self.row = self.ledger.identify_file(self.work, self.row, str(item["fid"]))
        if drive_owners.require(self.row, service) != binding:
            raise TransferNotReady("保存期间账号绑定已变化")
        if os.path.splitext(item["name"])[1].lower() not in VIDEO_EXTS:
            if not owned:
                raise TransferNotReady("已有非标准文件缺少转存归属，已保留")
            try:
                fixed = service.sniff_and_fix_file(item, parent)
            except ConfirmedNonVideo:
                service._discard_confirmed_nonvideo(self.work, self.row, item, parent)
                raise
            if (not fixed or self.drive.folder_id(parent) != folder
                    or fixed.get("path") != parent + "/" + fixed.get("name", "")
                    or not verified_target([dict(fixed, is_dir=False)], name, size, item["fid"])
                    or os.path.splitext(fixed["name"])[1].lower() not in VIDEO_EXTS):
                raise TransferNotReady("原转存文件格式尚未确认，请稍后重试")
            # A rename acknowledgement alone cannot prove the new name belongs to this ID.
            item = lookup()
            if (item is None or item["name"] != fixed["name"] or self.drive.folder_id(parent) != folder
                    or drive_owners.folder_identity(self.drive, folder) != identity):
                raise TransferNotReady("格式修复后无法回读原文件，保留转存意图")
        else:
            # Pin the observed ID across the SQLite write, including first adoption
            # after a lost reply. An equal-size replacement is not the same file.
            checked = verified_target(self.drive.list_folder(folder), item["name"], size, item["fid"])
            if (not checked or checked["name"] != item["name"] or self.drive.folder_id(parent) != folder
                    or drive_owners.folder_identity(self.drive, folder) != identity):
                raise TransferNotReady("确认期间目标身份已变化，停止发布")
        target = parent + "/" + item["name"]
        tid = self.row["id"]
        if (dict(db.get_transfer_by_id(tid) or {}) != self.row
                or drive_owners.require(self.row, service) != binding):
            raise TransferNotReady("目标记录或归属已变化，停止保存确认")
        if owned and binding:
            drive_owners.remember_file(tid, service, target, item, binding=binding)
        self.row = self.ledger.confirm(
            self.work, self.row, TargetReadback(target, size, str(item["fid"])),
            db.now() + config.KEEP_DAYS * 86400, staged=self.staged, aliases=service.paths.aliases(target),
        )
        transfer_audit.record(tid, "verify_target", outcome="saved")
        try:
            self.drive.refresh_playback(service.paths.play(target))
        except Exception:
            pass
        return tid, target
