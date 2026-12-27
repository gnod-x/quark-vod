"""Admission, add and replacement execution, and status reconciliation."""

import logging
import secrets
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.drives.drives import parse_share
from quark_vod.engine.matching.identity import Work
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.engine.transfer.transfer_runtime import pending_save

from .catalog import CINEMA2, _options
from .gateway import _core_resolve, _queue_preheat
from .library import (
    _ensure_metadata,
    _pending_entry_lock,
    _refresh_work,
    _register_pending,
    _sync_season_entries,
    _work_strm_path,
    playback_links,
)
from .receipts import _job_receipt
from .sources import _inspect, _selected, _share_service
from .state import _lock, _recall, _remember

_jobs = OrderedDict()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="portal-add")

_slots = threading.BoundedSemaphore(4)


def _choice_key(selected):
    candidate = selected.get("candidate")
    return (getattr(candidate, "share_url", ""), selected.get("selected_fid", ""),
            (selected.get("selection") or {}).get("file", ""))


def _submit_job(ident, selected, job):
    """Commit a private receipt before handing a write to the executor."""
    job["id"] = ident
    job["choice"] = _choice_key(selected)
    job["updated_at"] = int(time.time())
    try:
        _job_receipt(ident, job)
        _remember(_jobs, ident, job, ttl=3600)
        _pool.submit(_do_add, dict(selected), job)
    except Exception:
        with _lock:
            _jobs.pop(ident, None)
        _slots.release()
        raise


