"""Track A integration tests, using only temporary state and synthetic drive objects."""

from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.automation import automation_events
from quark_vod.workers.cleanup import cleanup
from quark_vod import cli
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db, lock_maintenance
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.drives import drive_owners
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.workers.maintenance import quark_owner_backfill as backfill
from quark_vod.api.admin import transfer_admin_api as api
from quark_vod.workers.automation import airing_chase as child, daily_update_and_prune as daily
from quark_vod.application.automation import episode_artwork, vod_automation as vod
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady


class IsolatedState(unittest.TestCase):
    def setUp(self):
        db.close()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="track-a-")))
        self.library = self.root / "cinema"
        self.state = self.root / "state.db"
        self.jellyfin = self.root / "jellyfin.db"
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.enterContext(patch.multiple(
            config, DATA_DIR=str(self.root), STATE_DB=str(self.state), CINEMA2_DIR=str(self.library),
            JELLYFIN2_DB=str(self.jellyfin), VOD_JELLYFIN_ENABLED=False, VOD_MAINTENANCE_ENABLED=False,
        ))
        self.enterContext(patch.multiple(
            daily, DATA_DIR=str(self.root), CINEMA2=str(self.library), JF_DB=str(self.jellyfin),
            QUARK_DB=str(self.state),
        ))
        self.mock(config, "get_quark_cookie", "__uid=offline-fixture")
        self.mock(daily, "log")
        self.mock(vod, "notify")
        self.con = db.init_db()
        self.addCleanup(db.close)

    def mock(self, module, name, value=None, **kwargs):
        return self.enterContext(patch.object(module, name, return_value=value, **kwargs))

    def cli_json(self, *args, status=0):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(list(args)), status, output.getvalue())
        return json.loads(output.getvalue())

    def invalid_cli(self, *args):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            cli.main(list(args))
        self.assertEqual(stopped.exception.code, 2)


