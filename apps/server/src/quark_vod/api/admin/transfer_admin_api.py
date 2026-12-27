"""Authenticated transfer, recovery and storage lifecycle administration."""

import os
import time

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.integrations.strm import strm_manager
from quark_vod.application.playback import server as playback
from quark_vod.engine.drives.drives import (
    DriveError,
    driver_for_row,
    driver_for_share,
    parse_share,
    persisted_drive_id,
    require_drive_id,
)
from quark_vod.engine.transfer.transfer_runtime import TransferNotReady, incomplete_save, pending_save
from quark_vod.engine.matching.selection_snapshot import SelectionError


def _selection_error(exc):
    status = {
        "selection_stale": 409, "save_intent_unconfirmed": 409,
        "selection_busy": 503, "inventory_incomplete": 503,
    }.get(exc.code, 422)
    return JSONResponse(status_code=status, content={
        "error": str(exc), "code": "transfer_not_ready",
        "reason_code": exc.code, "phase": "inspect_source",
    })

router = APIRouter()


@router.delete("/api/admin/transfer/{transfer_id}", tags=["Whitebox Admin"])
@coordination.maintenance
def admin_reset_transfer(transfer_id: int, force: int = 0):
    """重置可确认的记录；未决保存意图必须先核对，避免重复提交。"""
    row = db.get_transfer_by_id(transfer_id)
    if row is None:
        return JSONResponse(
            status_code=404, content={"error": "记录不存在", "code": "transfer_not_found"}
        )
    with coordination.file_lock(
        coordination.work_lock_name(row["cat"], row["title"], row["season"], row["variant"] or ""),
        timeout=2,
    ):
        return _reset_transfer_locked(transfer_id, force)


def _reset_protection(row):
    try:
        if db.is_pinned(row["title"], row["cat"]) or db.recently_accessed(row["id"]):
            return JSONResponse(
                status_code=409,
                content={"error": "条目已置顶或近期访问，已保留", "code": "transfer_protected"},
            )
        if config.VOD_JELLYFIN_ENABLED:
            protected = cleanup.get_protected_titles()
            if cleanup.protected_title(row["title"], protected, row["cat"]):
                return JSONResponse(
                    status_code=409,
                    content={"error": "条目受观看或收藏保护，已保留", "code": "transfer_protected"},
                )
    except Exception:
        return JSONResponse(
            status_code=409,
            content={"error": "条目保护状态无法确认，已保留", "code": "transfer_protection_unknown"},
        )
    return None


def _reset_entry(row, transfer=None):
    """A historical transfer never owns its successor's shared entry or audit."""
    options = {"variant": row["variant"]} if row["variant"] else {}
    others = (
        db._conn()
        .execute(
            "SELECT id FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? "
            "AND variant=? AND id<>? AND status='done' AND remote_path IS NOT NULL",
            (row["cat"], row["title"], row["season"], row["episode"], row["variant"] or "", row["id"]),
        )
        .fetchone()
    )
    latest = db.get_transfer(row["cat"], row["title"], row["season"], row["episode"], **options)
    historical = row["status"] == "cleaned" or others or latest and latest["id"] != row["id"]
    if row["status"] == "cleaned":
        return False, False
    audit = db.get_source_audit(row["cat"], row["title"], row["season"], row["episode"], **options)
    owns_audit = bool(audit and row["share_url"] and audit["best_share_url"] == row["share_url"])
    sp = db.get_strm_path(row["cat"], row["title"], row["season"], row["episode"], **options)
    if sp and os.path.isfile(sp):
        with coordination.strm_write_lock(sp):
            current = strm_manager.read_strm(sp)
            if strm_manager.is_pending(current):
                return False, owns_audit and not historical
            remote = strm_manager.parse_live_remote_path(current)
            target = row["remote_path"] or row["save_target"]
            canonical = transfer.paths.write if transfer is not None else config.write_path
            if not remote or not target or canonical(remote) != canonical(target):
                if historical:
                    return False, False
                raise RuntimeError("entry is not owned by this transfer")
            restored = strm_manager.restore_pending(
                sp, row["cat"], row["title"], row["season"], row["episode"], **options
            )
            if not strm_manager.is_pending(strm_manager.read_strm(sp)):
                raise RuntimeError("STRM is still live")
            return restored, owns_audit and not historical
    if historical and transfer is None:
        return False, False
    if config.VOD_JELLYFIN_ENABLED:
        raise RuntimeError("mapped STRM missing")
    return False, owns_audit