def _do_add(selected, job):
    from quark_vod.engine.matching import selection_snapshot
    try:
        work = selected["work"]
        item = work["item"]
        candidate = selected["candidate"]
        folder = work["folder"]
        cat = item["cat"]
        season = work["season"]
        episode = work["episode"]
        key = (cat, folder, season, episode)
        if job.get("replace"):
            job["stage"] = "saving"
            apply_season = bool(job.get("apply_season", False))
            if apply_season:
                result = _core_resolve(
                    selected, replace=True, reason=job.get("reason", "corrupted"), apply_season=True
                )
            else:
                result = _core_resolve(selected, replace=True, reason=job.get("reason", "corrupted"))
            cleanup_pending = bool(result.get("cleanup_pending"))
            message = "已替换片源并激活播放入口"
            if cleanup_pending:
                message += "；旧文件清理尚待重试，新片源可正常播放"
            if apply_season and item.get("media_type") == "tv":
                try:
                    sync = _sync_season_entries(
                        Path(CINEMA2) / cat / folder,
                        work,
                        candidate,
                        selected_video=selected.get("inspection"),
                        update_preference=True,
                    )
                    job["season_sync"] = sync
                    if sync["populated_count"]:
                        message += f"；已同步入库本季其余 {sync['populated_count']} 集占位并锁定{sync['preferred_tier']}片源"
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "season_sync_failed error_type=%s", type(exc).__name__
                    )
            job.update(
                stage="ready",
                message=message,
                cleanup_pending=cleanup_pending,
                refresh_ok=_refresh_work(work),
                refresh_attempted=True,
            )
            return
        root = Path(CINEMA2) / cat / folder
        path = _work_strm_path(root, work)
        job["strm_path"] = str(path)
        if candidate is not None and path.is_file():
            with _pending_entry_lock(cat, folder, season, **_options(work)):
                try:
                    existing = path.read_text()
                except (OSError, UnicodeError):
                    raise ValueError("现有播放入口不可读取，已停止修改") from None
                if strm_manager.is_live(existing):
                    # Existing live media remains the active item; an add request
                    # never replaces it with another candidate.
                    job.update(
                        stage="preserved",
                        message="该集已有播放入口，已保持原样；未验证当前可读性，也未执行新转存。",
                        refresh_ok=True,
                    )
                    return
        saved = db.find_done_transfer(*key, **_options(work))
        mapped = db.get_strm_path(*key, **_options(work))
        if saved and saved["remote_path"]:
            if candidate is not None:
                raise ValueError("该作品已保存，请选择播放已保存视频，或使用换源切换文件")
            root_real = root.resolve()
            mapped_candidate = Path(mapped).resolve() if mapped else None
            mapped_path = (
                mapped_candidate
                if mapped_candidate and mapped_candidate.is_relative_to(root_real)
                else None
            )
            if mapped_path is None:
                mapped_path = (
                    Path(strm_manager.strm_path_for(cat, folder, season, episode, **_options(work)))
                    if work.get("variant")
                    else Path(
                        tmdb_populate.episode_strm_path(
                            str(root / f"Season {season:02d}"), item["title"], season, episode
                        )
                    )
                    if episode
                    else root / (folder + ".strm")
                )
            with _pending_entry_lock(cat, folder, season, **_options(work)):
                try:
                    current = mapped_path.read_text()
                    reusable_entry = strm_manager.is_live(current) or strm_manager.is_pending(current)
                except (OSError, UnicodeError):
                    current = ""
                    reusable_entry = not mapped_path.exists()
                if reusable_entry:
                    # Existing saved media wins by design. Do not inspect or claim a new
                    # candidate the playback resolver will not use.
                    job["strm_path"] = str(mapped_path)
                    if not mapped_path.exists():
                        mapped_path.parent.mkdir(parents=True, exist_ok=True)
                        if not _register_pending(mapped_path, cat, folder, season, episode, work):
                            raise ValueError("已有保存视频的片库入口无法安全恢复")
                        current = mapped_path.read_text()
                    _ensure_metadata(root, mapped_path, work)
                    if not mapped:
                        db.save_strm_map(*key, str(mapped_path), **_options(work))
            if saved and saved["remote_path"] and reusable_entry:
                job["stage"] = "preparing"
                if strm_manager.is_live(current):
                    # A working live entry may be a user's explicitly selected source.
                    # Leave it byte-for-byte alone and do not start another resolution.
                    job.update(
                        stage="preserved",
                        message="该集已有播放入口，已保持原样；未验证当前可读性，也未执行新转存。",
                    )
                    return
                else:
                    # /preheat calls the normal resolver, which reuses this exact saved
                    # transfer and activates the pending entry without saving a copy.
                    _queue_preheat(cat, folder, season, episode, **_options(work))
                job.update(stage="submitted", updated_at=int(time.time()))
                return
        if candidate is None:
            raise ValueError("当前作品没有可复用的已保存视频")
        job["stage"] = "checking"
        inspected = _inspect(selected)
        if selected.get("selected_fid") and inspected.get("fid") != selected["selected_fid"]:
            raise selection_snapshot.SelectionError("selection_stale")
        with _pending_entry_lock(cat, folder, season, **_options(work)):
            # Do not replace the pinned source or write a pending entry for a
            # different choice. Transfer repeats the check under its own lock.
            identity = Work(*key, **_options(work))
            previous = db.get_transfer(*identity.args, **identity.options)
            if pending_save(previous):
                if not previous["save_started_at"] or not inspected.get("fid"):
                    raise selection_snapshot.SelectionError("save_intent_unconfirmed")
                _share_service(candidate.share_url).check_resume_selection(
                    identity, previous, parse_share(candidate.share_url), inspected["fid"]
                )
                if selected.get("selection"):
                    selection_snapshot.check_pending_target(selected["selection"], previous)
            if path.is_file():
                try:
                    existing = path.read_text()
                except (OSError, UnicodeError):
                    raise ValueError("现有播放入口不可读取，已停止修改") from None
                if not strm_manager.is_pending(existing):
                    raise ValueError("片库中已有非待点播入口；为保护现有播放地址，本次没有入库或转存")
            path.parent.mkdir(parents=True, exist_ok=True)
            _ensure_metadata(root, path, work)
            if not _register_pending(path, cat, folder, season, episode, work):
                raise ValueError("片库中已有非待点播入口；为保护现有播放地址，本次没有入库或转存")
            db.save_strm_map(*key, str(path), **_options(work))
            db.pin_item(cat, folder, reason="manual_add")
            # The actual target file was verified. This is a hint, not decoded resolution.
            db.save_source_audit(
                cat,
                folder,
                season,
                episode,
                has_quark_source=1,
                is_4k=int(inspected["quality"]["level"] == "4k"),
                best_share_url=candidate.share_url,
                best_share_title=candidate.name,
                check_status="selected_file",
                **_options(work),
            )
        job["stage"] = "preparing"
        selected["selected_fid"] = inspected.get("fid", "")
        _core_resolve(selected)
        if item.get("media_type") == "tv":
            try:
                sync = _sync_season_entries(
                    root, work, candidate, selected_video=inspected, update_preference=True
                )
                job["season_sync"] = sync
                if sync["populated_count"]:
                    job["message"] = (
                        f"文件已保存，播放入口已激活；已同步入库本季其余 "
                        f"{sync['populated_count']} 集占位并锁定{sync['preferred_tier']}片源"
                    )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "season_sync_failed error_type=%s", type(exc).__name__
                )
        job.update(stage="ready", refresh_ok=_refresh_work(work), refresh_attempted=True)
    except coordination.Busy as exc:
        job.update(stage="failed", message=str(exc))
    except selection_snapshot.SelectionError as exc:
        job.update(stage="failed", message=str(exc), reason_code=exc.code)
    except Exception as exc:
        job.update(
            stage="failed",
            message=str(exc) if isinstance(exc, ValueError) else "入库或转存暂时失败，请检查服务后重试",
        )
    finally:
        try:
            if job.get("id"):
                _job_receipt(job["id"], job)
        except Exception:
            logging.getLogger(__name__).warning("job_receipt_write_failed")
        db.close()
        _slots.release()


