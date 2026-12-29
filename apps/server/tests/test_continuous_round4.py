"""Round 4 offline regressions for playback, delivery, staging and local maintenance."""

from concurrent.futures import Future
from contextlib import nullcontext
import datetime as dt
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

BOOT = tempfile.TemporaryDirectory(prefix="round4-")
os.environ.update(
    VOD_BASE_DIR=BOOT.name,
    VOD_ENV_FILE="",
    VOD_JELLYFIN_ENABLED="0",
    VOD_MAINTENANCE_ENABLED="0",
    SELFHEAL_ENABLED="0",
    AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.infrastructure.cache import media_cache
from quark_vod.application.playback import playback_candidates
from quark_vod.engine.search import search
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import source_selection
from quark_vod.domain.identity import Work
from quark_vod.workers.automation import daily_update_and_prune as daily
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.application.automation import vod_automation as vod


class OfflineState(unittest.TestCase):
    cat = "国产剧集"
    title = "晨星 (2020)"
    item = {"id": 42, "name": "晨星", "first_air_date": "2020-01-01"}

    def setUp(self):
        db.close()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BOOT.name)))
        self.library = root / "cinema"
        self.enterContext(patch.multiple(
            config, DATA_DIR=str(root), STATE_DB=str(root / "state.db"),
            CINEMA2_DIR=str(self.library),
        ))
        self.enterContext(patch.multiple(daily, CINEMA2=str(self.library), QUARK_DB=config.STATE_DB))
        self.con = db.init_db()
        self.addCleanup(db.close)
        self.mock(vod, "notify")
        self.mock(tm, "read_tmdb_key", "fixture")
        self.detail = dict(self.item, status="Returning Series", seasons=[
            {"season_number": 1, "episode_count": 1},
        ])
        self.tmdb = self.mock(tm, "tmdb_object", self.detail)

    def mock(self, module, name, value=None, **kwargs):
        return self.enterContext(patch.object(module, name, return_value=value, **kwargs))

    def subscribe(self, episode=None):
        row = db.upsert_airing_calendar(
            42, self.cat, self.title, 1, "2020-01-01",
            is_user_watching=True, metadata={"item": self.item},
        )
        if episode is not None:
            db.update_airing_delivery(
                42, 1, attempted_at=None, revision=row["revision"], preheat_episode=episode,
            )
        return db.list_airing_calendar()[0]

    def unsubscribe(self):
        db.unsubscribe_season(42, self.cat, self.title, 1)


class CacheTests(OfflineState):
    def test_invalidated_fetch_cannot_publish_to_flight_or_lru(self):
        cache = media_cache.RangeCache(block_size=3, prefetch_blocks=0)
        self.addCleanup(cache.close)
        flights = []

        def invalidate_during_read(*args):
            flights.extend(cache._flights.values())
            cache.invalidate()
            return b"old", 3

        fetch = self.mock(cache, "_fetch", side_effect=invalidate_during_read)
        for expected in (None, 3, 4):
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(cleaner.CleanStreamError, "playback configuration changed") as caught:
                    cache.block("item", "fixture", 0, 0, expected_total=expected)
                self.assertEqual(caught.exception.status, 409)
                self.assertIsNone(flights[-1].result)
                self.assertFalse(cache._entries)
                self.assertFalse(cache._flights)
        fetch.side_effect = None
        fetch.return_value = b"new", 3
        self.assertEqual(cache.block("item", "fixture", 0, 0), (b"new", 3))

    def test_corrupt_profile_is_a_miss_and_live_inventory_still_runs(self):
        path = share_profile._cache_path()
        path.write_bytes(b"this is not sqlite" * 128)
        path.chmod(0o600)
        url = "https://pan.quark.cn/s/offlinefixture"
        service = Mock()
        service.resolve_share.return_value = ("fixture", "offlinefixture", [])
        service.walk_share_tree.return_value = share_profile._empty("empty_media")
        self.assertIsNone(share_profile.get_cached_profile(url))
        self.assertEqual(share_profile.inspect_share_profile(service, url)["status"], "empty_media")
        service.resolve_share.assert_called_once_with(url)

    def test_open_database_errors_only_degrade_for_readers(self):
        self.mock(share_profile, "_open_database", side_effect=sqlite3.DatabaseError("bad header"))
        with share_profile._connect(readonly=True) as con:
            self.assertIsNone(con)
        with self.assertRaises(sqlite3.DatabaseError), share_profile._connect():
            self.fail("a damaged database cannot be used for writing")


