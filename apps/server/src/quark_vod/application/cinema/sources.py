"""Candidate retrieval, file inspection and immutable user choices."""

import logging
import re
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from types import SimpleNamespace

from quark_vod.domain.identity import split_title
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search, search_ai
from quark_vod.engine.matching import selection_snapshot, source_selection
from quark_vod.engine.quality import share_profile
from quark_vod.engine.search.panshare_matrix import PanshareMatrix
from quark_vod.infrastructure.drives.catalogue import canonical_share
from quark_vod.engine.quality.quality import TIERS, quality_hint, video_quality_hint

from .catalog import _aliases, _options, _work
from .state import (
    CandidatesExpired,
    CinemaOperationError,
    InspectionBusy,
    SavedEntryNoFiles,
    _candidates,
    _details,
    _file_candidates,
    _identity_options,
    _lock,
    _raw_candidates,
    _recall,
    _remember,
    drive_current,
    valid_handle,
    valid_inspection_batch,
)

# Shared by all requests. The executor also serves identity suggestions, so
# keep its existing two-worker budget independent of the inspection limits.
_inspect_slots = threading.BoundedSemaphore(6)
_background_slots = threading.BoundedSemaphore(3)
_batch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="portal-inspect")
_batch_slots = threading.BoundedSemaphore(8)


def _looks_plausible_ambiguous(candidate_name: str, title: str, aliases=()):
    cand = (candidate_name or "").strip()
    if not cand or search._NON_VIDEO_SPAM_RE.search(cand):
        return False
    if "短剧" in cand or "微短剧" in cand:
        return False
    zh_target = "".join(re.findall(r"[一-龥]", title or ""))
    zh_cand = "".join(re.findall(r"[一-龥]", cand))
    if len(zh_target) >= 2 and zh_cand:
        shared = sum(1 for ch in set(zh_target) if ch in zh_cand)
        if shared >= 2:
            return True
    low_cand = cand.casefold()
    for term in (title, *aliases):
        for tok in re.findall(r"[A-Za-z0-9]{3,}", term or ""):
            if tok.lower() in low_cand:
                return True
    return False


def _cached_evidence(candidate, work=None):
    try:
        profile = share_profile.get_cached_profile(candidate.share_url)
    except (ValueError, OSError, sqlite3.Error):
        return {}
    if profile is None:
        return {}
    summary = _profile_summary(profile, work, candidate.name, share_url=candidate.share_url)
    state = share_profile.inspection_state(profile, summary) if work else _raw_profile_state(profile)
    return {
        "summary": share_profile.public_summary(summary),
        "inspection_state": state,
        "match_count": summary["match_count"],
        "quality": share_profile.summary_quality(summary),
    }


def _source_context(work):
    from dataclasses import replace
    from quark_vod.engine.matching.source_selection import work_context

    metadata = work.get("episode_data") or {}
    item = work.get("item") or {}
    season = _recall(_details, ("tv", item.get("id"), work["season"])) or {}
    episodes = work.get("episode_table")
    if episodes is None:
        episodes = tuple(
            (int(row["episode_number"]), row.get("name") or "", row.get("air_date") or "")
            for row in season.get("episodes", [])
            if int(row.get("episode_number") or 0) > 0
        )
    title = work["folder"]
    year_conflict = False
    if item.get("media_type") == "movie":
        # The storage key may be an older directory without a year. Use the
        # catalogue year only for matching, just as the NFO reader does.
        year = str(item.get("year") or "")
        name, folder_year = split_title(title)
        if re.fullmatch(r"(?:19|20)\d{2}", year):
            year_conflict = bool(folder_year and folder_year != year)
            if not folder_year:
                title = f"{name} ({year})"
    context = work_context(
        title,
        work["season"],
        work["episode"],
        _aliases(work),
        tmdb_id=int(item.get("id") or 0),
        media_type=item.get("media_type", ""),
        variant=work.get("variant", ""),
        metadata=metadata,
        table=episodes,
    )
    if year_conflict:
        return replace(context, metadata_issue="metadata_conflict")
    runtime = (work.get("detail") or {}).get("runtime")
    if not context.episode and type(runtime) is int and 0 < runtime < 10000:
        return replace(context, runtime_minutes=runtime)
    return context


