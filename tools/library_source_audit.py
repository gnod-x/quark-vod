#!/usr/bin/env python3
"""Read-only per-work source audit and paired comparison.

The state database is always opened with SQLite mode=ro. Share inspection is
limited to read APIs, while the separate share cache stores sanitized file
metadata and search labels without credentials or file tokens.
"""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from urllib.parse import urlsplit, urlunsplit

MAX_WORKERS = 2
MAX_VIABLE_TOTAL = 6
MAX_RAW_TOTAL = 18
MAX_CANDIDATES_TOTAL = 18
VIDEO_EXTS = frozenset({
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts", ".rmvb", ".webm", ".m4v", ".iso",
})
FILE_FIELDS = (
    "fid", "parent_fid", "file_name", "relative_path", "size", "duration",
    "video_duration", "video_width", "video_height", "video_max_resolution",
    "dir", "ban", "bad_content", "season_structure",
)
INVALID_AUDIT_STATUS = frozenset({"missing", "dead", "invalid", "unconfirmed", "error"})


def _database_uri(path):
    return Path(path).expanduser().absolute().as_uri() + "?mode=ro"


def _identity_hash(search_title, aliases):
    payload = json.dumps(
        {"title": str(search_title or ""), "aliases": [str(a) for a in (aliases or ())]},
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _has_video_files(files):
    for item in files or ():
        if item.get("dir"):
            continue
        name = str(item.get("file_name") or "").lower()
        if any(name.endswith(ext) for ext in VIDEO_EXTS):
            return True
    return False


def enumerate_units(db_path, cinema2_dir):
    """Read and aggregate the complete strm_map population without migrations."""
    database = Path(db_path).expanduser().absolute()
    if database.is_symlink() or not database.is_file():
        raise ValueError("database must be an existing regular file")
    root = Path(cinema2_dir).expanduser().absolute()
    if root.is_symlink() or not root.is_dir() or root.resolve(strict=True) != root:
        raise ValueError("cinema2 directory must be a real directory")
    with closing(sqlite3.connect(_database_uri(db_path), uri=True, timeout=2)) as connection:
        connection.row_factory = sqlite3.Row
        columns = {row[1] for row in connection.execute("PRAGMA table_info(strm_map)")}
        required = {"cat", "title", "season", "episode", "strm_path"}
        if not required.issubset(columns):
            raise ValueError("strm_map is missing required columns")
        rows = connection.execute(
            "SELECT cat,title,season,episode,strm_path FROM strm_map "
            "ORDER BY cat,title,season,episode,strm_path"
        ).fetchall()
    grouped = {}
    for row in rows:
        key = (str(row["cat"]), str(row["title"]), int(row["season"] or 0))
        unit = grouped.setdefault(key, {"episodes": set(), "paths": defaultdict(list)})
        episode = int(row["episode"] or 0)
        unit["episodes"].add(episode)
        unit["paths"][episode].append(str(row["strm_path"]))
    units = []
    for (cat, title, season), value in sorted(grouped.items()):
        episodes = sorted(value["episodes"])
        unit_id = f"{cat}/{title}/{season:02d}"
        unit_paths = sorted(path for values in value["paths"].values() for path in values)
        units.append({"unit_id": unit_id, "cat": cat, "title": title, "season": season,
                      "episodes": episodes, "total_episodes": len(episodes),
                      "strm_paths": unit_paths})
    return units


def _selected_units(units, *, limit=None, only_units_file=None):
    if only_units_file:
        payload = json.loads(Path(only_units_file).read_text(encoding="utf-8"))
        rows = payload.get("units", payload) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ValueError("only-units file must contain a list")
        wanted = set()
        for row in rows:
            if isinstance(row, str):
                wanted.add(row)
            elif isinstance(row, dict):
                wanted.add(row.get("unit_id") or f"{row.get('cat','')}/{row.get('title','')}/{int(row.get('season', 0)):02d}")
            else:
                raise ValueError("only-units file contains an invalid row")
        units = [row for row in units if row["unit_id"] in wanted]
    if limit is not None:
        units = units[:limit]
    return units


def _share_key(url, canonical_share):
    canonical = canonical_share(url)
    parsed = urlsplit(canonical)
    safe = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return hashlib.sha256(safe.encode("utf-8")).hexdigest()


def _safe_share_url(url, canonical_share):
    parsed = urlsplit(canonical_share(url))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _share_code(url, parse_share):
    try:
        return str(parse_share(url).share_id)
    except Exception:
        return ""


class AuditCache:
    """Persistent tool-owned cache with credential-free serialized values."""

    def __init__(self, path):
        self.path = Path(path).expanduser().absolute()
        if self.path.is_symlink():
            raise ValueError("share-cache cannot be a symlink")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS inventories_v2 (
                share_hash TEXT NOT NULL,
                season INTEGER NOT NULL,
                files_json TEXT NOT NULL,
                complete INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'ok',
                saved_at INTEGER NOT NULL,
                PRIMARY KEY(share_hash, season)
            );
            CREATE TABLE IF NOT EXISTS reports_v2 (
                unit_id TEXT NOT NULL,
                config_fingerprint TEXT NOT NULL,
                identity_hash TEXT NOT NULL,
                deep INTEGER NOT NULL,
                report_json TEXT NOT NULL,
                saved_at INTEGER NOT NULL,
                PRIMARY KEY(unit_id, config_fingerprint, identity_hash, deep)
            );
        """)
        self.connection.commit()
        self.lock = threading.RLock()

    def get_inventory(self, share_hash, season=0):
        with self.lock:
            row = self.connection.execute(
                "SELECT files_json,complete,status FROM inventories_v2 WHERE share_hash=? AND season=?",
                (share_hash, int(season or 0)),
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0]), bool(row[1]), str(row[2] or "ok")

    def put_inventory(self, share_hash, files, complete=True, *, season=0, status="ok"):
        sanitized = []
        for item in files or ():
            row = {key: item.get(key) for key in FILE_FIELDS if key in item}
            if isinstance(row.get("season_structure"), (set, tuple)):
                row["season_structure"] = sorted(row["season_structure"])
            sanitized.append(row)
        raw = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            self.connection.execute(
                "INSERT OR REPLACE INTO inventories_v2 VALUES(?,?,?,?,?,?)",
                (share_hash, int(season or 0), raw, int(bool(complete)), str(status or "ok"), int(time.time())),
            )
            self.connection.commit()

    def get_report(self, unit_id, fingerprint, deep, *, identity_hash=""):
        with self.lock:
            row = self.connection.execute(
                "SELECT report_json FROM reports_v2 WHERE unit_id=? AND config_fingerprint=? AND identity_hash=? AND deep=?",
                (unit_id, fingerprint, identity_hash, int(bool(deep))),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def put_report(self, unit_id, fingerprint, deep, report, canonical_share, *, identity_hash=""):
        results = []
        for item in report.get("results", ()):
            results.append({
                "source": item.source,
                "name": str(item.name or "")[:1000],
                "names": [str(name)[:1000] for name in getattr(item, "names", ())[:80]],
                "sources": [str(source)[:80] for source in getattr(item, "sources", ())[:32]],
                "share_url": _safe_share_url(item.share_url, canonical_share),
            })
        stored = {key: report.get(key) for key in (
            "queries", "planned_queries", "unexecuted_queries", "query_reports",
            "incomplete_queries", "deadline_exhausted", "partial", "configured",
            "configuration_error", "config_fingerprint", "degraded_nodes",
            "early_stopped", "deep_triggered",
        )}
        stored["results"] = results
        with self.lock:
            self.connection.execute(
                "INSERT OR REPLACE INTO reports_v2 VALUES(?,?,?,?,?,?)",
                (unit_id, fingerprint, identity_hash, int(bool(deep)),
                 json.dumps(stored, ensure_ascii=False, separators=(",", ":")), int(time.time())),
            )
            self.connection.commit()

    def close(self):
        with self.lock:
            self.connection.close()


def _summary_nodes(nodes):
    return [{key: node.get(key) for key in (
        "node", "provider", "partial", "skipped", "error_type", "error_class",
        "http_status", "result_state", "pages", "details", "candidates",
    ) if key in node} for node in nodes]


def _report_from_cache(stored, search_module, parse_share):
    results = []
    for item in stored.get("results", ()):
        try:
            ref = parse_share(item["share_url"])
        except Exception:
            continue
        results.append(search_module.SearchResult(
            engine="panshare", source=item.get("source", ""), name=item.get("name", ""),
            year="", poster="", episodes=[], share_url=item["share_url"],
            pan_type=ref.drive_id, names=item.get("names") or [item.get("name", "")],
            sources=item.get("sources") or [item.get("source", "")],
        ))
    return {**stored, "results": results, "nodes": [], "cached": True}


def _locked_shares(connection, unit):
    """Read up to two existing locked shares from read-only state tables."""
    locked = {}
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    dead_urls = set()
    now_ts = int(time.time())
    if "dead_sources" in tables:
        try:
            dead_urls = {
                str(r[0]) for r in connection.execute(
                    "SELECT source_url FROM dead_sources WHERE expires_at > ?", (now_ts,)
                )
            }
        except sqlite3.Error as exc:
            raise RuntimeError("state DB dead_sources schema is unsupported") from exc
    if "source_audits" in tables:
        try:
            audit_cols = {row[1] for row in connection.execute("PRAGMA table_info(source_audits)")}
            variant_clause = " AND (variant='' OR variant IS NULL)" if "variant" in audit_cols else ""
            rows = connection.execute(
                "SELECT best_share_url, best_share_title, check_status, has_quark_source "
                f"FROM source_audits WHERE cat=? AND title=? AND season=?{variant_clause} "
                "ORDER BY checked_at DESC",
                (unit["cat"], unit["title"], unit["season"]),
            ).fetchall()
            for row in rows:
                url = str(row["best_share_url"] or "").strip()
                status = str(row["check_status"] or "").lower()
                if row["has_quark_source"] and url and url not in dead_urls and status not in INVALID_AUDIT_STATUS:
                    locked.setdefault(url, str(row["best_share_title"] or unit["title"]))
        except sqlite3.Error as exc:
            raise RuntimeError("state DB source_audits schema is unsupported") from exc
    if "transfers" in tables and len(locked) < 2:
        try:
            rows = connection.execute(
                "SELECT share_url, title FROM transfers "
                "WHERE cat=? AND title=? AND season=? AND share_url IS NOT NULL AND share_url != '' "
                "ORDER BY id DESC LIMIT 4",
                (unit["cat"], unit["title"], unit["season"]),
            ).fetchall()
            for row in rows:
                url = str(row["share_url"] or "").strip()
                if url and url not in dead_urls:
                    locked.setdefault(url, str(row["title"] or unit["title"]))
        except sqlite3.Error as exc:
            raise RuntimeError("state DB transfers schema is unsupported") from exc
    return list(locked.items())[:2]


class _ReadOnlyOpenListGuard:
    """Block any accidental OpenList login or cloud write during read-only audits."""

    def __getattr__(self, name):
        raise RuntimeError(f"OpenList access ({name}) is forbidden in read-only audit")


class CandidateBudget:
    """One shared fast/deep candidate budget, matching the production auditor."""

    def __init__(self):
        self.matched = 0
        self.raw = 0
        self.total = 0

    def can_check(self):
        return (self.matched < MAX_VIABLE_TOTAL and self.raw < MAX_RAW_TOTAL
                and self.total < MAX_CANDIDATES_TOTAL)

    def record(self, status):
        if status != "skipped":
            self.raw += 1
            self.total += 1
        if status == "matched":
            self.matched += 1


def _audit_one(unit, *, root, cache, offline_only, deep_search, config_fingerprint,
               modules, state_db_uri):
    search, strm_manager, source_selection, parse_share, canonical_share, driver_for_share, operation = modules
    from quark_vod.infrastructure.database import db
    from quark_vod.workers.maintenance.auditor import _confirmed_dead
    from quark_vod.engine.transfer import library_context
    from quark_vod.domain.identity import split_title
    from quark_vod.engine.matching.source_identity import MatchDecision, resolve_inventory
    from quark_vod.engine.transfer.share_inspection import ShareInspection
    from quark_vod.infrastructure.http.request_context import request_context as _request_context

    class Selector:
        extract_episode_num = staticmethod(ShareInspection.extract_episode_num)
        match_episode_videos = staticmethod(ShareInspection.match_episode_videos)

    read_connection = sqlite3.connect(state_db_uri, uri=True, timeout=2)
    read_connection.row_factory = sqlite3.Row
    previous_connection = getattr(db._local, "conn", None)
    if previous_connection is not None:
        try:
            previous_connection.close()
        except Exception:
            pass
    db._local.conn = read_connection
    db._local.initialized = True
    _request_context.profile_read_only = True
    try:
        season = unit["season"]
        search_title, aliases = strm_manager.library_search_identity(unit["cat"], unit["title"], season)
        id_hash = _identity_hash(search_title, aliases)
        unit_year = split_title(unit["title"])[1]
        total = unit["total_episodes"]
        selected = {}
        selected_sources = set()
        attempted = set()
        reject_reasons = Counter()
        inspection_errors = []
        inspected = 0
        dead_count = 0
        empty_video_count = 0
        viable_with_videos = 0
        candidate_budget = CandidateBudget()

        def inspect_one(share_url, share_title, *, origin):
            nonlocal inspected, dead_count, empty_video_count, viable_with_videos
            try:
                safe_url = canonical_share(share_url)
            except Exception:
                return "skipped"
            if safe_url in attempted:
                return "skipped"
            attempted.add(safe_url)
            inspected += 1
            share_hash = _share_key(safe_url, canonical_share)
            cached_inventory = cache.get_inventory(share_hash, season=season)
            complete_inventory = True
            try:
                if cached_inventory is not None:
                    files, complete_inventory, inv_status = cached_inventory
                    if inv_status == "dead":
                        dead_count += 1
                        return "dead"
                    if offline_only and not complete_inventory:
                        inspection_errors.append("inventory_incomplete")
                        return "error"
                elif offline_only:
                    inspection_errors.append("inventory_cache_missing")
                    return "error"
                else:
                    driver = driver_for_share(safe_url, _ReadOnlyOpenListGuard(), capability="inspect")
                    with operation(driver):
                        token, password, roots = driver.resolve_share(safe_url)
                        files = driver.share_files(token, password, roots, season=season if season else None)
                    cache.put_inventory(share_hash, files, complete=True, season=season, status="ok")
                has_videos = _has_video_files(files)
                if not files or not has_videos:
                    empty_video_count += 1
                    return "unmatched" if any(not item.get("dir") for item in files) else "empty"
                viable_with_videos += 1
                matched_here = False
                for episode in unit["episodes"]:
                    context = library_context.library_work_context(
                        unit["cat"], unit["title"], season, episode, variant="")
                    from quark_vod.engine.matching.source_bindings import get_bindings
                    bindings = get_bindings(safe_url, context, files)
                    resolution = resolve_inventory(
                        Selector(), files, context, share_title=share_title,
                        complete=complete_inventory, bindings=bindings,
                    )
                    video = resolution.matches[0] if resolution.matches else None
                    if resolution:
                        reject_reasons.update(
                            decision.code for decision in resolution.decisions.values()
                            if isinstance(decision, MatchDecision) and decision.code != "matched"
                        )
                    if video:
                        matched_here = True
                        if episode in selected:
                            continue
                        file_row = video.get("share") or {}
                        selected[episode] = {
                            "episode": episode,
                            "file_name": str(file_row.get("file_name") or video.get("name") or "")[:1000],
                            "relative_path": str(video.get("path") or file_row.get("relative_path") or "")[:2000],
                            "share_code": _share_code(safe_url, parse_share),
                            "work_title": unit["title"],
                            "year": unit_year,
                            "season": season,
                            "origin": origin,
                        }
                        selected_sources.add(origin)
                has_files = any(not item.get("dir") for item in files)
                return "matched" if matched_here else ("unmatched" if has_files else "empty")
            except Exception as exc:
                if _confirmed_dead(exc):
                    dead_count += 1
                    if not offline_only:
                        cache.put_inventory(share_hash, [], complete=True, season=season, status="dead")
                    return "dead"
                inspection_errors.append("inventory_" + type(exc).__name__)
                return "error"

        # 1) Existing locked shares first (matches auditor.py semantics).
        for locked_url, locked_title in _locked_shares(read_connection, unit):
            if len(selected) == total:
                break
            inspect_one(locked_url, locked_title, origin="locked")

        report = {"results": [], "queries": [], "nodes": [], "partial": False, "deep_triggered": False}
        raw_result_count = 0
        ranked_candidate_count = 0
        search_complete = True
        cap_hit = False

        # 2) Search only if locked shares did not fully cover all target episodes.
        if len(selected) < total:
            stored_first = cache.get_report(unit["unit_id"], config_fingerprint, False, identity_hash=id_hash)
            if offline_only:
                if stored_first is None:
                    if not selected:
                        return _empty_unit(unit, search_title, aliases, "search_cache_missing", partial=True)
                    search_complete = False
                    first = None
                else:
                    first = _report_from_cache(stored_first, search, parse_share)
            else:
                if stored_first is not None:
                    first = _report_from_cache(stored_first, search, parse_share)
                else:
                    first = search.search_report(
                        search_title, aliases=aliases, season=season,
                        episode=unit["episodes"][0] if season and unit["episodes"] else 0,
                        use_cache=True,
                    )
                    effective_fp = str(first.get("config_fingerprint") or config_fingerprint)
                    cache.put_report(unit["unit_id"], effective_fp, False, first, canonical_share, identity_hash=id_hash)

            def run_round(current_report, *, batch_limit=18, previous_urls=()):
                nonlocal raw_result_count, ranked_candidate_count, cap_hit
                raw_result_count = max(raw_result_count, len(current_report.get("results", ())))
                candidates = source_selection.ranked(
                    current_report, search_title, season,
                    unit["episodes"][0] if season and unit["episodes"] else 0,
                    unit["cat"], aliases,
                )
                ranked_candidate_count = max(ranked_candidate_count, len(candidates))
                unattempted = [c for c in candidates if canonical_share(c.share_url) not in attempted]
                unattempted.sort(key=lambda c: canonical_share(c.share_url) in previous_urls)
                checked = 0
                batch_checked = 0
                for idx, candidate in enumerate(unattempted):
                    if (len(selected) == total or not candidate_budget.can_check()
                            or batch_checked >= batch_limit):
                        break
                    st = inspect_one(candidate.share_url, candidate.name, origin="searched")
                    checked = idx + 1
                    candidate_budget.record(st)
                    if st != 'skipped':
                        batch_checked += 1
                if checked < len(unattempted) and len(selected) < total:
                    cap_hit = True
                return {canonical_share(candidate.share_url) for candidate in candidates}

            if first is not None:
                report = first
                search_complete = source_selection.complete_search(first)
                deep_allowed = bool(
                    deep_search and search.deep_search_allowed(first)
                )
                fast_urls = run_round(first, batch_limit=12 if deep_allowed else 18)

            # 3) Escalate to deep search ONLY when enabled, uncovered, and budget remains.
            if len(selected) < total and deep_search and first is not None and candidate_budget.can_check():
                stored_deep = cache.get_report(unit["unit_id"], config_fingerprint, True, identity_hash=id_hash)
                deep_report = None
                if stored_deep is not None:
                    deep_report = _report_from_cache(stored_deep, search, parse_share)
                elif not offline_only and search.deep_search_allowed(first):
                    deep_report = search.search_report_with_deep(
                        search_title, aliases=aliases, season=season,
                        episode=unit["episodes"][0] if season and unit["episodes"] else 0,
                        use_cache=True, first_report=first, force=True,
                    )
                    effective_fp = str(deep_report.get("config_fingerprint") or config_fingerprint)
                    cache.put_report(unit["unit_id"], effective_fp, True, deep_report, canonical_share, identity_hash=id_hash)
                if deep_report is not None:
                    report = deep_report
                    search_complete = source_selection.complete_search(deep_report)
                    run_round(deep_report, batch_limit=18, previous_urls=fast_urls)

        matched = sorted(selected)
        if len(matched) == total:
            status = "complete"
            failure = ""
            if selected_sources == {"locked"}:
                coverage_source = "locked"
            elif selected_sources == {"searched"}:
                coverage_source = "searched"
            else:
                coverage_source = "mixed"
        elif matched:
            status = "partial"
            coverage_source = "partial"
            failure = "A2_partial_episodes_in_share" if viable_with_videos > 0 else "incomplete_search_or_error"
        else:
            coverage_source = "none"
            if viable_with_videos > 0:
                status, failure = "untransferable", "A2_rule_rejected_with_video_files"
            elif inspected > 0 and (dead_count > 0 or empty_video_count > 0) and not inspection_errors:
                status, failure = "untransferable", "C_all_cands_dead_or_nonvideo"
            elif raw_result_count > 0 and ranked_candidate_count == 0 and not inspection_errors:
                status, failure = "untransferable", "A1_search_all_filtered"
            elif raw_result_count == 0 and search_complete and not inspection_errors:
                status, failure = "untransferable", "B_search_zero_raw_results"
            else:
                status, failure = "incomplete", "incomplete_search_or_error"

        return {
            **{key: unit[key] for key in ("unit_id", "cat", "title", "season", "episodes", "total_episodes")},
            "search_title": search_title,
            "aliases": list(aliases),
            "status": status,
            "coverage_source": coverage_source,
            "failure_category": failure,
            "matched_episodes": matched,
            "matched_episode_count": len(matched),
            "selected_files": [selected[number] for number in sorted(selected)],
            "queries_executed": list(report.get("queries", ())),
            "deep_triggered": bool(report.get("deep_triggered", False)),
            "raw_result_count": raw_result_count,
            "ranked_candidate_count": ranked_candidate_count,
            "inspected_shares": inspected,
            "dead_shares": dead_count,
            "empty_video_shares": empty_video_count,
            "viable_video_shares": viable_with_videos,
            "candidate_budget": {
                "matched": candidate_budget.matched,
                "raw": candidate_budget.raw,
                "total": candidate_budget.total,
                "max_matched": MAX_VIABLE_TOTAL,
                "max_raw": MAX_RAW_TOTAL,
                "max_total": MAX_CANDIDATES_TOTAL,
            },
            "nodes_summary": _summary_nodes(report.get("nodes", ())),
            "reject_reasons": dict(sorted(reject_reasons.items())),
            "inspection_errors": sorted(set(inspection_errors)),
            "partial": bool(report.get("partial") or inspection_errors or cap_hit),
        }
    finally:
        try:
            read_connection.close()
        except Exception:
            pass
        db._local.conn = None


def _empty_unit(unit, search_title, aliases, failure, *, partial):
    return {
        **{key: unit[key] for key in ("unit_id", "cat", "title", "season", "episodes", "total_episodes")},
        "search_title": search_title, "aliases": list(aliases), "status": "incomplete",
        "coverage_source": "none", "failure_category": failure,
        "matched_episodes": [], "matched_episode_count": 0, "selected_files": [],
        "queries_executed": [], "deep_triggered": False, "raw_result_count": 0,
        "ranked_candidate_count": 0, "inspected_shares": 0, "dead_shares": 0,
        "empty_video_shares": 0, "viable_video_shares": 0, "nodes_summary": [],
        "reject_reasons": {}, "inspection_errors": [], "partial": partial,
    }


def run_audit(args):
    if not 1 <= args.workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    if args.limit is not None and args.limit < 1:
        raise ValueError("limit must be positive")
    os.environ["AI_PARSE_ENABLED"] = "false"
    os.environ["VOD_CINEMA2_DIR"] = str(Path(args.cinema2_dir).expanduser().absolute())
    if args.search_config:
        os.environ["VOD_SEARCH_CONFIG"] = str(Path(args.search_config).expanduser().absolute())
    results = enumerate_units(args.db, args.cinema2_dir)
    selected_units = _selected_units(results, limit=args.limit, only_units_file=args.only_units_file)
    state_db_uri = _database_uri(args.db)
    cache = AuditCache(args.share_cache)
    try:
        with tempfile.TemporaryDirectory(prefix="qv-library-source-audit-") as runtime:
            os.environ["VOD_BASE_DIR"] = runtime
            os.environ["VOD_DATA_DIR"] = str(Path(runtime) / "data")
            os.environ["VOD_STARTUP_SCAN"] = "false"
            os.environ["VOD_STARTUP_WRITE_PROBE"] = "false"
            from quark_vod.engine.search import search
            from quark_vod.integrations.strm import strm_manager
            from quark_vod.engine.matching import source_selection
            from quark_vod.engine.transfer.share_inspection import ShareInspection
            from quark_vod.infrastructure.drives.catalogue import parse_share
            from quark_vod.infrastructure.drives.runtime import operation
            from quark_vod.infrastructure.drives.catalogue import canonical_share
            from quark_vod.engine.search.panshare_matrix import source_snapshot
            snapshot, config_error = source_snapshot()
            fingerprint = snapshot.fingerprint if not config_error else "unconfigured"
            modules = (search, strm_manager, source_selection, parse_share, canonical_share,
                       ShareInspection.for_share, operation)
            completed = []
            with ThreadPoolExecutor(max_workers=args.workers, thread_name_prefix="library-audit") as pool:
                futures = [pool.submit(
                    _audit_one, unit, root=Path(args.cinema2_dir), cache=cache,
                    offline_only=args.offline_only, deep_search=args.deep_search,
                    config_fingerprint=fingerprint, modules=modules, state_db_uri=state_db_uri,
                ) for unit in selected_units]
                for idx, future in enumerate(as_completed(futures), 1):
                    completed.append(future.result())
                    if idx % 100 == 0 or idx == len(selected_units):
                        done_complete = sum(1 for r in completed if r["status"] == "complete")
                        print(f"[audit-progress] {idx}/{len(selected_units)} complete={done_complete}",
                              file=__import__("sys").stderr, flush=True)
            order = {unit["unit_id"]: index for index, unit in enumerate(selected_units)}
            completed.sort(key=lambda row: order[row["unit_id"]])
            payload = {
                "schema": 2,
                "mode": "offline_only" if args.offline_only else "read_only_live_search",
                "search_config_fingerprint": fingerprint,
                "deep_search_requested": bool(args.deep_search),
                "ai_parse_enabled": False,
                "state_db_read_only": True,
                "cloud_writes": 0,
                "unit_count": len(completed),
                "episode_count": sum(row["total_episodes"] for row in completed),
                "matched_episode_count": sum(row["matched_episode_count"] for row in completed),
                "stats": dict(Counter(row["status"] for row in completed)),
                "coverage_sources": dict(Counter(row.get("coverage_source", "") for row in completed)),
                "failure_categories": dict(Counter(row.get("failure_category", "") for row in completed if row.get("failure_category"))),
                "units": completed,
            }
    finally:
        cache.close()
    destination = Path(args.out).expanduser().absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + f".tmp-{os.getpid()}")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, destination)
    print(json.dumps({"out": str(destination), "unit_count": payload["unit_count"],
                      "episode_count": payload["episode_count"],
                      "matched_episode_count": payload["matched_episode_count"],
                      "stats": payload["stats"],
                      "failure_categories": payload["failure_categories"],
                      "state_db_read_only": True, "ai_parse_enabled": False,
                      "cloud_writes": 0}, ensure_ascii=False))
    return payload


def _identity_signature(row):
    return (str(row.get("work_title", "")), str(row.get("year", "")),
            int(row.get("season", 0)), int(row.get("episode", -1)))


def _source_signature(row):
    return tuple(str(row.get(key, "") or "") for key in
                 ("file_name", "relative_path", "share_code", "origin"))


def compare_reports(baseline_path, candidate_path):
    baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
    candidate = json.loads(Path(candidate_path).read_text(encoding="utf-8"))
    before = {row["unit_id"]: row for row in baseline.get("units", ())}
    after = {row["unit_id"]: row for row in candidate.get("units", ())}
    ids = sorted(set(before) | set(after))
    migrations = defaultdict(Counter)
    regressions = []
    source_changes = []
    new_hits = []
    for ident in ids:
        old, new = before.get(ident), after.get(ident)
        old_failure = old.get("failure_category", "missing_baseline") if old else "missing_baseline"
        new_failure = new.get("failure_category", "missing_candidate") if new else "missing_candidate"
        migrations[old_failure][new_failure] += 1
        if old and not new:
            lost = sorted(int(row["episode"]) for row in old.get("selected_files", ()))
            regressions.append({
                "unit_id": ident,
                "baseline_full": old.get("status") == "complete",
                "candidate_full": False,
                "lost_episodes": lost,
                "identity_changes": [],
                "missing_candidate": True,
            })
            continue
        if not old or not new:
            continue
        old_full = old.get("status") == "complete"
        new_full = new.get("status") == "complete"
        old_files = {int(row["episode"]): row for row in old.get("selected_files", ())}
        new_files = {int(row["episode"]): row for row in new.get("selected_files", ())}
        lost_episodes = sorted(set(old_files) - set(new_files))
        incompatible = []
        changed_sources = []
        for episode in sorted(set(old_files) & set(new_files)):
            if _identity_signature(old_files[episode]) != _identity_signature(new_files[episode]):
                incompatible.append({"episode": episode, "baseline": old_files[episode],
                                     "candidate": new_files[episode]})
            elif _source_signature(old_files[episode]) != _source_signature(new_files[episode]):
                changed_sources.append({"episode": episode, "baseline": old_files[episode],
                                        "candidate": new_files[episode]})
        if changed_sources:
            source_changes.append({"unit_id": ident, "selected_file_changes": changed_sources})
        if (old_full and not new_full) or lost_episodes or incompatible:
            regressions.append({
                "unit_id": ident, "baseline_full": old_full, "candidate_full": new_full,
                "lost_episodes": lost_episodes, "identity_changes": incompatible,
            })
        if (new.get("matched_episode_count", 0) > old.get("matched_episode_count", 0)):
            new_hits.append({
                "unit_id": new.get("unit_id"),
                "title": new.get("title"),
                "season": new.get("season"),
                "baseline_matched": old.get("matched_episode_count", 0),
                "candidate_matched": new.get("matched_episode_count", 0),
                "total_episodes": new.get("total_episodes", 0),
                "deep_triggered": new.get("deep_triggered", False),
                "selected_files": new.get("selected_files", [])[:3],
            })
    total_units = len(ids)
    total_episodes = sum(int(row.get("total_episodes", 0)) for row in after.values())
    comparison_total_episodes = sum(
        int((after.get(ident) or before[ident]).get("total_episodes", 0)) for ident in ids
    )
    matched_episodes = sum(int(row.get("matched_episode_count", 0)) for row in after.values())
    base_matched_episodes = sum(int(row.get("matched_episode_count", 0)) for row in before.values())
    base_fully = sum(row.get("status") == "complete" for row in before.values())
    fully = sum(row.get("status") == "complete" for row in after.values())
    partly = sum(row.get("status") == "partial" and row.get("matched_episode_count", 0) > 0
                 for row in after.values())
    unavailable = sum(row.get("status") == "untransferable" for row in after.values())
    report = {
        "baseline": str(baseline_path), "candidate": str(candidate_path),
        "total_units": total_units, "candidate_units": len(after),
        "missing_candidate_units": len(set(before) - set(after)),
        "candidate_total_episodes": total_episodes,
        "comparison_total_episodes": comparison_total_episodes,
        "baseline_fully_transferable": base_fully,
        "baseline_matched_episodes": base_matched_episodes,
        "fully_transferable": fully, "partially_transferable": partly,
        "untransferable": unavailable,
        "incomplete": sum(row.get("status") == "incomplete" for row in after.values()),
        "fully_transferable_rate": fully / total_units if total_units else 0.0,
        "partially_transferable_rate": partly / total_units if total_units else 0.0,
        "untransferable_rate": unavailable / total_units if total_units else 0.0,
        "candidate_fully_transferable_rate": fully / len(after) if after else 0.0,
        "candidate_partially_transferable_rate": partly / len(after) if after else 0.0,
        "candidate_untransferable_rate": unavailable / len(after) if after else 0.0,
        "episode_coverage": matched_episodes / comparison_total_episodes if comparison_total_episodes else 0.0,
        "candidate_episode_coverage": matched_episodes / total_episodes if total_episodes else 0.0,
        "matched_episodes": matched_episodes,
        "delta_fully_transferable": fully - base_fully,
        "delta_matched_episodes": matched_episodes - base_matched_episodes,
        "failure_category_migrations": {old: dict(sorted(counts.items()))
                                        for old, counts in sorted(migrations.items())},
        "strict_regressions": regressions,
        "strict_regression_count": len(regressions),
        "selected_source_changes": source_changes,
        "selected_source_change_count": sum(len(row["selected_file_changes"]) for row in source_changes),
        "new_hit_count": len(new_hits),
        "new_hit_samples": new_hits[:100],
    }
    return report


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    audit = subparsers.add_parser("audit", allow_abbrev=False)
    audit.add_argument("--db", required=True)
    audit.add_argument("--cinema2-dir", required=True)
    audit.add_argument("--search-config")
    audit.add_argument("--share-cache", required=True)
    audit.add_argument("--deep-search", action="store_true")
    audit.add_argument("--workers", type=int, default=2)
    audit.add_argument("--limit", type=int)
    audit.add_argument("--only-units-file")
    audit.add_argument("--offline-only", action="store_true")
    audit.add_argument("--out", required=True)
    compare = subparsers.add_parser("compare", allow_abbrev=False)
    compare.add_argument("--baseline", required=True)
    compare.add_argument("--candidate", required=True)
    compare.add_argument("--out")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.command == "compare":
        report = compare_reports(args.baseline, args.candidate)
        rendered = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            path = Path(args.out).expanduser().absolute()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0
    run_audit(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
