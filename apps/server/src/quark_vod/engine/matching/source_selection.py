"""Shared candidate provenance, exact episode context and inspection outcomes."""

import inspect
import re
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass, replace

from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search
from quark_vod.application.automation import season_preferences
from quark_vod.engine.quality import share_profile
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.drives.drive_plugins import DrivePluginError, operation
from quark_vod.infrastructure.config.drive_settings import DriveSettingsError
from quark_vod.engine.drives.drives import DriveError, parse_share
from quark_vod.engine.matching.episode_rules import air_date_markers
from quark_vod.engine.search.panshare_matrix import canonical_share
from quark_vod.engine.quality.quality import video_quality_hint
from quark_vod.infrastructure.config.runtime_settings import RuntimeSettingsError
from quark_vod.engine.matching.source_identity import WorkContext
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.transfer.transfer_runtime import TransferFailed, _request_context


def episode_table(episodes, season):
    table = {}
    for row in episodes:
        number = row.get("episode_number")
        if (
            type(number) is not int
            or not 0 < number <= 10000
            or number in table
            or row.get("season_number", season) != season
        ):
            raise ValueError("invalid episode identity")
        name, date = row.get("name") or "", row.get("air_date") or ""
        if not isinstance(name, str) or not isinstance(date, str):
            raise ValueError("invalid episode metadata")
        table[number] = (number, name, date)
    return tuple(table.values())


def work_context(
    title,
    season,
    episode,
    aliases,
    *,
    tmdb_id=0,
    media_type="",
    table=(),
    variant="",
    metadata=None,
    local=None,
):
    """Merge one exact episode table with optional local evidence.

    A portal request can retain the previous episode's display metadata while
    the user moves to another episode. When no local NFO context was supplied,
    the exact table is authoritative for that transient request. Background
    inspection passes a local context and keeps the conflict check strict.
    """
    metadata = metadata or {}
    supplied_local = local is not None
    if not local:
        local = WorkContext(
            title,
            season,
            episode,
            tuple(aliases),
            variant,
            metadata.get("air_date") or "",
            metadata.get("name") or "",
            media_type,
        )
    if tmdb_id and local.tmdb_id and tmdb_id != local.tmdb_id:
        raise ValueError("different TMDB identity")
    context = replace(
        local,
        tmdb_id=local.tmdb_id or tmdb_id,
        media_type=media_type or local.media_type,
        aliases=tuple(dict.fromkeys((*local.aliases, *aliases))),
        episode_table=table,
    )
    if not table:
        return context
    if not any(row[0] == episode for row in table):
        raise ValueError("missing exact episode metadata")
    target = context.with_episode(episode)
    if supplied_local and local.aired and target.aired:

        def normalized(value):
            dates = air_date_markers(value)
            return dates[0][1] if len(dates) == 1 else ""

        if not normalized(local.aired) or normalized(local.aired) != normalized(
            target.aired
        ):
            raise ValueError("conflicting episode dates")
    if (
        supplied_local
        and local.episode_title
        and target.episode_title
        and local.episode_title != target.episode_title
    ):
        from quark_vod.engine.matching.episode_rules import variety_episode_label

        old = variety_episode_label(local.episode_title)
        new = variety_episode_label(target.episode_title)
        if old != new:
            raise ValueError("conflicting programme parts")
    return replace(
        target,
        aired=target.aired or (local.aired if supplied_local else ""),
        episode_title=target.episode_title
        or (local.episode_title if supplied_local else ""),
    )


def preference(cat, title, season, variant=""):
    if season <= 0:
        return None
    try:
        return season_preferences.get_season_preference(
            cat, title, season, variant=variant
        )
    except (OSError, ValueError, RuntimeError):
        return None


def season_candidates(cat, title, season, variant, pref, *, include_history=True):
    """Return hints only. All consumers still check files and drive admission."""
    if not season:
        return []
    rows = []
    if pref and pref.get("share_url"):
        rows.append(
            (pref["share_url"], pref.get("share_title") or title, "season_lock")
        )
    if include_history:
        for row in db.get_season_sticky_shares(
            cat, title, season, variant=variant, limit=4
        ):
            rows.append(
                (row["share_url"], row.get("share_title") or title, "season_audit")
            )
    return unique(
        [
            search.SearchResult(
                engine="panshare",
                source=origin,
                name=name,
                year="",
                poster="",
                episodes=[],
                share_url=url,
            )
            for url, name, origin in rows
            if not db.is_dead_source(url)
        ]
    )[:4]