def _profile_summary(profile, work, label, *, transfer=None, include_tree=False, share_url=""):
    context = _source_context(work) if work else None
    return share_profile.summarize_profile(
        profile,
        transfer=transfer,
        title=work["folder"] if work else "",
        season=work["season"] if work else 0,
        episode=work["episode"] if work else 0,
        aliases=_aliases(work) if work else (),
        variant=work.get("variant", "") if work else "",
        share_title=label,
        include_tree=include_tree,
        aired=context.aired if context else "",
        episode_title=context.episode_title if context else "",
        work_context=context,
        share_url=share_url,
    )


def _raw_profile_state(profile):
    if profile["status"] in ("dead", "zip_only", "empty_media", "error"):
        return profile["status"]
    return (
        "matched"
        if any(share_profile.is_candidate_video(f["file_name"], f["size"]) for f in profile["files"])
        else "missing"
    )


def _saved_candidate(work):
    token = _candidates.issue({"work": work, "candidate": None})
    return {
        "token": token,
        "name": "播放已保存视频（不会重复转存）",
        "sources": ["当前作品已有转存"],
        "score": 101,
        "quality": {"level": "unknown", "label": "已保存文件优先复用，不覆盖"},
        "share_url": "",
        "locked": False,
        "reuse_saved": True,
        "status": "saved",
    }


