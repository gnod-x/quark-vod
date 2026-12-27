"""The single submission and readback path for TransferService.

Only an empty, newly prepared destination can enter submit_save. Resuming an
intent has no access to source credentials or a submit callback.
"""

import os
import time

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_owners
from quark_vod.engine.transfer import transfer_audit
from quark_vod.engine.drives.drive_common import safe_name
from quark_vod.engine.drives.drives import persisted_drive_id
from quark_vod.engine.transfer.transfer_runtime import (
    ConfirmedNonVideo, SaveRejected, TransferFailed, TransferNeedsReview,
    TransferNotReady, TransferTaskFailed, VIDEO_EXTS, pending_save,
)


def _valid_id(value):
    return (type(value) in (str, int) and bool(str(value).strip()) and str(value) != "0"
            and str(value) == str(value).strip() and not any(ord(c) < 32 for c in str(value))
            and len(str(value)) <= 512 and (type(value) is str or value > 0))


def source_identity(selected):
    name, size = selected.get("file_name"), selected.get("size")
    if (not safe_name(name) or not _valid_id(selected.get("fid"))
            or selected.get("dir", False) is not False or type(size) is not int or size <= 0):
        raise TransferFailed("分享文件身份不完整")
    return str(selected["fid"]), str(selected.get("parent_fid", "0")), name, size


def guard_other_intents(work, transfer_id):
    """Do not let a newer empty row hide an earlier unknown submission."""
    from quark_vod.engine.transfer import replacement
    from quark_vod.engine.matching.identity import same_title
    rows = db._conn().execute(
        "SELECT t.* FROM transfers t WHERE cat=? AND season=? AND episode=? "
        "AND variant=? AND id<>? AND NOT EXISTS "
        "(SELECT 1 FROM replacement_commits r WHERE r.old_transfer_id=t.id)",
        (work.cat, work.season, work.episode, work.variant, transfer_id or -1),
    )
    for row in rows:
        if not pending_save(row) or not same_title(row["title"], work.title):
            continue
        state = replacement.read_journal(work)
        if (state and transfer_id and state.get("preserve_old") is True
                and state.get("duplicate_risk_accepted") is True and state.get("old_id") == row["id"]
                and state.get("candidate_id") == transfer_id and row["id"] != transfer_id):
            continue
        raise TransferNeedsReview("同一作品仍有未确认的保存意图，请先核验原记录")


def verified_target(entries, name, size, fid=None):
    """Match by unique name initially, then by the recorded destination ID.

    After a format repair the extension can change. No other rename is valid.
    A name collision must never become evidence that a target is absent.
    """
    if not isinstance(entries, list) or not safe_name(name) or (fid is not None and not _valid_id(fid)):
        raise TransferNotReady("目标目录未完整核验")
    names, ids = {}, {}
    for entry in entries:
        if (not isinstance(entry, dict) or not safe_name(entry.get("name"))
                or type(entry.get("is_dir")) is not bool or not _valid_id(entry.get("fid"))):
            raise TransferNotReady("目标文件身份尚未确认")
        key = str(entry["fid"])
        if key in ids or entry["name"] in names:
            raise TransferNotReady("目标文件身份不唯一")
        ids[key] = names[entry["name"]] = entry
    entry = names.get(name)
    if fid:
        saved = ids.get(str(fid))
        if entry is not None and saved is not entry:
            raise TransferNotReady("原转存文件标识已变化")
        entry = saved
    if entry is None:
        return None
    if entry["is_dir"]:
        raise TransferFailed("转存目录同名对象无法确认为唯一文件")
    if type(size) is not int or size <= 0 or type(entry.get("size")) is not int or entry["size"] != size:
        raise TransferNotReady("原任务文件大小不符，停止自动覆盖")
    if entry["name"] != name:
        stem, ext = os.path.splitext(name)
        repaired, suffix = os.path.splitext(entry["name"])
        if ext.lower() in VIDEO_EXTS or stem != repaired or suffix.lower() not in VIDEO_EXTS:
            raise TransferNotReady("原转存文件路径已变化")
    return entry