def _inflight(key, selected, *, replacing=False, reason="", apply_season=False):
    variant = selected["work"].get("variant", "")
    wanted = Work(*key, variant=variant).key
    for ident, (expires, job) in _jobs.items():
        if (expires <= time.monotonic()
                or job["stage"] not in {"queued", "checking", "preparing", "saving", "submitted"}
                or Work(*job["key"], variant=job.get("variant", "")).key != wanted):
            continue
        other_operation = bool(job.get("replace")) != replacing
        # Reopening existing media has no new source. It must never attach to
        # a pending replacement or inherit its result.
        if other_operation and selected.get("candidate") is None:
            continue
        if (other_operation
                or (job.get("choice") and job["choice"] != _choice_key(selected))
                or (replacing and (job.get("reason"), job.get("apply_season")) != (reason, apply_season))):
            raise ValueError("同一作品已有其他文件或操作正在处理，请等待当前任务结束")
        return {"code": 0, "job": ident, "msg": "任务已存在，继续查看状态"}
    return None


def add_to_library(payload):
    selected = _selected(payload)
    work = selected["work"]
    key = (work["item"]["cat"], work["folder"], work["season"], work["episode"])
    with _lock:
        existing = _inflight(key, selected)
        if existing:
            return existing
        if not _slots.acquire(blocking=False):
            raise ValueError("点播任务繁忙，请稍后重试")
        ident = secrets.token_urlsafe(18)
        job = {
            "id": ident,
            "key": key,
            "stage": "queued",
            "message": "已排队，尚未开始转存",
            "refresh_ok": False,
            "refresh_attempted": False,
            "work": work,
            "variant": work.get("variant", ""),
        }
        _submit_job(ident, selected, job)
    return {"code": 0, "job": ident, "msg": "已排队，正在检查所选文件"}