def source_search(payload, *, remote_exists=None):
    work = _work(payload)
    item = work["item"]
    season = work["season"]
    episode = work["episode"]
    deep = bool(payload.get("deep"))
    saved = db.find_done_transfer(item["cat"], work["folder"], season, episode, **_options(work))
    has_saved = bool(saved and saved["remote_path"])
    saved_unconfirmed = False
    if payload.get("prefer_saved") is True and not deep and has_saved:
        try:
            has_saved = remote_exists is not None and remote_exists(saved) is True
        except Exception:
            has_saved = False
        if has_saved:
            return {
                "code": 0, "saved": True, "item": item,
                "season": season, "episode": episode, "seasons": work["seasons"],
                "candidates": [_saved_candidate(work)], "queries": [], "nodes": [],
                "partial": False, "cached": True, "truncated": False,
                "ai_reranked": False, "deep_searched": False,
                "can_deep_search": True, "batch_inspect_available": False,
            }
        # The saved record still owns this slot. Only an explicit replacement may change it.
        saved_unconfirmed = True
    aliases = _aliases(work)
    locked_url, locked_4k, locked_title = db.get_locked_4k_share(
        item["cat"], work["folder"], season, episode, **_options(work)
    )
    season_key = item["cat"], work["folder"], season, work.get("variant", "")
    season_pref = source_selection.preference(*season_key)
    season_sources = {
        canonical_share(c.share_url): c.name
        for c in source_selection.season_candidates(*season_key, season_pref)
    }
    try:
        report = search.search_report(
            work["folder"], aliases=aliases, season=season, episode=episode, deadline_seconds=7.5
        )
    except Exception as exc:
        # A verified exact-work lock remains useful when public index nodes fail.
        logging.getLogger(__name__).warning(
            "portal_source_search_failed error_type=%s", type(exc).__name__
        )
        report = {
            "results": [],
            "queries": [],
            "nodes": [],
            "partial": True,
            "cached": False,
            "configured": None,
            "configuration_error": "source_search_failed",
        }

    def filter_candidates(report):
        passed = []
        ambiguous = []
        _cov_fn = getattr(search, "_extract_season_coverage", None)
        for candidate in report["results"]:
            if not search.matches_kind(candidate, item["cat"]):
                continue
            score = source_selection.score_candidate(
                candidate, work["folder"], season, episode, aliases, year=item.get("year") or ""
            )
            if score >= 30:
                passed.append([score, candidate, False, "", False])
            elif _looks_plausible_ambiguous(candidate.name, item["title"], aliases) and len(ambiguous) < 20:
                # Skip obvious single-wrong-season mismatches even from ambiguous pool.
                covered = (
                    _cov_fn(candidate.name, item["title"], int(season or 0))
                    if _cov_fn is not None
                    else None
                )
                if (season or episode) and covered is not None and int(season or 0) not in covered:
                    continue
                ambiguous.append([score, candidate, False, "", False])
        return passed, ambiguous

    deep_searched = False
    passed, ambiguous = filter_candidates(report)
    if (deep or not (passed or ambiguous or has_saved)) and search.deep_search_allowed(report):
        deep_searched = True
        try:
            report = search.search_report_with_deep(
                work["folder"], aliases=aliases, season=season, episode=episode,
                first_report=report, force=True, use_cache=False,
            )
            passed, ambiguous = filter_candidates(report)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "portal_deep_search_failed error_type=%s", type(exc).__name__
            )
            report = {**report, "partial": True}

    ai_reranked = False
    if (passed or ambiguous) and search_ai.is_available():
        # Prioritize borderline/ambiguous items and non-100 matches in a single AI batch.
        batch_pool = list(ambiguous)
        batch_pool.extend(row for row in passed if row[0] < 100.0)
        batch_pool.extend(row for row in passed if row[0] >= 100.0)
        batch_inputs = []
        seen_ids = set()
        for sc, cand, _lk, _, _ in batch_pool:
            if not cand.share_url or cand.share_url in seen_ids:
                continue
            seen_ids.add(cand.share_url)
            batch_inputs.append({"id": cand.share_url, "name": cand.name, "rule_score": sc})
            if len(batch_inputs) >= search_ai.MAX_BATCH_CANDIDATES:
                break
        work_info = {
            "title": item["title"],
            "year": str(item.get("year") or ""),
            "media_type": item["media_type"],
            "cat": item["cat"],
            "season": season,
            "episode": episode,
            "aliases": aliases,
        }
        judgments = search_ai.rerank_candidates(work_info, batch_inputs)
        if judgments:
            ai_reranked = True
            surviving = []
            for sc, cand, is_lk, ai_rsn, ai_ver in passed:
                j = judgments.get(cand.share_url)
                if j:
                    if (
                        (not j["same_work"] or not j["covers_season"] or j["is_junk"])
                        and j["confidence"] >= 0.85
                        and sc < 100.0
                    ):
                        # Model ranking cannot erase a deterministic candidate.
                        sc = min(sc, 30.0)
                    if (
                        j["same_work"]
                        and j["covers_season"]
                        and not j["is_junk"]
                        and j["confidence"] >= 0.75
                    ):
                        sc = max(sc, 88.0)
                        ai_rsn = j.get("reason", "")
                        ai_ver = True
                surviving.append([sc, cand, is_lk, ai_rsn, ai_ver, judgments.get(cand.share_url)])
            rescued = []
            for sc, cand, is_lk, ai_rsn, ai_ver in ambiguous:
                j = judgments.get(cand.share_url)
                if (
                    j
                    and j["same_work"]
                    and j["covers_season"]
                    and not j["is_junk"]
                    and j["confidence"] >= 0.75
                ):
                    rescued.append([86.0, cand, False, j.get("reason", ""), True, j])
            scored = surviving + rescued
        else:
            scored = [[sc, cand, is_lk, "", False, None] for sc, cand, is_lk, _, _ in passed]
    else:
        scored = [[sc, cand, is_lk, "", False, None] for sc, cand, is_lk, _, _ in passed]

    if len(scored) < source_selection.INSPECTION_LIMIT:
        seen_urls = {row[1].share_url for row in scored}
        remaining = [row for row in report["results"] if row.share_url not in seen_urls]
        for candidate in source_selection.supplemental_candidates(
            remaining, work["folder"], season, episode, item["cat"], aliases,
        ):
            scored.append([0, candidate, False, "", False, None])

    if locked_url:
        scored = [row for row in scored if row[1].share_url != locked_url]
        locked = search.SearchResult(
            engine="panshare",
            source="locked",
            name=locked_title or work["folder"],
            year="",
            poster="",
            episodes=[],
            share_url=locked_url,
            pan_type=_pan_type(locked_url),
            sources=["已审核锁源"],
        )
        scored.append([100, locked, True, "", False, None])

    if season_sources:
        present = {canonical_share(row[1].share_url) for row in scored}
        for share_url, label in season_sources.items():
            if not share_url or share_url in present or db.is_dead_source(share_url):
                continue
            pinned = search.SearchResult(
                engine="panshare",
                source="season_lock",
                name=label,
                year="",
                poster="",
                episodes=[],
                share_url=share_url,
                pan_type=_pan_type(share_url),
                sources=["本季锁源"],
            )
            scored.append([99, pinned, False, "", False, None])

    def _effective_4k(row):
        if row[2]:
            return bool(locked_4k)
        q = quality_hint(row[1].name)
        if q["level"] == "4k":
            return True
        j = row[5]
        return bool(j and j.get("quality") in ("4k_dv", "4k") and q["level"] == "unknown")

    evidence = {row[1].share_url: _cached_evidence(row[1], work) for row in scored}

    def cached_rank(row):
        cached = evidence[row[1].share_url]
        state = cached.get("inspection_state")
        if state == "matched":
            return (2, len(TIERS) - TIERS.index(cached["quality"]["tier"]))
        rejected = state in ("dead", "zip_only", "empty_media", "conflict") or (
            state == "missing" and not cached["summary"]["truncated"]
        )
        return (0 if rejected else 1, 0)

    if season_pref and season_pref.get("preferred_tier") not in ("", "unknown"):
        from quark_vod.application.automation.season_preferences import tier_preference_key

        tier_key = lambda row: tier_preference_key(
            (evidence.get(row[1].share_url) or {}).get("quality", {}).get("tier", "unknown"),
            season_pref["preferred_tier"],
        )
    else:
        tier_key = lambda row: (0, 0, 0)
    scored.sort(
        key=lambda row: (
            cached_rank(row)[0] == 0,
            -int(bool(locked_url) and canonical_share(row[1].share_url) == canonical_share(locked_url)),
            -int(canonical_share(row[1].share_url) in season_sources),
            *tuple(-value for value in cached_rank(row)),
            -int(row[2]),
            -int(row[0] > 0),
            -(row[0] >= 85),
            tuple(-value for value in tier_key(row)),
            -int(_effective_4k(row)),
            -row[0],
            row[1].share_url,
        )
    )
    candidates = []
    for score, candidate, is_locked, ai_reason, ai_verified, j in scored[:80]:
        cached = evidence[candidate.share_url]
        token = _candidates.issue({"work": work, "candidate": candidate, **cached})
        quality = quality_hint(candidate.name)
        if is_locked and locked_4k and quality["level"] != "4k":
            quality = {
                "level": "4k",
                "tier": "4k",
                "label": "已审目标文件标注 4K·待解码",
                "evidence": "audited_filename",
                "verified": False,
            }
        elif quality["level"] == "unknown" and j and j.get("quality") in ("4k_dv", "4k"):
            quality = {
                "level": "4k",
                "tier": "4k",
                "label": "AI 识别疑似 4K·待实测",
                "evidence": "ai_filename",
                "verified": False,
            }
        season_locked = canonical_share(candidate.share_url) in season_sources
        sources = list(candidate.sources or [])
        if season_locked and "本季锁源" not in sources:
            sources.append("本季锁源")
        candidates.append(
            {
                "token": token,
                "name": candidate.name,
                "sources": sources,
                "score": score,
                "quality": quality,
                "share_url": candidate.share_url,
                "locked": is_locked,
                "season_locked": season_locked,
                "status": "unchecked",
                **cached,
                **(
                    {"ai_reason": ai_reason, "ai_verified": ai_verified}
                    if ai_reason or ai_verified
                    else {}
                ),
            }
        )
    if has_saved:
        candidates.insert(0, _saved_candidate(work))
        candidates = candidates[:80]
    return {
        "code": 0,
        "saved": has_saved,
        "saved_unconfirmed": saved_unconfirmed,
        "item": item,
        "season": season,
        "episode": episode,
        "seasons": work["seasons"],
        "candidates": candidates,
        "queries": report["queries"],
        "nodes": report["nodes"],
        "partial": report["partial"],
        "cached": report["cached"],
        "truncated": len(scored) > 80,
        "configured": report.get("configured"),
        "configuration_error": report.get("configuration_error"),
        "ai_reranked": ai_reranked,
        "deep_searched": deep_searched,
        "can_deep_search": not deep_searched and search.deep_search_allowed(report),
        "batch_inspect_available": any(
            _candidate_ready(row["share_url"]) for row in candidates if row.get("share_url")
        ),
    }


