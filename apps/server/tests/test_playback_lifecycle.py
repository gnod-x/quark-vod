"""Deterministic playback ownership, reconfiguration and shutdown races."""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient


TMP = tempfile.TemporaryDirectory(prefix="vod-lifecycle-")
os.environ.update(
    VOD_BASE_DIR=TMP.name,
    VOD_ENV_FILE="",
    SELFHEAL_ENABLED="0",
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    VOD_PREFETCH_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
)
if os.getenv("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod import main
from quark_vod.engine.transfer import strm_activation
from quark_vod.api.media import media_api
from quark_vod.application import connections
from quark_vod.application.playback import backend, media, resolution, subtitles
from quark_vod.application.playback.coordinator import Playback
from quark_vod.domain.identity import Work
from quark_vod.domain.playback import PlaybackResult, PlaybackUnavailable
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_owners, drive_plugins
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.http import cleaner, download_http
from quark_vod.application.automation import vod_automation


class PlaybackLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.work = Work("电影", "测试影片 (2026)")
        self.result = PlaybackResult("https://fixture.invalid/old", 7, "/test")
        self.addCleanup(db.close)
        self.login = self.enterContext(
            patch.object(backend, "OpenListClient", side_effect=lambda *_: object())
        )
        self.enterContext(patch.object(config, "get_quark_cookie", return_value=""))
        self.enterContext(
            patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected I/O"))
        )

    def test_cold_factories_do_not_allocate_resources_or_cross_auth_boundary(self):
        with patch.object(main, "Playback", side_effect=AssertionError("cold allocation")):
            app = main.create_app()
            self.assertIsNot(app, main.create_app())
            self.assertFalse(hasattr(app.state, "playback"))
            with patch.object(config, "get_admin_token", return_value="synthetic-admin"):
                client = TestClient(app)
                self.addCleanup(client.close)
                self.assertEqual(client.get("/preheat").status_code, 401)
                self.assertEqual(client.get("/play?cat=movie&t=Fixture").status_code, 503)
                self.assertEqual(client.get("/health").status_code, 200)
            self.login.assert_not_called()

    def test_same_app_new_lifespan_has_fresh_prefetch_and_no_old_resources(self):
        app = main.create_app()
        with patch.dict(os.environ, {"VOD_PREFETCH_ENABLED": "1"}):
            with TestClient(app):
                old = app.state.playback
                self.assertTrue(old.prefetch.thread.is_alive())
                old.ready.put(self.work.key, time.monotonic() + 30, self.result)
                old.backend.get_openlist()
            self.assertFalse(hasattr(app.state, "playback"))
            self.assertFalse(old.prefetch.thread.is_alive())
            self.assertFalse(old.prefetch.schedule(Work("剧集", "剧集", 1, 1)))
            self.assertFalse(old.ready.values)
            self.assertEqual(old.media.cache._bytes, 0)
            with self.assertRaises(PlaybackUnavailable):
                old.backend.get_openlist()
            with self.assertRaises(PlaybackUnavailable):
                old._submit(self.work)
            with TestClient(app):
                current = app.state.playback
                self.assertIsNot(current, old)
                self.assertTrue(current.prefetch.thread.is_alive())
                self.assertFalse(current.ready.values)
                self.assertIsNot(current.jobs, old.jobs)
                current.backend.get_openlist()
            self.assertEqual(self.login.call_count, 2)

    def test_failed_startup_joins_both_workers_and_releases_lifespan_lock(self):
        app = main.create_app()
        workers = []
        started = threading.Event()

        def wait_for_exit(*, stop_event, schedule_pending):
            workers.append(threading.current_thread())
            started.set()
            stop_event.wait(5)

        def fail_start(_):
            self.assertTrue(started.wait(3))
            raise RuntimeError("fixture startup failure")

        with (
            patch.object(config, "VOD_STARTUP_SCAN", True),
            patch.object(config, "SELFHEAL_ENABLED", True),
            patch.object(
                main.strm_manager,
                "scan_and_register",
                side_effect=lambda: workers.append(threading.current_thread()),
            ),
            patch.object(main.selfheal, "heal_loop", side_effect=wait_for_exit),
            patch.dict(os.environ, {"VOD_PREFETCH_ENABLED": "1"}),
            patch("quark_vod.application.playback.prefetch.SmartPrefetcher.start", fail_start),
        ):
            with self.assertRaisesRegex(RuntimeError, "fixture startup failure"), TestClient(app):
                self.fail("startup must fail")
        self.assertEqual(len(workers), 2)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertFalse(hasattr(app.state, "playback"))
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").status_code, 200)

    def test_overlapping_lifespans_cannot_take_or_close_the_other_owner(self):
        async def exercise():
            app = main.create_app()
            async with main.lifespan(app):
                active = app.state.playback
                with self.assertRaises(RuntimeError):
                    async with main.lifespan(app):
                        self.fail("overlap")
                self.assertIs(app.state.playback, active)
                self.assertIsNotNone(active.backend.get_openlist())

        asyncio.run(exercise())

    def test_two_live_apps_isolate_clients_jobs_probes_ready_bytes_and_stream_slots(self):
        left, right = main.create_app(), main.create_app()
        entered = threading.Barrier(3)
        release = threading.Event()

        def resolve(*args, **kwargs):
            entered.wait(4)
            self.assertTrue(release.wait(4))
            return self.result

        with (
            TestClient(left),
            TestClient(right),
            patch.object(resolution, "resolve_once", side_effect=resolve),
        ):
            a, b = left.state.playback, right.state.playback
            self.assertIsNot(a.backend.get_openlist(), b.backend.get_openlist())
            self.assertIsNot(a.backend.probes, b.backend.probes)
            self.assertIsNot(a.media.stream_slots, b.media.stream_slots)
            self.assertIsNot(a.inspections, b.inspections)
            self.assertIsNot(a.subtitles, b.subtitles)
            a.ready.put(self.work.key, time.monotonic() + 20, self.result)
            with patch.object(a.media.cache, "_fetch", return_value=(b"video", 5)):
                a.media.cache.block("sample", self.result.url, 0, 0)
            self.assertEqual(a.media.cache._bytes, 5)
            self.assertEqual(b.media.cache._bytes, 0)
            self.assertFalse(b.ready.values)
            first, started = a._submit(self.work)
            second, independent = b._submit(self.work)
            try:
                entered.wait(4)
                self.assertTrue(started and independent)
                self.assertIsNot(first, second)
                self.assertEqual(a._submit(self.work), (first, False))
                b.reset_clients()
                self.assertTrue(a.ready.values)
                self.assertEqual(a.media.cache._bytes, 5)
            finally:
                release.set()
            self.assertEqual(first.result(4), self.result)
            self.assertEqual(second.result(4), self.result)

    def test_close_refuses_new_admission_and_drains_resolver_before_children(self):
        runtime = self.enterContext(Playback())
        entered, release, stopped = (threading.Event() for _ in range(3))
        subtitle_started = threading.Event()
        observed = []

        def subtitle(_):
            observed.append("subtitle")
            subtitle_started.set()

        def resolve(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(4))
            observed.append(runtime.inspections.submit(lambda: "preview").result(3))
            self.assertTrue(runtime.subtitles.schedule())
            self.assertTrue(subtitle_started.wait(3))
            return self.result

        with (
            patch.object(resolution, "resolve_once", side_effect=resolve),
            patch.object(subtitles, "recover_pending", side_effect=subtitle),
            patch.object(runtime.prefetch, "close", side_effect=stopped.set),
            ThreadPoolExecutor(2) as pool,
        ):
            future, _ = runtime._submit(self.work)
            self.assertTrue(entered.wait(3))
            close1 = pool.submit(runtime.close)
            close2 = pool.submit(runtime.close)
            try:
                self.assertTrue(stopped.wait(3))
                self.assertFalse(close1.done() or close2.done())
                with self.assertRaises(PlaybackUnavailable):
                    runtime._submit(self.work)
            finally:
                release.set()
            self.assertIs(future.result(4), self.result)
            close1.result(4)
            close2.result(4)
        self.assertEqual(observed, ["preview", "subtitle"])
        self.assertFalse(runtime.jobs.in_flight)
        self.assertFalse(runtime.subtitles.schedule())
        with self.assertRaises(RuntimeError):
            runtime.inspections.submit(lambda: None)
        with self.assertRaises(cleaner.CleanStreamError):
            runtime.media.cache.block("test", self.result.url, 0, 0)

    def test_close_stops_media_before_resolver_drain_and_ignores_late_resets(self):
        entered, release, draining = (threading.Event() for _ in range(3))
        calls = []

        def heal(remote):
            calls.append(remote)
            entered.set()
            release.wait(5)
            raise OSError("fixture")

        with (
            Playback(heal_remote=heal) as runtime,
            patch.object(media.strm_manager, "parse_live_remote_path", side_effect=lambda url: url),
            patch.object(runtime.backend, "reset") as reset,
            patch.object(runtime.prefetch, "reset") as prefetch,
            patch.object(db, "record_access") as access,
            patch.object(db, "close", wraps=db.close) as close_db,
            ThreadPoolExecutor(2) as pool,
        ):
            streams = runtime.media
            streams.request_repair("/running", epoch=0)
            self.assertTrue(entered.wait(3))
            streams.request_repair("/queued", epoch=0)
            original = runtime.jobs.close

            def drain():
                draining.set()
                release.wait(5)
                original()

            with patch.object(runtime.jobs, "close", side_effect=drain):
                closing = pool.submit(runtime.close)
                try:
                    self.assertTrue(draining.wait(3))
                    pool.submit(runtime.reset_clients).result(2)
                    streams.request_repair("/late", epoch=streams.generation().epoch)
                    streams.record_access(1)
                    self.assertFalse(runtime.prefetch.schedule(Work("剧集", "测试", 1, 1)))
                    self.assertFalse(closing.done())
                finally:
                    release.set()
                closing.result(3)
            epoch = streams.generation().epoch
            cache_epoch = streams.cache._epoch
            runtime.reset_clients()
            streams.reset()
            streams.cache.invalidate(on_unavailable=self.fail)
            streams.record_access(1)
            self.assertEqual((epoch, cache_epoch), (1, 1))
            self.assertEqual((streams.generation().epoch, streams.cache._epoch), (epoch, cache_epoch))
            self.assertIsNone(streams.cache._on_unavailable)
            self.assertEqual(calls, ["/running"])
            self.assertEqual(close_db.call_count, 2)
            self.assertTrue(all(streams._capacity.acquire(False) for _ in range(16)))
            for _ in range(16):
                streams._capacity.release()
            reset.assert_not_called()
            prefetch.assert_not_called()
            access.assert_not_called()

    def test_access_reservations_do_not_serialize_sqlite_io_or_survive_failure(self):
        entered, release = threading.Event(), threading.Event()

        def record(tid):
            if tid == 1 and not release.is_set():
                entered.set()
                release.wait(5)
                raise OSError("fixture write failed")

        with (
            Playback() as runtime,
            patch.object(db, "record_access", side_effect=record) as write,
            ThreadPoolExecutor(2) as pool,
        ):
            streams = runtime.media
            first = pool.submit(streams.record_access, 1)
            try:
                self.assertTrue(entered.wait(3))
                pool.submit(streams.record_access, 1).result(2)
                pool.submit(streams.record_access, 2).result(2)
            finally:
                release.set()
            with self.assertRaises(OSError):
                first.result(2)
            for tid in (1, 2, 1):
                streams.record_access(tid)
            self.assertEqual([call.args[0] for call in write.call_args_list], [1, 2, 1])
            self.assertFalse(streams._recording)

    def test_same_value_reset_during_login_cannot_install_client_or_backoff(self):
        entered, release = threading.Event(), threading.Event()

        def login(*args):
            entered.set()
            release.wait(5)
            return object()

        self.login.side_effect = login
        with Playback() as runtime, ThreadPoolExecutor(2) as pool:
            plan = runtime._plan()
            old = pool.submit(runtime.backend.get_openlist)
            try:
                self.assertTrue(entered.wait(3))
                pool.submit(runtime.reset_clients).result(2)
            finally:
                release.set()
            with self.assertRaises(PlaybackUnavailable):
                old.result(2)
            with self.assertRaises(PlaybackUnavailable):
                plan.finish(self.work, 7, "/test")
            self.assertIsNone(runtime.backend._openlist)
            self.assertIsNotNone(runtime.backend.get_openlist())
            self.assertEqual(self.login.call_count, 2)

    def test_reset_during_next_episode_lookup_or_first_range_open_rejects_old_epoch(self):
        with Playback() as runtime:
            queue = runtime.prefetch
            queue.delay = 0
            queue.schedule(Work("剧集", "合成", 1, 1), generation=runtime._stamp())
            old = runtime.media.generation()

            def changed(*args):
                runtime.reset_clients()
                return "/fixture"

            with (
                patch.object(queue, "_watching", return_value=True),
                patch.object(db, "get_strm_path", side_effect=changed),
                patch.object(queue, "preheat") as preheat,
                patch.object(runtime.media.cache, "_fetch") as fetch,
            ):
                queue.tick()
                preheat.assert_not_called()
                with self.assertRaises(cleaner.CleanStreamError):
                    runtime.media.cache.open("old", "https://fixture.invalid", 0, epoch=old.epoch)
                fetch.assert_not_called()

    def test_cross_instance_setting_change_invalidates_queued_repairs_and_cache(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def heal(remote):
            calls.append(remote)
            entered.set()
            release.wait(4)

        with (
            Playback(heal_remote=heal) as runtime,
            patch.object(media.strm_manager, "parse_live_remote_path", side_effect=lambda url: url),
        ):
            streams = runtime.media
            old = streams.generation()
            streams.request_repair("/active", epoch=old.epoch)
            try:
                self.assertTrue(entered.wait(3))
                streams.request_repair("/queued", epoch=old.epoch)
                with patch.object(config, "OPENLIST_PUBLIC", "https://changed.invalid"):
                    release.set()
                    streams._repairs.submit(lambda: None).result(3)
                    new = streams.generation()
                    self.assertGreater(new.epoch, old.epoch)
                    self.assertEqual(new.epoch, streams.cache._epoch)
                    streams.request_repair("/late", epoch=old.epoch)
                    with self.assertRaises(cleaner.CleanStreamError):
                        streams.require_generation(old)
            finally:
                release.set()
        self.assertEqual(calls, ["/active"])

    def test_inspection_worker_exception_and_rejected_submit_release_exactly_one_slot(self):
        from quark_vod.application.playback import playback_candidates as candidates

        candidate = Mock(share_url="https://pan.quark.cn/s/fixture")
        with (
            Playback() as runtime,
            patch.object(candidates.source_selection, "ranked", return_value=[candidate]),
            patch.object(candidates.share_profile, "get_cached_profile", return_value=None),
        ):
            slots = threading.BoundedSemaphore(1)
            close = Mock(wraps=db.close)
            driver = Mock(side_effect=OSError("fixture"))

            def preview():
                candidates.plan_candidates(
                    self.work, self.work.title, (), {}, None, {}, None,
                    get_openlist=lambda: None, driver_for_share=driver, candidate_supported=lambda *_: True,
                    inspection_executor=runtime.inspections, inspection_slots=slots, close_database=close,
                    precomputed_report={},
                )
                self.assertTrue(slots.acquire(timeout=2))
                self.assertFalse(slots.acquire(False))
                slots.release()

            preview()
            runtime.inspections.shutdown()
            preview()
            driver.assert_called_once()
            close.assert_called_once()

    def test_reset_between_validation_and_publication_rejects_future_and_ready_hit(self):
        for cached in (True, False):
            with self.subTest(cached=cached), Playback() as runtime:
                if cached:
                    runtime.ready.put(self.work.key, time.monotonic() + 30, self.result)
                future = Future()
                future.set_result(self.result)

                def reset_after_read(*args):
                    runtime.reset_clients()
                    return True

                with (
                    patch.object(runtime, "_submit", return_value=(future, True)) as submit,
                    patch.object(runtime, "_current_result", side_effect=reset_after_read),
                    self.assertRaises(PlaybackUnavailable) as failure,
                ):
                    runtime.resolve_playback(self.work)
                self.assertEqual(failure.exception.code, "transfer_result_changed")
                self.assertEqual(submit.call_count, int(not cached))
                self.assertFalse(runtime.ready.values)

    def test_reset_cannot_rejoin_or_duplicate_an_inflight_save(self):
        runtime = self.enterContext(Playback())
        entered = threading.Event()
        release = threading.Event()

        def resolve(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(4))
            return self.result

        with patch.object(resolution, "resolve_once", side_effect=resolve) as execute:
            first, _ = runtime._submit(self.work)
            try:
                self.assertTrue(entered.wait(3))
                runtime.reset_clients()
                with self.assertRaises(PlaybackUnavailable) as error:
                    runtime._submit(self.work)
                self.assertEqual(error.exception.code, "in_progress")
                self.assertFalse(first.cancelled())
                self.assertEqual(execute.call_count, 1)
            finally:
                release.set()
            self.assertIs(first.result(4), self.result)
            next_job, started = runtime._submit(self.work)
            self.assertTrue(started)
            self.assertIsNot(first, next_job)
            self.assertIs(next_job.result(4), self.result)

    def test_queued_old_generation_stops_before_resolution(self):
        runtime = self.enterContext(Playback())
        release = threading.Event()
        blocked = [runtime.jobs.executor.submit(release.wait, 4) for _ in range(4)]
        with patch.object(resolution, "resolve_once") as resolve:
            try:
                pending, _ = runtime._submit(self.work)
                runtime.reset_clients()
            finally:
                release.set()
            self.assertTrue(all(f.result(3) for f in blocked))
            with self.assertRaises(PlaybackUnavailable) as failure:
                pending.result(3)
            self.assertEqual(failure.exception.code, "transfer_result_changed")
            resolve.assert_not_called()

    def test_backoff_and_credentials_do_not_cross_backend_generations(self):
        runtime = self.enterContext(Playback())
        before = config.playback_settings()
        after = replace(before, api="https://next.invalid", password="synthetic-only")
        self.assertNotIn("synthetic-only", repr(after))
        with self.assertRaises(FrozenInstanceError):
            after.api = "https://changed.invalid"
        self.login.side_effect = [OSError("synthetic-only"), object()]
        with (
            patch.object(backend.operational_events, "emit"),
            patch.object(
                config,
                "playback_settings",
                return_value=before,
            ) as read,
        ):
            self.assertIsNone(runtime.backend.get_openlist())
            self.assertIsNone(runtime.backend.get_openlist())
            self.assertEqual(runtime.backend.login_error, "OSError")
            self.assertEqual(self.login.call_count, 1)
            read.return_value = after
            self.assertIsNotNone(runtime.backend.get_openlist())
            self.assertEqual(runtime.backend.login_error, "")
            self.assertEqual(self.login.call_count, 2)
            self.assertTrue(self.login.call_args.args == (after.api, after.user, after.password))

    def test_login_finishing_after_settings_change_cannot_publish_old_client(self):
        runtime = self.enterContext(Playback())
        before = config.playback_settings()
        after = replace(before, api="https://changed.invalid")
        with patch.object(config, "playback_settings", side_effect=[before, after, after, after]):
            with self.assertRaises(PlaybackUnavailable):
                runtime.backend.get_openlist()
            self.assertIsNotNone(runtime.backend.get_openlist())
            self.assertEqual(self.login.call_count, 2)

    def test_drive_change_cannot_reuse_previous_preferred_service(self):
        runtime = self.enterContext(Playback())
        with (
            patch.object(drive_runtime, "require_active") as check,
            patch.object(drive_runtime, "token", side_effect=["one", "one", "two"]),
            patch.object(backend.TransferService, "for_row", side_effect=[object(), object()]) as create,
        ):
            first = runtime.backend.get_transfer()
            self.assertIs(runtime.backend.get_transfer(), first)
            self.assertIsNot(runtime.backend.get_transfer(), first)
            check.side_effect = drive_runtime.DrivePluginError()
            self.assertIsNone(runtime.backend.get_transfer())
            self.assertEqual(create.call_count, 2)

    def test_only_the_application_that_committed_a_plugin_change_is_invalidated(self):
        with Playback() as left, Playback() as right:
            left_before, right_before = left._stamp(), right._stamp()
            with patch.object(drive_plugins, "update", return_value={"revision": 2}):
                result = connections.update_plugin("quark", {}, reset_clients=left.reset_clients)
            self.assertEqual(result, {"revision": 2})
            self.assertNotEqual(left_before, left._stamp())
            self.assertEqual(right_before, right._stamp())

    def test_subtitle_signal_during_last_pass_is_retained_and_coalesced(self):
        runtime = self.enterContext(Playback())
        started, release = threading.Event(), threading.Event()

        def recover(_):
            started.set()
            self.assertTrue(release.wait(4))

        with patch.object(subtitles, "recover_pending", side_effect=recover) as process:
            self.assertTrue(runtime.subtitles.schedule())
            try:
                self.assertTrue(started.wait(3))
                for _ in range(5):
                    self.assertFalse(runtime.subtitles.schedule())
            finally:
                release.set()
            runtime.subtitles._executor.submit(lambda: None).result(3)
            runtime.close()
            self.assertEqual(process.call_count, 2)

    def test_subtitle_close_discards_pending_pass_and_closes_thread_database(self):
        runtime = self.enterContext(Playback())
        started, release, stopped = (threading.Event() for _ in range(3))
        queue = runtime.subtitles
        shutdown = queue._executor.shutdown

        def recover(_):
            started.set()
            release.wait(4)
            raise OSError("fixture")

        def join(**kwargs):
            stopped.set()
            shutdown(**kwargs)

        with (
            patch.object(subtitles, "recover_pending", side_effect=recover) as process,
            patch.object(queue._executor, "shutdown", side_effect=join),
            patch.object(db, "close", wraps=db.close) as close,
            ThreadPoolExecutor(1) as pool,
        ):
            self.assertTrue(queue.schedule())
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(queue.schedule())
                drain = pool.submit(queue.close)
                self.assertTrue(stopped.wait(2))
                self.assertFalse(queue.schedule())
            finally:
                release.set()
            drain.result(3)
            process.assert_called_once()
            close.assert_called_once()
            self.assertFalse(queue._running or queue._again)

    def test_repair_is_coalesced_and_joined_without_a_thread_per_failure(self):
        heal = Mock()
        with (
            Playback(heal_remote=heal) as runtime,
            patch.object(
                media.strm_manager,
                "parse_live_remote_path",
                return_value="/folder/video",
            ),
        ):
            for _ in range(50):
                runtime.media.request_repair(self.result.url, epoch=0)
            runtime.media._repairs.submit(lambda: None).result(3)
        heal.assert_called_once_with("/folder/video")

    def test_download_rewrite_uses_one_secret_free_route_snapshot(self):
        routes = download_http.DownloadRoutes("https://public.invalid", "http://backend.invalid", True)
        with (
            patch.object(download_http.DownloadRoutes, "current", return_value=routes) as read,
            patch.object(download_http, "direct_opener") as factory,
        ):
            download_http.urlopen("https://public.invalid/d/video")
            read.assert_called_once()
            opened = factory.return_value.open.call_args.args[0]
            self.assertEqual(opened.full_url, "http://backend.invalid/d/video")
            self.assertEqual(opened.get_method(), "GET")
            self.assertTrue(all(handler.routes is routes for handler in factory.call_args.args))
            self.assertFalse(hasattr(routes, "password"))

    def test_prefetch_cannot_send_a_new_key_to_the_previous_jellyfin_host(self):
        with (
            Playback() as runtime,
            patch.object(config, "VOD_JELLYFIN_ENABLED", True),
            patch.object(config, "JELLYFIN2_API", "https://previous.invalid"),
            patch.object(
                config,
                "saved_runtime",
                return_value={
                    "jellyfin_api_base": "https://next.invalid",
                    "jellyfin_api_key": "synthetic",
                },
            ),
            patch("quark_vod.infrastructure.http.api_http.urlopen") as send,
        ):
            self.assertFalse(runtime.prefetch._watching(Work("剧集", "测试剧集", 1, 2)))
            send.assert_not_called()

    def test_owner_cannot_mix_roots_or_account_from_different_profiles(self):
        service = TransferService(QuarkDrive())
        first = config.playback_settings()
        second = replace(first, api="https://changed.invalid", root="/changed")
        with (
            patch.object(service.drive, "account_scope", return_value="synthetic"),
            patch.object(config, "playback_settings", side_effect=[first, second, second]),
            self.assertRaises(backend.TransferNotReady),
        ):
            drive_owners.bind(100, service)
        directory, name = drive_owners._location(100)
        self.assertFalse((Path(directory) / name).exists())

    def test_changed_settings_discard_the_ready_link_even_without_local_reset(self):
        with Playback() as runtime:
            runtime._stamp()
            runtime.ready.put(self.work.key, time.monotonic() + 30, self.result)
            with (
                patch.object(config, "PENDING_BASE_URL", "http://next.invalid"),
                patch.object(runtime, "_current_result") as validate,
                patch.object(runtime, "_submit", side_effect=PlaybackUnavailable("fixture miss")) as submit,
                self.assertRaisesRegex(PlaybackUnavailable, "fixture miss"),
            ):
                runtime.resolve_playback(self.work)
            validate.assert_not_called()
            submit.assert_called_once()
            self.assertFalse(runtime.ready.values)

    def test_fresh_generation_cannot_inherit_an_old_probe_completion(self):
        with Playback() as runtime:
            before = runtime.backend.probes

            def read(*args):
                runtime.reset_clients()
                return b"video-proof"

            with (
                patch.object(backend.download_http, "urlopen"),
                patch.object(backend.media_probe, "read_response", side_effect=read),
            ):
                self.assertTrue(runtime.backend.wait_direct_url_ready(self.result.url))
            self.assertIsNot(before, runtime.backend.probes)
            self.assertFalse(runtime.backend.probes._entries)
            self.assertIn(self.result.url, before._entries)

    def test_prefetch_observation_cannot_submit_or_overwrite_a_new_reservation_after_reset(self):
        with Playback() as runtime:
            queue = runtime.prefetch
            queue.delay = 0
            work = Work("剧集", "测试剧集", 1, 2, "hdr")
            self.assertTrue(queue.schedule(work))
            replacement = []

            def watching(_):
                runtime.reset_clients()
                self.assertTrue(queue.schedule(work))
                replacement.append(next(iter(queue.pending.values())))
                return True

            with (
                patch.object(queue, "_watching", side_effect=watching),
                patch.object(queue, "_submit") as submit,
            ):
                queue.tick()
            submit.assert_not_called()
            self.assertIs(next(iter(queue.pending.values())), replacement[0])

    def test_queued_repair_is_dropped_when_its_backend_has_changed(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def heal(remote):
            calls.append(remote)
            started.set()
            release.wait(3)

        with (
            Playback(heal_remote=heal) as runtime,
            patch.object(
                media.strm_manager,
                "parse_live_remote_path",
                side_effect=lambda path: path,
            ),
        ):
            try:
                runtime.media.request_repair("/first", epoch=0)
                self.assertTrue(started.wait(3))
                runtime.media.request_repair("/stale", epoch=0)
                runtime.reset_clients()
                runtime.media.request_repair("/late", epoch=0)
                runtime.media.request_repair("/current", epoch=1)
            finally:
                release.set()
            runtime.media._repairs.submit(lambda: None).result(3)
        self.assertEqual(calls, ["/first", "/current"])

    def test_late_failed_read_cannot_schedule_repair_for_the_new_backend(self):
        heal = Mock()
        with (
            Playback(heal_remote=heal) as runtime,
            patch.object(
                media.strm_manager,
                "parse_live_remote_path",
                return_value="/folder/video",
            ),
        ):

            def late_http_error(url, skip, index, on_unavailable):
                runtime.reset_clients()
                on_unavailable(url)
                raise cleaner.CleanStreamError(502, "upstream failed")

            with (
                patch.object(runtime.media.cache, "_fetch", side_effect=late_http_error),
                self.assertRaises(cleaner.CleanStreamError),
            ):
                runtime.media.cache.block("test", self.result.url, 0, 0)
        heal.assert_not_called()

    def test_probe_generation_change_cannot_activate_or_record_access(self):
        with Playback() as runtime:
            service = Mock()
            service.playback_url.return_value = self.result.url
            row = {"id": 7, "file_size": 42, "remote_path": "/test", "pan_type": "quark"}

            def read(*args, **kwargs):
                runtime.reset_clients()
                return True

            with (
                patch.object(config, "VOD_JELLYFIN_ENABLED", True),
                patch.object(runtime.backend, "wait_direct_url_ready", side_effect=read),
                patch.object(strm_activation, "activate") as activate,
                patch.object(db, "record_access") as access,
                self.assertRaises(PlaybackUnavailable) as error,
            ):
                runtime._finish_owned(self.work, 7, "/test", row, service, runtime._stamp())
            self.assertEqual(error.exception.code, "transfer_result_changed")
            activate.assert_not_called()
            access.assert_not_called()

    def test_quota_client_switch_is_a_redacted_retryable_error(self):
        fixture = "synthetic-admin"
        with (
            patch.object(config, "get_admin_token", return_value=fixture),
            TestClient(main.create_app()) as client,
            patch.object(
                client.app.state.playback.backend,
                "get_openlist",
                side_effect=PlaybackUnavailable("synthetic-private", "transfer_result_changed"),
            ),
        ):
            response = client.get("/api/admin/quota", headers={"Authorization": "Bearer " + fixture})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "transfer_result_changed")
        self.assertNotIn("synthetic-private", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_late_capability_probe_cannot_republish_previous_readiness(self):
        with Playback() as runtime:

            def late(_):
                runtime.reset_clients()
                return {"ready": True}

            with self.assertRaises(PlaybackUnavailable):
                runtime.probe_capability(late)
            self.assertFalse(runtime.latest_capability())
            result = runtime.probe_capability(lambda _: {"ready": True})
            result["ready"] = False
            self.assertTrue(runtime.latest_capability()["ready"])
            runtime.reset_clients()
            self.assertFalse(runtime.latest_capability())

    def test_old_request_cannot_start_a_range_after_waiting_for_stream_capacity(self):
        with Playback() as runtime:
            streams = runtime.media
            before = streams.generation()
            service = Mock()
            request = Mock(method="GET", headers={})
            row = {"id": 7, "remote_path": "/video.mp4", "file_size": 9}
            runtime.reset_clients()
            with patch.object(streams.cache, "open") as upstream:
                result = media_api._cached_media_owned(
                    streams,
                    request,
                    "v",
                    0,
                    row,
                    service,
                    generation=before,
                )
                self.assertEqual(result.status_code, 409)
                service.playback_url.assert_not_called()
                upstream.assert_not_called()
            self.assertEqual(streams.stream_slots._value, 32)

    def test_old_clean_response_is_closed_when_reset_during_open(self):
        with Playback() as runtime:
            streams = runtime.media
            source = Mock()
            request = Mock(method="GET", headers={})

            def upstream(*args, **kwargs):
                runtime.reset_clients()
                return source

            with patch.object(cleaner, "open_clean_stream", side_effect=upstream):
                result = media_api._clean_stream_open(
                    streams,
                    request,
                    self.result.url,
                    0,
                    generation=streams.generation(),
                )
            self.assertEqual(result.status_code, 409)
            source.close.assert_called_once()
            source.chunks.assert_not_called()
            self.assertEqual(streams.stream_slots._value, 32)

    def test_calendar_run_owns_and_closes_one_runtime_on_partial_failure(self):
        observed = []

        def fail(limit, resolve):
            observed.append(resolve.__self__)
            raise RuntimeError("failed while chasing")

        with patch.object(vod_automation, "_chase", side_effect=fail):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "failed while chasing"):
                    vod_automation.airing_chase()
        self.assertIsNot(observed[0], observed[1])
        for runtime in observed:
            with self.assertRaises(PlaybackUnavailable):
                runtime._submit(self.work)


if __name__ == "__main__":
    unittest.main()