def _commit_reset(row, clear_audit, reason):
    with db._conn() as con:
        con.execute("BEGIN IMMEDIATE")
        if dict(db.get_transfer_by_id(row["id"]) or {}) != dict(row):
            return False
        con.execute(
            "UPDATE transfers SET status='cleaned',remote_path=NULL,save_target=NULL,save_task_id=NULL,"
            "save_started_at=NULL,save_file_fid=NULL,error=?,updated_at=? WHERE id=?",
            (reason, db.now(), row["id"]),
        )
        if clear_audit:
            con.execute("DELETE FROM source_audits WHERE cat=? AND title=? AND season=? AND episode=? "
                        "AND variant=? AND best_share_url=?",
                        (row["cat"], row["title"], row["season"], row["episode"],
                         row["variant"] or "", row["share_url"]))
    return True


def _reset_transfer_locked(transfer_id, force=0):
    if force:
        return _force_reset(transfer_id)
    con = db._conn()
    row = con.execute("SELECT * FROM transfers WHERE id=?", (transfer_id,)).fetchone()
    if not row:
        return JSONResponse(
            status_code=404, content={"error": "记录不存在", "code": "transfer_not_found"}
        )
    if pending_save(row):
        return JSONResponse(
            status_code=409,
            content={
                "error": "原转存意图结果未知，已保留原任务和播放入口；请先通过原转存流程恢复并确认终态，待保存意图清除后再重置",
                "code": "save_intent_unconfirmed",
            },
        )
    denied = _reset_protection(row)
    if denied is not None:
        return denied
    try:
        restored, clear_audit = _reset_entry(row)
    except Exception:
        return JSONResponse(
            status_code=409,
            content={"error": "无法确认或还原本任务入口，数据库未修改", "code": "strm_restore_failed"},
        )
    if not _commit_reset(row, clear_audit, "[管理台手动重置]"):
        return JSONResponse(status_code=409, content={"code": "recovery_conflict", "error": "记录已变化"})
    playback.invalidate_transfer_cache(transfer_id)
    return {"ok": True, "id": transfer_id, "strm_restored": restored}


def _force_reset(transfer_id):
    row = db.get_transfer_by_id(transfer_id)
    if not row:
        return JSONResponse(
            status_code=404, content={"error": "记录不存在", "code": "transfer_not_found"}
        )
    row = dict(row)
    # Without a task identity, neither an empty target nor elapsed time proves
    # that a submitted save cannot create an object after this reset returns.
    if incomplete_save(row) or (row.get("save_started_at") and not row.get("save_task_id")):
        return JSONResponse(
            status_code=409,
            content={
                "error": "保存记录不完整或缺少可确认终态的任务标识，已保留原任务和播放入口",
                "code": "save_intent_unconfirmed",
            },
        )
    denied = _reset_protection(row)
    if denied is not None:
        return denied
    try:
        drive_id = persisted_drive_id(row)
        require_drive_id(drive_id, "remove")
        if row.get("save_task_id"):
            require_drive_id(drive_id, "resume")
        transfer = driver_for_row(
            row,
            playback.get_openlist(),
            "remove",
            preferred=playback.get_transfer() if drive_id == "quark" else None,
        )
    except TransferNotReady:
        return JSONResponse(
            status_code=409,
            content={"error": "原账号或挂载已改变，已保留记录", "code": "transfer_owner_unavailable"},
        )
    except DriveError:
        return JSONResponse(
            status_code=422,
            content={"error": "原记录所属网盘当前不支持清理", "code": "unsupported_drive"},
        )
    from quark_vod.engine.drives.drive_plugins import operation

    with operation(transfer):
        return _force_reset_owned(transfer_id, row, transfer)