def raw_pan_search(keyword):
    """Direct PanSou/matrix search bypassing TMDB matching."""
    query = str(keyword or "").strip()
    if not query or len(query) > 100 or any(ord(c) < 32 for c in query):
        raise ValueError("片名长度需为 1 到 100 字符")
    report = PanshareMatrix.search_report(query, deadline_seconds=7.0)
    items = list(report.get("items") or [])
    corrected_query = None
    correction_source = None
    reason = ""
    if not items and search_ai.is_available():
        rewritten = search_ai.rewrite_query(query)
        if rewritten and rewritten.get("canonical") and rewritten["canonical"] != query:
            corrected_query = rewritten["canonical"]
            correction_source = "ai"
            reason = rewritten.get("reason") or f"AI 纠错为「{corrected_query}」"
            report = PanshareMatrix.search_report(corrected_query, deadline_seconds=7.0)
            items = list(report.get("items") or [])
    out = []
    for row in items[:100]:
        candidate = SimpleNamespace(name=row.get("name", ""), share_url=row.get("share_url", ""))
        token = _raw_candidates.issue({"candidate": candidate})
        out.append(
            {
                "token": token,
                "name": row.get("name", ""),
                "share_url": row.get("share_url", ""),
                "sources": list(row.get("sources") or ([row["source"]] if row.get("source") else [])),
                "quality": quality_hint(row.get("name", "")),
                "published_at": row.get("published_at", ""),
                **_cached_evidence(candidate),
            }
        )
    return {
        "code": 0,
        "query": query,
        "corrected_query": corrected_query,
        "correction_source": correction_source,
        "reason": reason,
        "partial": bool(report.get("partial")),
        "cached": bool(report.get("cached")),
        "total": len(items),
        "items": out,
    }


