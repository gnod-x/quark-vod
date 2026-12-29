"""Offline Phase 2 routing, budget and multi-package regression contracts."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = tempfile.TemporaryDirectory(prefix="qv-ticket-b-")
os.environ.update(VOD_BASE_DIR=ROOT.name, VOD_DATA_DIR=ROOT.name + "/data",
                  VOD_STATE_DB=ROOT.name + "/data/state.db",
                  VOD_CINEMA2_DIR=ROOT.name + "/library", AI_PARSE_ENABLED="false")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pydantic import ValidationError
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import backend as playback_backend
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search
from quark_vod.application.playback import playback_candidates
from quark_vod.engine.matching import source_selection, source_identity
from quark_vod.engine.quality import share_profile
from quark_vod.engine.transfer import library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.application.automation import season_preferences
from quark_vod.api.admin import cinema_api, transfer_admin_api
from quark_vod.domain.identity import Work
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.workers.maintenance.auditor import VodAuditor
from quark_vod.application.cinema import sources, gateway
from quark_vod.engine.matching.text_normalization import strip_neutral_decorations
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.engine.matching.source_identity import WorkContext


def candidate(code="first"):
    return search.SearchResult("fixture", "fixture", "样例 S02 (2026)", "", "", [],
                               share_url="https://pan.quark.cn/s/" + code, pan_type="quark")


def report(*rows, partial=False):
    return dict(results=list(rows), queries=["样例"], query_reports=[], nodes=[], cached=False,
                configured=True, partial=partial)


class TicketBTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.work = Work("国产剧集", "样例 (2025)", 2, 1)

    def mock(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def playback(self, first, second, outcome=None, timeout=120):
        self.mock(playback_resolution, "_saved_playback", return_value=None)
        self.mock(playback_resolution.coordination, "playback_lease", side_effect=lambda: nullcontext())
        self.mock(playback_resolution.coordination, "file_lock", side_effect=lambda *a, **k: nullcontext())
        self.mock(config, "TRANSFER_TIMEOUT", new=timeout)
        tr = Mock(drive_id="quark")
        tr.transfer.side_effect = outcome or (lambda *a, **k: (1, "/video.mkv"))
        self.mock(self.runtime.backend, "get_transfer", return_value=tr)
        self.mock(self.runtime.backend, "get_openlist", return_value=Mock())
        self.mock(playback_resolution.TransferService, "for_share", return_value=tr)
        self.mock(playback_resolution, "_supported_candidate", side_effect=lambda c, *_: parse_share(c.share_url))
        self.stack.enter_context(patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *a: nullcontext()))
        self.mock(db, "get_transfer", return_value=None)
        self.mock(db, "get_transfer_by_id", return_value={"status": "done"})
        self.mock(db, "get_locked_4k_share", return_value=("", False, ""))
        self.mock(db, "is_dead_source", return_value=False)
        self.mock(playback_resolution, "_mark_dead_source_if_unavailable", return_value=False)
        self.mock(source_selection, "preference", return_value=None)
        self.mock(source_selection, "season_candidates", return_value=[])
        self.mock(source_selection, "ranked", side_effect=lambda r, *a: r["results"])
        self.mock(strm_manager, "library_search_identity", return_value=(self.work.title, ()))
        self.mock(library_context, "episode_metadata", return_value={})
        self.mock(library_context, "library_work_context", return_value=WorkContext(self.work.title, 2, 1))
        self.mock(share_profile, "get_cached_profile", return_value=None)
        self.mock(self.runtime, "inspection_slots", new=Mock(acquire=Mock(return_value=False)))
        self.mock(playback_candidates, "remember_selection")
        self.mock(self.runtime, "finish", return_value=SimpleNamespace(remote_path="/video.mkv"))
        quick = self.mock(search, "search_report", return_value=first)
        deep = self.mock(search, "search_report_with_deep", return_value=second)
        return tr, quick, deep

    def test_backend_changes_during_admission_stop_before_any_save(self):
        service, quick, deep = self.playback(report(candidate()), report(candidate("deep")))

        def admitted():
            self.runtime.reset_clients()
            return True

        service.is_ready.side_effect = admitted
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as error:
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(error.exception.code, "transfer_result_changed")
        service.transfer.assert_not_called()
        quick.assert_called_once()
        deep.assert_not_called()

    def test_successful_save_with_a_late_reset_does_not_fall_back_or_activate(self):
        def save(*args, **kwargs):
            self.runtime.reset_clients()
            return 1, "/complete.mkv"

        service, _, deep = self.playback(report(candidate(), candidate("other")), report(), save)
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as error:
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(error.exception.code, "transfer_result_changed")
        service.transfer.assert_called_once()
        self.runtime.finish.assert_not_called()
        deep.assert_not_called()

    def test_fast_hit_has_no_deep_search(self):
        tr, quick, deep = self.playback(report(candidate()), report(candidate("deep")))
        playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(tr.transfer.call_count, 1)
        quick.assert_called_once()
        deep.assert_not_called()

    def test_failed_fast_search_deep_rescues_and_skips_equivalent_scope(self):
        first, second = candidate("first?pwd=abcd"), candidate("deep")
        equivalent = candidate("first#pwd=abcd")
        def save(*args, **kwargs):
            if args[-1] == first.share_url:
                raise TransferFailed("no match")
            return 1, "/video.mkv"
        tr, quick, deep = self.playback(report(first), report(equivalent, second), save)
        playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual([c.args[-1] for c in tr.transfer.call_args_list],
                         [first.share_url, second.share_url])
        self.assertEqual(deep.call_args.kwargs["first_report"]["results"], [first])
        self.assertTrue(deep.call_args.kwargs["force"])
        self.assertLessEqual(deep.call_args.kwargs["deadline_seconds"], 120)
        quick.assert_called_once()

    def test_empty_fast_search_deep_rescues(self):
        tr, _, deep = self.playback(report(), report(candidate("deep")))
        playback_resolution.resolve_once(self.runtime._plan(), self.work)
        deep.assert_called_once()
        self.assertEqual(tr.transfer.call_count, 1)

    def test_less_than_fifteen_seconds_does_not_deep_search(self):
        _, _, deep = self.playback(report(), report(candidate()), timeout=14)
        with self.assertRaises(playback_outcome.PlaybackUnavailable):
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
        deep.assert_not_called()

    def test_exhausted_deadline_does_not_attempt_deep_candidates(self):
        tr, _, deep = self.playback(report(), report(candidate()), timeout=15)
        clock = self.mock(playback_backend.time, "monotonic", return_value=0)
        def expired(*args, **kwargs):
            clock.return_value = 30
            return report(candidate())
        deep.side_effect = expired
        with self.assertRaises(playback_outcome.PlaybackUnavailable):
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
        deep.assert_called_once()
        tr.transfer.assert_not_called()

    def test_deep_attempts_have_independent_six_attempt_budget(self):
        first = [candidate(f"fast{i}") for i in range(9)]
        second = [candidate(f"deep{i}") for i in range(15)]
        tr, _, deep = self.playback(report(*first), report(*second),
                                   lambda *a, **k: (_ for _ in ()).throw(TransferFailed("failure")))
        with self.assertRaises(playback_outcome.PlaybackUnavailable):
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(tr.transfer.call_count, 14)
        deep.assert_called_once()

    def test_final_error_uses_deep_partial_status(self):
        for partial, code in ((True, "search_incomplete"), (False, "source_unavailable")):
            with self.subTest(partial=partial):
                self.stack.close()
                self.playback(report(), report(partial=partial))
                with self.assertRaises(playback_outcome.PlaybackUnavailable) as failed:
                    playback_resolution.resolve_once(self.runtime._plan(), self.work)
                self.assertEqual(failed.exception.code, code)

    def test_season_level_year_and_share_title(self):
        context = WorkContext("样例 (2025)", 2, 0)
        self.assertFalse(source_identity._year_conflict("样例 S02 (2026)", context))
        self.assertTrue(source_identity.label_identity("样例 S02 (2026)", context, parent=True).matched)
        self.assertTrue(source_identity._share_title_trusted("样例 S02 (2026)", context))
        self.assertFalse(source_identity._share_title_trusted("样例 S01 (2025)", context))
        self.assertTrue(source_identity._year_conflict("样例 (2026)", context))
        self.assertTrue(source_identity._year_conflict("样例 (2026)", WorkContext("样例 (2025)", 0, 0)))
        self.assertTrue(source_identity._year_conflict("样例 S02 真人版 (2026)", context))

    def test_harmless_tags_and_conflicting_editions(self):
        for tag in "夸克网盘 网盘 高帧率 杜比 中字 中英双字 中英字幕 简繁 繁简 简中 繁中 内封 内嵌 外挂 国语 粤语 双语 国粤双语 帧率版".split():
            with self.subTest(tag=tag):
                self.assertEqual(strip_neutral_decorations(f"【{tag}】样例"), "样例")
        for tag in ("杜比真人版", "国语番外", "中英字幕2026", "网盘S02"):
            self.assertEqual(strip_neutral_decorations(f"【{tag}】样例"), f"【{tag}】样例")

    def portal(self, initial):
        work = dict(item=dict(cat=self.work.cat, title="样例", media_type="tv", year="2025"),
                    folder=self.work.title, season=2, episode=1, seasons=[], variant="")
        self.mock(sources, "_work", return_value=work)
        self.mock(sources, "_aliases", return_value=())
        self.mock(db, "get_locked_4k_share", return_value=("", False, ""))
        self.mock(db, "find_done_transfer", return_value=None)
        self.mock(source_selection, "preference", return_value=None)
        self.mock(source_selection, "season_candidates", return_value=[])
        self.mock(sources.search_ai, "is_available", return_value=False)
        self.mock(sources, "_cached_evidence", return_value={})
        self.mock(sources, "_candidate_ready", return_value=True)
        self.mock(search, "matches_kind", return_value=True)
        self.mock(source_selection, "score_candidate", return_value=100)
        self.mock(search, "search_report", return_value=initial)
        return work

    def test_portal_explicit_deep_and_flags(self):
        self.portal(report(candidate()))
        deep = self.mock(search, "search_report_with_deep", return_value=report(candidate("deep")))
        result = sources.source_search({"deep": True})
        deep.assert_called_once()
        self.assertTrue(result["deep_searched"])
        self.assertFalse(result["can_deep_search"])
        self.assertEqual(result["candidates"][0]["share_url"], candidate("deep").share_url)

    def test_saved_shortcut_issues_exact_work_handle_without_search_or_ai(self):
        work = self.portal(report())
        work["variant"] = "hdr"
        saved = {"remote_path": "/fixture.mkv"}
        db.find_done_transfer.return_value = saved
        check = self.mock(self.runtime.backend, "remote_still_exists", return_value=True)
        deep = self.mock(search, "search_report_with_deep")
        payload = {"id": 42, "media_type": "tv", "prefer_saved": True}
        self.assertTrue(cinema_api._valid_payload("sources", payload))
        for value in (1, "true", None):
            self.assertFalse(cinema_api._valid_payload("sources", dict(payload, prefer_saved=value)))
        result = sources.source_search(payload, remote_exists=self.runtime.backend.remote_still_exists)
        db.find_done_transfer.assert_called_once_with("国产剧集", work["folder"], 2, 1, variant="hdr")
        check.assert_called_once_with(saved)
        search.search_report.assert_not_called()
        deep.assert_not_called()
        sources.search_ai.is_available.assert_not_called()
        source, = result["candidates"]
        self.assertTrue(source["reuse_saved"])
        self.assertEqual(sources._recall(sources._candidates, source["token"]),
                         {"work": work, "candidate": None})
        for field, value in dict(saved=True, queries=[], nodes=[], partial=False, cached=True,
                                 can_deep_search=True, batch_inspect_available=False).items():
            self.assertEqual(result[field], value)

    def test_missing_and_unconfirmed_saved_files_fall_back_without_reselecting_them(self):
        self.portal(report(candidate()))
        db.find_done_transfer.return_value = {"remote_path": "/fixture.mkv"}
        self.mock(self.runtime.backend, "remote_still_exists", side_effect=[False, None, RuntimeError()])
        for _ in range(3):
            result = sources.source_search({"prefer_saved": True}, remote_exists=self.runtime.backend.remote_still_exists)
            self.assertFalse(result["saved"])
            self.assertTrue(result["saved_unconfirmed"])
            self.assertEqual(result["candidates"][0]["share_url"], candidate().share_url)
        self.assertEqual(search.search_report.call_count, 3)

    def test_manual_search_preserves_saved_and_only_deepens_on_request(self):
        self.portal(report())
        db.find_done_transfer.return_value = {"remote_path": "/fixture.mkv"}
        check = self.mock(self.runtime.backend, "remote_still_exists")
        deep = self.mock(search, "search_report_with_deep", return_value=report(candidate()))
        result = sources.source_search({})
        self.assertTrue(result["can_deep_search"])
        self.assertTrue(result["candidates"][0]["reuse_saved"])
        self.assertEqual(search.search_report.call_args.kwargs["deadline_seconds"], 7.5)
        deep.assert_not_called()
        result = sources.source_search({"deep": True, "prefer_saved": True}, remote_exists=self.runtime.backend.remote_still_exists)
        self.assertEqual(len(result["candidates"]), 2)
        check.assert_not_called()
        deep.assert_called_once()

    def test_portal_empty_filtered_results_auto_deep(self):
        self.portal(report(candidate()))
        self.mock(source_selection, "score_candidate", side_effect=[0, 100])
        self.mock(sources, "_looks_plausible_ambiguous", return_value=False)
        deep = self.mock(search, "search_report_with_deep", return_value=report(candidate("deep")))
        self.assertTrue(sources.source_search({})["deep_searched"])
        deep.assert_called_once()

    def test_portal_valid_fast_result_advertises_deep(self):
        self.portal(report(candidate()))
        deep = self.mock(search, "search_report_with_deep")
        result = sources.source_search({})
        self.assertFalse(result["deep_searched"])
        self.assertTrue(result["can_deep_search"])
        deep.assert_not_called()

    def test_portal_deep_exception_preserves_fast_candidates(self):
        self.portal(report(candidate()))
        self.mock(search, "search_report_with_deep", side_effect=OSError("offline"))
        result = sources.source_search({"deep": True})
        self.assertTrue(result["partial"])
        self.assertTrue(result["deep_searched"])
        self.assertFalse(result["can_deep_search"])
        self.assertEqual(len(result["candidates"]), 1)

    def test_portal_disallowed_search_does_not_offer_deep(self):
        self.portal({**report(), "configured": False})
        deep = self.mock(search, "search_report_with_deep")
        result = sources.source_search({"deep": True})
        self.assertFalse(result["can_deep_search"])
        self.assertFalse(result["deep_searched"])
        deep.assert_not_called()

    def test_sources_deep_strict_boolean(self):
        base = dict(id=42, media_type="tv", season=2, episode=1)
        for value in (True, False):
            self.assertTrue(cinema_api._valid_payload("sources", {**base, "deep": value}))
        for value in (0, 1, "true", None, [], {}):
            self.assertFalse(cinema_api._valid_payload("sources", {**base, "deep": value}))

    def test_inspection_forwards_share_title_to_both_selectors(self):
        work = self.portal(report())
        tr = Mock()
        tr.inspect_share_video.return_value = tr.select_share_video.return_value = dict(
            name="01.mkv", size=1024, fid="one")
        tr.resolve_share.return_value = ("token", "id", [])
        self.mock(sources, "_share_service", return_value=tr)
        self.mock(sources, "_source_context", return_value=WorkContext(self.work.title, 2, 1))
        self.stack.enter_context(patch("quark_vod.infrastructure.drives.runtime.require_active"))
        sources._inspect(dict(work=work, candidate=candidate(), selected_fid="one"))
        for method in (tr.inspect_share_video, tr.select_share_video):
            self.assertEqual(method.call_args.kwargs["share_title"], candidate().name)

    def test_gateway_resolve_and_replace_forward_bounded_title(self):
        work = self.portal(report())
        row = candidate()
        row.name = "样" * 300
        self.mock(gateway.config, "get_admin_token", return_value="synthetic-token")
        response = Mock()
        response.read.return_value = b'{"ok":true}'
        opened = self.mock(gateway.api_http, "urlopen")
        opened.return_value.__enter__.return_value = response
        for replace in (False, True):
            gateway._core_resolve(dict(work=work, candidate=row), replace=replace)
            payload = json.loads(opened.call_args.args[0].data)
            self.assertEqual(payload["share_title"], "样" * 256)

    def test_admin_share_title_validation_and_resolve_forwarding(self):
        base = dict(cat=self.work.cat, title=self.work.title, season=2, episode=1,
                    share_url=candidate().share_url)
        for value in (123, None, "x" * 257, "bad\n", "bad\x00", "bad\x7f", "bad\x85"):
            with self.assertRaises(ValidationError):
                transfer_admin_api.ResolveRequest(**base, share_title=value)
        request = transfer_admin_api.ResolveRequest(**base, share_title=candidate().name)
        tr = Mock()
        tr.transfer.return_value = (1, "/video")
        self.mock(transfer_admin_api, "require_drive_id")
        self.mock(transfer_admin_api.TransferService, "for_share", return_value=tr)
        self.mock(self.runtime.backend, "get_openlist", return_value=Mock())
        self.mock(self.runtime.backend, "get_transfer", return_value=tr)
        self.mock(self.runtime, "finish")
        self.mock(db, "get_transfer_by_id", return_value={"status": "done"})
        self.stack.enter_context(patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *a: nullcontext()))
        self.assertTrue(transfer_admin_api.admin_resolve(request, playback=self.runtime)["ok"])
        self.assertEqual(tr.transfer.call_args.kwargs["share_title"], candidate().name)

    def test_deep_search_accepts_remaining_budget_without_changing_default(self):
        first = report()
        call = self.mock(search, "search_report", return_value=report())
        search.search_report_with_deep(self.work.title, first_report=first, force=True, deadline_seconds=15)
        self.assertEqual(call.call_args.kwargs["deadline_seconds"], 15)
        search.search_report_with_deep(self.work.title, first_report=first, force=True)
        self.assertEqual(call.call_args.kwargs["deadline_seconds"], 22)

    def test_four_hints_do_not_skip_unseen_candidates_across_staging_rounds(self):
        rows = list(range(44))
        visited = set()
        for retry in range(5):
            window = source_selection.ScanPosition.for_staging(retry).window(rows, 4)
            self.assertEqual(window[:4], rows[:4])
            self.assertEqual(len(window), 12)
            visited.update(window)
        self.assertEqual(visited, set(rows))

    def test_precomputed_plan_prunes_cache_and_bounds_previews(self):
        from concurrent.futures import Future
        rows = [candidate(f"plan{i}") for i in range(6)]
        self.mock(source_selection, "ranked", return_value=rows)
        self.mock(share_profile, "get_cached_profile", side_effect=lambda url:
                  {"status": "dead"} if url == rows[1].share_url else None)
        self.mock(share_profile, "summarize_profile", return_value={"matched_files": []})
        inspect = self.mock(share_profile, "inspect_share_profile", return_value={})
        quick = self.mock(search, "search_report")
        def immediate(fn, row):
            future = Future()
            future.set_result(fn(row))
            return future
        executor = Mock(submit=Mock(side_effect=immediate))
        slots = Mock(acquire=Mock(return_value=True))
        received, planned = playback_candidates.plan_candidates(
            self.work, self.work.title, (), None, None, {}, Mock(),
            get_openlist=Mock(), driver_for_share=Mock(), candidate_supported=lambda *a: True,
            inspection_executor=executor, inspection_slots=slots, close_database=Mock(),
            precomputed_report=report(*rows), skip_scope_keys={parse_share(rows[0].share_url).scope_key})
        self.assertEqual(planned, rows[2:])
        self.assertEqual(inspect.call_count, 3)
        self.assertEqual(slots.release.call_count, 3)
        self.assertEqual(received["results"], rows)
        quick.assert_not_called()

    def test_four_sticky_packages_are_remembered(self):
        db.close()
        self.addCleanup(db.close)
        self.mock(config, "STATE_DB", new=ROOT.name + "/sticky.db")
        db.init_db()
        for ep in range(1, 5):
            db.save_source_audit(self.work.cat, self.work.title, 2, ep, 1, 1,
                                 candidate(f"package{ep}").share_url, "样例 S02", "valid_4k")
        rows = db.get_season_sticky_shares(self.work.cat, self.work.title, 2)
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(source_selection.season_candidates(
            self.work.cat, self.work.title, 2, "", None)), 4)

    def test_audit_two_packages_binds_only_each_packages_exact_episodes(self):
        from quark_vod.engine.transfer.transfer import TransferService
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        db.close()
        self.addCleanup(db.close)
        self.mock(config, "STATE_DB", new=ROOT.name + "/packages.db")
        db.init_db()
        first, second = candidate("packageA"), candidate("packageB")
        db.save_source_audit(*self.work.args, 1, 1, first.share_url, first.name, "selected_file")
        tr = TransferService(QuarkDrive(None))
        files = {
            c.share_url: [dict(file_name=f"样例.S02E{ep:02d}.2160p.mkv",
                              relative_path=f"样例.S02E{ep:02d}.2160p.mkv",
                              size=1024**3, fid=str(ep)) for ep in eps]
            for c, eps in ((first, (1, 2)), (second, (3, 4)))
        }
        self.mock(source_selection, "preference", return_value=None)
        self.mock(strm_manager, "library_search_identity", return_value=(self.work.title, ()))
        self.mock(library_context, "library_work_context",
                  side_effect=lambda cat, title, season, ep, **k: WorkContext(title, season, ep))
        self.mock(source_selection, "share_inventory", side_effect=lambda tr, url, season: files[url])
        self.stack.enter_context(patch("quark_vod.engine.transfer.transfer.TransferService.for_share", return_value=tr))
        self.mock(source_selection.ShareInspection, "for_share", return_value=tr)
        self.stack.enter_context(patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *a: nullcontext()))
        self.mock(search, "search_report", return_value=report(second))
        self.mock(source_selection, "ranked", return_value=[second])
        deep = self.mock(search, "search_report_with_deep")
        result = VodAuditor(Mock()).audit_tv_season(
            self.work.cat, self.work.title, 2, [1, 2, 3, 4], force=True)
        self.assertTrue(result[0])
        deep.assert_not_called()
        for ep in range(1, 5):
            row = db.get_source_audit(self.work.cat, self.work.title, 2, ep)
            self.assertTrue(row["has_quark_source"])
            self.assertEqual(row["best_share_url"], first.share_url if ep <= 2 else second.share_url)
        evidence = source_selection.inspect_candidates(
            cat=self.work.cat, title=self.work.title, season=2, episodes=[1, 2, 3, 4],
            aliases=(), report=report(second),
            factory=lambda: Mock(), preferred=tr)
        self.assertTrue(evidence["covered"])
        self.assertEqual({ep: row["share_url"] for ep, row in evidence["found"].items()},
                         {ep: first.share_url if ep <= 2 else second.share_url for ep in range(1, 5)})

    def test_playback_two_packages_cover_all_episodes_without_search(self):
        first, second = candidate("packageA"), candidate("packageB")
        for ep in range(1, 5):
            with self.subTest(episode=ep):
                self.stack.close()
                self.work = Work(self.work.cat, self.work.title, 2, ep)
                tr, quick, deep = self.playback(report(), report())
                self.mock(source_selection, "season_candidates", return_value=[first, second])
                self.mock(share_profile, "get_cached_profile",
                          side_effect=lambda url: {"status": "ok", "truncated": False, "url": url})
                self.mock(share_profile, "summarize_profile", side_effect=lambda profile, **k: {
                    "resolution_state": "matched" if profile["url"] == (
                        first.share_url if ep <= 2 else second.share_url) else "missing"})
                self.mock(db, "save_source_audit")
                playback_resolution.resolve_once(self.runtime._plan(), self.work)
                self.assertEqual(tr.transfer.call_args.args[-1],
                                 first.share_url if ep <= 2 else second.share_url)
                tr.transfer.assert_called_once()
                quick.assert_not_called()
                deep.assert_not_called()

    def test_fourth_sticky_package_can_play(self):
        rows = [candidate(f"package{i}") for i in range(4)]
        def save(*args, **kwargs):
            if args[-1] != rows[3].share_url:
                raise TransferFailed("missing episode")
            return 1, "/video"
        tr, quick, deep = self.playback(report(), report(), save)
        self.mock(source_selection, "season_candidates", return_value=rows)
        self.mock(db, "save_source_audit")
        playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(tr.transfer.call_count, 4)
        quick.assert_not_called()
        deep.assert_not_called()

    def test_remember_low_quality_fill_preserves_high_quality_primary(self):
        from quark_vod.infrastructure.http.request_context import request_context as _request_context
        self.mock(config, "DATA_DIR", new=ROOT.name + "/quality")
        self.mock(db, "is_dead_source", return_value=False)
        primary, fill = candidate("primary"), candidate("fill")
        pref = season_preferences.save_season_preference(
            cat=self.work.cat, title=self.work.title, season=2, share_url=primary.share_url,
            preferred_tier="4k", source="auto")
        self.mock(_request_context, "last_selected_video", new={
            "name": "样例.S02E03.1080p.mkv", "path": "样例/S02/1080p/样例.S02E03.1080p.mkv"},
            create=True)
        playback_candidates.remember_selection(self.work, fill, "/1080p.mkv", pref,
                                                self.work.title, (), None, {})
        stored = season_preferences.get_season_preference(self.work.cat, self.work.title, 2)
        self.assertEqual(stored["share_url"], primary.share_url)
        self.assertEqual(stored["preferred_tier"], "4k")


if __name__ == "__main__":
    unittest.main()
