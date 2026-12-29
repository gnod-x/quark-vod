"""Offline coverage for alias recall, NFO backfill and isolated library audits."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import nullcontext
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

ROOT = tempfile.TemporaryDirectory(prefix="qv-recall-phase1-tests-")
os.environ.update(
    VOD_BASE_DIR=ROOT.name,
    VOD_DATA_DIR=str(Path(ROOT.name) / "data"),
    VOD_STATE_DB=str(Path(ROOT.name) / "data" / "state.db"),
    VOD_CINEMA2_DIR=str(Path(ROOT.name) / "library"),
    VOD_ENV_FILE="",
    AI_PARSE_ENABLED="false",
    SELFHEAL_ENABLED="false",
)
if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/src"))

from quark_vod.engine.search import search
from quark_vod.engine.matching import source_identity
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.application.automation import vod_automation
from quark_vod.application.library.nfo_aliases import backfill_aliases
from quark_vod.engine.search.panshare_matrix import source_snapshot
from quark_vod.engine.matching.source_identity import WorkContext
from quark_vod.engine.matching.text_normalization import normalize_title_text
from quark_vod.engine.matching import source_selection
from quark_vod.engine.transfer import library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.workers.maintenance.auditor import VodAuditor

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import library_source_audit as audit_tool


def _node_report(*, partial=False, deadline=False, queries=None, results=None):
    return {
        "results": list(results or []),
        "queries": list(queries or ["Fixture"]),
        "planned_queries": list(queries or ["Fixture"]),
        "unexecuted_queries": [],
        "query_reports": [{"query": value, "status": "completed", "partial": partial}
                          for value in (queries or ["Fixture"])],
        "incomplete_queries": [],
        "configured": True,
        "configuration_error": None,
        "partial": partial,
        "deadline_exhausted": deadline,
        "degraded_nodes": [],
        "nodes": [],
        "cached": False,
        "config_fingerprint": "fixture-config",
    }


def _candidate(name, code):
    return search.SearchResult(
        "panshare", "fixture", name, "", "", [],
        share_url=f"https://pan.quark.cn/s/{code}",
    )


class NormalizationAndAliasSafetyTests(unittest.TestCase):
    def test_opencc_t2s_nfkc_zero_width_and_query_variants(self):
        from quark_vod.engine.matching.text_normalization import _converter
        _converter.cache_clear()
        self.assertEqual(normalize_title_text("臺灣Ａ​龜與龍"), "台湾A龟与龙")
        self.assertEqual(search.normalize_keyword("臺灣電影"), "台湾电影")
        variants = search.query_variants("臺灣電影 (2020)")
        self.assertEqual(variants[0], "台湾电影")
        self.assertIn("臺灣電影", variants)
        season_variants = search.query_variants("庆余年 (2024)", season=2)
        self.assertEqual(season_variants[0], "庆余年")
        self.assertEqual(season_variants[1], "庆余年 第二季")
        self.assertIn("慶餘年", season_variants[2:])
        info = _converter.cache_info()
        self.assertGreaterEqual(info.maxsize, 2)
        self.assertEqual(info.misses, 2)

    def test_low_information_alias_requires_exact_year_or_episode_evidence(self):
        self.assertFalse(search._matches_full_alias("Home 4K", "Home"))
        self.assertTrue(search._matches_full_alias("Home 2021 4K", "Home", year="2021"))
        self.assertFalse(search._matches_full_alias("Home 2020 4K", "Home", year="2021"))
        self.assertTrue(search._matches_full_alias(
            "Home S01E03 1080p", "Home", season=1, episode=3))
        self.assertFalse(search._matches_full_alias(
            "Home S01E02 1080p", "Home", season=1, episode=3))
        self.assertLess(source_selection.score_candidate(
            _candidate("Home 4K", "low-no-year"), "正式片名 (2021)", 0, 0,
            ("Home",), year="2021"), 30)
        self.assertGreaterEqual(source_selection.score_candidate(
            _candidate("Home 2021 4K", "low-with-year"), "正式片名 (2021)", 0, 0,
            ("Home",), year="2021"), 85)

        movie = WorkContext("正式片名 (2021)", aliases=("Home",), media_type="movie")
        self.assertFalse(source_identity.label_identity("Home", movie).matched)
        self.assertTrue(source_identity.label_identity("Home 2021", movie).matched)
        show = WorkContext("正式剧名 (2021)", 1, 3, aliases=("Home",), media_type="tv")
        self.assertFalse(source_identity.label_identity("Home S01E02", show).matched)
        self.assertTrue(source_identity.label_identity("Home S01E03", show).matched)
        exact = WorkContext("作品 (2021)", aliases=("A Different English Title",))
        self.assertTrue(source_identity.label_identity("A.Different.English.Title", exact).matched)
        mixed = WorkContext("作品 (2021)", aliases=("Home", "My Wonderful Home"), media_type="movie")
        self.assertTrue(source_identity.label_identity("Home - My Wonderful Home", mixed).matched)
        # TV show with low-information short alias must see S01E01 on full filename
        # even after _select_candidates strips S01E01/year from file_title.
        from quark_vod.engine.transfer.transfer import TransferService
        class Selector:
            extract_episode_num = staticmethod(TransferService.extract_episode_num)
            match_episode_videos = staticmethod(TransferService.match_episode_videos)
        lucky_ctx = WorkContext("幸运女神", 1, 1, aliases=("Lucky",), media_type="tv")
        files_ok = [{
            "fid": "f1", "parent_fid": "root",
            "file_name": "Lucky.2026.S01E01.2160p.ATVP.WEB-DL.H.265.mkv",
            "relative_path": "4K/Lucky.2026.S01E01.2160p.ATVP.WEB-DL.H.265.mkv",
            "size": 2 * 1024**3, "duration": 2400, "dir": False,
        }]
        res_ok = source_identity.resolve_inventory(Selector(), files_ok, lucky_ctx, share_title="幸运女神")
        self.assertEqual(len(res_ok.matches), 1)
        files_weak = [{
            "fid": "f2", "parent_fid": "root",
            "file_name": "Lucky.E01.1080p.mkv",
            "relative_path": "Lucky.E01.1080p.mkv",
            "size": 1 * 1024**3, "duration": 2400, "dir": False,
        }]
        res_weak = source_identity.resolve_inventory(Selector(), files_weak, lucky_ctx, share_title="Lucky")
        self.assertEqual(len(res_weak.matches), 0)

    def test_query_skip_and_deep_budget_are_explicit(self):
        snapshot, _ = source_snapshot()
        calls = []

        def immediate(function, *args):
            future = Future()
            try:
                future.set_result(function(*args))
            except Exception as exc:
                future.set_exception(exc)
            return future

        empty = {"items": [], "nodes": [], "partial": False, "cached": False}
        with patch("quark_vod.engine.search.panshare_matrix.source_snapshot", return_value=(snapshot, None)), \
                patch("quark_vod.engine.search.panshare_matrix._start_task", side_effect=immediate), \
                patch("quark_vod.engine.search.panshare_matrix.PanshareMatrix.search_report",
                      side_effect=lambda query, **kwargs: (calls.append((query, kwargs)) or empty)):
            report = search.search_report(
                "Fixture", aliases=("Original Name",), skip_queries=("Fixture",),
                prefer_aliases=True, deep=True, use_cache=False,
            )
        self.assertEqual([query for query, _ in calls], ["Original Name"])
        self.assertEqual(report["budget_seconds"], 22.0)
        self.assertEqual(report["planned_queries"], ["Original Name"])

    def test_deep_merge_skips_completed_query_and_retains_partial_state(self):
        first = _node_report(results=[_candidate("unrelated", "first")], queries=["Fixture"])
        second = _node_report(
            partial=True, deadline=True,
            results=[_candidate("Original Name S01E01 4K", "second")],
            queries=["Original Name"],
        )
        second["planned_queries"].append("Season subtitle")
        second["unexecuted_queries"] = ["Season subtitle"]
        with patch.object(search, "search_report", return_value=second) as followup:
            merged = search.search_report_with_deep(
                "Fixture", aliases=("Original Name",), season=1, episode=1,
                use_cache=False, first_report=first,
            )
        followup.assert_called_once()
        self.assertEqual(followup.call_args.kwargs["skip_queries"], {"Fixture"})
        self.assertTrue(followup.call_args.kwargs["prefer_aliases"])
        self.assertEqual(len(merged["results"]), 2)
        self.assertTrue(merged["partial"])
        self.assertTrue(merged["deadline_exhausted"])
        self.assertTrue(merged["unexecuted_queries"])
        self.assertTrue(merged["deep_triggered"])


class NfoBackfillTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(ROOT.name) / "nfo-fixtures" / "电影" / "样例 (2020)"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "movie.nfo"
        self.original = (
            "<?xml version='1.0' encoding='utf-8'?>\n"
            "<movie>\n"
            "  <title>样例 (2020)</title>\n"
            "  <originaltitle>Original Name</originaltitle>\n"
            "  <tmdbid>501</tmdbid>\n"
            "  <uniqueid type='tmdb'>501</uniqueid>\n"
            "  <aka>已有别名</aka>\n"
            "</movie>\n"
        ).encode()
        self.path.write_bytes(self.original)
        self.detail = {
            "id": 501,
            "original_title": "Original Name",
            "alternative_titles": {"titles": [
                {"iso_3166_1": "HK", "title": "港版片名"},
                {"iso_3166_1": "CN", "title": "简体别名"},
                {"iso_3166_1": "FR", "title": "忽略地区"},
            ]},
            "translations": {"translations": [
                {"iso_639_1": "en", "data": {"title": "English Name"}},
                {"iso_639_1": "zh", "data": {"name": "简体别名"}},
                {"iso_639_1": "fr", "data": {"title": "Ignored French"}},
            ]},
        }

    def fetch(self, kind, ident, *, api_key, timeout):
        self.assertEqual((kind, ident), ("movie", 501))
        self.assertEqual(api_key, "synthetic-key")
        self.assertGreater(timeout, 0)
        return self.detail

    def test_dry_run_reports_aliases_and_never_changes_nfo(self):
        report_path = Path(ROOT.name) / "nfo-dry-run.json"
        with patch.object(tmdb_populate, "read_tmdb_key", return_value="synthetic-key"), \
                patch("quark_vod.application.library.nfo_aliases._fetch_detail", side_effect=self.fetch) as fetch:
            report = backfill_aliases(
                root=self.path.parents[2], category="电影", delay=0,
                output_json=str(report_path),
            )
        fetch.assert_called_once()
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(report["stats"]["would_update"], 1)
        aliases = report["items"][0]["aliases_to_add"]
        self.assertIn("港版片名", aliases)
        self.assertIn("简体别名", aliases)
        self.assertIn("English Name", aliases)
        self.assertNotIn("Original Name", aliases)
        self.assertNotIn("已有别名", aliases)
        self.assertNotIn("忽略地区", aliases)
        self.assertNotIn("Ignored French", aliases)
        rendered = report_path.read_text(encoding="utf-8")
        self.assertNotIn("synthetic-key", rendered)

    def test_apply_appends_only_aka_and_preserves_owner_mode_and_xattr(self):
        os.chmod(self.path, 0o640)
        try:
            os.setxattr(self.path, "user.qv-test", b"preserved", follow_symlinks=False)
            acl = struct.pack("<I", 2) + b"".join(
                struct.pack("<HHI", *row) for row in (
                    (1, 6, 0xFFFFFFFF), (2, 4, 12345), (4, 4, 0xFFFFFFFF),
                    (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF),
                )
            )
            os.setxattr(self.path, "system.posix_acl_access", acl, follow_symlinks=False)
        except OSError:
            self.skipTest("filesystem does not support ACL and xattrs")
        acl_before = os.getxattr(self.path, "system.posix_acl_access", follow_symlinks=False)
        before = ET.fromstring(self.original)
        with patch.object(tmdb_populate, "read_tmdb_key", return_value="synthetic-key"), \
                patch("quark_vod.application.library.nfo_aliases._fetch_detail", side_effect=self.fetch):
            report = backfill_aliases(root=self.path.parents[2], category="电影",
                                      apply=True, delay=0)
        after_text = self.path.read_text(encoding="utf-8")
        self.assertIn("\n  <aka>English Name</aka>\n", after_text)
        self.assertTrue(after_text.endswith("\n</movie>\n"))
        after = ET.parse(self.path).getroot()
        self.assertEqual(report["stats"]["updated"], 1)
        self.assertEqual([child.tag for child in before],
                         [child.tag for child in list(after)[:len(before)]])
        self.assertEqual([(child.tag, child.attrib, child.text) for child in before],
                         [(child.tag, child.attrib, child.text) for child in list(after)[:len(before)]])
        info = self.path.stat()
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o640)
        self.assertEqual((info.st_uid, info.st_gid), (os.getuid(), os.getgid()))
        self.assertEqual(os.getxattr(self.path, "user.qv-test", follow_symlinks=False), b"preserved")
        self.assertEqual(os.getxattr(self.path, "system.posix_acl_access", follow_symlinks=False),
                         acl_before)

    def test_tmdb_request_uses_append_response_without_leaking_key(self):
        from urllib.parse import parse_qs, urlsplit

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit):
                return json.dumps({"id": 501}).encode()

        requests = []

        def open_request(request, timeout):
            requests.append((request.full_url, timeout))
            return Response()

        with patch("quark_vod.application.library.nfo_aliases.urlopen", side_effect=open_request):
            from quark_vod.application.library.nfo_aliases import _fetch_detail
            _fetch_detail("movie", 501, api_key="synthetic-key", timeout=3)
        query = parse_qs(urlsplit(requests[0][0]).query)
        self.assertEqual(query["append_to_response"], ["alternative_titles,translations"])
        self.assertEqual(query["api_key"], ["synthetic-key"])
        self.assertEqual(requests[0][1], 3)

    def test_failed_tmdb_and_symlink_are_skipped_without_edit(self):
        with patch.object(tmdb_populate, "read_tmdb_key", return_value="synthetic-key"), \
                patch("quark_vod.application.library.nfo_aliases._fetch_detail",
                      side_effect=RuntimeError("rate_limited")):
            report = backfill_aliases(root=self.path.parents[2], category="电影", delay=0)
        self.assertEqual(report["stats"]["failed"], 1)
        self.assertEqual(self.path.read_bytes(), self.original)
        outside = Path(ROOT.name) / "external.nfo"
        outside.write_bytes(self.original)
        self.path.unlink()
        link = self.directory / "movie.nfo"
        link.symlink_to(outside)
        report = backfill_aliases(root=self.path.parents[2], category="电影", delay=0)
        self.assertEqual(report["stats"]["skipped"], 1)
        self.assertEqual(outside.read_bytes(), self.original)

    def test_apply_stops_when_tmdb_fetch_races_with_nfo_change(self):
        def concurrent_update(*args, **kwargs):
            self.path.write_bytes(b"<movie><title>concurrent replacement</title></movie>")
            return self.detail

        with patch.object(tmdb_populate, "read_tmdb_key", return_value="synthetic-key"), \
                patch("quark_vod.application.library.nfo_aliases._fetch_detail", side_effect=concurrent_update):
            with self.assertRaises(RuntimeError):
                backfill_aliases(root=self.path.parents[2], category="电影", apply=True, delay=0)
        self.assertEqual(ET.parse(self.path).getroot().findtext("title"), "concurrent replacement")

    def test_apply_stops_when_permission_metadata_cannot_be_preserved(self):
        with patch.object(tmdb_populate, "read_tmdb_key", return_value="synthetic-key"), \
                patch("quark_vod.application.library.nfo_aliases._fetch_detail", side_effect=self.fetch), \
                patch("quark_vod.integrations.hometheater.host_atomic.atomic_write_text",
                      side_effect=OSError("denied")):
            with self.assertRaises(RuntimeError):
                backfill_aliases(root=self.path.parents[2], category="电影", apply=True, delay=0)
        self.assertEqual(self.path.read_bytes(), self.original)


class DeepIntegrationAndAliasForwardingTests(unittest.TestCase):
    def _scan_rounds(self, first, added, target, *, hints=(), rounds=2, staging=False):
        report = _node_report(results=first)
        merged = _node_report(results=[*hints, *first, *added])
        attempts = []

        def match(service, files, context, url, **kw):
            if target is not None and url == target.share_url:
                return {"name": "Fixture.S01E01.2160p.mkv", "size": 2**30}, "matched"
            return None, "missing"

        with patch.object(search, "search_report", return_value=report), \
                patch.object(search, "report_has_high_score", return_value=False), \
                patch.object(search, "deep_search_allowed", return_value=True), \
                patch.object(search, "search_report_with_deep", return_value=merged) as deep, \
                patch.object(source_selection, "preference", return_value=None), \
                patch.object(source_selection, "season_candidates", return_value=hints), \
                patch.object(source_selection, "ranked", side_effect=lambda report, *a: report["results"]), \
                patch.object(db, "is_dead_source", return_value=False), \
                patch.object(vod_automation, "OpenListClient", return_value=None), \
                patch("quark_vod.engine.transfer.share_inspection.ShareInspection.for_share"), \
                patch.object(source_selection, "operation", side_effect=lambda service: nullcontext()), \
                patch.object(source_selection, "share_inventory", return_value=[]) as inventory, \
                patch.object(library_context, "library_work_context", return_value=None), \
                patch.object(source_selection, "work_context"), \
                patch.object(source_selection, "select_file", side_effect=match), \
                patch.object(db, "save_source_audit"):
            scan = source_selection.ScanPosition()
            for index in range(rounds):
                if staging:
                    scan = source_selection.ScanPosition.for_staging(index)
                inventory.reset_mock()
                result = vod_automation.source_evidence("剧集", "Fixture", 1, [1], scan=scan)
                urls = [call.args[1] for call in inventory.call_args_list]
                self.assertEqual(len(set(urls)), len(urls))
                self.assertEqual(result["inspected"], len(urls))
                self.assertLessEqual(len(urls), source_selection.INSPECTION_LIMIT)
                scan = result["next_scan"]
                self.assertEqual(scan.round, index + 1)
                attempts.append((result, urls, deep.call_count))
        return attempts

    def test_thirteenth_quick_candidate_survives_deep_search_with_or_without_new_results(self):
        rows = [_candidate("Fixture", f"quick{i}") for i in range(13)]
        for added in ([], [_candidate("Fixture", "invalid")]):
            with self.subTest(extra=len(added)):
                first, second = self._scan_rounds(rows, added, rows[12])
                self.assertEqual(first[0]["next_scan"].offset, 12)
                self.assertFalse(first[0]["no_source"])
                self.assertEqual(first[2], 0)
                self.assertEqual(second[1][0], rows[12].share_url)
                self.assertTrue(second[0]["covered"])
                self.assertEqual(second[2], 1)

    def test_deep_only_suffix_rotates_under_shared_budget_with_four_fixed_hints(self):
        rows = [_candidate("Fixture", f"scope{i}") for i in range(14)]
        attempts = self._scan_rounds(rows[4:11], rows[11:], rows[-1], hints=rows[:4], rounds=3)
        for index, (result, urls, _) in enumerate(attempts):
            self.assertEqual(result["candidates"], 14)
            self.assertEqual(len(urls), 12)
            self.assertEqual(urls[-1], rows[11 + index].share_url)
            self.assertFalse(result["no_source"])
        self.assertTrue(attempts[-1][0]["covered"])

    def test_deep_tail_rotates_with_staging_retries_and_persisted_positions(self):
        for quick, deep in ((8, 8), (11, 4), (12, 8), (13, 6)):
            first = [_candidate("Fixture", f"quick{i}") for i in range(quick)]
            added = [_candidate("Fixture", f"deep{i}") for i in range(deep)]
            for pinned in (0, 4):
                for staging in (False, True):
                    with self.subTest(quick=quick, deep=deep, pinned=pinned, staging=staging):
                        attempts = self._scan_rounds(first[pinned:], added, None, hints=first[:pinned],
                                                     rounds=12, staging=staging)
                        seen_quick = {url for _, urls, _ in attempts for url in urls if "quick" in url}
                        seen_deep = {url for _, urls, _ in attempts for url in urls if "deep" in url}
                        self.assertEqual(seen_quick, {row.share_url for row in first})
                        self.assertEqual(seen_deep, {row.share_url for row in added})
                        for result, urls, _ in attempts:
                            self.assertLessEqual(result["inspected"], 12)
                            self.assertEqual(urls[:pinned], [row.share_url for row in first[:pinned]])

    def test_full_quick_pool_reserves_deep_slots_on_retry_and_backfills_when_deep_empty(self):
        for quick in (12, 13):
            first = [_candidate("Fixture", f"quick{i}") for i in range(quick)]
            added = [_candidate("Fixture", f"deep{i}") for i in range(6)]
            for staging in (False, True):
                attempts = self._scan_rounds(first, added, added[-1], rounds=4, staging=staging)
                self.assertFalse(attempts[0][0]["covered"])
                self.assertEqual(attempts[0][2], 0)
                self.assertTrue(any(row[0]["covered"] for row in attempts[1:]))
        twelve = [_candidate("Fixture", f"quick{i}") for i in range(12)]
        attempts = self._scan_rounds(twelve, [], None, rounds=2)
        self.assertEqual(attempts[1][0]["inspected"], 12)
        self.assertTrue(attempts[1][0]["no_source"])

    def test_auditor_confirmed_dead_reads_business_code_and_diagnostic(self):
        from quark_vod.workers.maintenance.auditor import _confirmed_dead
        from quark_vod.domain.transfer_errors import TransferFailed
        exc = TransferFailed("upstream HTTP 404")
        exc.code = 404
        exc.business_code = 41012
        exc.diagnostic = {"rejection": "share_unavailable"}
        self.assertTrue(_confirmed_dead(exc))
        auth_exc = TransferFailed("upstream HTTP 401 cookie expired")
        auth_exc.code = 401
        auth_exc.diagnostic = {"rejection": "auth_required"}
        self.assertFalse(_confirmed_dead(auth_exc))

    def test_auditor_runs_deep_after_initial_exact_file_checks_fail(self):
        first_candidate = _candidate("Sample", "audit-first")
        deep_candidate = _candidate("Sample S01E01 2160p", "audit-deep")
        first = _node_report(results=[first_candidate])
        second = _node_report(results=[deep_candidate])
        found_video = {
            "name": "Sample S01E01 2160p.mkv",
            "path": "Sample/Sample S01E01 2160p.mkv",
            "size": 2 * 1024**3,
            "share": {"file_name": "Sample S01E01 2160p.mkv", "size": 2 * 1024**3},
        }
        auditor = VodAuditor(Mock())
        with patch.object(db, "get_source_audit", return_value=None), \
                patch.object(db, "is_dead_source", return_value=False), \
                patch.object(db, "save_source_audit") as save_audit, \
                patch.object(strm_manager, "library_search_identity",
                             return_value=("Sample", ("Original",))), \
                patch.object(search, "search_report", return_value=first) as quick, \
                patch.object(search, "search_report_with_deep", return_value=second) as deep, \
                patch.object(search, "deep_search_allowed", return_value=True), \
                patch.object(source_selection, "ranked",
                             side_effect=[[first_candidate], [deep_candidate]]), \
                patch.object(source_selection, "share_inventory", return_value=[{}]), \
                patch.object(source_selection, "select_file",
                             side_effect=[(None, "missing"), (found_video, "matched")]), \
                patch("quark_vod.engine.transfer.transfer.TransferService.for_share", return_value=Mock()), \
                patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *_: nullcontext()):
            result = auditor.audit_tv_season("剧集", "Sample", 1, [1], force=True)
        quick.assert_called_once()
        self.assertEqual(quick.call_args.kwargs["aliases"], ("Original",))
        deep.assert_called_once()
        self.assertTrue(result[0])
        save_audit.assert_called_once()
        self.assertEqual(save_audit.call_args.kwargs["best_share_url"], deep_candidate.share_url)

    def test_source_evidence_runs_deep_only_after_initial_coverage_fails(self):
        first = _node_report(results=[_candidate("Sample", "first")])
        second = _node_report(results=[_candidate("Sample S01E01 4K", "second")])
        first_evidence = {"found": {}, "covered": False, "complete": False,
                          "no_source": False, "errors": 0, "inspected": 1,
                          "candidates": 1, "next_scan": source_selection.ScanPosition(),
                          "reasons": ["source_missing"]}
        deep_evidence = {"found": {1: {"is_4k": True, "share_url": "fixture",
                                        "share_title": "Sample S01E01 4K"}},
                         "covered": True, "complete": True, "no_source": False,
                         "errors": 0, "inspected": 1, "candidates": 1,
                         "next_scan": source_selection.ScanPosition(), "reasons": []}
        with patch.object(search, "search_report", return_value=first) as quick, \
                patch.object(search, "search_report_with_deep", return_value={
                    **second, "deep_triggered": True,
                }) as deep, \
                patch.object(source_selection, "inspect_candidates",
                             side_effect=[first_evidence, deep_evidence]), \
                patch.object(vod_automation.db, "save_source_audit"):
            result = vod_automation.source_evidence("剧集", "Sample", 1, [1], ("Original",))
        quick.assert_called_once()
        self.assertEqual(quick.call_args.kwargs["aliases"], ("Original",))
        deep.assert_called_once()
        self.assertTrue(result["covered"])
        self.assertTrue(result["deep_triggered"])

    def test_deep_duplicate_cannot_erase_first_inventory_error_for_no_source(self):
        candidate = _candidate("Sample", "same-inventory-timeout")
        first = _node_report(results=[candidate])
        deep = {**first, "deep_triggered": True}
        initial = {"found": {}, "covered": False, "complete": False,
                   "no_source": False, "errors": 1, "inspected": 1,
                   "candidates": 1, "next_scan": source_selection.ScanPosition(),
                   "reasons": ["source_budget"]}
        repeated = {"found": {}, "covered": False, "complete": True,
                    "no_source": True, "errors": 0, "inspected": 0,
                    "candidates": 0, "next_scan": source_selection.ScanPosition(),
                    "reasons": []}
        with patch.object(search, "search_report", return_value=first), \
                patch.object(search, "report_has_high_score", return_value=False), \
                patch.object(search, "deep_search_allowed", return_value=True), \
                patch.object(search, "search_report_with_deep", return_value=deep), \
                patch.object(source_selection, "ranked", side_effect=lambda report, *a, **kw: report["results"]), \
                patch.object(source_selection, "inspect_candidates", side_effect=[initial, repeated]), \
                patch.object(vod_automation.db, "save_source_audit") as save:
            result = vod_automation.source_evidence("剧集", "Sample", 1, [1])
        self.assertEqual(result["errors"], 1)
        self.assertFalse(result["complete"])
        self.assertFalse(result["no_source"])
        save.assert_not_called()

    def test_source_evidence_deep_round_skips_first_round_hints_and_candidates(self):
        hint = _candidate("Locked Hint", "locked-hint-1")
        first_cand = _candidate("First Cand", "first-cand-1")
        deep_cand = _candidate("Deep Cand", "deep-cand-2")
        first = _node_report(results=[first_cand])
        deep = {**_node_report(results=[first_cand, deep_cand]), "deep_triggered": True}
        initial = {"found": {}, "covered": False, "complete": False,
                   "no_source": False, "errors": 0, "inspected": 2,
                   "candidates": 2, "next_scan": source_selection.ScanPosition(),
                   "reasons": ["source_search_partial"]}
        deep_ev = {"found": {}, "covered": False, "complete": True,
                   "no_source": True, "errors": 0, "inspected": 1,
                   "candidates": 1, "next_scan": source_selection.ScanPosition(),
                   "reasons": ["source_missing"]}
        with patch.object(search, "search_report", return_value=first), \
                patch.object(search, "report_has_high_score", return_value=False), \
                patch.object(search, "deep_search_allowed", return_value=True), \
                patch.object(search, "search_report_with_deep", return_value=deep), \
                patch.object(source_selection, "preference", return_value=None), \
                patch.object(source_selection, "season_candidates", return_value=[hint]), \
                patch.object(source_selection, "ranked", side_effect=lambda report, *a, **kw: report["results"]), \
                patch.object(source_selection, "inspect_candidates", side_effect=[initial, deep_ev]) as inspect_call, \
                patch.object(vod_automation.db, "save_source_audit"):
            result = vod_automation.source_evidence("剧集", "Sample", 1, [1])
        self.assertEqual(inspect_call.call_count, 2)
        deep_kwargs = inspect_call.call_args_list[1].kwargs
        self.assertFalse(deep_kwargs["include_hints"])
        self.assertEqual(deep_kwargs["skip_urls"], {hint.share_url, first_cand.share_url})
        self.assertTrue(result["complete"])
        self.assertTrue(result["no_source"])

    def test_quality_upgrade_passes_library_aliases_to_search_and_ranking(self):
        row = {"saved_id": 9, "cat": "电影", "title": "样例 (2020)", "season": 0,
               "episode": 0, "best_share_url": "https://pan.quark.cn/s/old", "variant": ""}
        report = {"partial": False, "results": []}
        with patch.object(vod_automation, "maintenance_window", side_effect=nullcontext), \
                patch("quark_vod.infrastructure.library.protection.pruning_titles",
                      return_value={row["title"]}), \
                patch("quark_vod.infrastructure.storage.job_store.locked", side_effect=[nullcontext(None), nullcontext(None)]), \
                patch("quark_vod.infrastructure.storage.job_store.read_json", return_value={"after_id": 0}), \
                patch("quark_vod.infrastructure.storage.job_store.write_json"), \
                patch.object(vod_automation.db, "upgrade_candidates", return_value=[row]), \
                patch.object(vod_automation, "_old_upgrade_quality", return_value={"level": "hd", "score": 1}), \
                patch.object(vod_automation.strm_manager, "library_search_identity",
                             return_value=("样例 (2020)", ("Original Name", "短别名"))) as local_identity, \
                patch.object(search, "search_report", return_value=report) as search_call, \
                patch.object(search, "report_has_high_score", return_value=True), \
                patch.object(search, "rank_candidates", return_value=[]) as rank_call, \
                patch.object(search, "deep_search_allowed", return_value=False):
            result = vod_automation.quality_upgrade(limit=1)
        self.assertEqual(result["checked"], 1)
        local_identity.assert_called_once_with("电影", row["title"], 0)
        self.assertEqual(search_call.call_args.args[0], "样例 (2020)")
        self.assertEqual(search_call.call_args.kwargs["aliases"], ("Original Name", "短别名"))
        self.assertEqual(rank_call.call_args.kwargs["aliases"], ("Original Name", "短别名"))


class LibraryAuditToolTests(unittest.TestCase):
    def test_candidate_budget_is_shared_across_fast_and_deep_rounds(self):
        budget = audit_tool.CandidateBudget()
        for _ in range(audit_tool.MAX_VIABLE_TOTAL):
            self.assertTrue(budget.can_check())
            budget.record('matched')
        deep_round_calls = 0
        while budget.can_check():
            deep_round_calls += 1
            budget.record('empty')
        self.assertEqual(deep_round_calls, 0)
        self.assertEqual(budget.total, audit_tool.MAX_VIABLE_TOTAL)

    def test_locked_share_reads_schema_four_columns_and_filters_dead_source(self):
        database = sqlite3.connect(":memory:")
        database.row_factory = sqlite3.Row
        database.executescript("""
            CREATE TABLE dead_sources(source_url TEXT, source_type TEXT, reason TEXT,
                                      created_at INTEGER, expires_at INTEGER);
            CREATE TABLE source_audits(cat TEXT, title TEXT, season INTEGER,
                best_share_url TEXT, best_share_title TEXT, check_status TEXT,
                has_quark_source INTEGER, checked_at INTEGER, variant TEXT DEFAULT '');
            CREATE TABLE transfers(id INTEGER, cat TEXT, title TEXT, season INTEGER,
                share_url TEXT, status TEXT);
        """)
        dead = "https://pan.quark.cn/s/dead-audit-fixture"
        expired_dead = "https://pan.quark.cn/s/expired-dead-fixture"
        live = "https://pan.quark.cn/s/live-audit-fixture"
        hdr_only = "https://pan.quark.cn/s/hdr-only-fixture"
        transfer = "https://pan.quark.cn/s/transfer-audit-fixture"
        database.executemany("INSERT INTO dead_sources VALUES(?,?,?,?,?)", [
            (dead, "panshare", "dead", 1, 9999999999),
            (expired_dead, "panshare", "expired", 1, 100),
        ])
        database.executemany("INSERT INTO source_audits VALUES(?,?,?,?,?,?,?,?,?)", [
            ("剧集", "Fixture", 1, dead, "dead", "valid_hd", 1, 4, ""),
            ("剧集", "Fixture", 1, hdr_only, "hdr", "valid_4k", 1, 3, "hdr"),
            ("剧集", "Fixture", 1, expired_dead, "revived", "valid_hd", 1, 2, ""),
            ("剧集", "Fixture", 1, live, "live", "valid_hd", 1, 1, ""),
        ])
        database.execute("INSERT INTO transfers VALUES(1,'剧集','Fixture',1,?,'done')", (transfer,))
        rows = audit_tool._locked_shares(database, {"cat": "剧集", "title": "Fixture", "season": 1})
        self.assertEqual(dict(rows), {expired_dead: "revived", live: "live"})
        database.close()

    def test_sqlite_unit_enumeration_is_read_only_and_groups_all_episodes(self):
        root = Path(ROOT.name) / "audit-enumeration"
        root.mkdir(exist_ok=True)
        database = root / "state.sqlite3"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE strm_map(cat TEXT,title TEXT,season INTEGER,episode INTEGER,strm_path TEXT,variant TEXT)")
            connection.executemany("INSERT INTO strm_map VALUES(?,?,?,?,?,?)", [
                ("剧集", "Fixture", 1, 1, "/a/1.strm", ""),
                ("剧集", "Fixture", 1, 1, "/a/1-hdr.strm", "hdr"),
                ("剧集", "Fixture", 1, 2, "/a/2.strm", ""),
                ("电影", "Movie (2020)", 0, 0, "/b/movie.strm", ""),
            ])
        units = audit_tool.enumerate_units(database, root)
        self.assertEqual(len(units), 2)
        self.assertEqual(sum(row["total_episodes"] for row in units), 3)
        series = next(row for row in units if row["cat"] == "剧集")
        self.assertEqual(series["episodes"], [1, 2])
        with self.assertRaises(sqlite3.OperationalError):
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as read_only:
                read_only.execute("INSERT INTO strm_map VALUES('x','y',0,0,'/x','')")

    def test_cache_strips_credentials_and_compare_finds_strict_regression(self):
        path = Path(ROOT.name) / "audit-cache.sqlite3"
        cache = audit_tool.AuditCache(path)
        try:
            cache.put_inventory("hash", [{"fid": "fid1", "file_name": "A.mkv",
                                          "share_token": "secret-value", "cookie": "secret-cookie"}],
                                season=1)
            cache.put_inventory("hash", [{"fid": "fid2", "file_name": "B.mkv"}], season=2)
            files_s1, _complete, status_s1 = cache.get_inventory("hash", season=1)
            files_s2, _complete2, status_s2 = cache.get_inventory("hash", season=2)
            self.assertEqual(status_s1, "ok")
            self.assertEqual(status_s2, "ok")
            self.assertEqual(files_s1[0], {"fid": "fid1", "file_name": "A.mkv"})
            self.assertEqual(files_s2[0], {"fid": "fid2", "file_name": "B.mkv"})
            raw = path.read_bytes()
            self.assertNotIn(b"secret-value", raw)
            self.assertNotIn(b"secret-cookie", raw)
        finally:
            cache.close()
        baseline = Path(ROOT.name) / "baseline.json"
        candidate = Path(ROOT.name) / "candidate.json"
        unit = {"unit_id": "电影/A/00", "title": "A (2020)", "season": 0,
                "total_episodes": 1, "matched_episode_count": 1,
                "matched_episodes": [0], "status": "complete", "failure_category": "",
                "selected_files": [{"episode": 0, "file_name": "A.2020.mkv",
                                    "work_title": "A (2020)", "year": "2020", "season": 0}]}
        baseline.write_text(json.dumps({"units": [unit]}), encoding="utf-8")
        changed = {**unit, "status": "untransferable", "matched_episode_count": 0,
                   "failure_category": "no_exact_file_match", "selected_files": []}
        candidate.write_text(json.dumps({"units": [changed]}), encoding="utf-8")
        compared = audit_tool.compare_reports(baseline, candidate)
        self.assertEqual(compared["strict_regressions"][0]["unit_id"], unit["unit_id"])
        self.assertEqual(compared["untransferable"], 1)
        self.assertEqual(compared["failure_category_migrations"][""]["no_exact_file_match"], 1)

    def test_compare_reports_counts_missing_candidates_and_records_source_changes(self):
        baseline = Path(ROOT.name) / "compare-baseline.json"
        candidate = Path(ROOT.name) / "compare-candidate.json"
        first = {"unit_id": "tv/A/01", "title": "A (2020)", "season": 1,
                 "total_episodes": 2, "matched_episode_count": 2, "status": "complete",
                 "failure_category": "", "selected_files": [
                     {"episode": 1, "work_title": "A (2020)", "year": "2020", "season": 1,
                      "file_name": "A.S01E01.mkv", "relative_path": "old/A.S01E01.mkv", "share_code": "old"},
                     {"episode": 2, "work_title": "A (2020)", "year": "2020", "season": 1,
                      "file_name": "A.S01E02.mkv", "relative_path": "A.S01E02.mkv", "share_code": "same"},
                 ]}
        missing = {"unit_id": "tv/B/01", "title": "B (2020)", "season": 1,
                   "total_episodes": 3, "matched_episode_count": 3, "status": "complete",
                   "failure_category": "", "selected_files": []}
        changed = {**first, "selected_files": [
            {**first["selected_files"][0], "file_name": "A.S01E01.NEW.mkv",
             "relative_path": "new/A.S01E01.NEW.mkv", "share_code": "new"},
            first["selected_files"][1],
        ]}
        baseline.write_text(json.dumps({"units": [first, missing]}), encoding="utf-8")
        candidate.write_text(json.dumps({"units": [changed]}), encoding="utf-8")
        compared = audit_tool.compare_reports(baseline, candidate)
        self.assertEqual(compared["missing_candidate_units"], 1)
        self.assertEqual(compared["strict_regression_count"], 1)
        self.assertTrue(compared["strict_regressions"][0]["missing_candidate"])
        self.assertEqual(compared["fully_transferable_rate"], 0.5)
        self.assertEqual(compared["candidate_fully_transferable_rate"], 1.0)
        self.assertEqual(compared["selected_source_change_count"], 1)

    def test_offline_cli_uses_only_cached_search_and_inventory(self):
        root = Path(ROOT.name) / "offline-e2e"
        library = root / "library"
        folder = library / "电影" / "Fixture (2020)"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "movie.nfo").write_text(
            "<movie><title>Fixture (2020)</title><tmdbid>33</tmdbid></movie>", encoding="utf-8")
        database = root / "state.sqlite3"
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE strm_map(cat TEXT,title TEXT,season INTEGER,episode INTEGER,strm_path TEXT)")
            connection.execute("INSERT INTO strm_map VALUES('电影','Fixture (2020)',0,0,'/fixture.strm')")
        cache_path = root / "cache.sqlite3"
        cache = audit_tool.AuditCache(cache_path)
        share = "https://pan.quark.cn/s/fixturecode"
        share_hash = hashlib.sha256(share.encode()).hexdigest()
        cache.put_inventory(share_hash, [{
            "fid": "file1", "parent_fid": "root", "file_name": "Fixture (2020).mkv",
            "relative_path": "Fixture (2020)/Fixture (2020).mkv", "size": 2 * 1024**3,
            "duration": 5000, "dir": False,
        }], season=0)
        config_fingerprint = hashlib.sha256(json.dumps(
            {"version": 1, "nodes": []}, sort_keys=True, ensure_ascii=False,
            separators=(",", ":")).encode()).hexdigest()
        stored = {
            "results": [{"source": "fixture", "name": "Fixture (2020)",
                         "names": ["Fixture (2020)"], "sources": ["fixture"],
                         "share_url": share}],
            "queries": ["Fixture (2020)"], "planned_queries": ["Fixture (2020)"],
            "unexecuted_queries": [], "query_reports": [], "incomplete_queries": [],
            "deadline_exhausted": False, "partial": False, "configured": True,
            "configuration_error": None, "config_fingerprint": config_fingerprint,
            "degraded_nodes": [], "early_stopped": False,
        }
        id_hash = audit_tool._identity_hash("Fixture (2020)", ())
        cache.connection.execute("INSERT INTO reports_v2 VALUES(?,?,?,?,?,?)", (
            "电影/Fixture (2020)/00", config_fingerprint, id_hash, 0,
            json.dumps(stored, ensure_ascii=False), 1,
        ))
        cache.connection.commit()
        cache.close()
        output = root / "result.json"
        environment = {key: value for key, value in os.environ.items()
                       if key in {"PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SYSTEMROOT"}}
        environment.update(PYTHONPATH=os.environ.get("PYTHONPATH", ""),
                           AI_PARSE_ENABLED="true", VOD_ENV_FILE="")
        subprocess.run([
            sys.executable, str(Path(__file__).resolve().parents[2] / "tools" / "library_source_audit.py"),
            "audit", "--db", str(database), "--cinema2-dir", str(library),
            "--share-cache", str(cache_path), "--offline-only", "--limit", "1",
            "--out", str(output),
        ], cwd=root, env=environment, check=True, capture_output=True, text=True, timeout=20)
        result = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(result["ai_parse_enabled"], False)
        self.assertTrue(result["state_db_read_only"])
        self.assertEqual(result["cloud_writes"], 0)
        self.assertEqual(result["units"][0]["status"], "complete", result["units"][0])
        self.assertEqual(result["units"][0]["selected_files"][0]["file_name"],
                         "Fixture (2020).mkv")
        rendered = output.read_text(encoding="utf-8")
        for forbidden in ("api_key", "cookie", "share_token", "#pwd="):
            self.assertNotIn(forbidden, rendered.casefold())


if __name__ == "__main__":
    unittest.main(verbosity=2)