def _force_reset_owned(transfer_id, row, transfer):
    # A running remote task may create an object after deletion; prove terminal first.
    if row.get("save_task_id"):
        try:
            transfer.drive.wait_task(row["save_task_id"])
        except Exception:
            return JSONResponse(
                status_code=409,
                content={"error": "远端保存任务尚不能确认终态", "code": "save_intent_unconfirmed"},
            )
    target = row.get("remote_path") or row.get("save_target")
    if not target and (row.get("save_started_at") or row["status"] == "saving"):
        return JSONResponse(
            status_code=409,
            content={"error": "保存意图没有可确认的精确目标", "code": "save_intent_unconfirmed"},
        )
    if target:
        target = transfer.paths.write(target)
        if len(transfer.paths.leaf_parts(target)) != 2:
            return JSONResponse(
                status_code=409,
                content={"error": "远端对象不属于点播专用槽位", "code": "transfer_target_rejected"},
            )

        if not cleanup.exclusive_leaf(transfer, target, row):
            return JSONResponse(
                status_code=409,
                content={"error": "目标仍被其他转存记录引用，已保留", "code": "transfer_target_in_use"},
            )
        if not cleanup._registered_leaf(transfer, target, [row]):
            return JSONResponse(
                status_code=409,
                content={
                    "error": "远端文件类型或大小已变化或无法确认，已保留",
                    "code": "transfer_target_unconfirmed",
                },
            )
    live_snapshots = cleanup._live_snapshots(row, transfer) if target else {}
    try:
        restored, clear_audit = _reset_entry(row, transfer)
    except Exception:
        cleanup._restore_live_snapshots(row, transfer, target, live_snapshots)
        return JSONResponse(
            status_code=409,
            content={
                "error": "无法确认或还原本任务入口，已停止远端删除",
                "code": "strm_restore_failed",
            },
        )
    if target:
        try:
            if (not cleanup.exclusive_leaf(transfer, target, row) or _reset_protection(row) is not None
                    or not cleanup._registered_leaf(transfer, target, [row])):
                raise RuntimeError("remote identity changed")
            if not cleanup.delete_verified(transfer, target, [row]):
                raise RuntimeError("remote deletion unconfirmed")
        except Exception:
            cleanup._restore_live_snapshots(row, transfer, target, live_snapshots)
            return JSONResponse(
                status_code=503,
                content={
                    "error": "远端未确认删除；保存状态保留，可重试",
                    "code": "transfer_delete_unconfirmed",
                },
            )
    if not _commit_reset(row, clear_audit, "管理员确认清理"):
        return JSONResponse(status_code=409, content={"code": "recovery_conflict", "error": "记录已变化"})
    playback.invalidate_transfer_cache(transfer_id)
    return {"ok": True, "id": transfer_id, "strm_restored": restored}


class ResolveRequest(BaseModel):
    cat: str = Field(max_length=100)
    title: str = Field(max_length=200)
    season: int = Field(default=0, ge=0, le=1000)
    episode: int = Field(default=0, ge=0, le=10000)
    variant: str = Field(default="", pattern="^(hdr|sdr|dubbed|remux)?$")
    share_url: str = Field(max_length=500)
    share_title: str = Field(default="", max_length=256, strict=True)
    selected_fid: str = Field(default="", max_length=200)
    selection_ref: str = Field(default="", strict=True, pattern="^(?:[A-Za-z0-9_-]{32})?$")
    apply_season: bool = False
    reason: str = Field(
        default="corrupted",
        pattern="^(dv_color_issue|wrong_audio|wrong_episode|hardcoded_ad|corrupted|quality_upgrade)$",
    )

    @field_validator("share_title")
    @classmethod
    def validate_share_title(cls, value):
        if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
            raise ValueError("share_title must not contain control characters")
        return value


