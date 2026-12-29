"""Resolve one work under library, work and drive leases, with bounded fallback."""

import os
import time
from collections.abc import Callable
from concurrent.futures import Executor
from contextlib import ExitStack
from dataclasses import dataclass
from threading import BoundedSemaphore

from quark_vod.application.playback import playback_candidates
from quark_vod.application.playback.backend import PlaybackBackend
from quark_vod.domain.identity import Work
from quark_vod.domain.playback import (
    SUBSCRIPTION_CHANGED,
    PlaybackResult,
    PlaybackUnavailable,
)
from quark_vod.domain.transfer_state import (
    incomplete_save,
    pending_save,
    persisted_drive_id,
)
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.infrastructure.drives.runtime import DrivePluginError
from quark_vod.domain.shares import DriveError
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.drives.admission import require_drive, require_drive_id
from quark_vod.infrastructure.drives.catalogue import parse_share as parse_drive_share
from quark_vod.engine.matching import source_selection
from quark_vod.engine.quality import share_profile
from quark_vod.engine.quality.quality import video_quality_hint
from quark_vod.engine.search import search
from quark_vod.infrastructure.drives.catalogue import canonical_share
from quark_vod.domain.transfer_errors import ConfirmedNonVideo, TransferNeedsReview, TransferNotReady
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
import quark_vod.infrastructure.library.work_metadata as library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.transfer import verified_delete

DEAD_SHARE_MARKERS = (
    "41011",
    "41012",
    "41031",
    "41010",
    "分享链接内没有文件",
    "已取消了分享",
    "已失效",
    "已过期",
    "违规",
    "封禁",
)


@dataclass(frozen=True, slots=True)
class Resolution:
    """Only the operations available to a single reserved work item."""

    backend: PlaybackBackend
    inspections: Executor
    inspection_slots: BoundedSemaphore
    finish: Callable[[Work, int, str], PlaybackResult]
    check_generation: Callable[[], None]


def _mark_dead_source_if_unavailable(share_url, exc):
    diagnostic = getattr(exc, "diagnostic", {})
    if diagnostic.get("rejection") == "share_unavailable" or any(
        marker in str(exc) for marker in DEAD_SHARE_MARKERS
    ):
        db.mark_dead_source(share_url, "panshare", "upstream share unavailable")
        return True
    return False


def _supported_candidate(candidate, capability="inspect"):
    """Validate a candidate's drive before it reaches profile or cloud code."""
    try:
        ref = parse_drive_share(candidate.share_url)
        require_drive(ref, capability)
        return ref
    except (DriveError, AttributeError, TypeError):
        return None


def _share_drive_id(share_url, default=""):
    try:
        return parse_drive_share(share_url).drive_id
    except (DriveError, TypeError, ValueError):
        return default


def _saved_playback(plan: Resolution, work, *, repair=False):
    """Use the fast read path. Only the season lock holder can repair a miss."""
    row = db.find_done_transfer(*work.args, **work.options)
    if not row:
        return None
    try:
        require_drive_id(persisted_drive_id(row), "playback")
    except DriveError as exc:
        raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
    with ExitStack() as admission:
        if repair:
            # A missing-object decision cannot span an unload and remount.
            service = admission.enter_context(plan.backend.admitted_playback(row, local_only=True))
        exists = plan.backend.remote_still_exists(row)
        plan.check_generation()
        if exists is not False:
            return plan.finish(work, row["id"], row["remote_path"])
        if not repair:
            return None
        refs = verified_delete._unresolved_cloud_references(db._conn())
        if pending_save(row) or verified_delete._has_unresolved_overlap(row["remote_path"], refs, service):
            raise PlaybackUnavailable("远端仍有未决保存引用", "transfer_unconfirmed")
        plan.check_generation()
        if not verified_delete._restore_all(row, verbose=False):
            raise PlaybackUnavailable("远端文件已失效，但片库占位恢复失败", "restore_failed")
        if not verified_delete.retire_missing(service, row["remote_path"], [row]):
            raise PlaybackUnavailable("原任务发生变化，停止自动修复", "transfer_result_changed")
    return None


