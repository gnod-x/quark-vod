#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quark candidate search and deterministic identity scoring."""

import math
import re
import time
from concurrent.futures import wait, FIRST_COMPLETED

from quark_vod.domain.identity import INVISIBLE_CHARS_PATTERN, split_title, strip_invisible
from quark_vod.engine.matching.text_normalization import normalize_title_text
# Keep the historical search API while matching and transfer import only the rules.
from quark_vod.engine.search.ranking import (
    CN_NUM, LEGAL_SUFFIX_TOKENS, ROMAN_NUM_MAP, SERIES_MARKERS, STOP_WORDS,
    TEMPLATE_NOISE_REGEX, SearchResult, _NON_VIDEO_SPAM_RE, _clean_title_text,
    _extract_season_coverage, _extract_season_from_name, _is_legal_title_suffix,
    _matches_full_alias, _parse_cn_or_int, _score_name, _season_ranges,
    _strip_leading_tags, _strip_season_phrases, _strip_template_noise,
    matches_kind, normalize_keyword, rank_candidates, sanitize_title,
    score_search_result, trusted_initial_alias,
)


def _chinese_number(number):
    digits = "零一二三四五六七八九"
    if number < 10:
        return digits[number]
    if number < 100:
        return (digits[number//10] if number >= 20 else "") + "十" + (digits[number%10] if number%10 else "")
    return str(number)


def query_variants(title, aliases=(), season=0, *, prefer_aliases=False):
    core = normalize_keyword(sanitize_title(title))
    variants = [core]
    original_core = sanitize_title(title)
    simplified = normalize_title_text(original_core)
    if simplified and simplified.casefold() != core.casefold():
        variants.append(normalize_keyword(simplified))
    traditional_variants = []
    if re.search(r"[\u3400-\u9fff]", original_core):
        traditional = normalize_title_text(original_core, direction="s2t")
        if traditional and traditional.casefold() != core.casefold():
            traditional_variants.append(normalize_keyword(traditional, direction="s2t"))
    if season > 1:
        variants.extend((f"{core} 第{_chinese_number(season)}季",
                         f"{core}第{_chinese_number(season)}季",
                         f"{core} 第{season}季", f"{core} S{season:02d}"))
        if core and not core[-1].isdigit():
            variants.append(f"{core}{season}")
    year = re.search(r"[(（](\d{4})[)）]\s*$", title)
    if year:
        variants.append(core + year.group(1))
    alias_variants = []
    for alias in aliases:
        if alias:
            cleaned = normalize_keyword(sanitize_title(alias))
            if cleaned:
                alias_variants.append(cleaned)
    # Add compact forms without dropping the verified full title.
    for value in tuple(variants):
        if re.search(r"[一-龥]", value) and " " in value:
            variants.append(re.sub(r"\s+", "", value))
    # A subtitle is a recall term only; it never relaxes identity verification.
    parts = re.split(r"[:：]", core, maxsplit=1)
    if len(parts) > 1 and len(parts[1].strip()) >= 3:
        variants.append(parts[1].strip())
    if prefer_aliases:
        variants = [core, *alias_variants, *traditional_variants, *variants[1:]]
    else:
        variants.extend(traditional_variants)
        variants.extend(alias_variants)
    return list(dict.fromkeys(q for q in variants if q))[:48]


SEARCH_DEADLINE_SECONDS = 7.5
SEARCH_DEEP_DEADLINE_SECONDS = 22.0


def query_order(queries, retry_round, *, skip_queries=(), prefer_aliases=False):
    """Keep the canonical title. Give each alternate term a turn before early stop."""
    skipped = set(skip_queries or ())
    queries = [query for query in queries if query not in skipped]
    if prefer_aliases and len(queries) > 1:
        # Alias names, original title and subtitle variants have already been
        # arranged by query_variants. Keep the primary query at the head.
        queries = queries[:1] + queries[1:]
    if len(queries) <= 2 or not retry_round:
        return queries
    index = 1 + retry_round % (len(queries) - 1)
    return queries[:1] + queries[index:] + queries[1:index]


def search_report(title, *, aliases=(), season=0, episode=0, use_cache=True, category=None,
                  deadline_seconds=None, retry_round=0, deep=False,
                  skip_queries=(), prefer_aliases=False):
    from quark_vod.engine.search.panshare_matrix import PanshareMatrix, merge_items, source_snapshot, _start_task
    from quark_vod.engine.quality.quality import quality_hint
    if type(deep) is not bool:
        raise ValueError("deep must be a boolean")
    budget = (SEARCH_DEEP_DEADLINE_SECONDS if deep else SEARCH_DEADLINE_SECONDS) if deadline_seconds is None else deadline_seconds
    if (isinstance(budget, bool) or not isinstance(budget, (int, float))
            or not math.isfinite(budget) or not .05 <= budget <= SEARCH_DEEP_DEADLINE_SECONDS):
        raise ValueError("search deadline must be between 0.05 and 22 seconds")
    started = time.monotonic()
    deadline = started + budget
    snapshot, configuration_error = source_snapshot()
    node_ids = {node.id for node in snapshot.enabled_nodes
                if not category or not node.categories or category in node.categories}
    prefer_aliases = bool(prefer_aliases or deep)
    queries = query_order(
        query_variants(title, aliases, season, prefer_aliases=prefer_aliases), retry_round,
        skip_queries=skip_queries, prefer_aliases=prefer_aliases,
    )
    reports, executed, query_reports = [], [], []
    early_stopped = False
    deadline_exhausted = False

    def sufficient(items, *, require_diversity=True):
        matches, matching_sources, matched_4k = 0, set(), False
        for row in items:
            matching_names = set()
            for name in row.get('names', [row['name']]):
                if time.monotonic() >= deadline:
                    return False
                result = SearchResult('panshare', row['source'], name, '', '', [],
                                      share_url=row['share_url'])
                if score_search_result(result, title, season=season, episode=episode, aliases=aliases) >= 85:
                    matching_names.add(name)
                    matched_4k |= quality_hint(name)['level'] == '4k'
            if not matching_names:
                continue
            matches += 1
            # Deduplication keeps title-to-node evidence. A matching title
            # from one node cannot credit another node's unrelated title or
            # borrow its 4K label merely because they share the same URL.
            evidence = row.get('source_names', {})
            matching_sources.update(source for source, names in evidence.items()
                                    if source in node_ids and matching_names.intersection(names))
            diverse = (not require_diversity or len(node_ids) < 2 or
                       len(matching_sources) >= 2)
            if diverse and matches >= 5 and matched_4k:
                return time.monotonic() < deadline
        return False

    def record(query, report, status="completed"):
        # Copy cached reports: adding the query must not mutate shared cache data.
        reports.append({**report, "nodes": [{**node, "query": query} for node in report["nodes"]]})
        query_reports.append({"query": query, "status": status,
                              "partial": bool(report["partial"])})

    def failure(query, reason):
        record(query, {"items": [], "nodes": [
            {"node": node.id, "provider": node.provider, "errors": 1, "partial": True,
             "pages": 0, "details": 0, "candidates": 0, "truncated": True,
             "error_type": reason, "result_state": "unavailable",
             "seconds": round(time.monotonic()-started, 3)}
            for node in snapshot.enabled_nodes
            if not category or not node.categories or category in node.categories],
            "partial": True, "cached": False}, reason)

    def run(query, stage_budget):
        # The absolute deadline also includes waiting for matrix search slots.
        return PanshareMatrix.search_report(query, use_cache=use_cache, snapshot=snapshot,
            configuration_error=configuration_error, category=category,
            deadline_seconds=stage_budget, deadline_at=deadline-.01, stop_when=sufficient,
                reuse_partial_cache=budget <= SEARCH_DEADLINE_SECONDS)

    # All stages share one round budget; aliases never obtain a fresh round.
    for stage, stage_queries in enumerate((queries[:2], queries[2:])):
        queue = iter(stage_queries)
        pending = {}
        exhausted = False
        while not exhausted or pending:
            while not exhausted and len(pending) < 2 and time.monotonic() < deadline-.05:
                query = next(queue, None)
                if query is None:
                    exhausted = True
                    break
                stage_cap = min(6.5, budget) if stage == 0 else 7.0
                stage_budget = min(stage_cap, max(.001, deadline-time.monotonic()))
                future = _start_task(run, query, stage_budget)
                if future is None:
                    failure(query, "SearchCapacity")
                else:
                    executed.append(query)
                    pending[future] = query
            if not pending:
                if time.monotonic() >= deadline-.05:
                    deadline_exhausted = True
                    break
                continue
            done, _ = wait(pending, timeout=max(0, deadline-time.monotonic()),
                           return_when=FIRST_COMPLETED)
            for future in done:
                query = pending.pop(future)
                record(query, future.result())
            items = merge_items([row for report in reports for row in report["items"]])
            completed_nodes = {node['node'] for report in reports for node in report['nodes']
                               if not node.get('skipped')}
            hit_deadline = any(node.get('error_type') in ('SearchDeadline', 'ProviderTimeout')
                               for report in reports for node in report['nodes'])
            if (not hit_deadline and time.monotonic() < deadline and
                    sufficient(items, require_diversity=bool(pending) or bool(node_ids - completed_nodes)) and
                    time.monotonic() < deadline):
                early_stopped = True
                for future, query in pending.items():
                    future.cancel()
                    query_reports.append({"query": query, "status": "early_stopped", "partial": False})
                pending.clear()
                break
            if time.monotonic() >= deadline:
                deadline_exhausted = True
                for future, query in pending.items():
                    future.cancel()
                    failure(query, "SearchDeadline")
                pending.clear()
                break
        if early_stopped or deadline_exhausted:
            break
    unexecuted = [query for query in queries if query not in executed]
    # A matrix may finish just before the outer wait with its own deadline report.
    deadline_exhausted = deadline_exhausted or any(
        node.get("error_type") in ("SearchDeadline", "ProviderTimeout")
        for report in reports for node in report["nodes"])
    if unexecuted and not early_stopped and time.monotonic() >= deadline:
        deadline_exhausted = True
    if deadline_exhausted:
        recorded = {row["query"] for row in query_reports}
        for query in unexecuted:
            if query not in recorded:
                failure(query, "SearchDeadline")
    items = merge_items([row for report in reports for row in report["items"]])
    from quark_vod.infrastructure.drives.catalogue import parse_share
    results = [SearchResult(engine="panshare", source=row["source"], name=row["name"], year="", poster="", episodes=[],
               share_url=row["share_url"], pan_type=parse_share(row["share_url"]).drive_id, names=row["names"], sources=row["sources"]) for row in items]
    return {"results": results, "queries": executed, "planned_queries": queries,
            "unexecuted_queries": unexecuted, "query_reports": query_reports,
            "incomplete_queries": [row["query"] for row in query_reports if row["partial"]],
            "deadline_exhausted": deadline_exhausted, "budget_seconds": float(budget),
            "nodes": [node for report in reports for node in report["nodes"]],
            "degraded_nodes": sorted({node for report in reports for node in report.get("degraded_nodes", [])}),
            "early_stopped": early_stopped, "seconds": round(time.monotonic()-started, 3),
            "partial": deadline_exhausted or any(report["partial"] for report in reports) or not bool(snapshot.enabled_nodes),
            "cached": bool(reports) and all(report["cached"] for report in reports),
            "deep_triggered": bool(deep),
            "configured": bool(snapshot.enabled_nodes), "configuration_error": configuration_error,
            "config_fingerprint": snapshot.fingerprint}


def search(keyword, prefer_panshare=False, season=0, episode=0, *, aliases=()):
    # Public share searches don't require a drive cookie; saving does.
    if not prefer_panshare:
        return []
    return search_report(keyword, aliases=aliases, season=season, episode=episode)['results']


def report_has_high_score(report, title, *, aliases=(), season=0, episode=0, threshold=85):
    return any(
        score_search_result(row, title, season=season, episode=episode, aliases=aliases) >= threshold
        for row in report.get("results", ())
    )


def deep_search_allowed(report):
    if (report.get("configuration_error") or not report.get("configured")
            or "queries" not in report or "query_reports" not in report):
        return False
    nodes = [row for row in report.get("nodes", ()) if not row.get("skipped")]
    fatal = {"rate_limited", "challenge", "http_5xx", "timeout", "dns_error",
             "connect_error", "tls_error"}
    if nodes and all(row.get("error_class") in fatal for row in nodes):
        return False
    return True


def search_report_with_deep(title, *, aliases=(), season=0, episode=0, category=None,
                            use_cache=False, retry_round=0, first_report=None,
                            force=False, deadline_seconds=SEARCH_DEEP_DEADLINE_SECONDS):
    """Run the fast pass, then search only uncompleted terms within a fresh 22s budget."""
    first = first_report or search_report(
        title, aliases=aliases, season=season, episode=episode, category=category,
        use_cache=use_cache, retry_round=retry_round,
    )
    if not force and report_has_high_score(
        first, title, aliases=aliases, season=season, episode=episode
    ):
        return first
    if not deep_search_allowed(first):
        return first
    completed = {
        row["query"] for row in first.get("query_reports", ())
        if row.get("status") == "completed" and not row.get("partial")
    }
    if not completed and not first.get("query_reports"):
        completed = set(first.get("queries", ()))
    second = search_report(
        title, aliases=aliases, season=season, episode=episode, category=category,
        use_cache=use_cache, deadline_seconds=min(SEARCH_DEEP_DEADLINE_SECONDS, max(0, deadline_seconds)),
        retry_round=retry_round, skip_queries=completed, prefer_aliases=True,
    )
    from quark_vod.engine.search.panshare_matrix import merge_items
    from quark_vod.infrastructure.drives.catalogue import parse_share

    rows = merge_items([
        *[{
            "source": result.source, "name": result.name, "names": result.names,
            "sources": result.sources, "share_url": result.share_url,
        } for result in first.get("results", ())],
        *[{
            "source": result.source, "name": result.name, "names": result.names,
            "sources": result.sources, "share_url": result.share_url,
        } for result in second.get("results", ())],
    ])
    combined_results = [SearchResult(
        engine="panshare", source=row["source"], name=row["name"], year="", poster="", episodes=[],
        share_url=row["share_url"], pan_type=parse_share(row["share_url"]).drive_id,
        names=row["names"], sources=row["sources"],
    ) for row in rows]
    all_query_reports = [*first.get("query_reports", ()), *second.get("query_reports", ())]
    latest_status = {}
    for row in all_query_reports:
        latest_status[row["query"]] = row.get("status")
    planned = list(dict.fromkeys([
        *first.get("planned_queries", ()), *second.get("planned_queries", ())
    ]))
    unresolved = [query for query in planned if latest_status.get(query) != "completed"]
    return {
        **second,
        "results": combined_results,
        "queries": list(dict.fromkeys([*first.get("queries", ()), *second.get("queries", ())])),
        "planned_queries": list(dict.fromkeys([
            *first.get("planned_queries", ()), *second.get("planned_queries", ())
        ])),
        "unexecuted_queries": unresolved,
        "query_reports": all_query_reports,
        "incomplete_queries": list(dict.fromkeys([
            *first.get("incomplete_queries", ()), *second.get("incomplete_queries", ())
        ])),
        "nodes": [*first.get("nodes", ()), *second.get("nodes", ())],
        "degraded_nodes": sorted(set(first.get("degraded_nodes", ())) |
                                  set(second.get("degraded_nodes", ()))),
        "partial": bool(first.get("partial") or second.get("partial")),
        "deadline_exhausted": bool(first.get("deadline_exhausted") or
                                    second.get("deadline_exhausted")),
        "early_stopped": bool(second.get("early_stopped") or (first.get("early_stopped") and bool(unresolved))),
        "configuration_error": first.get("configuration_error") or second.get("configuration_error"),
        "deep_triggered": True,
        "deep_report": second,
        "fast_report": first,
        "seconds": round(float(first.get("seconds") or 0) +
                          float(second.get("seconds") or 0), 3),
        "cached": bool(first.get("cached") and second.get("cached")),
    }