@router.post("/api/admin/resolve")
def admin_resolve(req: ResolveRequest):
    from quark_vod.engine.matching.identity import Work

    work = Work(req.cat, req.title, req.season, req.episode, req.variant)
    try:
        ref = parse_share(req.share_url)
        require_drive_id(ref.drive_id, "save")
        transfer = driver_for_share(
            ref,
            playback.get_openlist(),
            "save",
            preferred=playback.get_transfer() if ref.drive_id == "quark" else None,
        )
    except DriveError:
        return JSONResponse(
            status_code=422,
            content={"error": "分享所属网盘当前不支持转存", "code": "unsupported_drive"},
        )
    options = {"variant": req.variant} if req.variant else {}
    if req.share_title:
        options["share_title"] = req.share_title
    if req.selected_fid:
        options["selected_fid"] = req.selected_fid
    if req.selection_ref:
        options["selection_ref"] = req.selection_ref
    try:
        from quark_vod.engine.drives.drive_plugins import operation

        with operation(transfer):
            tid, remote = transfer.transfer(*work.args, req.share_url, **options)
            saved = db.get_transfer_by_id(tid)
            if not saved or saved["status"] != "done":
                raise TransferNotReady("候选尚未发布，请接续原恢复任务")
            playback._finish(work, tid, remote)
        return {"ok": True, "transfer_id": tid, "state": "ready"}
    except SelectionError as exc:
        return _selection_error(exc)
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "error": "所选文件保存或读取尚未就绪",
                "type": type(exc).__name__,
                "code": "transfer_not_ready",
            },
        )


@router.post("/api/admin/replace")
@coordination.maintenance
def admin_replace(req: ResolveRequest):
    from quark_vod.engine.transfer.replacement import ReplacementUnavailable, replace

    transfer = playback.get_transfer()
    try:
        return replace(req, transfer, playback._finish, playback.invalidate_transfer_cache)
    except SelectionError as exc:
        return _selection_error(exc)
    except ReplacementUnavailable as exc:
        return JSONResponse(status_code=exc.status, content={"error": str(exc), "code": exc.code})
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "error": "新源保存或激活尚未完成；旧文件已保留，可重试原选择",
                "type": type(exc).__name__,
                "code": "replacement_not_ready",
            },
        )


class RecoveryRequest(BaseModel):
    preview_id: str = Field(min_length=16, max_length=128)
    revision: str = Field(min_length=64, max_length=64)
    idempotency_key: str = Field(min_length=8, max_length=128)
    accept_duplicate_risk: bool = False


def _recovery_call(callback):
    from quark_vod.engine.transfer.replacement import ReplacementUnavailable
    from quark_vod.engine.transfer.transfer_runtime import _request_context
    from quark_vod.engine.transfer.transfer_recovery import RecoveryUnavailable

    prior = getattr(_request_context, "deadline", None)
    _request_context.deadline = time.monotonic() + config.TRANSFER_TIMEOUT
    try:
        return callback()
    except (RecoveryUnavailable, ReplacementUnavailable) as exc:
        return JSONResponse(status_code=exc.status, content={"error": str(exc), "code": exc.code})
    except coordination.Busy:
        raise
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "error": "核验或恢复尚未完成，原任务和已有恢复任务均已保留，请重新核验后继续",
                "code": "recovery_not_ready",
                "type": type(exc).__name__,
            },
        )
    finally:
        _request_context.deadline = prior


@router.get("/api/admin/transfer/{transfer_id}/recovery")
def admin_recovery_preview(transfer_id: int):
    from quark_vod.engine.transfer.transfer_recovery import preview

    transfer = playback.get_transfer()
    return _recovery_call(lambda: preview(transfer_id, transfer))


@router.post("/api/admin/transfer/{transfer_id}/recovery")
@coordination.maintenance
def admin_recovery_execute(transfer_id: int, req: RecoveryRequest):
    from quark_vod.engine.transfer.transfer_recovery import execute

    transfer = playback.get_transfer()
    return _recovery_call(
        lambda: execute(
            transfer_id, req, transfer, playback._finish, playback.invalidate_transfer_cache
        )
    )