def _resolve_choice_token(token, *, parent_only=False):
    selected = _candidates.resolve(token, parent_only=parent_only)
    if selected is None:
        raise CandidatesExpired()
    return selected


def _selected(payload, *, parent_only=False):
    return _resolve_choice_token(str(payload.get("token") or ""), parent_only=parent_only)


@contextmanager
def _inspection_slot(*, background=False, timeout=5):
    """Reserve half the six slots for clicks even across simultaneous batches."""
    if background and not _background_slots.acquire(blocking=False):
        raise InspectionBusy()
    try:
        if not _inspect_slots.acquire(timeout=timeout):
            raise InspectionBusy()
        try:
            yield
        finally:
            _inspect_slots.release()
    finally:
        if background:
            _background_slots.release()


def _pan_type(url):
    from quark_vod.infrastructure.drives.catalogue import parse_share

    return parse_share(url).drive_id


def _candidate_ready(url):
    try:
        return bool(_share_service(url).is_ready())
    except (ValueError, RuntimeError):
        return False


def _share_service(url):
    from quark_vod.engine.transfer.transfer import TransferService

    return TransferService.for_share(url)


@contextmanager
def _inspection_service(selected, *, background=False, timeout=5):
    """A queue wait may span a drive reload. Check under the admitted lease."""
    from quark_vod.infrastructure.drives.runtime import operation

    with _inspection_slot(background=background, timeout=timeout):
        service = _share_service(selected["candidate"].share_url)
        with operation(service):
            if not drive_current(selected):
                raise CandidatesExpired()
            yield service


