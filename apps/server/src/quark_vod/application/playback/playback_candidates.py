"""Search and bounded inspection plan for playback candidates."""

import os
import sqlite3
import time
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures import as_completed

from quark_vod.engine.matching import season_preferences
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.engine.matching import source_selection
from quark_vod.engine.quality import share_profile
from quark_vod.engine.quality.quality import video_quality_hint, video_rank
from quark_vod.engine.search import search
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.infrastructure.config import config


def plan_candidates(
    work,
    title,
    aliases,
    preference,
    source_context,
    episode_metadata,
    preferred_transfer,
    *,
    get_openlist,
    driver_for_share,
    candidate_supported,
    inspection_executor,
    inspection_slots,
    close_database,
    precomputed_report=None,
    skip_scope_keys=(),
    deadline=None,
):
    """Return the search receipt and inspection-ranked candidate list.

    Search remains read-only. Profile results are advisory, full enumeration is
    bounded to three unchecked shares, and only the downstream TransferService
    can admit a save.
    """
    report = precomputed_report if precomputed_report is not None else search.search_report(
        title, aliases=aliases, season=work.season, episode=work.episode)
    candidates = source_selection.ranked(report, title, work.season, work.episode, work.cat, aliases)
    candidates = [candidate for candidate in candidates
                  if candidate_supported(candidate, "inspect")
                  and parse_share(candidate.share_url).scope_key not in skip_scope_keys]

    ranked = []
    previews = {}
    unchecked = []
    usable = []
    for candidate in candidates:
        try:
            profile = share_profile.get_cached_profile(candidate.share_url)
            summary = (
                share_profile.summarize_profile(
                    profile,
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
                if profile
                else None
            )
        except (ValueError, OSError, sqlite3.DatabaseError):
            profile = summary = None
        if (
            profile
            and profile["status"] != "error"
            and (
                profile["status"] in ("dead", "zip_only", "empty_media")
                or not profile.get("truncated")
                and summary.get("resolution_state", "missing") == "missing"
            )
        ):
            continue
        usable.append(candidate)
        if summary and summary["matched_files"] and summary.get("can_auto_select", True):
            match = representative(summary["matched_files"], candidate, preference)
            tier = video_quality_hint(
                match.get("share") or match,
                relative_path=match.get("path") or match.get("relative_path", ""),
                share_title=candidate.name,
            ).get("tier", "unknown")
            ranked.append((tier, video_rank(match), candidate))
        else:
            unchecked.append(candidate)

    def preview(candidate):
        try:
            transfer = driver_for_share(
                candidate.share_url, get_openlist(), capability="inspect", preferred=preferred_transfer
            )
            profile = share_profile.inspect_share_profile(
                transfer,
                candidate.share_url,
                title=title,
                season=work.season,
                aliases=aliases,
                share_title=candidate.name,
                timeout=8,
            )
            summary = share_profile.summarize_profile(
                profile,
                transfer=transfer,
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
            return (
                representative(summary["matched_files"], candidate, preference)
                if summary["matched_files"] and summary.get("can_auto_select", True)
                else None
            )
        finally:
            close_database()

    preview_timeout = min(9, max(0, deadline - time.monotonic())) if deadline is not None else 9
    for candidate in unchecked[:3]:
        if preview_timeout <= 0:
            break
        if not inspection_slots.acquire(blocking=False):
            break
        try:
            future = inspection_executor.submit(preview, candidate)
        except BaseException as exc:
            inspection_slots.release()
            if not isinstance(exc, Exception):
                raise
            continue
        # The callback covers success, worker failure and pre-start cancellation.
        future.add_done_callback(lambda _: inspection_slots.release())
        previews[future] = candidate

    try:
        for future in as_completed(previews, timeout=preview_timeout):
            try:
                checked = future.result()
                if isinstance(checked, dict):
                    tier = video_quality_hint(
                        checked.get("share") or checked,
                        relative_path=checked.get("path") or checked.get("relative_path", ""),
                        share_title=previews[future].name,
                    ).get("tier", "unknown")
                    ranked.append((tier, video_rank(checked), previews[future]))
            except Exception:
                pass
    except FutureTimeout:
        pass
    finally:
        for future in previews:
            if not future.done():
                future.cancel()

    candidates = source_selection.order_ranked_candidates(usable, ranked, preference)
    return report, candidates


def representative(matched, candidate, pref):
    if not pref or pref.get("preferred_tier") in ("", "unknown", None):
        return matched[0]

    def preference(video):
        path = video.get("path") or video.get("relative_path", "")
        tier = video_quality_hint(
            video.get("share") or video, relative_path=path, share_title=candidate.name
        ).get("tier", "unknown")
        return (
            season_preferences.tier_preference_key(tier, pref["preferred_tier"]),
            season_preferences.dir_affinity(path, pref.get("dir_prefix", "")),
            video_rank(video),
        )

    return max(matched, key=preference)


def remember_selection(work, candidate, remote, pref, title, aliases, source_context, episode_metadata):

    selected_video = getattr(_request_context, "last_selected_video", None)
    source_path = (selected_video or {}).get("path") or ""
    actual_hint = video_quality_hint(
        (selected_video or {}).get("share") or selected_video or os.path.basename(remote),
        relative_path=source_path or remote,
        share_title=candidate.name,
    )
    actual = actual_hint.get("tier", "unknown")
    if pref and pref.get("preferred_tier") not in ("", "unknown"):
        preferred = pref["preferred_tier"]
        tier_order = ("4k", "2k", "1080p", "720p", "sd", "unknown")
        if (
            actual in tier_order
            and preferred in tier_order
            and tier_order.index(actual) > tier_order.index(preferred)
        ):
            print(
                f"[{config.SERVICE_NAME}] 同季画质降级 S{work.season:02d}E{work.episode:02d}: preferred={preferred} actual={actual}",
                flush=True,
            )
    if work.season > 0 and candidate.source != "resume":
        # A durable hint from the exact saved path prevents arbitrary
        # metadata from being treated as verified playback quality.
        tier = actual
        directory = season_preferences.extract_dir_prefix(source_path) if source_path else ""
        if not source_path:
            try:
                profile = share_profile.get_cached_profile(candidate.share_url)
                summary = (
                    share_profile.summarize_profile(
                        profile,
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
                    if profile
                    else None
                )
                matched = (summary or {}).get("matched_files") or []
                if matched:
                    source_file = representative(matched, candidate, pref)
                    hint = video_quality_hint(
                        source_file.get("share") or source_file,
                        relative_path=source_file.get("path") or source_file.get("relative_path", ""),
                        share_title=candidate.name,
                    )
                    tier = hint.get("tier") or tier
                    directory = season_preferences.extract_dir_prefix(
                        source_file.get("path") or source_file.get("relative_path", "")
                    )
            except Exception:
                pass
        try:
            season_preferences.save_season_preference(
                cat=work.cat,
                title=work.title,
                season=work.season,
                variant=work.variant,
                share_url=candidate.share_url,
                share_title=candidate.name,
                dir_prefix=directory,
                preferred_tier=tier,
                quality_label=actual_hint.get("label", ""),
                source="auto",
                locked_episodes=[work.episode],
            )
        except Exception:
            pass