class SaveConfirmation:
    """One work-locked attempt, pinned to one transfer row through publication."""

    def __init__(self, service, work, row, *, staged):
        self.service = service
        self.drive = service.drive
        self.work = work
        self.row = dict(row)
        self.staged = staged
        self.options = dict(work.options, _transfer_id=row["id"])
        self.phase = "inspect_source"

    def _update(self, **changes):
        self.row = db.upsert_transfer(*self.work.args, **self.options, _expected=self.row,
                                      _snapshot=True, **changes)

    def fail(self, exc):
        transfer_audit.record(self.row["id"], self.phase, outcome="failed",
                              code=getattr(exc, "code", None), error_type=type(exc).__name__,
                              diagnostic=getattr(exc, "diagnostic", None))
        # A stale observer must not write an error over a newer receipt.
        current = db.get_transfer_by_id(self.row["id"])
        if current and dict(current) == self.row:
            self._update(status="failed", error=type(exc).__name__ + ": " + str(exc)[:180])

    def _terminal_failure(self):
        self._update(status="failed", save_started_at=None, save_target=None,
                     save_task_id=None, save_file_fid=None)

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
        guard_other_intents(self.work, self.row["id"])
        for other in db._conn().execute(
                "SELECT * FROM transfers WHERE id<>? AND save_target IS NOT NULL", (self.row["id"],)):
            if self.service.paths.write(other["save_target"]) == target:
                raise TransferNeedsReview("目标仍有未决保存引用，禁止重复提交")
        binding = drive_owners.bind_destination(
            self.row, self.service, target.rsplit("/", 1)[0], identity)
        self._update(status="saving", save_target=target, save_started_at=db.now(),
                     save_task_id=None, save_file_fid=None, file_size=size)
        self.phase = "submit_save"
        transfer_audit.record(self.row["id"], self.phase, outcome="started")
        if (drive_owners.require(self.row, self.service) != binding
                or dict(db.get_transfer_by_id(self.row["id"]) or {}) != self.row):
            raise TransferNotReady("提交前记录或账号已变化，停止保存")
        try:
            task = self.drive.submit_save(*prepared, folder)
        except SaveRejected:
            self._terminal_failure()
            raise
        if task is not None:
            if not _valid_id(task):
                raise TransferNotReady("远端任务标识无效，保留原提交")
            self._update(save_task_id=str(task))
            transfer_audit.record(self.row["id"], "query_task", outcome="accepted")

        return binding

    def _poll(self, lookup, submitted):
        task = self.row["save_task_id"]
        if task is not None and not _valid_id(task):
            raise TransferNeedsReview("任务标识损坏，请先核验原任务")
        if task:
            self.phase = "query_task"
            try:
                self.drive.wait_task(task)
            except TransferTaskFailed:
                self._terminal_failure()
                raise
        elif not submitted:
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
                or not service.paths.leaf_parts(target) or service.paths.write(target) != target):
            raise TransferNotReady("转存目标记录无效，停止自动重试")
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
        if not _valid_id(folder):
            raise TransferNotReady("无法确认原转存目录")

        identity = drive_owners.folder_identity(self.drive, folder)
        if not prepared:
            drive_owners.verify_destination(binding, parent, identity)

        def lookup():
            return verified_target(self.drive.list_folder(folder), name, size, self.row["save_file_fid"])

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
            self._update(save_file_fid=str(item["fid"]))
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
        target = parent + "/" + item["name"]
        tid = self.row["id"]
        if (dict(db.get_transfer_by_id(tid) or {}) != self.row
                or drive_owners.require(self.row, service) != binding):
            raise TransferNotReady("目标记录或归属已变化，停止保存确认")
        if owned and binding:
            drive_owners.remember_file(tid, service, target, item, binding=binding)
        db.complete_transfer(*self.work.args, target, size, db.now() + config.KEEP_DAYS * 86400,
                             _expected=self.row, _staged=self.staged, **self.options)
        transfer_audit.record(tid, "verify_target", outcome="saved")
        try:
            self.drive.refresh_playback(service.paths.play(target))
        except Exception:
            pass
        return tid, target
