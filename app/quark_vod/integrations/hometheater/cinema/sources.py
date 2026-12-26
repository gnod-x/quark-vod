"""Candidate retrieval, file inspection and immutable user choices."""

import logging
import re
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeout
from types import SimpleNamespace

from quark_vod import (
    db,
    search,
    search_ai,
    share_profile,
    source_selection,
)
from quark_vod.panshare_matrix import PanshareMatrix
from quark_vod.quality import TIERS, quality_hint, video_quality_hint

from .catalog import _aliases, _options, _work
from .state import (
    _candidates,
    _details,
    _identity_options,
    _lock,
    _raw_candidates,
    _recall,
    _remember,
)

_inspect_slots = threading.BoundedSemaphore(6)
_batch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="portal-inspect")
_batch_slots = threading.BoundedSemaphore(8)


def _looks_plausible_ambiguous(candidate_name: str, title: str, aliases=()):
    import re as _re

    cand = (candidate_name or "").strip()
    if not cand or search._NON_VIDEO_SPAM_RE.search(cand):
        return False
    if "短剧" in cand or "微短剧" in cand:
        return False
    zh_target = "".join(_re.findall(r"[一-龥]", title or ""))
    zh_cand = "".join(_re.findall(r"[一-龥]", cand))
    if len(zh_target) >= 2 and zh_cand:
        shared = sum(1 for ch in set(zh_target) if ch in zh_cand)
        if shared >= 2:
            return True
    low_cand = cand.casefold()
    for term in (title, *aliases):
        for tok in _re.findall(r"[A-Za-z0-9]{3,}", term or ""):
            if tok.lower() in low_cand:
                return True
    return False


def _cached_evidence(candidate, work=None):
    try:
        profile = share_profile.get_cached_profile(candidate.share_url)
    except (ValueError, OSError, sqlite3.DatabaseError):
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
    from quark_vod.identity import split_title
    from quark_vod.source_selection import work_context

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
    token = secrets.token_urlsafe(18)
    _remember(_candidates, token, {"work": work, "candidate": None}, ttl=1200, limit=320)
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


def source_search(payload):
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
            from quark_vod.server import _remote_still_exists

            has_saved = _remote_still_exists(saved) is True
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
    from quark_vod.panshare_matrix import canonical_share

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
        batch_pool = [row for row in ambiguous]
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
        from quark_vod.panshare_matrix import canonical_share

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

    from quark_vod.panshare_matrix import canonical_share

    if season_pref and season_pref.get("preferred_tier") not in ("", "unknown"):
        from quark_vod.season_preferences import tier_preference_key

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
        token = secrets.token_urlsafe(18)
        cached = evidence[candidate.share_url]
        _remember(
            _candidates, token, {"work": work, "candidate": candidate, **cached}, ttl=1200, limit=320
        )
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
        token = secrets.token_urlsafe(18)
        _remember(_raw_candidates, token, candidate, ttl=1200, limit=320)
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


def _selected(payload):
    selected = _recall(_candidates, str(payload.get("token") or ""))
    if selected is None:
        raise ValueError("片源列表已过期，请重新查找片源")
    return selected


def _pan_type(url):
    from quark_vod.drives import parse_share

    return parse_share(url).drive_id


def _candidate_ready(url):
    try:
        return bool(_share_service(url).is_ready())
    except (ValueError, RuntimeError):
        return False


def _share_service(url):
    from quark_vod.drives import driver_for_share

    return driver_for_share(url)