@router.get("/api/admin/transfers")
def admin_transfers(
    status: str = "", q: str = "", page: int = Query(1, ge=1), size: int = Query(30, ge=1, le=100)
):
    where = []
    args = []
    if status:
        if status not in ("pending", "searching", "found", "saving", "done", "failed", "cleaned"):
            return JSONResponse(
                status_code=422, content={"error": "未知任务状态", "code": "invalid_transfer_status"}
            )
        where.append("status=?")
        args.append(status)
    if q:
        where.append("instr(title,?)>0")
        args.append(q[:200])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    con = db._conn()
    total = con.execute("SELECT COUNT(*) FROM transfers" + clause, args).fetchone()[0]
    rows = con.execute(
        """
        SELECT id,cat,title,season,episode,variant,status,file_size,created_at,updated_at,
               save_started_at,save_target,save_task_id,save_file_fid,
               (SELECT COUNT(*) FROM plays p WHERE p.transfer_id=transfers.id) AS play_count
        FROM transfers
        """
        + clause
        + " ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
        [*args, size, (page - 1) * size],
    )
    from quark_vod.engine.transfer.transfer_audit import latest
    from quark_vod.engine.transfer.transfer_recovery import recovery_origin

    items = []
    for row in rows:
        public = (
            "id",
            "cat",
            "title",
            "season",
            "episode",
            "variant",
            "status",
            "file_size",
            "created_at",
            "updated_at",
            "play_count",
        )
        item = {field: row[field] for field in public}
        item["manual_review"] = incomplete_save(row)
        item["recovery_available"] = bool(row["save_started_at"])
        item["audit"] = latest(item["id"])
        origin = recovery_origin(item)
        if origin is not None:
            item["recovery_origin_id"] = origin
            item["recovery_available"] = True
        items.append(item)
    return {"items": items, "total": total, "page": page, "size": size}


@router.get("/api/admin/lifecycle")
def admin_lifecycle():
    from quark_vod.infrastructure.database.storage_status import snapshot

    con = db._conn()
    now = db.now()
    with con:
        con.execute("BEGIN")
        result = snapshot(con, now)
        result["pins"] = db.explicit_pins(con)
        result["bans"] = [
            dict(row)
            for row in con.execute(
                """
            SELECT source_url,reason,expires_at FROM dead_sources WHERE expires_at>?
            ORDER BY created_at DESC LIMIT 500
        """,
                (now,),
            )
        ]
    return result


class LifecycleRequest(BaseModel):
    action: str
    cat: str = ""
    title: str = Field(default="", max_length=200)
    id: int = Field(default=0, ge=0, le=2**63 - 1)
    source_url: str = Field(default="", max_length=500)

    @field_validator("id", mode="before")
    @classmethod
    def record_id(cls, value):
        # Older clients can send decimal strings. Never coerce true to row 1.
        if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()):
            return value
        raise ValueError("invalid record ID")


_LIFECYCLE_CONFLICTS = {
    "lifecycle_changed": "记录已变更，请刷新列表",
    "pin_protected_by_subscription": "作品仍在追更订阅中，请先在影院或追更页取消本季追更",
    "ambiguous_pin_match": "存在多部同名或衍生保护作品，请刷新列表后按具体条目取消",
}


def _change_lifecycle(req):
    if req.action == "pin":
        db.pin_item(req.cat, req.title, reason="manual")
    elif req.action == "unpin":
        db.unpin_item(req.cat, req.title, pin_id=req.id)
    elif req.action == "ban":
        db.mark_dead_source(req.source_url, reason="manual")
    else:
        with db._conn() as con:
            if req.action == "extend":
                change = con.execute("""
                    UPDATE cleanup_queue SET due_at=MAX(due_at,?)+?
                    WHERE id=? AND cleaned=0
                """, (db.now(), 7 * 86400, req.id))
            else:
                change = con.execute(
                    "DELETE FROM dead_sources WHERE source_url=?",
                    (db._canonical_source(req.source_url),),
                )
            if not change.rowcount:
                return "lifecycle_changed"


@router.post("/api/admin/lifecycle")
def admin_lifecycle_update(req: LifecycleRequest):
    if req.action not in {"pin", "unpin", "extend", "ban", "unban"}:
        return JSONResponse(
            status_code=422, content={"error": "未知操作", "code": "invalid_lifecycle_action"}
        )
    needs_title = req.action == "pin" or (req.action == "unpin" and not req.id)
    if needs_title and not db._pin_title(req.title):
        return JSONResponse(status_code=422, content={"error": "请输入作品名", "code": "invalid_title"})
    try:
        with coordination.playback_lease():
            conflict = _change_lifecycle(req)
    except db.PinConflict as exc:
        conflict = exc.code
    except coordination.Busy:
        return JSONResponse(
            status_code=409, content={"error": "正在执行维护，请稍后重试", "code": "resource_busy"}
        )
    if conflict:
        return JSONResponse(
            status_code=409, content={"error": _LIFECYCLE_CONFLICTS[conflict], "code": conflict}
        )
    return {"ok": True}