class SubscriptionTests(OfflineState):
    def setUp(self):
        super().setUp()
        self.runtime = self.enterContext(coordinator.Playback())

    def test_manual_year_is_preserved_and_undated_unpin_remains_compatible(self):
        db.pin_item(self.cat, " (2020) ", "manual")
        db.pin_item(self.cat, f"  {self.title}  ", "manual")
        db.pin_item(self.cat, self.title, "preheated")
        self.assertEqual(db.get_all_pinned_titles(), {self.title})
        self.assertTrue(db.has_scoped_watch_interest(self.cat, "晨星（2020）", 42))
        self.assertTrue(db.is_pinned("晨星", self.cat))
        remake = "晨星 (2026)"
        self.assertFalse(db.has_scoped_watch_interest(self.cat, remake, 22))
        self.assertFalse(db.is_pinned(remake, self.cat))
        db.unpin_item(self.cat, "晨星")
        self.assertFalse(db.is_pinned(self.title, self.cat))
        db.pin_item(self.cat, "晨星", "manual")
        db.unpin_item(self.cat, self.title)
        self.assertFalse(db.get_all_pinned_titles())

    def test_replaced_or_deleted_claim_is_skipped_without_metadata_failure(self):
        row = self.subscribe()
        self.unsubscribe()
        with patch.object(db, "list_airing_calendar", return_value=[row]):
            result = vod.airing_chase()
        self.assertEqual(result["errors"], 0)
        self.assertFalse(result["partial"])
        self.tmdb.assert_not_called()
        with self.con:
            self.con.execute("DELETE FROM airing_calendar")
        with self.assertRaises(db.AiringAttemptChanged):
            db.record_airing_attempt(row)

    def test_invalid_live_metadata_is_an_error_even_after_revision_change(self):
        row = self.subscribe()
        for raw in ("{", "[]", "null", '"text"'):
            with self.subTest(raw=raw):
                with self.con:
                    self.con.execute(
                        "UPDATE airing_calendar SET metadata_json=?, revision=revision+1", (raw,),
                    )
                with self.assertRaisesRegex(ValueError, "metadata unavailable") as caught:
                    db.record_airing_attempt(row)
                self.assertIs(type(caught.exception), ValueError)
                self.assertEqual(vod.airing_chase()["error_counts"], {"metadata_invalid": 1})

    def test_preheat_rechecks_all_fields_on_each_authorization(self):
        row = self.subscribe(1)
        attempted_at = db.record_airing_attempt(row)
        for change in (
            "is_user_watching=0", "next_air_date='9999-12-31'",
            "refresh_pending=1", "preheat_episode=2",
            "revision=revision+1", "last_attempt_at=last_attempt_at+1",
        ):
            def resolve(work, *, authorize):
                self.assertTrue(authorize())
                self.con.execute("UPDATE airing_calendar SET " + change)
                self.assertFalse(authorize())
                raise playback_outcome.PlaybackUnavailable("取消", "subscription_changed")

            stale = change.startswith(("revision=", "last_attempt_at="))
            expected = self.assertRaises(db.AiringAttemptChanged) if stale else nullcontext()
            with self.subTest(change=change), patch.object(self.runtime, "resolve_playback", resolve):
                try:
                    with expected:
                        vod._deliver_airing(row, attempted_at, resolve_playback=self.runtime.resolve_playback)
                    self.assertEqual(row["preheat_episode"], 1)
                    self.assertTrue(self.con.in_transaction)
                finally:
                    self.con.rollback()

    def test_revoke_before_admission_or_under_work_lock(self):
        work = Work(self.cat, self.title, 1, 1)
        with patch.object(self.runtime, "_submit") as submit:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                self.runtime.resolve_playback(work, authorize=lambda: False)
            self.assertEqual(caught.exception.code, "subscription_changed")
            submit.assert_not_called()
        service = self.mock(self.runtime.backend, "get_transfer")
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
            self.runtime.resolve_playback(work, authorize=Mock(side_effect=[True, False]))
        self.assertEqual(caught.exception.code, "subscription_changed")
        service.assert_not_called()

    def test_unsubscribe_during_search_stops_worker_without_a_transfer(self):
        self.subscribe(1)
        self.mock(vod, "publish_staged", {"published": 0, "partial": False})
        service = Mock(drive_id="quark")
        self.mock(self.runtime.backend, "get_transfer", service)
        self.mock(playback_resolution.TransferService, "for_share", service)
        self.mock(self.runtime.backend, "get_openlist")
        self.mock(drive_runtime, "operation", side_effect=lambda _: nullcontext())
        self.mock(source_selection, "season_candidates", [])

        def search_then_unsubscribe(*args, **kwargs):
            self.unsubscribe()
            candidate = search.SearchResult(
                "fixture", "fixture", self.title, "", "", [],
                share_url="https://pan.quark.cn/s/fixture", pan_type="quark",
            )
            return {"partial": False}, [candidate]

        plan = self.mock(playback_candidates, "plan_candidates", side_effect=search_then_unsubscribe)
        result = vod._chase(20, self.runtime.resolve_playback)
        plan.assert_called_once()
        service.transfer.assert_not_called()
        self.assertFalse(result["partial"])
        live, = db.list_airing_calendar()
        self.assertFalse(live["is_user_watching"])
        self.assertEqual(live["preheat_episode"], 1)
        self.assertEqual(live["source_failures"], 0)

    def test_revocation_during_drive_admission_stops_the_selected_candidate(self):
        row = self.subscribe(1)
        attempt = db.record_airing_attempt(row)
        service = Mock(drive_id="quark")

        def revoke():
            self.unsubscribe()
            return True

        service.is_ready.side_effect = revoke
        self.mock(self.runtime.backend, "get_transfer", service)
        self.mock(playback_resolution.TransferService, "for_share", service)
        self.mock(self.runtime.backend, "get_openlist")
        self.mock(drive_runtime, "operation", side_effect=lambda _: nullcontext())
        self.mock(db, "get_locked_4k_share", ("https://pan.quark.cn/s/fixture", True, self.title))
        plan = self.mock(playback_candidates, "plan_candidates")
        with self.assertRaises(db.AiringAttemptChanged):
            vod._deliver_airing(row, attempt, resolve_playback=self.runtime.resolve_playback)
        service.is_ready.assert_called_once()
        service.transfer.assert_not_called()
        plan.assert_not_called()

    def test_preheat_cannot_replace_or_cancel_an_existing_manual_job(self):
        work = Work(self.cat, self.title, 1, 1)
        pending = Future()
        executor = Mock()
        executor.submit.return_value = pending
        registry = coordinator.PlaybackJobRegistry(executor=executor)
        self.enterContext(patch.object(self.runtime, "jobs", registry))
        manual, started = self.runtime._submit(work)
        self.assertTrue(started)
        joined, started = self.runtime._submit(work, authorize=lambda: False)
        self.assertFalse(started)
        self.assertIs(joined, manual)
        executor.submit.assert_called_once()
        runner, submitted = executor.submit.call_args.args
        self.assertEqual(submitted, work)
        self.assertEqual(runner.func, self.runtime._run)
        self.assertIsNone(runner.keywords["authorize"])
        with self.assertRaises(playback_outcome.PlaybackUnavailable):
            self.runtime.resolve_playback(work, authorize=lambda: False)
        self.assertFalse(manual.done())
        manual.set_result(None)
        self.assertFalse(registry.in_flight)

    def test_manual_waiter_cannot_surface_internal_subscription_error(self):
        cancelled = Future()
        cancelled.set_exception(playback_outcome.PlaybackUnavailable("取消", "subscription_changed"))
        self.mock(self.runtime, "_submit", (cancelled, False))
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
            self.runtime.resolve_playback(Work(self.cat, self.title, 1, 1))
        self.assertEqual(caught.exception.code, "temporarily_unavailable")

    def test_disk_refresh_survives_subscription_change_before_preheat_claim(self):
        self.subscribe()

        def publish(*args, **kwargs):
            self.unsubscribe()
            return {"published": 1, "created_episodes": [3], "partial": False}

        publication = self.mock(vod, "publish_staged", side_effect=publish)
        refresh = self.mock(vod, "refresh_series")
        playback = self.mock(coordinator.Playback, "resolve_playback")
        self.assertFalse(vod.airing_chase()["partial"])
        live, = db.list_airing_calendar()
        self.assertTrue(live["refresh_pending"])
        self.assertIsNone(live["preheat_episode"])
        refresh.assert_not_called()

        publication.side_effect = None
        publication.return_value = {"published": 0, "partial": False}
        self.assertFalse(vod.airing_chase()["partial"])
        refresh.assert_called_once_with(42, self.title, self.cat)
        self.assertFalse(db.list_airing_calendar()[0]["refresh_pending"])
        playback.assert_not_called()

    def test_nfo_repair_is_persisted_even_if_programme_reconciliation_loses_claim(self):
        self.subscribe()
        self.mock(vod, "publish_staged", {"published": 0, "nfo_repaired": [1]})
        self.mock(vod.variety, "is_variety", True)

        def reconcile(*args):
            self.unsubscribe()
            raise db.AiringAttemptChanged("newer revision")

        self.mock(vod.programme_updates, "reconcile", side_effect=reconcile)
        self.assertFalse(vod.airing_chase()["partial"])
        self.assertTrue(db.list_airing_calendar()[0]["refresh_pending"])

    def test_programme_only_delivery_survives_resubscription(self):
        self.subscribe()
        self.mock(vod, "publish_staged", {"published": 0})
        self.mock(vod.variety, "is_variety", True)
        refresh = self.mock(vod, "refresh_series")

        def reconcile(*args):
            self.subscribe()
            return {"added": 0, "delivery": True}

        self.mock(vod.programme_updates, "reconcile", side_effect=reconcile)
        self.assertFalse(vod.airing_chase()["partial"])
        live, = db.list_airing_calendar()
        self.assertTrue(live["refresh_pending"])
        self.assertIsNone(live["preheat_episode"])
        refresh.assert_not_called()