def _inspect(selected):
    candidate = selected.get("candidate")
    if candidate is not None:
        from quark_vod.drive_plugins import require_active
        from quark_vod.drives import parse_share

        require_active(parse_share(candidate.share_url).drive_id)
    checked = selected.get("inspection")
    if checked and checked.get("checked_at", 0) > time.time() - 600:
        return checked
    if selected.get("selection") and selected.get("selected_fid"):
        from quark_vod.selection_snapshot import SelectionError
        raise SelectionError("selection_stale")
    if not _inspect_slots.acquire(timeout=1):
        raise ValueError("正在检查其他片源，请稍后重试")
    try:
        work = selected["work"]
        candidate = selected["candidate"]
        if candidate is None:
            raise ValueError("所选条目使用已保存视频，无需重新检查分享")
        tr = _share_service(candidate.share_url)
        aliases = _aliases(work)
        context = _source_context(work)
        episode_options = {"aired": context.aired, "episode_title": context.episode_title}
        video = tr.inspect_share_video(
            candidate.share_url,
            work["folder"],
            work["season"],
            work["episode"],
            aliases=aliases,
            share_title=candidate.name,
            work_context=context,
            **_options(work),
            **episode_options,
        )
        if selected.get("selected_fid"):
            token, pwd_id, root_files = tr.resolve_share(candidate.share_url)
            files = tr.share_files(token, pwd_id, root_files)
            video = tr.select_share_video(
                files,
                work["folder"],
                work["season"],
                work["episode"],
                aliases=aliases,
                share_title=candidate.name,
                selected_fid=selected["selected_fid"],
                work_context=context,
                share_url=candidate.share_url,
                **_options(work),
                **episode_options,
            )
        if not video:
            from quark_vod.selection_snapshot import failed_selection
            from quark_vod.transfer_runtime import _request_context
            raise failed_selection(getattr(_request_context, "last_match_resolution", None))
        result = {
            "name": video["name"],
            "size": video["size"],
            "fid": str((video.get("share") or {}).get("fid") or video.get("fid") or ""),
            "quality": video_quality_hint(
                video.get("share") or video["name"],
                relative_path=video.get("path", ""),
                share_title=candidate.name,
            ),
            "status": "file_found",
            "checked_at": int(time.time()),
        }
        from quark_vod import selection_snapshot

        if (video.get("share") or {}).get("fid") and work["item"].get("cat"):
            selected["selection"] = selection_snapshot.capture(work, context, candidate, video["share"])
        selected["inspection"] = result
        return result
    finally:
        _inspect_slots.release()


def inspect_source(payload):
    try:
        return {"code": 0, "file": _inspect(_selected(payload))}
    except ValueError:
        raise
    except Exception:
        raise ValueError("未能确认目标文件，分享可能失效或暂时不可读；可重试或换源") from None


def _inspect_profile(selected, *, timeout=12, force=False, include_tree=False):
    started = time.monotonic()
    candidate = selected["candidate"]
    if not candidate:
        raise ValueError("已保存文件无需展开分享")
    if not _inspect_slots.acquire(timeout=min(1, max(0, timeout))):
        raise ValueError("正在检查其他片源，请稍后重试")
    try:
        work = selected["work"]
        transfer = _share_service(candidate.share_url)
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
    finally:
        _inspect_slots.release()


def inspect_batch(payload):
    tokens = payload.get("tokens")
    if (
        not isinstance(tokens, list)
        or not 1 <= len(tokens) <= 8
        or any(not isinstance(t, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", t) for t in tokens)
        or "force" in payload
        and type(payload["force"]) is not bool
        or set(payload) - {"tokens", "force"}
    ):
        raise ValueError("无效的批量检查请求")
    selected = [_selected({"token": token}) for token in tokens]
    deadline = time.monotonic() + 18
    results, futures = {}, {}

    def run(choice):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("检查预算耗尽")
            result = _inspect_profile(
                choice, timeout=min(8, remaining), force=payload.get("force", False)
            )
            return dict(result, summary=share_profile.public_summary(result["summary"]))
        except Exception:
            return {
                "state": "error",
                "match_count": 0,
                "quality": quality_hint(""),
                "summary": {},
                "error": "分享暂时不可读，请稍后重试",
            }
        finally:
            db.close()

    for index, choice in enumerate(selected):
        if not _batch_slots.acquire(blocking=False):
            results[index] = {
                "state": "error",
                "match_count": 0,
                "quality": quality_hint(""),
                "summary": {},
                "error": "正在检查其他片源，请稍后重试",
            }
            continue
        try:
            future = _batch_pool.submit(run, choice)
            future.add_done_callback(lambda _: _batch_slots.release())
            futures[future] = index
        except Exception:
            _batch_slots.release()
            raise
    try:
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
            dict(
                results.get(
                    index,
                    {
                        "state": "error",
                        "match_count": 0,
                        "quality": quality_hint(""),
                        "summary": {},
                        "error": "检查超时，请稍后重试",
                    },
                ),
                token=token,
            )
            for index, token in enumerate(tokens)
        ],
    }