def check_authorization(authorize):
    if authorize is not None and not authorize():
        raise PlaybackUnavailable("追更订阅已变更，已取消自动预热", SUBSCRIPTION_CHANGED)


def resolve_once(plan: Resolution, work: Work, *, authorize=None):
    plan.check_generation()
    # Saved playback never waits behind a slow save of another episode.
    with coordination.playback_lease():
        result = _saved_playback(plan, work)
        if result:
            return result
    lock_name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    with coordination.playback_lease(), coordination.file_lock(lock_name, timeout=config.TRANSFER_TIMEOUT):
        check_authorization(authorize)
        plan.check_generation()
        result = _saved_playback(plan, work, repair=True)
        if result:
            return result

        tr = plan.backend.get_transfer()
        tried = set()
        last_error = None
        pref = source_selection.preference(*work.args[:3], variant=work.variant)
        try:
            title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
        except Exception:
            title, aliases = work.title, ()
        episode_metadata = library_context.episode_metadata(*work.args) if work.episode else {}
        source_context = library_context.library_work_context(*work.args, variant=work.variant)

        non_viable_keys = set()

        def attempt(candidate, *, preferred_dir="", preferred_tier=""):
            nonlocal last_error
            check_authorization(authorize)
            with ExitStack() as runtime:
                ref = _supported_candidate(candidate, "save")
                if ref is None:
                    non_viable_keys.add(candidate.share_url)
                    return None
                try:
                    if candidate.source == "resume":
                        if ref.drive_id != persisted_drive_id(unfinished):
                            raise DriveError("分享所属网盘与持久任务不一致")
                        candidate_transfer = TransferService.for_row(
                            unfinished, plan.backend.get_openlist(), capability="resume", preferred=tr
                        )
                    else:
                        candidate_transfer = TransferService.for_share(
                            candidate.share_url, plan.backend.get_openlist(), capability="save", preferred=tr
                        )
                    runtime.enter_context(drive_runtime.operation(candidate_transfer))
                    if not candidate_transfer.is_ready():
                        last_error = PlaybackUnavailable("该网盘尚未配置或授权", "not_configured")
                        if candidate.source == "resume":
                            raise last_error
                        return None
                except (DriveError, DrivePluginError) as exc:
                    if candidate.source == "resume":
                        raise PlaybackUnavailable(
                            "原转存所属网盘不可用，已保留原任务", "unsupported_drive"
                        ) from exc
                    non_viable_keys.add(candidate.share_url)
                    return None
                except TransferNotReady as exc:
                    raise PlaybackUnavailable(
                        "转存账号或挂载不匹配，已保留原任务", "transfer_owner_unavailable"
                    ) from exc
                share_key = ref.scope_key
                if share_key in tried or (
                    candidate.source != "resume" and db.is_dead_source(candidate.share_url)
                ):
                    non_viable_keys.add(candidate.share_url)
                    return None
                tried.add(share_key)
                # Drive admission may have blocked. Cancellation must also bypass
                # the candidate failure handler and stop the entire search.
                check_authorization(authorize)
                plan.check_generation()
                try:
                    # transfer validates the target file before saving it.
                    kwargs = dict(work.options)
                    kwargs["share_title"] = candidate.name
                    if preferred_dir or preferred_tier:
                        kwargs.update(preferred_dir=preferred_dir, preferred_tier=preferred_tier)
                    _request_context.last_selected_video = None
                    _request_context.last_match_resolution = None
                    tid, remote = candidate_transfer.transfer(*work.args, candidate.share_url, **kwargs)
                except Exception as exc:
                    if isinstance(exc, TransferNeedsReview):
                        raise PlaybackUnavailable(str(exc), "transfer_manual_review") from exc
                    if isinstance(exc, TransferNotReady):
                        raise PlaybackUnavailable(str(exc), "transfer_unconfirmed") from exc
                    state = db.get_transfer(*work.args, **work.options)
                    if pending_save(state):
                        raise PlaybackUnavailable(
                            "上次转存结果尚未确认，请稍后重试", "transfer_unconfirmed"
                        ) from exc
                    last_error = exc
                    is_dead = _mark_dead_source_if_unavailable(candidate.share_url, exc)
                    match_res = getattr(_request_context, "last_match_resolution", None)
                    empty_media = isinstance(exc, ConfirmedNonVideo) or (
                        match_res is not None and not getattr(match_res, "matches", None)
                    )
                    if is_dead or empty_media:
                        non_viable_keys.add(candidate.share_url)
                    # Persist only structured, credential-free metadata. The
                    # source URL and upstream body never enter logs.
                    print(
                        f"[{config.SERVICE_NAME}] 候选转存失败 {work.title}: {type(exc).__name__}", flush=True
                    )
                    return None
                if not remote:
                    last_error = PlaybackUnavailable("转存未返回文件")
                    return None
                saved = db.get_transfer_by_id(tid)
                if saved and saved["status"] != "done":
                    raise PlaybackUnavailable("候选尚未发布，请接续原恢复任务", "transfer_unconfirmed")
                # Once saved, failure of the reading side must NOT save another copy.
                plan.check_generation()
                result = plan.finish(work, tid, remote)
                playback_candidates.remember_selection(
                    work, candidate, remote, pref, title, aliases, source_context, episode_metadata
                )
                return result

        # Resume a durable save before consulting public search or switching source.
        unfinished = db.get_transfer(*work.args, **work.options)
        if incomplete_save(unfinished) or (
            unfinished and unfinished["save_started_at"] and not unfinished["share_url"]
        ):
            raise PlaybackUnavailable("历史保存记录不完整，请先人工核验网盘结果", "transfer_manual_review")
        if unfinished and unfinished["save_started_at"]:
            pending = search.SearchResult(
                engine="panshare",
                source="resume",
                name=work.title,
                year="",
                poster="",
                episodes=[],
                share_url=unfinished["share_url"],
                pan_type=persisted_drive_id(unfinished),
            )
            result = attempt(pending)
            if result:
                return result
            raise PlaybackUnavailable("原转存结果尚未确认，已保留原任务", "transfer_unconfirmed")

        # Locked shares remain useful even when public search nodes are down.
        locked, _, locked_title = db.get_locked_4k_share(*work.args, **work.options)
        if locked:
            candidate = search.SearchResult(
                engine="panshare",
                source="locked",
                name=locked_title or work.title,
                year="",
                poster="",
                episodes=[],
                share_url=locked,
                pan_type=_share_drive_id(locked),
            )
            # This audit row is already keyed by the exact category/title/season/episode
            # and the auditor checked the target file. Re-scoring its display title can
            # discard valid sources with release labels such as "(德国版)".
            same_share = bool(pref and canonical_share(locked) == pref.get("share_url"))
            result = attempt(
                candidate,
                preferred_dir=(pref.get("dir_prefix", "") if same_share else ""),
                preferred_tier=(pref.get("preferred_tier", "") if pref else ""),
            )
            if result:
                return result

        if work.season > 0:
            sticky = source_selection.season_candidates(*work.args[:3], work.variant, pref)
            for candidate in sticky[:4]:
                key = canonical_share(candidate.share_url)
                if key in tried or db.is_dead_source(candidate.share_url):
                    continue
                try:
                    cached = share_profile.get_cached_profile(candidate.share_url)
                    summary = (
                        share_profile.summarize_profile(
                            cached,
                            title=title,
                            season=work.season,
                            episode=work.episode,
                            aliases=aliases,
                            variant=work.variant,
                            share_title=candidate.name,
                            work_context=source_context,
                            share_url=candidate.share_url,
                            **episode_metadata,
                        )
                        if cached
                        else None
                    )
                    if (
                        cached
                        and cached.get("status") not in ("error",)
                        and not cached.get("truncated")
                        and summary
                        and summary.get("resolution_state", "missing") == "missing"
                    ):
                        continue
                except Exception:
                    pass
                same_share = bool(pref and key == pref.get("share_url"))
                result = attempt(
                    candidate,
                    preferred_dir=(pref.get("dir_prefix", "") if same_share else ""),
                    preferred_tier=(pref.get("preferred_tier", "") if pref else ""),
                )
                if result:
                    if not locked:
                        try:
                            actual_video = getattr(_request_context, "last_selected_video", None)
                            actual = video_quality_hint(
                                (actual_video or {}).get("share")
                                or actual_video
                                or os.path.basename(result.remote_path),
                                relative_path=(actual_video or {}).get("path") or result.remote_path,
                                share_title=candidate.name,
                            )
                            db.save_source_audit(
                                *work.args,
                                has_quark_source=1,
                                is_4k=int(actual.get("level") == "4k"),
                                best_share_url=candidate.share_url,
                                best_share_title=candidate.name,
                                check_status="selected_file",
                                **work.options,
                            )
                        except Exception:
                            pass
                    return result

        def rank_candidates(**options):
            return playback_candidates.plan_candidates(
                work,
                title,
                aliases,
                pref,
                source_context,
                episode_metadata,
                tr,
                get_openlist=plan.backend.get_openlist,
                driver_for_share=TransferService.for_share,
                candidate_supported=_supported_candidate,
                inspection_executor=plan.inspections,
                inspection_slots=plan.inspection_slots,
                close_database=db.close,
                **options,
            )

        search_deadline = time.monotonic() + config.TRANSFER_TIMEOUT
        try:
            report, candidates = rank_candidates()
        except Exception as exc:
            raise PlaybackUnavailable("片源搜索暂不可用，请稍后重试", "search_unavailable") from exc
        viable_attempts = 0
        for candidate in candidates[:20]:
            if viable_attempts >= 8 or time.monotonic() > search_deadline:
                break
            result = attempt(candidate, preferred_tier=(pref.get("preferred_tier", "") if pref else ""))
            if result:
                return result
            if candidate.share_url not in non_viable_keys:
                viable_attempts += 1
        remaining = search_deadline - time.monotonic()
        if remaining >= 15 and search.deep_search_allowed(report):
            try:
                report = search.search_report_with_deep(
                    title,
                    aliases=aliases,
                    season=work.season,
                    episode=work.episode,
                    first_report=report,
                    force=True,
                    use_cache=False,
                    deadline_seconds=remaining,
                )
                report, candidates = rank_candidates(
                    precomputed_report=report,
                    skip_scope_keys=tried,
                    deadline=search_deadline,
                )
            except Exception:
                report = {**report, "partial": True}
                candidates = []
            viable_attempts = 0
            for candidate in candidates[:12]:
                if viable_attempts >= 6 or time.monotonic() >= search_deadline:
                    break
                result = attempt(candidate, preferred_tier=(pref.get("preferred_tier", "") if pref else ""))
                if result:
                    return result
                if candidate.share_url not in non_viable_keys:
                    viable_attempts += 1
        if last_error is not None:
            if isinstance(last_error, PlaybackUnavailable) and last_error.code == "not_configured":
                raise last_error
            message = "找到片源候选，但未能确认或转存目标视频，可在门户检查或换源"
            if report["partial"]:
                message += "；本轮搜索未完成"
            raise PlaybackUnavailable(message, "transfer_failed")
        if report.get("configured") is False:
            raise PlaybackUnavailable("尚未配置搜索源，请在管理台配置并加载插件", "search_not_configured")
        if report["partial"]:
            raise PlaybackUnavailable("片源搜索未完成，请稍后重试", "search_incomplete")
        raise PlaybackUnavailable("本轮未找到可尝试的匹配片源，可在门户重新查找", "source_unavailable")