class StagingTests(OfflineState):
    def test_gap_selection_uses_scan_round_then_season_and_excludes_active_chases(self):
        detail = dict(self.detail, status="Ended", seasons=[
            {"season_number": season, "episode_count": 2} for season in (2, 1, 3)
        ])
        meta = {"item": self.item, "detail": detail}
        db.upsert_staging_media(
            42, self.cat, self.title, 2020, "tv", status="live", metadata=meta, next_check_at=1,
        )
        for season in (1, 2, 3):
            db.save_strm_map(self.cat, self.title, season, 1, str(self.library / f"{season}.strm"))
        db.upsert_airing_calendar(42, self.cat, self.title, 3, "2020-01-01")
        for scans, expected in (
            ({}, 1),
            ({"1": [0, 1]}, 2),
            ({"1": [0, 2], "2": [99, 1]}, 2),
            ({"1": [99, 2], "2": [0, 2]}, 1),
        ):
            with self.subTest(scans=scans):
                db.update_staging_media(42, "tv", metadata=dict(meta, source_scans=scans))
                row, = db.partial_finished_series(1, 10)
                self.assertEqual(row["partial_season"], expected)

    def stage(self):
        db.upsert_staging_media(
            42, self.cat, self.title, 2020, "tv", next_check_at=1, release_date="2020-01-01",
            metadata={"item": self.item, "detail": self.detail, "source_scans": {"1": [0, 5]}},
        )
        db.update_staging_media(42, "tv", retry_count=5)
        self.tmdb.return_value = {"episodes": [{"episode_number": 1, "air_date": "2020-01-01"}]}

    def test_already_present_work_has_one_final_schedule_and_no_retry(self):
        self.stage()
        self.mock(vod, "_present_strm", True)
        self.mock(vod, "_episode_nfo_present", True)
        gate = self.mock(vod, "gate_media")
        now = db.now()
        with patch.object(db, "now", return_value=now), \
                patch.object(db, "update_staging_media", wraps=db.update_staging_media) as save:
            stats = vod.run_staging(limit=1)
        self.assertEqual((stats["errors"], stats["published"]), (0, 0))
        save.assert_called_once()
        gate.assert_not_called()
        row, = db.list_staging_media(status="live")
        self.assertEqual((row["retry_count"], row["next_check_at"]), (0, now + 86400))
        self.assertNotIn("source_scans", row["metadata"])

    def test_no_evidence_increments_once_and_exception_still_schedules_retry(self):
        self.stage()
        gate = self.mock(vod, "gate_media", ({}, False))
        with patch.object(db, "update_staging_media", wraps=db.update_staging_media) as save:
            self.assertEqual(vod.run_staging(limit=1)["errors"], 1)
        save.assert_called_once()
        row, = db.list_staging_media()
        self.assertEqual(row["retry_count"], 6)
        self.assertGreater(row["next_check_at"], db.now())
        db.update_staging_media(42, "tv", next_check_at=1)
        gate.side_effect = TimeoutError()
        self.assertEqual(vod.run_staging(limit=1)["errors"], 1)
        row, = db.list_staging_media()
        self.assertEqual(row["retry_count"], 7)
        self.assertGreater(row["next_check_at"], db.now())

    def test_notification_error_after_publication_cannot_rewrite_progress(self):
        self.stage()
        self.mock(vod, "gate_media", ({1: {1}}, True))
        self.mock(tm, "download_poster")
        self.mock(tm, "download_fanart")
        with patch.object(vod, "notify", side_effect=OSError("notification failed")) as notify:
            stats = vod.run_staging(limit=1)
        notify.assert_called_once()
        self.assertEqual(stats["errors"], 1)
        row, = db.list_staging_media(status="live")
        self.assertEqual(row["retry_count"], 0)
        self.assertGreater(row["next_check_at"], db.now() + 86400)