def unique(candidates):
    seen = set()
    result = []
    for item in candidates:
        try:
            key = parse_share(item.share_url).scope_key
        except (ValueError, TypeError, AttributeError):
            key = item.share_url
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def supplemental_candidates(candidates, title, season, episode, cat, aliases=()):
    """Reserve at most two recall opportunities. No abbreviation proves a file."""
    from quark_vod.engine.matching.identity import split_title
    from quark_vod.engine.matching.source_identity_ai import _hard_conflict
    from quark_vod.engine.search.search_ai import _to_pinyin_tokens

    core, year = split_title(title)
    if not year:
        return []
    context = WorkContext(title, season, episode, tuple(aliases))
    chinese = "".join(re.findall(r"[一-龥]", core))
    initials = ""
    result = []
    for candidate in unique(candidates):
        if len(result) == 2:
            break
        name = candidate.name or ""
        if (not candidate.share_url or not search.matches_kind(candidate, cat)
                or not re.search(r"(?<!\d)" + year + r"(?!\d)", name)
                or search._NON_VIDEO_SPAM_RE.search(name) or _hard_conflict(name, context)):
            continue
        if episode and season not in (search._extract_season_coverage(name, core, season) or ()):
            continue
        if not initials and len(chinese) >= 4:
            initials = "".join(part[0] for part in _to_pinyin_tokens(chinese) if part)
        if (initials and re.search(r"(?i)(?<![a-z0-9])" + re.escape(initials) + r"(?![a-z0-9])", name)
                or any(len(alias) >= 5 and not alias.isdigit() and alias.casefold() in name.casefold()
                       for alias in aliases)):
            result.append(candidate)
    return result


def ranked(report, title, season, episode, cat, aliases):
    results = report.get("results", [])
    primary = unique(search.rank_candidates(results, title, season, episode, cat, aliases=aliases))
    if len(primary) >= INSPECTION_LIMIT:
        return primary
    seen = {row.share_url for row in primary}
    more = supplemental_candidates(
        [row for row in results if row.share_url not in seen], title, season, episode, cat, aliases,
    )
    return unique([*primary, *more])


def score_candidate(candidate, title, season, episode, aliases=(), *, year=""):
    """One deterministic title/episode score shared by portal and playback."""
    return search.score_search_result(
        candidate, title, year=year, season=season, episode=episode, aliases=aliases
    )


def order_ranked_candidates(candidates, ranked, preference=None):
    """Promote inspected candidates while retaining deterministic fallbacks.

    ``ranked`` entries are ``(quality_tier, file_score, candidate)``. A season
    preference changes the tier comparison only. Exact identity and provider
    admission have already been checked by the caller.
    """
    if not ranked:
        return list(candidates)
    # Preview futures may finish out of order. Preserve search order for ties.
    positions = {id(item): index for index, item in enumerate(candidates)}
    ranked = sorted(ranked, key=lambda row: positions[id(row[2])])
    if preference and preference.get("preferred_tier") not in ("", "unknown", None):
        from quark_vod.application.automation.season_preferences import tier_preference_key

        ordered = [
            candidate
            for _, _, candidate in sorted(
                ranked,
                key=lambda row: (
                    tier_preference_key(row[0], preference["preferred_tier"]),
                    row[1],
                ),
                reverse=True,
            )
        ]
    else:
        ordered = [
            candidate
            for _, _, candidate in sorted(
                ranked,
                key=lambda row: row[1],
                reverse=True,
            )
        ]
    promoted = {id(candidate) for candidate in ordered}
    return ordered + [
        candidate for candidate in candidates if id(candidate) not in promoted
    ]


def complete_search(report):
    return (
        bool(report.get("configured"))
        and not report.get("partial")
        and not report.get("configuration_error")
        and not report.get("deadline_exhausted")
        and not report.get("early_stopped")
        and not report.get("unexecuted_queries")
    )


def select_file(service, files, context, url, *, pref=None, label="", inventory_revision=None):
    """Apply optional preferences only to the same share. Preserve legacy drivers."""
    options = {
        "aliases": context.aliases,
        "work_context": context,
        "share_url": url,
        "aired": context.aired,
        "episode_title": context.episode_title,
        "share_title": label,
    }
    if inventory_revision is not None:
        options["inventory_revision"] = inventory_revision
    if context.variant:
        options["variant"] = context.variant
    if pref and canonical_share(url) == pref.get("share_url"):
        options.update(
            preferred_dir=pref.get("dir_prefix", ""),
            preferred_tier=pref.get("preferred_tier", ""),
        )
    selector = service.select_share_video
    params = inspect.signature(selector).parameters
    if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        options = {k: v for k, v in options.items() if k in params}
    _request_context.last_match_resolution = None
    video = selector(files, context.title, context.season, context.episode, **options)
    resolution = getattr(_request_context, "last_match_resolution", None)
    return video, getattr(resolution, "state", None)