def _inspection_record(video, candidate):
    """Bind the normalized display name to the original provider file ID."""
    raw = video.get("share") or {}
    path = video.get("path") or raw.get("relative_path") or video["name"]
    return {
        "name": video["name"],
        "size": video.get("size", 0),
        "fid": str(raw.get("fid") or video.get("fid") or ""),
        "quality": video_quality_hint(
            raw or video["name"], relative_path=path, share_title=candidate.name,
        ),
        "status": "file_found",
        "checked_at": int(time.time()),
    }


def _bind_inspection(choice, video, context, inspection):
    raw = video.get("share") or {}
    work = choice["work"]
    changes = {"inspection": inspection}
    if raw.get("fid") and work["item"].get("cat"):
        changes["selection"] = selection_snapshot.capture(work, context, choice["candidate"], raw)
    with _lock:
        choice.update(changes)


def _inspect(selected):
    from quark_vod.infrastructure.drives.runtime import require_active
    from quark_vod.infrastructure.http.request_context import request_context as _request_context

    candidate = selected["candidate"]
    if candidate is None:
        raise SavedEntryNoFiles()
    require_active(_pan_type(candidate.share_url))
    checked = selected.get("inspection")
    if checked and checked.get("checked_at", 0) > time.time() - _file_candidates.ttl:
        if not drive_current(selected):
            raise CandidatesExpired()
        return checked
    selected_fid = selected.get("selected_fid")
    if selected.get("selection") and selected_fid:
        raise selection_snapshot.SelectionError("selection_stale")

    with _inspection_service(selected) as tr:
        work = selected["work"]
        context = _source_context(work)
        target = work["folder"], work["season"], work["episode"]
        options = {
            "aliases": _aliases(work),
            "share_title": candidate.name,
            "work_context": context,
            "aired": context.aired,
            "episode_title": context.episode_title,
            **_options(work),
        }
        if selected_fid:
            options["selected_fid"] = selected_fid
        video = tr.inspect_share_video(candidate.share_url, *target, **options)
        if selected_fid and video and not (video.get("share") or {}).get("fid"):
            # A display-only result cannot establish the provider file snapshot.
            # Resolve the same exact choice against a strict, complete inventory.
            files = tr.share_files(*tr.resolve_share(candidate.share_url))
            video = tr.select_share_video(files, *target, share_url=candidate.share_url, **options)
        if not video:
            raise selection_snapshot.failed_selection(
                getattr(_request_context, "last_match_resolution", None)
            )
        inspection = _inspection_record(video, candidate)
        if selected_fid and inspection["fid"] != selected_fid:
            raise selection_snapshot.SelectionError("selection_stale")
        _bind_inspection(selected, video, context, inspection)
        return inspection


def inspect_source(payload):
    return {"code": 0, "file": _inspect(_selected(payload))}