class PruneTests(OfflineState):
    def setUp(self):
        super().setUp()
        show = self.library / self.cat / self.title
        self.entry = show / "Season 01" / "S01E01.strm"
        self.entry.parent.mkdir(parents=True)
        (show / "tvshow.nfo").write_text("<tvshow><status>Returning Series</status></tvshow>")
        self.nfo = self.entry.with_suffix(".nfo")
        self.nfo.write_text("<episodedetails><aired>2099-01-01</aired></episodedetails>")
        self.key = self.cat, self.title, 1, 1
        tm.add_pending_strm(str(self.entry), *self.key)
        db.save_strm_map(*self.key, str(self.entry))
        self.today = dt.date(2026, 1, 1)

    def test_main_unlink_failure_rolls_back_previous_map_deletion(self):
        def fail(path):
            self.assertEqual(path, self.entry)
            self.assertTrue(self.con.in_transaction)
            self.assertIsNone(db.get_strm_path(*self.key))
            raise PermissionError()

        with patch.object(Path, "unlink", fail), self.assertRaises(PermissionError):
            daily._prune_unaired_entry(self.entry, self.today, False)
        self.assertEqual(db.get_strm_path(*self.key), str(self.entry))
        self.assertTrue(self.entry.exists() and self.nfo.exists())

    def test_sidecar_unlink_failure_cannot_restore_a_dangling_map(self):
        unlink = Path.unlink

        def fail_sidecar(path, **kwargs):
            if path == self.nfo:
                self.assertFalse(self.con.in_transaction)
                self.assertFalse(self.entry.exists())
                raise PermissionError()
            return unlink(path, **kwargs)

        with patch.object(Path, "unlink", fail_sidecar), self.assertRaises(PermissionError):
            daily._prune_unaired_entry(self.entry, self.today, False)
        self.assertIsNone(db.get_strm_path(*self.key))
        self.assertTrue(self.nfo.exists())

    def test_disappearing_sidecar_does_not_block_remaining_cleanup(self):
        thumb = self.entry.with_name(self.entry.stem + "-thumb.jpg")
        thumb.touch()
        unlink = Path.unlink

        def race(path, **kwargs):
            if path == self.entry:
                unlink(self.nfo)
            return unlink(path, **kwargs)

        with patch.object(Path, "unlink", race):
            self.assertTrue(daily._prune_unaired_entry(self.entry, self.today, False))
        self.assertFalse(thumb.exists())
        self.assertIsNone(db.get_strm_path(*self.key))


if __name__ == "__main__":
    unittest.main()