INSPECTION_LIMIT = 12


@dataclass(frozen=True)
class ScanPosition:
    """Non-authoritative offsets. Never persist a candidate or its credentials."""

    offset: int = 0
    round: int = 0

    @classmethod
    def for_staging(cls, retries):
        # Without a saved position, use the shared retry count and the minimum
        # number of ordinary slots even when four hints are present.
        return cls((INSPECTION_LIMIT - 4) * retries, retries)

    @classmethod
    def resume(cls, row):
        if not row.get("source_failures"):
            return cls()
        position = (row.get("metadata") or {}).get("source_scan")
        return cls.from_metadata(position) or cls()

    @classmethod
    def from_metadata(cls, position):
        if (
            isinstance(position, list)
            and len(position) == 2
            and all(type(n) is int and 0 <= n < 2**31 for n in position)
        ):
            return cls(*position)
        return None

    def window(self, candidates, pinned):
        """Keep verified season hints first and rotate the remaining distinct scopes."""
        fixed = candidates[:pinned]
        pool = candidates[pinned:]
        offset = self.offset % len(pool) if pool else 0
        size = INSPECTION_LIMIT - len(fixed)
        return fixed + (pool[offset:] + pool[:offset])[:size]

    def advance(self, total, pinned, inspected):
        pool_size = total - pinned
        visited = max(0, inspected - pinned)
        offset = (self.offset + visited) % pool_size if pool_size else self.offset
        return ScanPosition(offset, (self.round + 1) % 2**31)


_CACHE_ERRORS = (OSError, ValueError, sqlite3.Error, DrivePluginError, DriveSettingsError, RuntimeSettingsError)


def _strict_tree(service, url, season):
    """Keep directory and archive evidence from the same strict traversal."""
    share = service.resolve_share(url)
    if season is None and isinstance(service, TransferService):
        # Match share_files' stricter entry bound, including its failure on
        # incomplete pages. Calling share_files here would discard the counts.
        return service.walk_share_tree(*share, max_entries=3000, season=None, allow_truncated=False)

    reader = service.share_files
    options = {}
    if season is not None and "season" in inspect.signature(reader).parameters:
        options["season"] = season
    files = reader(*share, **options)
    return {
        "files": files,
        "status": getattr(files, "status", None),
        "scan_season": getattr(files, "scan_season", season),
        "truncated": getattr(files, "truncated", False),
        "truncation_reason": getattr(files, "truncation_reason", ""),
        "extras_skipped": getattr(files, "extras_skipped", False),
    }


def share_inventory(service, url, season):
    """The strict reader is authoritative. Only a whole walk can refresh the UI."""
    # A movie's season 0 uses the driver's unscoped default. Never promote a
    # season request, even on an older adapter without the season keyword.
    scan_season = season or None
    try:
        tree = _strict_tree(service, url, scan_season)
    except Exception as exc:
        if share_profile._confirmed_dead(exc):
            with suppress(*_CACHE_ERRORS):
                share_profile.record_dead_share(url)
        raise
    if not share_profile.inventory_complete(tree, season=scan_season):
        raise TransferFailed("分享目录检查不完整")
    if scan_season is None:
        with suppress(*_CACHE_ERRORS):
            share_profile.record_full_tree(url, tree)
    return tree["files"]


@dataclass(frozen=True)
class InspectionPool:
    preference: dict | None
    hints: list
    candidates: list


def inspection_pool(cat, title, season, episodes, aliases, report, *, include_hints=True):
    """Freeze the ranking and all season hints for one inspection pass."""
    pref = preference(cat, title, season)
    hints = season_candidates(cat, title, season, "", pref)[:4] if include_hints else []
    rows = ranked(report, title, season, episodes[0] if episodes else 0, cat, aliases)
    return InspectionPool(pref, unique(hints), unique([*hints, *rows]))