def _inspect_profile(selected, *, timeout=12, force=False, include_tree=False, background=False):
    started = time.monotonic()
    candidate = selected["candidate"]
    if candidate is None:
        raise SavedEntryNoFiles()
    wait = min(1 if background else 5, max(0, timeout))
    with _inspection_service(selected, background=background, timeout=wait) as transfer:
        work = selected["work"]
        profile = share_profile.inspect_share_profile(
            transfer,
            candidate.share_url,
            title=work["item"]["title"],
            aliases=_aliases(work),
            season=work["season"],
            share_title=candidate.name,
            timeout=max(0.01, timeout - (time.monotonic() - started)),
            force=force,
            allow_truncated=True,
        )
        summary = _profile_summary(
            profile,
            work,
            candidate.name,
            transfer=transfer,
            include_tree=include_tree,
            share_url=candidate.share_url,
        )
        if include_tree:
            summary["_profile"] = profile
        result = {
            "state": share_profile.inspection_state(profile, summary),
            "summary": summary,
            "match_count": summary["match_count"],
            "quality": share_profile.summary_quality(summary),
            "error": profile.get("error", ""),
        }
        with _lock:
            selected.update(
                summary=share_profile.public_summary(summary),
                inspection_state=result["state"],
                match_count=result["match_count"],
                quality=result["quality"],
            )
        return result


def _batch_error(error):
    result = {
        "state": "error",
        "match_count": 0,
        "quality": quality_hint(""),
        "summary": {},
        "error": str(error),
    }
    if isinstance(error, CinemaOperationError):
        result["code"] = error.code
    return result


def inspect_batch(payload):
    if not valid_inspection_batch(payload):
        raise ValueError("无效的批量检查请求")
    tokens = payload["tokens"]
    selected = [_resolve_choice_token(token, parent_only=True) for token in tokens]
    deadline = time.monotonic() + 18
    results = [None] * len(tokens)
    futures = {}

    def run(choice):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _batch_error("检查超时，请稍后重试")
            result = _inspect_profile(
                choice, timeout=min(8, remaining), force=payload.get("force", False), background=True,
            )
            return dict(result, summary=share_profile.public_summary(result["summary"]))
        except CinemaOperationError as exc:
            return _batch_error(exc)
        except Exception:
            return _batch_error("分享暂时不可读，请稍后重试")
        finally:
            db.close()

    try:
        for index, choice in enumerate(selected):
            if not _batch_slots.acquire(blocking=False):
                results[index] = _batch_error(InspectionBusy())
                continue
            try:
                future = _batch_pool.submit(run, choice)
            except Exception:
                _batch_slots.release()
                raise
            future.add_done_callback(lambda _: _batch_slots.release())
            futures[future] = index
        for future in as_completed(futures, timeout=max(0, deadline - time.monotonic())):
            results[futures[future]] = future.result()
    except FutureTimeout:
        pass
    finally:
        for future in futures:
            future.cancel()
    return {
        "code": 0,
        "results": [
            dict(result or _batch_error("检查超时，请稍后重试"), token=token)
            for token, result in zip(tokens, results)
        ],
    }


def inspect_raw_share(payload):
    if set(payload) != {"token"} or not valid_handle(payload["token"]):
        raise ValueError("无效的分享检查请求")
    selected = _raw_candidates.resolve(payload["token"])
    if selected is None:
        raise CandidatesExpired()
    candidate = selected["candidate"]
    with _inspection_service(selected) as transfer:
        profile = share_profile.inspect_share_profile(
            transfer, candidate.share_url, share_title=candidate.name, allow_truncated=True
        )
        summary = _profile_summary(profile, None, candidate.name, transfer=transfer, include_tree=True)
        return {
            "code": 0,
            "name": candidate.name,
            "share_url": candidate.share_url,
            "state": _raw_profile_state(profile),
            "quality": share_profile.summary_quality(summary),
            "summary": share_profile.public_summary(summary),
            "tree": summary["tree"],
        }