def inspect_raw_share(payload):
    token = payload.get("token")
    if (
        not isinstance(token, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token)
        or set(payload) != {"token"}
    ):
        raise ValueError("无效的分享检查请求")
    candidate = _recall(_raw_candidates, token)
    if candidate is None:
        raise ValueError("片源列表已过期，请重新搜索")
    if not _inspect_slots.acquire(timeout=1):
        raise ValueError("正在检查其他片源，请稍后重试")
    try:
        transfer = _share_service(candidate.share_url)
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
    finally:
        _inspect_slots.release()


def list_source_files(payload):
    selected = _selected(payload)
    candidate, work = selected["candidate"], selected["work"]
    result = _inspect_profile(selected, include_tree=True)
    from quark_vod import selection_snapshot

    rows = []
    context = _source_context(work)
    for chosen in result["summary"]["matched_files"][:100]:
        fid = str((chosen.get("share") or {}).get("fid") or chosen.get("fid") or "")
        if not fid:
            continue
        ident = secrets.token_urlsafe(18)
        raw = chosen.get("share") or {}
        path = chosen.get("path") or raw.get("relative_path") or chosen["name"]
        quality = video_quality_hint(
            raw or chosen["name"], relative_path=path, share_title=candidate.name
        )
        child = {
            "work": work,
            "candidate": candidate,
            "selected_fid": fid,
            "inspection": {
                "name": chosen["name"],
                "size": chosen.get("size", 0),
                "fid": fid,
                "quality": quality,
                "status": "file_found",
                "checked_at": int(time.time()),
            },
        }
        if raw.get("fid") and work["item"].get("cat"):
            child["selection"] = selection_snapshot.capture(work, context, candidate, raw)
        _remember(_candidates, ident, child, ttl=600, limit=320)
        rows.append(
            {
                "token": ident,
                "name": chosen["name"],
                "size": chosen.get("size", 0),
                "path": path,
                "duration": raw.get("duration") or raw.get("video_duration") or 0,
                "quality": quality,
            }
        )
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
    from quark_vod import source_bindings
    from quark_vod.source_identity_ai import _display_relative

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
            item
            for item in files
            if resolution.decisions.get(
                (str(item.get("fid", "")), item.get("relative_path") or item["file_name"])
            ).state
            == "needs_resolution"
        ]
        if not pending and not bound:
            continue
        token = secrets.token_urlsafe(18)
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
        _remember(_identity_options, token, choice, ttl=600, limit=320)
        options.append(
            {
                "token": token,
                "directory": directory or "根目录",
                "files": len(files),
                "bound": bool(bound and bound["valid"]),
                "stale": bool(bound and not bound["valid"]),
                "ai_recommended": bool(ai_directory and (
                    directory == ai_directory or _display_relative(directory) == ai_directory
                )),
            }
        )
        if not context.episode and len(files) > 1 and not bound:
            options.pop()  # Multiple features require an explicit single-file preview.
        for item in pending[:8]:
            token = secrets.token_urlsafe(18)
            _remember(
                _identity_options,
                token,
                dict(
                    choice,
                    single_key=(
                        str(item.get("fid", "")),
                        item.get("relative_path") or item["file_name"],
                    ),
                    binding_id="",
                ),
                ttl=600,
                limit=320,
            )
            options.append(
                {
                    "token": token,
                    "directory": directory or "根目录",
                    "files": 1,
                    "name": item["file_name"],
                    "bound": False,
                    "stale": False,
                    "ai_recommended": False,
                }
            )
    return options