def inspect_candidates(
    cat,
    title,
    season,
    episodes,
    aliases,
    report,
    *,
    factory,
    preferred=None,
    table=(),
    tmdb_id=0,
    require_matrix=False,
    matrix=False,
    scan=ScanPosition(),
    include_hints=True,
    skip_urls=(),
    limit=INSPECTION_LIMIT,
    pool=None,
):
    """Inspect at most twelve distinct shares. Unknown scans never prove absence."""
    from quark_vod.engine.drives.drives import driver_for_share

    def _scope_key(url):
        try:
            return parse_share(url).scope_key
        except (ValueError, TypeError, AttributeError):
            return url

    skipped_keys = {_scope_key(url) for url in skip_urls if url}
    limit = max(0, min(limit, INSPECTION_LIMIT))
    pool = pool or inspection_pool(
        cat, title, season, episodes, aliases, report, include_hints=include_hints,
    )
    pref, hints, candidates = pool.preference, pool.hints, pool.candidates
    if skipped_keys:
        candidates = [c for c in candidates if _scope_key(c.share_url) not in skipped_keys]
        hints = [h for h in hints if _scope_key(h.share_url) not in skipped_keys]
    live_candidates = []
    live_hints = []
    dead_keys = set()
    for candidate in candidates:
        if db.is_dead_source(candidate.share_url):
            dead_keys.add(_scope_key(candidate.share_url))
            continue
        live_candidates.append(candidate)
    for hint in hints:
        if _scope_key(hint.share_url) not in dead_keys:
            live_hints.append(hint)
    candidates = live_candidates
    hints = live_hints
    complete = complete_search(report) and (matrix or not require_matrix)
    reasons = set()
    if dead_keys:
        reasons.add("source_unavailable")
    if not complete:
        reasons.add(
            "source_search_partial"
            if report.get("configured")
            else "source_not_configured"
        )
    if len(candidates) > limit:
        reasons.add("source_candidate_limit")
    found = {}
    contexts = {}
    errors = inspected = 0
    deadline = getattr(_request_context, "deadline", None)
    for candidate in scan.window(candidates, len(hints))[:limit]:
        if deadline is not None and time.monotonic() >= deadline:
            reasons.add("source_budget")
            break
        inspected += 1
        try:
            service = driver_for_share(
                candidate.share_url,
                factory(),
                capability="inspect",
                preferred=preferred,
            )
            with operation(service):
                files = share_inventory(service, candidate.share_url, season)
                from quark_vod.engine.matching.source_identity import inventory_fingerprint
                inventory_revision = inventory_fingerprint(files)
                for ep in episodes:
                    if ep in found and found[ep]["is_4k"]:
                        continue
                    if deadline is not None and time.monotonic() >= deadline:
                        reasons.add("source_budget")
                        break
                    if ep not in contexts:
                        contexts[ep] = work_context(
                            title,
                            season,
                            ep,
                            aliases,
                            tmdb_id=tmdb_id,
                            table=table,
                            local=strm_manager.library_work_context(
                                cat, title, season, ep
                            ),
                        )
                    selected, state = select_file(
                        service,
                        files,
                        contexts[ep],
                        candidate.share_url,
                        pref=pref,
                        label=candidate.name,
                        inventory_revision=inventory_revision,
                    )
                    if not selected:
                        if state in ("needs_resolution", "incomplete", "conflict"):
                            reasons.add({
                                "needs_resolution": "source_identity_pending",
                                "incomplete": "source_inventory_partial",
                                "conflict": "source_identity_conflict",
                            }[state])
                        continue
                    quality = video_quality_hint(
                        selected.get("share") or selected,
                        relative_path=selected.get("path")
                        or selected.get("relative_path", ""),
                        share_title=candidate.name,
                    )
                    high = quality.get("level") == "4k"
                    if ep not in found or (high and not found[ep]["is_4k"]):
                        found[ep] = {
                            "is_4k": high,
                            "share_url": candidate.share_url,
                            "share_title": candidate.name,
                            "file": selected,
                        }
                if set(episodes).issubset(found):
                    break
        except Exception as exc:
            errors += 1
            if isinstance(exc, DriveError):
                reasons.add("source_drive_unavailable")
            elif isinstance(exc, TimeoutError):
                reasons.add("source_budget")
            elif hasattr(exc, "partial_items"):
                reasons.add("source_inventory_partial")
            else:
                reasons.add("source_inspection_failed")
    covered = bool(episodes) and set(episodes).issubset(found)
    complete = complete and not reasons and (inspected == len(candidates) or covered)
    if not covered and not reasons:
        reasons.add("source_missing" if not found else "source_partial_coverage")
    return {
        "found": found,
        "complete": complete,
        "covered": covered,
        "no_source": complete and bool(episodes) and not found,
        "errors": errors,
        "matrix": matrix,
        "inspected": inspected,
        "candidates": len(candidates),
        "pinned": len(hints),
        "next_scan": scan.advance(len(candidates), len(hints), inspected),
        "reasons": sorted(reasons),
    }