def job_status(ident):
    job = _recall(_jobs, ident)
    if job is None:
        saved = _job_receipt(ident)
        if not saved:
            return {
                "code": 0,
                "state": "failed",
                "message": "任务记录已过期，请到转存记录核对结果",
                "refresh_ok": False,
                "cleanup_pending": False,
                "play_url": "",
                "jellyfin_item_id": None,
            }
        job = saved
    state = job["stage"]
    message = job.get("message", "")
    opts = {"variant": job["variant"]} if job.get("variant") else {}
    row = db.find_done_transfer(*job["key"], **opts) or db.get_transfer(*job["key"], **opts)
    if row is None:
        from quark_vod.engine.matching.identity import normalize
        cat, title, season, episode = job["key"]
        canonical = normalize(title)
        if canonical != title:
            row = db.get_transfer(cat, canonical, season, episode, **opts)
    if state == "ready" or (job.get("recovered") and state == "preserved"):
        path = db.get_strm_path(*job["key"], **opts)
        current = strm_manager.read_strm(path) if path else ""
        if (
            not strm_manager.is_live(current)
            or state == "ready"
            and (
                not row
                or row["status"] != "done"
                or not row["remote_path"]
                or strm_manager.parse_live_remote_path(current) != row["remote_path"]
            )
        ):
            state = "failed"
            message = "原播放入口已变化，请刷新片目并核对转存记录"
    if row and state == "submitted":
        if row["status"] == "failed":
            state = "failed"
            message = "转存失败，可在管理台查看原因并重试"
        elif row["status"] == "done":
            path = job.get("strm_path", "")
            if not path:
                path = db.get_strm_path(*job["key"], **opts)
            current = strm_manager.read_strm(path) if path else ""
            live = bool(
                current
                and strm_manager.is_live(current)
                and strm_manager.parse_live_remote_path(current) == row["remote_path"]
            )
            state = "ready" if live else "preparing"
            message = "文件已保存，播放入口已激活" if live else "文件已保存，正在准备播放入口"
        else:
            state = "preparing"
            message = "正在搜索、保存或检查可读性"
        if state in ("ready", "failed"):
            job.update(stage=state, message=message)
            if job.get("id"):
                _job_receipt(ident, job)
    if job["stage"] == "submitted" and state not in ("ready", "failed"):
        if time.time() - job.get("updated_at", 0) > config.TRANSFER_TIMEOUT + 60:
            state = "failed"
            message = "预热状态尚未确认，请到转存记录核对结果"
    if state == "failed":
        job.update(stage=state, message=message)
        job.pop("links", None)
    if (
        state in ("ready", "preserved")
        and not job.get("refresh_ok")
        and int(job.get("refresh_retry_after", 0)) <= int(time.time())
    ):
        job["refresh_attempted"] = True
        job["refresh_ok"] = _refresh_work(job.get("work") or {})
        job["refresh_retry_after"] = int(time.time()) + (3600 if job["refresh_ok"] else 30)
        if job.get("id"):
            _job_receipt(ident, job)
    links = job.get("links") or {"play_url": "", "jellyfin_item_id": None}
    if state in ("ready", "preserved") and not job.get("links"):
        links = job["links"] = playback_links(job["key"], variant=job.get("variant", ""))
    season_sync = job.get("season_sync")
    return {
        "code": 0,
        "state": state,
        "message": message,
        **({"reason_code": job["reason_code"], "phase": "inspect_source"}
           if job.get("reason_code") else {}),
        "refresh_ok": job["refresh_ok"],
        "cleanup_pending": bool(job.get("cleanup_pending")),
        **(
            {
                "season_sync": {
                    "populated_count": season_sync.get("populated_count", 0),
                    "locked_count": season_sync.get("locked_count", 0),
                    "preferred_tier": season_sync.get("preferred_tier", "unknown"),
                }
            }
            if season_sync
            else {}
        ),
        **links,
        "cat": job["key"][0],
        "title": job["key"][1],
        "season": job["key"][2],
        "episode": job["key"][3],
        "variant": job.get("variant", ""),
        "item": (job.get("work") or {}).get("item"),
    }


def replace_to_library(payload):
    selected = _selected(payload)
    reason = payload.get("reason", "corrupted")
    if reason not in ("dv_color_issue", "wrong_audio", "wrong_episode", "hardcoded_ad", "corrupted"):
        raise ValueError("请选择有效的换源原因")
    if selected["candidate"] is None:
        raise ValueError("请选择其他片源")
    work = selected["work"]
    apply_season = payload.get("apply_season", work["item"].get("media_type") == "tv")
    if type(apply_season) is not bool:
        raise ValueError("apply_season 必须是布尔值")
    key = (work["item"]["cat"], work["folder"], work["season"], work["episode"])
    ident = secrets.token_urlsafe(18)
    job = {
        "key": key,
        "work": work,
        "stage": "queued",
        "message": "已排队换源",
        "refresh_ok": False,
        "refresh_attempted": False,
        "replace": True,
        "reason": reason,
        "variant": work.get("variant", ""),
        "apply_season": apply_season,
    }
    with _lock:
        existing = _inflight(key, selected, replacing=True, reason=reason, apply_season=apply_season)
        if existing:
            return existing
        if not _slots.acquire(blocking=False):
            raise ValueError("点播任务繁忙，请稍后重试")
        _submit_job(ident, selected, job)
    return {"code": 0, "job": ident, "msg": "已开始校验新片源"}