def list_source_files(payload):
    selected = _selected(payload, parent_only=True)
    candidate, work = selected["candidate"], selected["work"]
    result = _inspect_profile(selected, include_tree=True)
    rows = []
    context = _source_context(work)
    for chosen in result["summary"]["matched_files"][:100]:
        raw = chosen.get("share") or {}
        if not raw.get("fid"):
            continue
        inspection = _inspection_record(chosen, candidate)
        child = {"work": work, "candidate": candidate, "selected_fid": inspection["fid"]}
        if "_drive_epoch" in selected:
            child["_drive_epoch"] = selected["_drive_epoch"]
        _bind_inspection(child, chosen, context, inspection)
        rows.append({
            "token": _file_candidates.issue(child),
            "name": inspection["name"],
            "size": inspection["size"],
            "path": chosen.get("path") or raw.get("relative_path") or inspection["name"],
            "duration": raw.get("duration") or raw.get("video_duration") or 0,
            "quality": inspection["quality"],
        })
    return {
        "code": 0,
        "files": rows,
        "summary": share_profile.public_summary(result["summary"]),
        "quality": result["quality"],
        "tree": result["summary"]["tree"],
        "state": result["state"],
        "identity_options": _source_identity_options(selected, result["summary"]),
    }


def _source_identity_options(selected, summary):
    from quark_vod.engine.matching import source_bindings
    from quark_vod.engine.matching.source_identity import file_key
    from quark_vod.engine.matching.source_identity_ai import _display_relative

    resolution = summary.get("_resolution")
    if resolution is None or summary.get("truncated"):
        return []
    profile = summary.get("_profile") or share_profile.get_cached_profile(selected["candidate"].share_url)
    if not profile or profile.get("status") != "ok" or profile.get("truncated"):
        return []
    context = _source_context(selected["work"])
    ai_identity = summary.get("ai_identity") or {}
    ai_directory = ai_identity.get("matched_dir") if isinstance(ai_identity, dict) else ""
    revision, rows = source_bindings.binding_status(
        selected["candidate"].share_url, context, profile["files"]
    )
    directories = sorted(
        {
            (item.get("relative_path") or item["file_name"]).rsplit("/", 1)[0]
            if "/" in (item.get("relative_path") or "")
            else ""
            for item in profile["files"]
        }
    )
    options = []
    for directory in directories[:24]:
        files = source_bindings.scope_files(profile["files"], directory)
        if not files:
            continue
        bound = next((row for row in rows if row["directory"] == directory), None)
        pending = [
            item for item in files
            if (decision := resolution.decisions.get(file_key(item))) is not None
            and decision.state == "needs_resolution"
        ]
        if not pending and not bound:
            continue
        choice = {
            "selected": selected,
            "directory": directory,
            "profile": profile,
            "revision": revision,
            "snapshot": resolution.inventory_revision,
            "scope": source_bindings.share_scope(selected["candidate"].share_url),
            "context": context,
            "binding_id": bound["id"] if bound else "",
            "single_key": None,
        }
        # Multiple movie features require an explicit single-file preview.
        if context.episode or len(files) == 1 or bound:
            ident = secrets.token_urlsafe(18)
            _remember(_identity_options, ident, choice, ttl=600, limit=320)
            options.append({
                "token": ident,
                "directory": directory or "根目录",
                "files": len(files),
                "bound": bool(bound and bound["valid"]),
                "stale": bool(bound and not bound["valid"]),
                "ai_recommended": bool(ai_directory and (
                    directory == ai_directory or _display_relative(directory) == ai_directory
                )),
            })
        for item in pending[:8]:
            ident = secrets.token_urlsafe(18)
            single = dict(choice, single_key=file_key(item), binding_id="")
            _remember(_identity_options, ident, single, ttl=600, limit=320)
            options.append({
                "token": ident,
                "directory": directory or "根目录",
                "files": 1,
                "name": item["file_name"],
                "bound": False,
                "stale": False,
                "ai_recommended": False,
            })
    return options