class PinTests(IsolatedState):
    cat = "剧集"

    def insert(self, title, reason="manual", cat=None):
        with self.con:
            return self.con.execute("""
                INSERT INTO user_pinned(cat,title,reason,pinned_at) VALUES(?,?,?,?)
            """, (cat or self.cat, title, reason, db.now())).lastrowid

    def unpin(self, *, code=None, **fields):
        result = api.admin_lifecycle_update(api.LifecycleRequest(action="unpin", **fields))
        if not code:
            self.assertEqual(result, {"ok": True})
            return
        self.assertEqual(result.status_code, 409)
        self.assertEqual(json.loads(result.body)["code"], code)

    def test_malformed_record_ids_and_empty_normalized_titles_cannot_change_protection(self):
        first = self.insert("保留")
        for bad in (True, False, 1.0, "1.0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                api.LifecycleRequest(action="unpin", id=bad)
        for title in ("（2026）", " (2026) "):
            result = api.admin_lifecycle_update(api.LifecycleRequest(action="pin", cat=self.cat, title=title))
            self.assertEqual(result.status_code, 422)
            self.assertEqual(json.loads(result.body)["code"], "invalid_title")
        self.assertEqual([row["id"] for row in api.admin_lifecycle()["pins"]], [first])
        self.unpin(id=str(first))

    def test_explicit_id_and_optional_identity_are_checked_together(self):
        pin = self.insert("星河")
        ova = self.insert("星河 (OVA)")
        hidden = self.insert("历史标记", "played")
        rows = api.admin_lifecycle()["pins"]
        self.assertEqual({r["id"] for r in rows}, {pin, ova})
        self.assertEqual(set(rows[0]), {"id", "cat", "title", "reason", "pinned_at"})
        for fields in (dict(id=hidden), dict(id=999), dict(id=pin, cat="电影"),
                       dict(id=pin, title="其他作品")):
            self.unpin(code="lifecycle_changed", **fields)
        self.unpin(id=ova, cat=self.cat, title="星河 (ova)（2027）")
        self.unpin(id=ova, code="lifecycle_changed")
        self.unpin(id=pin)
        self.assertEqual(api.admin_lifecycle()["pins"], [])
        self.assertEqual(self.con.execute("SELECT id FROM user_pinned").fetchone()[0], hidden)

    def test_legacy_exact_then_stripped_then_unique_normalized_match(self):
        self.insert("星河")
        self.insert("星河 (OVA)")
        self.insert("星河 (OVA) (2026)")
        self.unpin(cat=self.cat, title="星河 (OVA) (2026)")
        self.assertEqual(len(api.admin_lifecycle()["pins"]), 2)
        self.unpin(cat=self.cat, title="星河 (OVA)（2026）")
        self.unpin(cat=self.cat, title="星河 (ova)", code="lifecycle_changed")
        self.assertEqual([row["title"] for row in api.admin_lifecycle()["pins"]], ["星河"])
        self.insert("星河 (OVA)")
        self.unpin(cat=self.cat, title="星河 (ova)")
        self.unpin(cat=self.cat, title="星河")
        self.unpin(cat=self.cat, title="星河", code="lifecycle_changed")

    def test_same_title_different_years_or_categories_do_not_cascade(self):
        first = self.insert("星河 (2020)")
        self.insert("星河 (2026)")
        other = self.insert("星河", cat="电影")
        self.unpin(cat=self.cat, title="星河", code="ambiguous_pin_match")
        self.unpin(cat=self.cat, title="星河（2026）")
        self.assertEqual({p["id"] for p in api.admin_lifecycle()["pins"]}, {first, other})

    def test_subscription_guard_covers_all_active_seasons_and_retired_rows(self):
        for season in (1, 2):
            db.upsert_airing_calendar(10, self.cat, "星河？ (2026)", season, "2026-02-01",
                                      is_user_watching=True, pin_subscription=True)
        pin, = api.admin_lifecycle()["pins"]
        self.unpin(id=pin["id"], code="pin_protected_by_subscription")
        db.unsubscribe_season(10, self.cat, "星河? (2026)", 1)
        self.unpin(cat=self.cat, title="星河?", code="pin_protected_by_subscription")
        db.unsubscribe_season(10, self.cat, "星河? (2026)", 2)
        self.assertFalse(db.is_pinned("星河?", self.cat))
        retired = self.insert("星河?", "subscribed")
        db.upsert_airing_calendar(10, self.cat, "星河？ (2026)", 2, "9999-12-31", is_user_watching=True)
        self.unpin(id=retired)

    def test_global_subscription_pin_is_shared_until_last_matching_category_unsubscribes(self):
        pin = self.insert("星河", "subscribed")
        with self.con:
            self.con.execute("UPDATE user_pinned SET cat='' WHERE id=?", (pin,))
        for key, cat in enumerate(("剧集", "综艺"), 1):
            db.upsert_airing_calendar(key, cat, "星河 (2026)", 1, "2099-01-01", is_user_watching=True)
        for key, cat in enumerate(("剧集", "综艺"), 1):
            self.unpin(id=pin, code="pin_protected_by_subscription")
            db.unsubscribe_season(key, cat, "星河 (2026)", 1)
        self.assertFalse(api.admin_lifecycle()["pins"])

    def test_subscription_date_distinguishes_remakes_in_pin_list_and_calendar(self):
        old = self.insert("星河 (2020)", "subscribed")
        db.upsert_airing_calendar(10, self.cat, "星河 (2026)", 1, "2099-01-01",
                                  is_user_watching=True, pin_subscription=True)
        self.unpin(id=old)
        self.assertFalse(db.is_pinned("星河 (2020)", self.cat))
        self.assertFalse(db.get_all_pinned_titles().matches("星河 (2020)", self.cat))
        self.assertTrue(db.is_pinned("星河", self.cat))
        other = self.insert("星河 (2010)", "subscribed")
        db.unsubscribe_season(10, self.cat, "星河 (2026)", 1)
        self.assertEqual([row["id"] for row in api.admin_lifecycle()["pins"]], [other])

    def test_manual_pin_removal_preserves_calendar_even_without_a_pin_row(self):
        manual = self.insert("星河")
        db.upsert_airing_calendar(10, self.cat, "星河 (2026)", 1, "2026-02-01",
                                  is_user_watching=True, pin_subscription=True)
        self.unpin(id=manual)
        self.assertEqual(api.admin_lifecycle()["pins"], [])
        self.assertTrue(db.is_pinned("星河 (2026)", self.cat))
        self.assertTrue(cleanup.protected_title("星河 (2026)", db.get_all_pinned_titles(), self.cat))
        self.assertFalse(db.is_pinned("星河", "电影"))
        db.unsubscribe_season(10, self.cat, "星河 (2026)", 1)
        self.assertFalse(db.is_pinned("星河"))

    def test_snapshot_and_workbench_check_the_category_of_each_transfer(self):
        from quark_vod.application.library import workbench_operations

        title = "同名 (2026)"
        self.insert("同名")
        for cat in ("电影", self.cat):
            history.seed(cat, title, 0, 0, status="done")
        rows = api.admin_lifecycle()["protected"]
        self.assertEqual([row["cat"] for row in rows if "pinned" in row["protections"]], [self.cat])

        from quark_vod.infrastructure.library import protection
        self.mock(protection, "get_protected_titles", db.get_all_pinned_titles())
        movie = dict(cat="电影", title=title, season=0, episode=0, variant="")
        workbench_operations._protected([movie])
        with self.assertRaises(coordination.Busy):
            workbench_operations._protected([dict(movie, cat=self.cat)])

    def test_automatic_history_and_watching_have_one_protection_policy(self):
        with sqlite3.connect(self.jellyfin) as jf:
            jf.executescript("""
                CREATE TABLE BaseItems(Id TEXT, Type TEXT, Name TEXT, SeriesName TEXT);
                CREATE TABLE UserData(ItemId TEXT, IsFavorite INTEGER, PlaybackPositionTicks INTEGER, Played INTEGER);
                INSERT INTO BaseItems VALUES('1','Movie','收藏电影',NULL);
                INSERT INTO UserData VALUES('1',1,0,0);
            """)
        for ident, reason in enumerate(("preheated", "manual_add", "played"), 1):
            title = f"剧名{ident} (2026)"
            db.pin_item(self.cat, title, reason)
            self.unpin(cat=self.cat, title=title, code="lifecycle_changed")
            for watching in (False, True, False):
                db.upsert_airing_calendar(ident, self.cat, title, 1, "2026-01-01",
                                          is_user_watching=watching)
                self.assertEqual(db.is_pinned(title, self.cat), watching)
                for view in (cleanup.get_protected_titles(self.jellyfin), daily.get_protected_titles()):
                    self.assertTrue(cleanup.protected_title("收藏电影", view))
                    self.assertEqual(cleanup.protected_title(title, view, self.cat), watching)
                    self.assertFalse(cleanup.protected_title(title, view, "电影"))
        self.assertFalse(api.admin_lifecycle()["pins"])


class QuotaTests(IsolatedState):
    def pending(self, name, order, reason=None):
        folder = self.library / "电影" / name
        folder.mkdir(parents=True)
        entry = folder / "main.strm"
        self.assertTrue(tm.add_pending_strm(str(entry), "电影", name, 0, 0))
        db.save_strm_map("电影", name, 0, 0, str(entry))
        os.utime(folder, (order, order))
        if reason:
            db.pin_item("电影", name, reason)
        return entry

    def test_quota_skips_late_pin_and_replaces_it_with_next_removable_work(self):
        a = self.pending("A (2026)", 1)
        b = self.pending("B (2026)", 2, "preheated")
        c = self.pending("C (2026)", 3, "manual_add")
        d = self.pending("D (2026)", 4, "manual")
        e = self.pending("E (2026)", 5)
        snapshot = db.get_all_pinned_titles()
        db.pin_item("电影", a.parent.name, "manual")
        removed = daily.prune_category("电影", snapshot, limit=3, current_year=2026)
        self.assertEqual(removed, 2)
        self.assertEqual([p.exists() for p in (a, b, c, d, e)], [True, False, False, True, True])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM strm_map").fetchone()[0], 3)

    def test_vetoed_old_work_still_counts_towards_quota(self):
        old = self.pending("旧片 (2010)", 1)
        recent = self.pending("新片 (2026)", 2)
        history.seed("电影", old.parent.name, 0, 0, status="pending")
        self.assertEqual(daily.prune_category("电影", set(), limit=1, current_year=2026), 1)
        self.assertTrue(old.exists())
        self.assertFalse(recent.exists())

    def test_exhaustion_preserves_protected_and_live_entries(self):
        watched = self.pending("在看 (2026)", 1, "played")
        db.upsert_airing_calendar(4, "电影", watched.parent.name, 1, "2026-08-01", is_user_watching=True)
        live = self.pending("已转存 (2026)", 2)
        live.write_text("https://example.invalid/live")
        self.assertEqual(daily.prune_category("电影", set(), limit=0, current_year=2026), 0)
        self.assertTrue(watched.exists() and live.exists())

    def test_quota_keeps_mismatched_placeholders_aliases_and_dangling_mappings(self):
        cat = "电影"
        db.pin_item(cat, "受保护", "manual")
        entries = []
        for i, conflict in enumerate(("url", "map", "both", "variant", "stale", "cat"), start=1):
            title = f"候选{i} (2026)"
            entry = self.pending(title, i)
            entries.append(entry)
            if conflict in ("url", "both", "cat"):
                entry.unlink()
                self.assertTrue(tm.add_pending_strm(
                    str(entry), "其他" if conflict == "cat" else cat,
                    title if conflict == "cat" else "受保护 (2026)", 0, 0,
                ))
            if conflict in ("map", "both"):
                db.save_strm_map(cat, f"其他{i}", 0, 0, str(entry))
            if conflict == "variant":
                db.save_strm_map(cat, title, 0, 0, str(entry), variant="hdr")
            if conflict == "stale":
                db.save_strm_map(cat, "受保护", 0, 0, str(entry.parent / "missing.strm"))
        before = list(self.con.execute("SELECT * FROM strm_map ORDER BY strm_path"))
        self.assertEqual(daily.prune_category(cat, db.get_all_pinned_titles(), limit=0, current_year=2026), 0)
        self.assertTrue(all(entry.is_file() for entry in entries))
        self.assertEqual(list(self.con.execute("SELECT * FROM strm_map ORDER BY strm_path")), before)

    def test_unaired_episode_rechecks_protection_and_exact_pending_file_before_removal(self):
        cat = "国产剧集"

        def future(title):
            show = self.library / cat / title
            season = show / "Season 01"
            season.mkdir(parents=True)
            (show / "tvshow.nfo").write_text("<tvshow><status>Returning Series</status></tvshow>")
            entry = season / "S01E01.strm"
            self.assertTrue(tm.add_pending_strm(str(entry), cat, title, 1, 1))
            db.save_strm_map(cat, title, 1, 1, str(entry))
            entry.with_suffix(".nfo").write_text("<episodedetails><aired>2099-01-01</aired></episodedetails>")
            return entry

        removable = future("普通")
        late_pin = future("订阅")
        live = future("正在转存")
        broken = future("格式错误")
        linked = future("链接")
        wrong_show = future("目录不一致")
        wrong_show.unlink()
        self.assertTrue(tm.add_pending_strm(str(wrong_show), cat, "订阅", 1, 1))
        wrong_map = future("映射冲突")
        db.save_strm_map(cat, "其他引用", 1, 1, str(wrong_map))
        wrong_episode = future("季集冲突")
        wrong_episode.write_text(wrong_episode.read_text().replace("&e=1", "&e=2"))
        wrong_nfo = future("描述冲突")
        wrong_nfo.with_suffix(".nfo").write_text(
            "<episodedetails><episode>3</episode><aired>2099-01-01</aired></episodedetails>"
        )
        os.link(linked, self.root / "shared")
        broken.write_text(broken.read_text().strip() + "&e=2")
        self.mock(daily, "get_protected_titles", db.get_all_pinned_titles())
        db.upsert_airing_calendar(9, cat, "订阅", 1, "2099-01-01", is_user_watching=True)
        history.seed(cat, "正在转存", 1, 1, status="pending")
        self.mock(coordination, "ensure_idle")
        self.assertEqual(daily.prune_unaired_pending_strms(dry_run=True), 1)
        self.assertTrue(removable.exists())
        self.assertEqual(daily.prune_unaired_pending_strms(), 1)
        for path in (wrong_show, wrong_episode, wrong_map, wrong_nfo):
            self.assertTrue(path.exists() and path.with_suffix(".nfo").exists())
        self.assertEqual(db.get_strm_path(cat, "其他引用", 1, 1), str(wrong_map))
        self.assertFalse(removable.exists())
        self.assertIsNone(db.get_strm_path(cat, "普通", 1, 1))
        for entry in (late_pin, live, broken, linked):
            self.assertTrue(entry.exists())
            self.assertTrue(entry.with_suffix(".nfo").exists())
            self.assertEqual(db.get_strm_path(cat, entry.parents[1].name, 1, 1), str(entry))


class ChaseTests(IsolatedState):
    def chase(self, art):
        item = {"id": 4, "name": "甲", "first_air_date": "2020-01-01"}
        detail = dict(item, seasons=[{"season_number": 1}], status="Returning Series")
        db.upsert_airing_calendar(4, "剧集", "甲", 1, "2020-01-01",
                                  is_user_watching=True, metadata={"item": item})

        def publish(row, **kwargs):
            row["artwork"] = {1: {"episode_number": 1}}
            return {"published": 0, "partial": False, "season_complete": False}

        with (
            patch.multiple(config, VOD_JELLYFIN_ENABLED=True, VOD_MAINTENANCE_ENABLED=True),
            patch.object(tm, "read_tmdb_key", return_value="fixture"),
            patch.object(tm, "tmdb_object", return_value=detail),
            patch.object(vod, "publish_staged", side_effect=publish),
            patch.object(episode_artwork, "run", return_value=art) as repair,
            patch.object(vod, "_deliver_airing") as deliver,
        ):
            stats = vod.airing_chase()
        repair.assert_called_once()
        deliver.assert_not_called()
        return stats

    def test_artwork_result_only_affects_overall_success(self):
        for status, errors, partial in (
            ("partial", 0, True), ("deferred", 0, True), ("complete", 1, True),
            ("skipped", 0, False), ("complete", 0, False),
        ):
            with self.subTest(status=status, errors=errors):
                stats = self.chase(dict(status=status, errors=errors, added=8, checked=10))
                self.assertIs(stats["partial"], partial)
                self.assertEqual((stats["added"], stats["checked"], stats["errors"]), (0, 1, 0))
                self.assertEqual(self.con.execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 0)

    def test_artwork_only_failure_exits_nonzero_and_keeps_episode_totals(self):
        stats = self.chase(dict(status="partial", errors=1, added=5, checked=7))
        self.mock(child, "airing_chase", stats)
        events = self.mock(automation_events, "emit")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(child.main(), 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "partial")
        self.assertEqual(events.call_args_list[0].args[0]["changed"], 5)
        self.assertEqual(events.call_args.args[0]["result"],
                         {"status": "partial", "count": 1, "changed": 0, "failed": 0})


class DailyStageTests(IsolatedState):
    def setUp(self):
        super().setUp()
        self.path = self.root / "tmdb_populate_state.json"

    def child(self, code, state=None):
        def launch(cmd, *, check, timeout):
            self.assertFalse(check)
            self.assertEqual(timeout, 3600)
            if state is not None:
                self.path.write_text(json.dumps(state) if isinstance(state, dict) else state)
            return subprocess.CompletedProcess(cmd, code)

        return patch.object(daily.subprocess, "run", side_effect=launch)

    def test_partial_exit_retains_only_numeric_stage_metrics(self):
        state = dict(status="partial", last_new=74, last_eps=155, error_count=3,
                     categories={"甲": {"new": 34, "skipped": 9}, "乙": {"new": 40, "skipped": 1}},
                     errors=["private.invalid"], category_cursors={"private": 1})
        self.mock(daily, "run_pruning", 0)
        self.mock(daily, "run_inline_cleanup", {"complete": True})
        self.mock(daily, "precheck_newly_added")
        self.mock(daily, "refresh_jellyfin", True)
        self.mock(daily, "clean_orphan_people")
        self.mock(daily, "run_vod_canary_test", {"sampled": 1, "readable": 1})
        self.mock(vod, "run_staging", {})
        self.mock(vod, "airing_chase", {})
        self.mock(vod, "retire_ghosts", {})
        self.mock(episode_artwork, "run", {})
        self.mock(automation_events, "emit")
        self.enterContext(patch("quark_vod.application.automation.notifier.notify"))
        with self.child(1, state), patch.object(sys, "argv", ["daily", "--fresh"]):
            self.assertEqual(daily.main(), 1)
        raw = (self.root / private.DAILY_REPORT).read_text()
        self.assertNotIn("private", raw)
        entry = next(stage for stage in json.loads(raw)["stages"] if stage["name"] == "tmdb")
        self.assertEqual((entry["status"], entry["error_code"]), ("unconfirmed", "stage_incomplete"))
        self.assertEqual(entry["result"], dict(checked=84, published=74, episodes_added=155,
                                               errors=3, partial=True, status="partial"))
        summary = daily._stage_summary(entry)
        self.assertEqual((summary["changed"], summary["failed"]), (74, 3))

    def test_crash_remains_an_exception_and_zero_exit_respects_state(self):
        for code in (2, -9):
            with self.child(code), self.assertRaises(subprocess.CalledProcessError) as caught:
                daily.run_update()
            self.assertEqual(caught.exception.returncode, code)
        with self.child(0, dict(status="complete", total_new=2, total_skip=5, last_new=2)):
            result = daily.run_update()
            self.assertFalse(result["partial"])
            self.assertEqual(result["checked"], 7)
        with self.child(0, dict(status="partial", error_count=2)):
            self.assertTrue(daily.run_update()["partial"])

    def test_current_category_counts_take_precedence_over_stale_totals(self):
        state = dict(status="complete", total_new=1, total_skip=1, last_new=25,
                     categories={"甲": {"new": 25, "skipped": 10}})
        self.assertEqual(daily._tmdb_result(state, 0)["checked"], 35)
        for counts in ({}, {"new": 25}, {"skipped": 0}, {"new": 3, "skipped": 10}):
            with self.subTest(counts=counts):
                state["categories"]["甲"] = counts
                self.assertTrue(daily._tmdb_result(state, 0)["partial"])

    def test_same_tick_checkpoint_replacement_is_not_a_stale_report(self):
        stamp = db.now()
        self.path.write_text(json.dumps({"status": "complete", "last_new": 999}))
        os.utime(self.path, (stamp, stamp))

        def update(cmd, **kwargs):
            self.path.write_text(json.dumps({"status": "partial", "last_new": 7, "last_eps": 30}))
            os.utime(self.path, (stamp, stamp))
            return subprocess.CompletedProcess(cmd, 1)

        with patch.object(daily.time, "time", return_value=stamp), patch.object(subprocess, "run", update):
            result = daily.run_update()
        self.assertEqual((result["published"], result["episodes_added"], result["errors"]), (7, 30, 1))

    def test_missing_stale_invalid_or_running_checkpoint_never_replays_counts(self):
        for data in (None, "[]", "{", {"status": "running", "last_new": 50},
                     {"status": "partial", "last_new": -80, "error_count": True}):
            with self.child(1, data):
                result = daily.run_update()
            self.assertTrue(result["partial"])
            self.assertEqual((result["published"], result["errors"]), (0, 1))
        self.path.write_text(json.dumps({"status": "complete", "last_new": 70}))
        with self.child(1):
            self.assertEqual(daily.run_update()["published"], 0)
        self.path.unlink()
        self.path.symlink_to(self.state)
        with self.child(0):
            result = daily.run_update()
            self.assertTrue(result["partial"])
            self.assertEqual(result["published"], 0)

    def test_exit_zero_needs_current_valid_completion_to_allow_resume(self):
        for data in (None, "[]", "{", {"status": "running"}, {"status": "partial"},
                     {"status": "complete"}, {"status": "complete", "last_new": -1},
                     {"status": "complete", "last_new": 2, "error_count": True},
                     {"status": "complete", "categories": {"甲": {"skipped": "unknown"}}},
                     {"status": "complete", "error_count": 2}):
            with self.subTest(data=data), self.child(0, data):
                result = daily.run_update()
                self.assertTrue(result["partial"])
                self.assertEqual(result["status"], "partial")
                self.assertGreaterEqual(result["errors"], 1)


class StagingTests(IsolatedState):
    def add(self, key, release, *, year="2027", kind="movie", due=1, popularity=0):
        return db.upsert_staging_media(
            key, "作品", f"测试{key} ({year})", year, kind, popularity=popularity,
            release_date=release, next_check_at=due, metadata={"needs_tmdb_refresh": True},
        )

    def test_far_future_movie_never_searches_or_consumes_retry_budget(self):
        release = (dt.date.today() + dt.timedelta(days=120)).isoformat()
        self.add(1, release)
        row = db.update_staging_media(1, "movie", retry_count=6)
        now = db.now()
        with (
            patch.object(vod.time, "time", return_value=now),
            patch.object(vod, "gate_media") as gate,
            patch.object(tm, "read_tmdb_key") as key,
        ):
            result = vod.run_staging(limit=1)
        gate.assert_not_called()
        key.assert_not_called()
        self.assertEqual(result["deferred_unreleased"], 1)
        self.assertEqual((result["published"], result["errors"]), (0, 0))
        after, = db.list_staging_media()
        self.assertEqual(after["next_check_at"], now + 14 * 86400)
        self.assertEqual(after["retry_count"], row["retry_count"])
        self.assertEqual(after["metadata"], row["metadata"])

    def test_calendar_boundaries_and_strict_iso_dates(self):
        row = self.add(1, "2027-02-01")
        today = dt.date(2026, 12, 21)
        now = int(dt.datetime.combine(today, dt.time(12)).timestamp())

        def until(release, year="2027"):
            return vod._future_release_defer_until(dict(row, release_date=release, year=year), now, today)

        self.assertEqual(until("2027-02-01"), now + 14 * 86400)
        self.assertEqual(until(""), int(dt.datetime(2026, 12, 25).timestamp()))
        self.assertEqual(until("2026-12-29"), now + 86400)
        for malformed in ("2026-12-28", "2026-12-12", "2027-02-31", "20270101", "2027-W02-1", "2027-01"):
            self.assertIsNone(until(malformed))
        self.assertIsNone(until("", "2026"))
        self.assertIsNone(until("", "20xx"))

    def test_future_priority_keeps_user_choices_and_automatic_markers_distinct(self):
        release = (dt.date.today() + dt.timedelta(days=60)).isoformat()
        row = self.add(1, release, kind="tv", popularity=500)
        self.add(2, "", year=str(dt.date.today().year + 2), due=2)
        self.add(3, "2020-01-01", due=3)
        db.pin_item("作品", row["title"], "played")
        self.assertEqual([r["tmdb_id"] for r in db.list_due_staging_media(db.now(), 3)], [3, 1, 2])
        db.upsert_airing_calendar(1, "作品", "历史别名", 1, release, is_user_watching=True)
        self.assertIsNone(vod._future_release_defer_until(row, db.now()))
        self.assertEqual(db.list_due_staging_media(db.now(), 1)[0]["tmdb_id"], 1)
        db.unsubscribe_season(1, "作品", "历史别名", 1)
        db.pin_item("", row["title"], "manual")
        self.assertIsNone(vod._future_release_defer_until(row, db.now()))

    def test_new_detail_can_defer_before_season_load(self):
        row = self.add(1, "", year="", kind="tv")
        detail = dict(id=1, first_air_date=(dt.date.today() + dt.timedelta(days=35)).isoformat(),
                      seasons=[{"season_number": 1}])
        self.mock(tm, "read_tmdb_key", "fixture")
        fetch = self.mock(tm, "tmdb_object", detail)
        result = vod.publish_staged(row)
        self.assertEqual(result, dict(published=0, partial=False, season_complete=False,
                                      deferred_unreleased=True, reasons=[]))
        fetch.assert_called_once()
        saved, = db.list_staging_media()
        self.assertEqual(saved["release_date"], detail["first_air_date"])
        self.assertEqual(saved["retry_count"], 0)

    def test_daily_discovery_does_not_search_or_reschedule_sleeping_movies(self):
        now = db.now()
        release = (dt.date.today() + dt.timedelta(days=90)).isoformat()
        item = dict(id=1, title="新作")
        detail = dict(item, release_date=release)
        probe = self.mock(vod, "source_evidence", {"found": {}, "complete": True})

        def discover():
            return vod.gate_media(item, detail, "电影", "新作", "movie", {0: [0]})

        with patch.object(vod.time, "time", return_value=now):
            self.assertFalse(any(discover()[0].values()))
        with patch.object(vod.time, "time", return_value=now + 86400):
            discover()
        probe.assert_not_called()
        saved, = db.list_staging_media()
        self.assertEqual(saved["release_date"], release)
        self.assertEqual(saved["next_check_at"], now + 14 * 86400)
        db.pin_item("电影", "新作", "manual")
        discover()
        probe.assert_called_once()

    def test_queue_only_demotes_dates_that_are_eligible_for_deferral(self):
        now = int(dt.datetime(2026, 12, 27, 12).timestamp())
        self.add(1, "2027-02-31", due=1)
        self.add(2, "", year="2027", due=2)
        self.add(3, "2026-05-01", due=3)
        self.add(4, "2027-12-01", due=0, popularity=99)
        self.assertEqual([row["tmdb_id"] for row in db.list_due_staging_media(now, 4)], [1, 2, 3, 4])


class CoordinationTests(IsolatedState):
    def setUp(self):
        super().setUp()
        self.locks = self.root / "locks"

    def lock_path(self, name):
        return self.locks / (hashlib.sha256(name.encode()).hexdigest() + ".lock")

    def test_wait_is_bounded_and_only_covers_lease_acquisition(self):
        held = threading.Event()
        release = threading.Event()

        def reader():
            with coordination.playback_lease():
                held.set()
                release.wait(3)

        thread = threading.Thread(target=reader)
        thread.start()
        try:
            self.assertTrue(held.wait(2))
            with self.assertRaises(coordination.Busy), coordination.maintenance_window():
                self.fail("maintenance cannot overlap a playback reader")
            with self.assertRaises(coordination.Busy), coordination.maintenance_window(timeout=0.01):
                self.fail("the deadline cannot override a reader")
            idle = self.mock(coordination, "ensure_idle")
            self.mock(daily, "get_protected_titles", set())
            self.mock(cleanup, "clean_mismatched_short_dramas", 0)
            self.mock(cleanup, "enforce_vod_quota", (0, 0, 0))
            self.mock(cleanup, "run_cleanup", (0, 0, 0))
            self.enterContext(patch("quark_vod.integrations.openlist.openlist_client.OpenListClient"))
            with (
                patch.object(coordination, "file_lock", wraps=coordination.file_lock) as lock,
                patch.object(coordination.time, "sleep", side_effect=lambda _: release.set()),
            ):
                self.assertTrue(daily.run_inline_cleanup()["complete"])
                lock.assert_called_once_with("library", exclusive=True, timeout=30)
            idle.assert_called_once()
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_active_playback_is_immediately_busy_even_with_timeout(self):
        self.jellyfin.touch()
        response = io.BytesIO(b'[{"NowPlayingItem":{"Id":"fixture"}}]')
        with (
            patch.multiple(config, VOD_MAINTENANCE_ENABLED=True, VOD_JELLYFIN_ENABLED=True),
            patch.object(config, "get_jellyfin2_key", return_value="fixture"),
            patch.object(coordination.api_http, "urlopen", return_value=response),
            patch.object(coordination.time, "sleep") as sleep,
            self.assertRaisesRegex(coordination.Busy, "正在播放"),
        ):
            daily.run_inline_cleanup()
        sleep.assert_not_called()

    def test_blocking_lock_inversions_and_nonfinite_waits_fail_before_contention(self):
        key = coordination.work_lock_name("　ＴＶ", "测试　(2026)", 1)
        self.assertEqual(key, coordination.work_lock_name("TV", "测试 (2026)", 1))
        with coordination.strm_write_lock("/fixture"):
            with self.assertRaises(RuntimeError), coordination.file_lock(key, timeout=1):
                self.fail("inverted STRM/work order")
        with coordination.file_lock(key):
            with self.assertRaises(RuntimeError), coordination.playback_lease():
                self.fail("inverted work/library order")
        for invalid in (True, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError), coordination.file_lock(key, timeout=invalid):
                self.fail("invalid timeout")
        with coordination.playback_lease(), coordination.file_lock(key, timeout=1):
            with coordination.playback_lease(), coordination.strm_write_lock("/fixture"):
                pass

    def test_defaults_nested_locks_and_no_unlink_on_unlock(self):
        idle = self.mock(coordination, "ensure_idle")

        @coordination.maintenance
        def bare():
            with coordination.maintenance_window(timeout=1):
                with coordination.file_lock("work:sample"):
                    return self.lock_path("work:sample").stat().st_ino

        inode = bare()
        idle.assert_called_once()
        self.assertEqual(self.lock_path("work:sample").stat().st_ino, inode)
        with coordination.playback_lease(), self.assertRaises(RuntimeError):
            bare()

    def test_lock_pruning_requires_stopped_writers_and_preserves_special_entries(self):
        self.locks.mkdir()
        for name in ("automation:staging", "automation:airing_chase", "episode-artwork"):
            self.lock_path(name).touch()
        orphan = self.lock_path("work:orphan")
        orphan.touch()
        data = self.lock_path("work:nonempty")
        data.write_bytes(b"keep")
        original = self.lock_path("work:original")
        original.touch()
        os.link(original, self.locks / "hardlink.lock")
        (self.lock_path("work:link")).symlink_to(orphan)
        (self.lock_path("work:directory")).mkdir()
        os.mkfifo(self.lock_path("work:fifo"))
        (self.locks / "untouched.log").touch()
        self.invalid_cli("locks", "prune", "--apply")
        self.invalid_cli("locks", "prune", "--apply", "--dry-run", "--writers-stopped")
        with self.assertRaises(ValueError):
            lock_maintenance.prune_lock_files(dry_run=False)
        with coordination.file_lock("work:active"):
            dry = self.cli_json("locks", "prune")
            before = {p.name for p in self.locks.iterdir()}
            self.assertEqual((dry["active"], dry["eligible"], dry["pruned"]), (1, 1, 0))
            self.assertTrue(orphan.exists())
            applied = self.cli_json("locks", "prune", "--apply", "--writers-stopped")
            self.assertEqual((applied["active"], applied["pruned"], applied["errors"]), (1, 1, 0))
            self.assertEqual(applied["kept"], applied["scanned"] - 1)
            self.assertEqual({p.name for p in self.locks.iterdir()}, before - {orphan.name})
            self.assertIn(self.lock_path("library").name, before)
        self.assertTrue(self.lock_path("work:active").is_file())

    def test_pruning_honors_exclusive_library_lock_before_scanning(self):
        self.locks.mkdir()
        victim = self.lock_path("work:old")
        victim.touch()
        with self.lock_path("library").open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            with self.assertRaises(coordination.Busy):
                lock_maintenance.prune_lock_files(dry_run=False, writers_stopped=True)
        self.assertTrue(victim.is_file())

    def test_pruning_does_not_unlink_replaced_inode(self):
        self.locks.mkdir()
        victim = self.lock_path("work:candidate")
        victim.touch()
        inode = victim.stat().st_ino
        flock = fcntl.flock

        def replace_after_lock(fd, mode):
            flock(fd, mode)
            if isinstance(fd, int) and os.fstat(fd).st_ino == inode:
                victim.rename(self.locks / "moved")
                victim.touch()

        with patch.object(fcntl, "flock", side_effect=replace_after_lock):
            result = lock_maintenance.prune_lock_files(dry_run=False, writers_stopped=True)
        self.assertEqual(result["pruned"], 0)
        self.assertNotEqual(victim.stat().st_ino, inode)


class QuarkFixture(IsolatedState):
    def setUp(self):
        super().setUp()
        self.service = TransferService(QuarkDrive())
        self.remote = self.service.paths.root
        self.tree = {self.remote: []}
        self.folders = {}
        self.factory = self.mock(DriveSession, "for_row", self.service)
        self.mock(self.service.drive, "get_cookie", "__uid=offline-fixture")
        self.mock(self.service.drive, "folder_id", side_effect=self.folders.get)
        self.listing = self.mock(self.service, "list_remote", side_effect=self.tree.__getitem__)
        self.delete = self.mock(self.service, "delete_remote", side_effect=AssertionError("cloud deletion"))
        self.submit = self.mock(self.service.drive, "submit_save", side_effect=AssertionError("cloud write"))

    def tearDown(self):
        self.delete.assert_not_called()
        self.submit.assert_not_called()

    def file(self, slot, fid, *, name="movie.mkv", size=100):
        parent = f"{self.remote}/{slot}"
        if parent not in self.tree:
            self.tree[self.remote].append(dict(name=slot, is_dir=True, size=0))
            self.tree[parent] = []
            self.folders[parent] = "folder-" + slot
        self.tree[parent].append(dict(name=name, is_dir=False, size=size, fid=fid))
        return parent + "/" + name

    def transfer(self, title, remote, **options):
        values = dict(status="done", remote_path=remote, file_size=100, pan_type="quark")
        values.update(options)
        tid = history.seed("电影", title, 0, 0, **values)
        return dict(db.get_transfer_by_id(tid))

    def owner_path(self, row):
        return Path(*drive_owners._location(row["id"]))

    def bind(self, row, fid):
        drive_owners.bind(row["id"], self.service)
        drive_owners.remember_file(row["id"], self.service, row["remote_path"],
                                   {"fid": fid, "size": row["file_size"]})

    def historical(self, title, remote, fid, **options):
        row = self.transfer(title, remote, save_file_fid=fid, **options)
        drive_owners.bind(row["id"], self.service)
        return row


class QuarkBackfillTests(QuarkFixture):
    def test_dry_run_cloud_summary_then_verified_private_idempotent_apply(self):
        path = self.file("vod_pending", "native-id")
        legacy = self.historical("旧记录", self.service.paths.play(path), "native-id", pan_type="")
        original = self.owner_path(legacy).read_bytes()
        bound = self.transfer("已归属", self.file("vod_owned", "bound-id"))
        self.bind(bound, "bound-id")
        target = self.file("vod_intent", "intent-file", size=20)
        self.transfer("未决", None, status="failed", save_target=target, save_started_at=1)
        self.file("vod_" + "b" * 24, "lost-file", name="private-filename.mkv", size=33)
        self.file("vod_do-not-show?key=private", "another", size=44)
        self.transfer("其他网盘", "/unrelated", pan_type="baidu")
        with self.assertRaises(TransferNotReady):
            drive_owners.deletion_fid(legacy, self.service)
        before = list(self.con.execute("SELECT * FROM transfers ORDER BY id"))
        operation = self.enterContext(patch.object(drive_runtime, "operation", wraps=drive_runtime.operation))
        dry = self.cli_json("drives", "backfill-quark-owners", "--json")
        self.factory.assert_called_once_with({"pan_type": "quark"}, capability="inspect")
        operation.assert_any_call(self.service)
        self.assertTrue(dry["dry_run"])
        self.assertEqual((dry["scanned"], dry["already_owned"], dry["eligible"], dry["applied"]),
                         (2, 1, 1, 0))
        self.assertEqual(self.owner_path(legacy).read_bytes(), original)
        inventory = dry["reconciliation"]
        self.assertEqual(inventory["owned_done"], {"count": 1, "bytes": 100})
        self.assertEqual(inventory["unowned_done"], {"count": 1, "bytes": 100})
        self.assertEqual(inventory["unresolved_intent_match"], {"count": 1, "bytes": 20})
        self.assertEqual(inventory["untracked_orphan"],
                         {"count": 2, "bytes": 77, "slots": ["vod_" + "b" * 24]})
        for private in ("private", "native-id", "bound-id", "offline-fixture", self.remote):
            self.assertNotIn(private, json.dumps(dry, ensure_ascii=False))
        applied = self.cli_json("drives", "backfill-quark-owners", "--json", "--apply")
        self.assertEqual(applied["applied"], 1)
        self.assertEqual(applied["reconciliation"]["owned_done"]["count"], 2)
        owner = self.owner_path(legacy)
        self.assertEqual(stat.S_IMODE(owner.stat().st_mode), 0o600)
        self.assertIn("destination", drive_owners.require(legacy, self.service))
        self.assertEqual(drive_owners.deletion_fid(legacy, self.service), "native-id")
        inode = owner.stat().st_ino
        repeat = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual((repeat["already_owned"], repeat["applied"]), (2, 0))
        self.assertEqual(owner.stat().st_ino, inode)
        self.assertEqual(list(self.con.execute("SELECT * FROM transfers ORDER BY id")), before)

    def test_automatic_expiry_cannot_claim_even_a_perfectly_matching_file(self):
        item = self.transfer("未绑定", self.file("vod_legacy", "known"))
        history.expiry(item["id"], item["remote_path"], 1)
        self.mock(coordination, "ensure_idle")
        self.mock(cleanup, "get_protected_titles", set())
        self.mock(cleanup, "OpenListClient")
        self.mock(cleanup.DriveSession, "for_row", self.service)
        result = cleanup.run_cleanup(verbose=False)
        self.assertEqual(result, (0, 0, 1))
        self.assertEqual(result.reasons, {"identity": 1})
        self.assertFalse(self.owner_path(item).exists())
        self.assertEqual(dict(db.get_transfer_by_id(item["id"])), item)

    def test_absent_database_is_never_bootstrapped_by_inspection(self):
        missing = self.root / "missing.db"
        with patch.object(config, "STATE_DB", str(missing)):
            self.cli_json("drives", "backfill-quark-owners", "--dry-run", "--json", status=1)
        self.assertFalse(missing.exists())
        self.factory.assert_not_called()
        self.invalid_cli("drives", "backfill-quark-owners", "--dry-run", "--apply")

    def test_partial_binding_needs_matching_directory_and_account(self):
        good = self.historical("缺目标", self.file("vod_good", "good"), "good")
        bad = self.historical("目录变更", self.file("vod_bad", "bad"), "bad")
        wrong = self.transfer("账号变更", self.file("vod_other", "other"))
        drive_owners.bind_destination(bad, self.service, self.remote + "/vod_bad", "different-parent")
        with patch.object(self.service.drive, "account_scope", return_value="different-account"):
            drive_owners.bind(wrong["id"], self.service)
        saved = [self.owner_path(row).read_bytes() for row in (bad, wrong)]
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual((report["applied"], report["rejected"]), (1, 2))
        self.assertEqual(saved, [self.owner_path(row).read_bytes() for row in (bad, wrong)])
        self.assertEqual(drive_owners.deletion_fid(good, self.service), "good")

    def test_untrusted_path_size_folder_listing_and_fid_never_publish_an_object(self):
        invalid = [
            self.transfer("空路径", None),
            self.transfer("越界", self.remote + "/../a.mkv"),
            self.transfer("根外", "/other/a.mkv"),
            self.transfer("零大小", self.file("vod_zero", "zero"), file_size=0),
            self.historical("大小不符", self.file("vod_size", "size", size=101), "size"),
            self.historical("目标不符", self.file("vod_mismatch", "new"), "old"),
        ]
        for index, key in enumerate(("zero_parent", "no_parent", "leaf_dir", "empty_fid", "zero_fid",
                                     "wrong_leaf", "duplicate", "malformed", "negative", "no_fid")):
            path = self.file("vod_" + key, f"test-{index}")
            invalid.append(self.historical(key, path, f"test-{index}"))
            parent = path.rsplit("/", 1)[0]
            items = self.tree[parent]
            if key in ("zero_parent", "no_parent"):
                self.folders[parent] = "0" if key == "zero_parent" else None
            elif key == "duplicate":
                items.append(dict(items[0], fid="second"))
            elif key == "malformed":
                items.append(dict(name="../unsafe", size=1, is_dir=False))
            elif key == "no_fid":
                items[0].pop("fid")
            else:
                items[0].update({
                    "leaf_dir": {"is_dir": True}, "empty_fid": {"fid": " "},
                    "zero_fid": {"fid": "0"}, "wrong_leaf": {"name": "Movie.mkv"},
                    "negative": {"fid": -1},
                }[key])
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual((report["applied"], report["rejected"]), (0, len(invalid)))
        self.assertEqual(report["reasons"]["invalid_folder"], 2)
        self.assertGreaterEqual(report["reasons"]["file_mismatch"], 7)
        for row in invalid:
            self.assertNotIn("object", drive_owners.require(row, self.service) or {})

    def test_both_sides_of_late_fid_collision_and_intent_alias_are_preserved(self):
        self.historical("左", self.file("vod_left", "same"), "same")
        self.historical("右", self.file("vod_right", "same"), "same")
        bound = self.transfer("原归属", self.file("vod_bound", "bound"))
        self.bind(bound, "bound")
        self.historical("碰撞原绑定", self.file("vod_duplicate", "bound"), "bound")
        pending = self.file("vod_samepath", "different")
        self.historical("未决冲突", pending, "different")
        self.transfer("保存", None, status="pending", save_target=self.service.paths.play(pending))
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual(report["reasons"], {"conflicting_claim": 4})
        self.assertEqual(report["applied"], 0)
        self.assertEqual(report["already_owned"], 1)

    def test_pending_owner_and_late_conflicts_block_the_same_fid(self):
        blocked = self.historical("受阻", self.file("vod_fid", "reserved"), "reserved")
        target = self.file("vod_persisted", "reserved")
        pending = self.transfer("尚未提交", None, status="saving", save_target=target)
        drive_owners.bind(pending["id"], self.service)
        drive_owners.remember_file(
            pending["id"], self.service, target, {"fid": "reserved", "size": 100}
        )
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual(report["reasons"], {"conflicting_claim": 1})
        self.assertNotIn("object", drive_owners.require(blocked, self.service))

    def test_new_claim_during_second_listing_is_rechecked_before_writing(self):
        row = self.historical("即将回填", self.file("vod_check", "candidate"), "candidate")
        parent = row["remote_path"].rsplit("/", 1)[0]
        calls = []

        def listing(path):
            if path == parent and path in calls:
                self.transfer("同期转存", None, status="saving", save_file_fid="candidate")
            calls.append(path)
            return self.tree[path]

        self.listing.side_effect = listing
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual(report["reasons"], {"conflicting_claim": 1})
        self.assertNotIn("object", drive_owners.require(row, self.service))

    def test_replaced_row_or_native_object_cannot_be_bound(self):
        changed = self.historical("记录变化", self.file("vod_row", "row"), "row")
        switched = self.historical("文件变化", self.file("vod_file", "before"), "before")
        reads = []

        def listing(path):
            if path.endswith("/vod_row"):
                with self.con:
                    self.con.execute("UPDATE transfers SET status='cleaned' WHERE id=?", (changed["id"],))
            if path.endswith("/vod_file") and path in reads:
                return [dict(self.tree[path][0], fid="after")]
            reads.append(path)
            return self.tree[path]

        self.listing.side_effect = listing
        report = backfill.backfill_quark_owners(dry_run=False)
        self.assertEqual(report["reasons"], {"transfer_changed": 1, "fid_mismatch": 1})
        for row in (changed, switched):
            self.assertNotIn("object", drive_owners.require(row, self.service))

    def test_cloud_walk_is_bounded_by_depth_and_entries(self):
        path = self.remote
        for n in range(6):
            self.tree[path] = [dict(name=f"vod_{n}", size=0, is_dir=True)]
            path += f"/vod_{n}"
        depth = backfill.backfill_quark_owners()["reconciliation"]
        self.assertTrue(depth["truncated"])
        self.assertLessEqual(self.listing.call_count, 5)
        self.tree[self.remote] = [dict(name=f"{n}.mkv", is_dir=False, size=2) for n in range(10001)]
        entries = backfill.backfill_quark_owners()["reconciliation"]
        self.assertTrue(entries["truncated"])
        self.assertEqual(entries["entries"], 10000)
        self.assertEqual(entries["untracked_orphan"]["bytes"], 20000)

    def test_only_sanitized_slot_names_are_exposed(self):
        for n, slot in enumerate(("vod_cookie_private", "vod_token_secret", "other", "vod_" + "a" * 24)):
            self.file(slot, str(n + 1))
        report = backfill.backfill_quark_owners()
        orphan = report["reconciliation"]["untracked_orphan"]
        self.assertEqual(orphan, {"count": 4, "bytes": 400, "slots": ["vod_" + "a" * 24]})

    def test_read_errors_expose_no_native_diagnostics(self):
        self.historical("不可用", self.file("vod_bad", "test"), "test")
        self.listing.side_effect = OSError("private.invalid /secret/path")
        result = self.cli_json("drives", "backfill-quark-owners", "--json")
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(result["reconciliation"]["errors"], 1)
        self.assertNotIn("private", json.dumps(result))


if __name__ == "__main__":
    unittest.main(verbosity=2)
