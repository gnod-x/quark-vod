"""Track B contracts using synthetic inventories, byte streams and local SQLite."""

import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

ROOT = tempfile.TemporaryDirectory(prefix="track-b-")
os.environ.update(
    VOD_BASE_DIR=ROOT.name,
    VOD_DATA_DIR=ROOT.name + "/data",
    VOD_STATE_DB=ROOT.name + "/data/state.db",
    VOD_ENV_FILE="",
    AI_PARSE_ENABLED="0",
    SELFHEAL_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.application.playback import media as media_links
from quark_vod.api.admin import cinema_api
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_plugins
from quark_vod.api.media import media_api
from quark_vod.infrastructure.cache import media_cache
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import source_selection
from quark_vod.engine.transfer import library_context
from quark_vod.application.cinema import catalog, jobs, sources, state
from quark_vod.engine.matching.source_identity import WorkContext
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed

URL = "https://pan.quark.cn/s/trackbfixture"
MEDIA = "https://media.invalid/sample"
TITLE = "Sample (2026)"


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT.name)))
        self.enterContext(patch.multiple(
            config,
            DATA_DIR=str(self.root / "data"),
            STATE_DB=str(self.root / "data/state.db"),
            CINEMA2_DIR=str(self.root / "cinema"),
        ))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("offline only")))
        self.addCleanup(db.close)


class RangeTests(IsolatedTest):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        super().setUp()
        self.body = bytes(range(256)) * 64
        self.reads = []
        self.enterContext(patch.object(cleaner, "open_clean_stream", side_effect=self.upstream))

    def upstream(self, url, skip, header, *, opener, on_unavailable=None):
        start, end = cleaner.parse_range_header(header)
        self.reads.append((skip, start))
        if start >= len(self.body):
            raise cleaner.CleanStreamError(416, "range not satisfiable")
        end = min(end, len(self.body) - 1)
        data = self.body[start:end + 1]
        bounds = f"bytes {start}-{end}/{len(self.body)}"
        return cleaner.CleanStream(
            io.BytesIO(data), 206, {"Content-Range": bounds}, 0, len(data),
        )

    def cache(self, block_size=1024, **options):
        cache = media_cache.RangeCache(block_size=block_size, **options)
        self.addCleanup(cache.close)
        return cache

    def test_known_suffix_fetches_only_the_tail_even_with_a_prefix(self):
        cache = self.cache(block_size=media_cache.BLOCK_SIZE)
        self.body = bytes(range(256)) * 32768
        status, headers, chunks = cache.open(
            "movie", MEDIA, 8, "bytes=-65536", known_total=len(self.body), content_type="video/quicktime",
        )
        self.assertEqual(status, 206)
        self.assertEqual(b"".join(chunks), self.body[-65536:])
        self.assertEqual(self.reads, [(8, 3 * cache.block_size)])
        self.assertEqual(headers["Content-Range"], "bytes 8323072-8388607/8388608")
        self.assertEqual(headers["Content-Length"], "65536")
        self.assertEqual(headers["Content-Type"], "video/quicktime")

    def test_cross_block_and_oversized_suffix_resolve_exact_bytes(self):
        for length in (1041, len(self.body) + 1):
            with self.subTest(length=length):
                self.reads.clear()
                cache = self.cache(prefetch_blocks=0)
                _, _, body = cache.open("video", MEDIA, 0, f"bytes=-{length}", known_total=len(self.body))
                self.assertEqual(b"".join(body), self.body[-length:])
                self.assertEqual(self.reads[0][1], max(0, len(self.body) - length) // 1024 * 1024)

    def test_stale_total_and_out_of_bounds_tail_are_gateway_errors(self):
        for size in (len(self.body) - 1, len(self.body) + 4096):
            with self.subTest(size=size):
                with self.assertRaisesRegex(cleaner.CleanStreamError, "^media size mismatch$") as caught:
                    self.cache().open("video", MEDIA, 0, "bytes=-64", known_total=size)
                self.assertEqual(caught.exception.status, 502)
        self.assertNotIn((0, 0), self.reads)
        with self.assertRaises(cleaner.CleanStreamError) as normal:
            self.cache().open("video", MEDIA, 0, "bytes=32768-", known_total=len(self.body))
        self.assertEqual(normal.exception.status, 416)

    def test_unknown_and_invalid_hints_use_the_original_size_discovery(self):
        for size in (None, True, -1, 0, "16384", 100.0):
            with self.subTest(size=size):
                self.reads.clear()
                _, headers, body = self.cache().open("v", MEDIA, 0, "bytes=-17", known_total=size)
                self.assertEqual(b"".join(body), self.body[-17:])
                self.assertEqual(self.reads, [(0, 0), (0, 15360)])
                self.assertEqual(headers["Content-Type"], "video/mp4")

    def test_rejected_suffix_block_cannot_poison_retry_after_origin_recovers(self):
        cache = self.cache()
        expected = len(self.body)
        self.body += b"x"
        with self.assertRaisesRegex(cleaner.CleanStreamError, "media size mismatch"):
            cache.open("v", MEDIA, 0, "bytes=-32", known_total=expected)
        self.body = b"y" * expected
        _, _, stream = cache.open("v", MEDIA, 0, "bytes=-32", known_total=expected)
        self.assertEqual(b"".join(stream), b"y" * 32)
        self.assertEqual(self.reads, [(0, 15360), (0, 15360)])

    def test_registered_length_checked_before_serving_or_caching_any_first_block(self):
        service = SimpleNamespace(playback_url=lambda path: MEDIA)
        row = {"id": 42, "remote_path": "sample.mkv", "file_size": len(self.body) + 8 - 1}
        cache = self.cache()
        for method in ("HEAD", "GET"):
            for header in ("", "bytes=0-5", "bytes=10-", "bytes=2048-2050"):
                with self.subTest(method=method, header=header), patch.object(self.runtime.media, "cache", cache):
                    request = SimpleNamespace(method=method, headers={"range": header})
                    result = media_api._cached_media_owned(
                        self.runtime.media, request, "v", 8, row, service,
                        generation=self.runtime.media.generation(),
                    )
                    self.assertEqual(result.status_code, 502)
                    self.assertEqual(cache._bytes, 0)
        cache.block("v", MEDIA, 8, 0)
        with self.assertRaisesRegex(cleaner.CleanStreamError, "media size mismatch"):
            cache.open("v", MEDIA, 8, "bytes=0-5", known_total=len(self.body) - 1)
        self.assertEqual(cache._bytes, 0)

    def test_late_prefetch_from_changed_origin_never_repopulates_bad_blocks(self):
        cache = self.cache(prefetch_workers=2, prefetch_blocks=2)
        started, release = threading.Event(), threading.Event()

        def changed(url, skip, index, on_unavailable):
            if index == 2:
                started.set()
                self.assertTrue(release.wait(3))
            return (b"a" * 1024, 4096) if not index else (b"b" * 1024, 4080)

        with patch.object(cache, "_fetch", side_effect=changed):
            _, _, chunks = cache.open("v", MEDIA, 8, "bytes=0-4095", known_total=4096)
            try:
                self.assertEqual(next(chunks), b"a" * 1024)
                self.assertTrue(started.wait(2))
                with self.assertRaisesRegex(cleaner.CleanStreamError, "media size mismatch"):
                    next(chunks)
            finally:
                release.set()
                cache._prefetch_pool.shutdown(wait=True)
        # A total mismatch invalidates the entire media scope, including the
        # previously matching first block.
        self.assertEqual(cache._bytes, 0)
        self.body = b"z" * 4096
        _, headers, chunks = cache.open("v", MEDIA, 8, "bytes=2048-2050", known_total=4096)
        self.assertEqual(headers["Content-Range"], "bytes 2048-2050/4096")
        self.assertEqual(b"".join(chunks), b"zzz")

    def test_failed_initial_read_releases_stream_slot_and_returns_fixed_gateway_error(self):
        service = SimpleNamespace(playback_url=lambda path: MEDIA)
        request = SimpleNamespace(method="GET", headers={"range": "bytes=24-"})
        row = {"id": 42, "remote_path": "test.mp4", "file_size": len(self.body)}
        slots = threading.BoundedSemaphore(1)
        cache = self.cache()
        with patch.multiple(self.runtime.media, cache=cache, stream_slots=slots), \
                patch.object(cache, "_fetch", side_effect=OSError("fixture-private-upstream")):
            response = media_api._cached_media_owned(
                self.runtime.media, request, "video", 0, row, service,
                generation=self.runtime.media.generation(),
            )
        self.assertEqual(response.status_code, 502)
        self.assertNotIn(b"fixture-private", response.body)
        self.assertTrue(slots.acquire(blocking=False))
        self.assertFalse(cache._flights)
        self.assertEqual(cache._bytes, 0)

    def test_registered_head_infers_type_and_subtracts_skip(self):
        service = SimpleNamespace(playback_url=lambda path: MEDIA)
        request = SimpleNamespace(method="HEAD", headers={"range": "bytes=-32"})
        cache = self.cache()
        with patch.object(self.runtime.media, "cache", cache):
            for extension, mime in (
                ("mov", "video/quicktime"), ("MKV", "video/x-matroska"),
                ("webm", "video/webm"), ("mp4", "video/mp4"), ("other", "video/mp4"),
            ):
                with self.subTest(extension=extension):
                    row = {"id": 42, "remote_path": "test." + extension, "file_size": len(self.body) + 8}
                    response = media_api._cached_media_owned(
                        self.runtime.media, request, extension, 8, row, service,
                        generation=self.runtime.media.generation(),
                    )
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.headers["content-type"], mime)
                    self.assertEqual(response.headers["content-length"], "32")
            self.assertEqual(self.reads, [(8, 15360)] * 5)
            for size in (True, None, 7, 8, "16392"):
                row["file_size"] = size
                response = media_api._cached_media_owned(
                    self.runtime.media, request, repr(size), 8, row, service,
                    generation=self.runtime.media.generation(),
                )
                self.assertEqual(response.status_code, 206)
                self.assertEqual(self.reads[-1], (8, 0))
        self.assertIsNone(cache._prefetch_pool)

    def drive_actions(self, *actions):
        """Exercise lease exclusion against a separate process in the fixture only."""
        script = """
import json
import sys

from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_plugins

statuses = []
for action in sys.argv[1:]:
    revision = drive_plugins.public_view()["revision"]
    try:
        drive_plugins.update("quark", {"revision": revision, "action": action})
        statuses.append(200)
    except drive_runtime.DrivePluginError as exc:
        statuses.append(exc.status)
print(json.dumps(statuses))
"""
        child = subprocess.run(
            [sys.executable, "-B", "-c", script, *actions],
            cwd=self.root,
            env={
                "HOME": str(self.root),
                "TMPDIR": str(self.root),
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "VOD_BASE_DIR": str(self.root),
                "VOD_DATA_DIR": config.DATA_DIR,
                "VOD_ENV_FILE": "",
            },
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return json.loads(child.stdout)

    def test_registered_suffix_checks_version_and_opens_tail_inside_the_drive_lease(self):
        db.init_db()
        remote = config.QUARK_VOD_ROOT.rstrip("/") + "/vod_example/fixture.mov"
        ident = history.seed(
            "电影", TITLE, 0, 0, status="done", pan_type="quark",
            remote_path=remote, file_size=len(self.body) + 8,
        )
        version = media_links.version
        expected = version(db.get_transfer_by_id(ident))
        held = []

        def check_version(row):
            value = version(row)
            held.append(dict(drive_runtime._held()))
            self.assertEqual(self.drive_actions("drain", "unload"), [200, 409])
            return value

        def open_tail(*args, **kwargs):
            held.append(dict(drive_runtime._held()))
            return self.upstream(*args, **kwargs)

        request = SimpleNamespace(method="HEAD", headers=Headers({"range": "bytes=-32"}))
        with patch.object(self.runtime.media, "cache", self.cache()), \
                patch.object(media_links, "version", side_effect=check_version), \
                patch.object(cleaner, "open_clean_stream", side_effect=open_tail):
            response = media_api.cached_media(request, ident, expected, 8, playback=self.runtime)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.headers["content-type"], "video/quicktime")
        self.assertEqual(self.reads, [(8, 15360)])
        self.assertTrue(held[0])
        self.assertEqual(held, [held[0], held[0]])
        self.assertFalse(drive_runtime._held())
        self.assertEqual(self.drive_actions("unload"), [200])

    def test_player_container_routing_preserves_skip_and_original_mkv(self):
        cleaned = MEDIA + "/clean?skip=8"
        with patch.object(media_links, "version", return_value="version"):
            for extension in ("mp4", "M4V", "mov", "mp41"):
                row = {"id": 42, "remote_path": "/test." + extension}
                target = urlsplit(media_links.player_url(row, cleaned))
                self.assertEqual(target.path, "/media/42")
                self.assertEqual(parse_qs(target.query), {"skip": ["8"], "v": ["version"]})
            row["remote_path"] = "test.mkv"
            self.assertEqual(media_links.player_url(row, MEDIA), MEDIA)
            self.assertEqual(media_links.player_url(row, cleaned), cleaned)

    def test_open_probes_do_not_start_prefetch_until_consumed(self):
        self.body = bytes(range(256)) * 16384
        cache = self.cache(block_size=1024 * 1024)
        with patch.object(cache, "_schedule_prefetch") as schedule:
            _, _, probe = cache.open("v", MEDIA, 0, "bytes=17-")
            next(probe)
            next(probe)
            probe.close()
            schedule.assert_not_called()
            _, _, stream = cache.open("v", MEDIA, 0, "bytes=17-")
            for _ in range(4):
                self.assertEqual(len(next(stream)), 128 * 1024)
                schedule.assert_not_called()
            next(stream)
            schedule.assert_called_once_with("v", MEDIA, 0, 1, 3, 0, len(self.body))
            self.assertEqual(b"".join(stream), self.body[17 + 5 * 128 * 1024:])
            self.assertEqual([c.args[3] for c in schedule.call_args_list], [1, 2, 3])

    def test_small_and_boundary_reads_prefetch_after_the_first_yield(self):
        for size in (16, 1024 * 1024):
            with self.subTest(size=size):
                self.body = b"x" * (3 * size)
                cache = self.cache(block_size=size)
                with patch.object(cache, "_schedule_prefetch") as schedule:
                    _, _, chunks = cache.open("v", MEDIA, 0, f"bytes={size - 3}-")
                    self.assertEqual(next(chunks), b"xxx")
                    schedule.assert_not_called()
                    next(chunks)
                    self.assertEqual(schedule.call_args_list[0].args[3:5], (1, 2))
                    chunks.close()

    def test_bounded_or_whole_stream_starts_at_first_yield(self):
        cache = self.cache()
        for header in ("", "bytes=1-2047"):
            with self.subTest(header=header), patch.object(cache, "_schedule_prefetch") as schedule:
                _, _, chunks = cache.open("v", MEDIA, 0, header)
                schedule.assert_not_called()
                next(chunks)
                schedule.assert_called_once()
                chunks.close()

    def test_physical_reservation_under_slow_prefetch(self):
        cache = self.cache(fetch_slots=5, prefetch_workers=8)
        release = threading.Event()
        background = [threading.Event() for _ in range(3)]
        interactive = [threading.Event() for _ in range(2)]

        def fetch(url, skip, index, on_unavailable):
            if index in (0, 1, 2):
                background[index].set()
            elif index in (10, 11):
                interactive[index - 10].set()
            if not release.wait(5):
                raise TimeoutError("fixture blocked")
            return b"x" * 1024, len(self.body)

        with patch.object(cache, "_fetch", side_effect=fetch) as transport, ThreadPoolExecutor(8) as pool:
            try:
                tasks = [pool.submit(cache._prefetch_one, "v", MEDIA, 0, i, 0) for i in range(3)]
                self.assertTrue(all(event.wait(2) for event in background))
                pool.submit(cache._prefetch_one, "v", MEDIA, 0, 3, 0).result(timeout=1)
                self.assertEqual(transport.call_count, 3)
                tasks.extend(pool.submit(cache.block, "v", MEDIA, 0, i) for i in (10, 11))
                self.assertTrue(all(event.wait(2) for event in interactive))
            finally:
                release.set()
            for task in tasks:
                task.result(timeout=2)
        self.assertFalse(cache._flights)

    def test_busy_key_or_upstream_slot_never_parks_a_prefetch_worker(self):
        cache = self.cache(fetch_slots=1)
        with ThreadPoolExecutor(1) as pool:
            with cache._block_lock((0, "v", MEDIA, 0, 1)):
                pool.submit(cache._prefetch_one, "v", MEDIA, 0, 1, 0).result(timeout=1)
            with cache._fetch_slots:
                pool.submit(cache._prefetch_one, "v", MEDIA, 0, 2, 0).result(timeout=1)
        self.assertEqual(self.reads, [])
        cache._prefetch_one("v", MEDIA, 0, 3, 0)
        self.assertEqual(self.reads, [])

    def test_shutdown_cancels_queued_keys_and_invalidated_flight_cannot_refill(self):
        cache = self.cache(prefetch_workers=1)
        entered, release = threading.Event(), threading.Event()

        def delayed(url, skip, index, on_unavailable):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("fixture blocked")
            return b"a" * cache.block_size, len(self.body)

        with patch.object(cache, "_fetch", side_effect=delayed):
            cache._schedule_prefetch("v", MEDIA, 0, 1, 3, 0)
            pool = cache._prefetch_pool
            try:
                self.assertTrue(entered.wait(2))
                cache.invalidate()
                with ThreadPoolExecutor(max_workers=1) as shutdown:
                    entered_shutdown = threading.Event()
                    original = pool.shutdown

                    def drain(**options):
                        entered_shutdown.set()
                        return original(**options)

                    with patch.object(pool, "shutdown", side_effect=drain):
                        stopped = shutdown.submit(cache.close)
                        try:
                            self.assertTrue(entered_shutdown.wait(2))
                            self.assertFalse(stopped.done())
                        finally:
                            release.set()
                        stopped.result(timeout=3)
            finally:
                release.set()
                pool.shutdown(wait=True)
        self.assertFalse(cache._prefetching)
        self.assertFalse(cache._flights)
        self.assertEqual(cache._bytes, 0)
        with self.assertRaises(cleaner.CleanStreamError):
            cache.block("v", MEDIA, 0, 1)
        fresh = self.cache(prefetch_workers=1)
        self.assertEqual(fresh.block("v", MEDIA, 0, 1)[0], self.body[1024:2048])

    def test_small_slot_counts_and_shared_flights_do_not_duplicate_reads(self):
        for count in (1, 2):
            cache = self.cache(fetch_slots=count)
            self.reads.clear()
            with ThreadPoolExecutor(6) as pool:
                tasks = [pool.submit(cache.block, "v", MEDIA, 0, 5) for _ in range(6)]
                for task in tasks:
                    self.assertEqual(task.result(timeout=2)[0], self.body[5120:6144])
            self.assertEqual(self.reads, [(0, 5120)])
            _, _, chunks = cache.open("v", MEDIA, 0, "bytes=0-4095")
            self.assertEqual(b"".join(chunks), self.body[:4096])


class CinemaTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.work = {
            "item": {"title": "Sample", "cat": "电影", "media_type": "movie", "year": "2026"},
            "season": 0,
            "episode": 0,
            "folder": TITLE,
            "detail": {},
        }
        self.candidate = SimpleNamespace(name="Sample", share_url=URL)
        for store in (sources._candidates, sources._file_candidates, sources._raw_candidates):
            store.clear()
            self.addCleanup(store.clear)

    def parent(self):
        return sources._candidates.issue({"work": self.work, "candidate": self.candidate})

    @staticmethod
    def profile(count=1):
        videos = []
        for i in range(count):
            raw = {"fid": f"exact-{i}", "file_name": f"sample-{i}.mkv", "size": 1024**3}
            videos.append({"name": raw["file_name"], "share": raw, "size": raw["size"]})
        return {"summary": {"matched_files": videos, "tree": []}, "state": "matched", "quality": {}}

    def client(self):
        app = FastAPI()
        app.include_router(cinema_api.create_router(lambda: None))
        return self.enterContext(TestClient(app))

    def test_expanding_twenty_one_shares_cannot_displace_parents_or_reexpand_files(self):
        parents = [self.parent() for _ in range(21)]
        with patch.object(sources, "_inspect_profile", return_value=self.profile(100)) as inspect, \
                patch.object(sources.selection_snapshot, "capture", return_value={"file": "signature"}):
            pages = [sources.list_source_files(dict(token=handle)) for handle in parents]
            self.assertEqual(len(sources._candidates), len(parents))
            self.assertEqual(len(sources._file_candidates), 2048)
            for handle in parents:
                choice = sources._resolve_choice_token(handle, parent_only=True)
                self.assertIs(choice["candidate"], self.candidate)
            first = pages[0]["files"][0]["token"]
            last = pages[-1]["files"][-1]["token"]
            self.assertNotIn(last, sources._candidates)
            with self.assertRaises(state.CandidatesExpired):
                sources._resolve_choice_token(first)
            with self.assertRaises(state.CandidatesExpired):
                sources.list_source_files(dict(token=last))
            self.assertEqual(inspect.call_count, len(parents))
        # Eviction in the other direction must also preserve a precise file choice.
        for _ in range(sources._candidates.capacity):
            sources._saved_candidate(self.work)
        with self.assertRaises(state.CandidatesExpired):
            sources._resolve_choice_token(parents[-1])
        self.assertEqual(sources._resolve_choice_token(last)["selected_fid"], "exact-99")

    def test_file_selection_survives_inspect_add_and_replace_without_reselecting(self):
        with patch.object(sources, "_inspect_profile", return_value=self.profile(2)):
            page = sources.list_source_files(dict(token=self.parent()))
        row = page["files"][1]
        self.assertNotIn("exact-1", json.dumps(row))
        choice = dict(token=row["token"])
        with patch.object(sources, "_share_service", side_effect=AssertionError("unexpected inspection")):
            self.assertEqual(sources.inspect_source(choice)["file"]["fid"], "exact-1")
        with patch.object(jobs, "_submit_job") as submit, patch.object(jobs, "_slots"):
            jobs.add_to_library(choice)
            jobs.replace_to_library(choice)
        self.assertEqual(submit.call_count, 2)
        for entry in submit.call_args_list:
            selected = entry.args[1]
            self.assertEqual(selected["selected_fid"], "exact-1")
            self.assertEqual(selected["inspection"]["fid"], "exact-1")
            self.assertIn("file", selected["selection"])

    def test_reloaded_drive_invalidates_both_parent_and_child(self):
        with patch.object(drive_runtime, "fingerprint", return_value="one"):
            parent = self.parent()
            with patch.object(sources, "_inspect_profile", return_value=self.profile()):
                page = sources.list_source_files(dict(token=parent))
        child = page["files"][0]["token"]
        with patch.object(drive_runtime, "fingerprint", return_value="two"):
            for handle in (parent, child):
                with self.assertRaises(state.CandidatesExpired):
                    sources._resolve_choice_token(handle)

    def test_raw_search_handle_also_expires_after_drive_reload(self):
        report = {"items": [{"name": "Sample", "share_url": URL}]}
        with patch.object(drive_runtime, "fingerprint", return_value="one"), \
                patch.object(sources.PanshareMatrix, "search_report", return_value=report):
            raw = sources.raw_pan_search("Sample")["items"][0]["token"]
        with patch.object(drive_runtime, "fingerprint", return_value="two"), \
                patch.object(sources, "_share_service") as driver:
            with self.assertRaises(state.CandidatesExpired):
                sources.inspect_raw_share(dict(token=raw))
            driver.assert_not_called()

    def test_display_only_file_without_provider_identity_cannot_issue_a_choice(self):
        profile = self.profile()
        item = profile["summary"]["matched_files"][0]
        item["fid"] = item["share"].pop("fid")
        with patch.object(sources, "_inspect_profile", return_value=profile):
            page = sources.list_source_files(dict(token=self.parent()))
        self.assertEqual(page["files"], [])
        self.assertFalse(sources._file_candidates)

    def test_queued_inspection_rechecks_drive_generation_at_admission(self):
        current = "first"
        service = Mock()

        def after_reload(url):
            nonlocal current
            current = "second"
            return service

        with patch.object(drive_runtime, "fingerprint", side_effect=lambda ident: current), \
                patch.object(sources, "_share_service", side_effect=after_reload), \
                patch.object(share_profile, "inspect_share_profile") as inspect:
            choices = sources._resolve_choice_token(self.parent())
            for inspect_choice in (sources._inspect_profile, sources._inspect):
                current = "first"
                with self.assertRaises(state.CandidatesExpired):
                    inspect_choice(choices)
            inspect.assert_not_called()
            service.inspect_share_video.assert_not_called()

    def test_exact_file_probe_uses_one_selector_and_rejects_an_unrelated_result(self):
        service = Mock()
        wrong, exact = self.profile(2)["summary"]["matched_files"]
        service.inspect_share_video.side_effect = [wrong, exact]
        selected = sources._resolve_choice_token(self.parent())
        selected["selected_fid"] = "exact-1"
        with patch.object(sources, "_share_service", return_value=service):
            with self.assertRaises(sources.selection_snapshot.SelectionError):
                sources._inspect(selected)
            self.assertNotIn("inspection", selected)
            self.assertEqual(sources._inspect(selected)["fid"], "exact-1")
        service.resolve_share.assert_not_called()
        service.share_files.assert_not_called()
        self.assertEqual(service.inspect_share_video.call_count, 2)
        for call in service.inspect_share_video.call_args_list:
            self.assertEqual(call.kwargs["selected_fid"], "exact-1")

    def test_display_only_probe_needs_raw_metadata_for_the_selection_snapshot(self):
        service = Mock()
        exact = self.profile(2)["summary"]["matched_files"][1]
        service.inspect_share_video.return_value = {"name": exact["name"], "fid": "exact-1"}
        service.resolve_share.return_value = ("fixture", "inventory", [])
        service.share_files.return_value = [exact["share"]]
        service.select_share_video.return_value = exact
        selected = sources._resolve_choice_token(self.parent())
        selected["selected_fid"] = "exact-1"
        with patch.object(sources, "_share_service", return_value=service):
            self.assertEqual(sources._inspect(selected)["fid"], "exact-1")
        service.share_files.assert_called_once_with("fixture", "inventory", [])
        self.assertIn("file", selected["selection"])
        for selector in (service.inspect_share_video, service.select_share_video):
            self.assertEqual(selector.call_args.kwargs["selected_fid"], "exact-1")
            self.assertEqual(selector.call_args.kwargs["share_title"], "Sample")

    def test_http_expiry_and_saved_entry_codes_are_specific(self):
        client = self.client()
        parent = self.parent()
        raw = sources._raw_candidates.issue({"candidate": self.candidate})
        for store, handle in ((sources._candidates, parent), (sources._raw_candidates, raw)):
            store[handle] = (0, store[handle][1])
        for operation, handle in (("files", parent), ("add", parent), ("replace", parent), ("raw-files", raw)):
            with self.subTest(operation=operation):
                reply = client.post("/api/admin/cinema/" + operation, json=dict(token=handle))
                self.assertEqual(reply.status_code, 409)
                self.assertEqual(reply.json(), dict(error="cinema_candidates_expired", code="cinema_candidates_expired"))
        saved = sources._saved_candidate(self.work)
        reply = client.post("/api/admin/cinema/files", json=dict(token=saved["token"]))
        self.assertEqual(reply.status_code, 400)
        self.assertEqual(reply.json(), dict(error="cinema_saved_entry_no_files", code="cinema_saved_entry_no_files"))

    def test_interactive_admission_waits_five_seconds_and_returns_retry_after(self):
        client = self.client()
        parent = self.parent()
        raw = sources._raw_candidates.issue({"candidate": self.candidate})
        with patch.object(sources, "_inspect_slots") as slots, patch.object(sources, "_share_service") as driver:
            slots.acquire.return_value = False
            for operation, handle in (("files", parent), ("raw-files", raw)):
                reply = client.post("/api/admin/cinema/" + operation, json=dict(token=handle))
                self.assertEqual(reply.status_code, 429)
                self.assertEqual(reply.headers["Retry-After"], "2")
                self.assertEqual(reply.json(), dict(error="cinema_inspect_busy", code="cinema_inspect_busy"))
            with self.assertRaises(state.InspectionBusy):
                sources.inspect_source(dict(token=parent))
            self.assertEqual([c.kwargs for c in slots.acquire.call_args_list], [{"timeout": 5}] * 3)
            slots.release.assert_not_called()
            driver.assert_not_called()

    def test_batch_admission_keeps_three_real_slots_for_interactive_calls(self):
        handles = [self.parent() for _ in range(6)]
        parked = threading.Event()
        release = threading.Event()
        entered = []
        guard = threading.Lock()

        def wait_for_consumer(*args, **kwargs):
            with guard:
                entered.append(True)
                if len(entered) == 3:
                    parked.set()
            if not release.wait(5):
                raise TimeoutError("fixture blocked")
            return share_profile._empty("empty_media")

        # Exercise admission independently of the smaller default executor.
        with ThreadPoolExecutor(6) as workers, ThreadPoolExecutor(1) as caller, \
                patch.object(sources, "_batch_pool", workers), \
                patch.object(sources, "_share_service", return_value=Mock()), \
                patch.object(share_profile, "inspect_share_profile", side_effect=wait_for_consumer), \
                patch.object(sources, "_profile_summary", return_value={"match_count": 0}):
            result = caller.submit(sources.inspect_batch, {"tokens": handles})
            try:
                self.assertTrue(parked.wait(2))
                with ExitStack() as stack:
                    for _ in range(3):
                        stack.enter_context(sources._inspection_slot(timeout=0))
                    with self.assertRaises(state.InspectionBusy):
                        with sources._inspection_slot(timeout=0):
                            self.fail("unexpected seventh inspection")
                with self.assertRaises(state.InspectionBusy):
                    with sources._inspection_slot(background=True, timeout=0):
                        self.fail("unexpected fourth background inspection")
            finally:
                release.set()
            rows = result.result(timeout=3)["results"]
            self.assertEqual([row["token"] for row in rows], handles)
            self.assertTrue(all(row["state"] in ("error", "empty_media") for row in rows))

    def test_failed_inspection_releases_both_tiers(self):
        for _ in range(7):
            with self.assertRaises(OSError), sources._inspection_slot(background=True, timeout=0):
                raise OSError("fixture")
        with ExitStack() as stack:
            for _ in range(6):
                stack.enter_context(sources._inspection_slot(timeout=0))


class ProfileTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.path = Path(config.DATA_DIR) / "share_profile_cache.db"
        self.files = [{
            "fid": "video-42",
            "file_name": "Sample.2026.1080p.mkv",
            "relative_path": "Sample/Sample.2026.1080p.mkv",
            "size": 700_000_000,
            "video_width": 3840,
            "video_height": 2160,
            "share_fid_token": "synthetic-private",
            "cookie": "synthetic-private",
            "season_structure": [1, 2],
        }]
        self.service = SimpleNamespace(
            resolve_share=Mock(return_value=("fixture", "inventory", [])),
            share_files=Mock(return_value=self.files),
            select_share_video=Mock(return_value={"share": self.files[0], "name": "Sample.mkv"}),
        )

    def inspect(self):
        candidate = SimpleNamespace(share_url=URL, name="Sample")
        pool = source_selection.InspectionPool(None, [], [candidate])
        with patch.object(source_selection.ShareInspection, "for_share", return_value=self.service), \
                patch.object(library_context, "library_work_context", return_value=WorkContext(TITLE)), \
                patch.object(db, "is_dead_source", return_value=False):
            return source_selection.inspect_candidates(
                "电影", TITLE, 0, [0], (), {"configured": True}, factory=lambda: None, pool=pool,
            )

    def test_live_wal_returns_latest_commit_and_never_uncommitted_or_stale_data(self):
        share_profile.record_full_tree(URL, {"files": self.files})
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            changed = json.dumps(share_profile._empty("dead"))
            writer.execute("UPDATE profiles SET profile=?", (changed,))
            self.assertEqual(share_profile.get_cached_profile(URL)["status"], "ok")
            writer.commit()
            self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 0)
            self.assertEqual(share_profile.get_cached_profile(URL)["status"], "dead")
            writer.execute("UPDATE profiles SET expires_at=0")
            writer.commit()
            self.assertIsNone(share_profile.get_cached_profile(URL))

    def test_lookup_is_read_only_and_secures_new_sqlite_sidecars(self):
        share_profile.record_dead_share(URL)
        before = self.path.stat()
        with share_profile._connect(readonly=True) as reader:
            self.assertEqual(reader.execute("PRAGMA query_only").fetchone()[0], 1)
            accessed = reader.execute("SELECT accessed_at FROM profiles").fetchone()[0]
            with self.assertRaises(sqlite3.OperationalError):
                reader.execute("DELETE FROM profiles")
        self.assertEqual(share_profile.get_cached_profile(URL)["status"], "dead")
        with share_profile._connect(readonly=True) as reader:
            self.assertEqual(reader.execute("SELECT accessed_at FROM profiles").fetchone()[0], accessed)
        self.assertEqual(self.path.stat().st_mtime_ns, before.st_mtime_ns)
        for entry in self.path.parent.glob(self.path.name + "*"):
            self.assertTrue(stat.S_ISREG(entry.lstat().st_mode))
            self.assertEqual(stat.S_IMODE(entry.stat().st_mode), 0o600)
            self.assertEqual(entry.stat().st_uid, os.getuid())

    def test_background_refresh_does_not_wait_for_an_older_wal_snapshot(self):
        share_profile.record_dead_share(URL)
        with ThreadPoolExecutor(1) as worker, closing(sqlite3.connect(self.path)) as reader:
            reader.execute("BEGIN")

            def snapshot():
                return json.loads(reader.execute("SELECT profile FROM profiles").fetchone()[0])["status"]

            self.assertEqual(snapshot(), "dead")
            write = worker.submit(share_profile.record_full_tree, URL, {"files": self.files})
            write.result(timeout=1)
            self.assertEqual(snapshot(), "dead")
            self.assertEqual(share_profile.get_cached_profile(URL)["status"], "ok")

    def test_empty_database_and_operational_failures_are_cache_misses(self):
        self.assertIsNone(share_profile.get_cached_profile(URL))
        self.assertFalse(self.path.parent.exists())
        self.path.parent.mkdir()
        self.path.touch(mode=0o600)
        with patch.object(sqlite3, "connect") as connect:
            self.assertIsNone(share_profile.get_cached_profile(URL))
            connect.assert_not_called()
        share_profile.record_dead_share(URL)
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("cannot open shm")):
            with share_profile._connect(readonly=True) as reader:
                self.assertIsNone(reader)
            self.assertIsNone(share_profile.get_cached_profile(URL))
            with self.assertRaises(sqlite3.OperationalError):
                share_profile.record_dead_share(URL)
        reader = Mock()
        reader.execute.side_effect = [None, sqlite3.OperationalError("unable to read WAL index")]
        with patch.object(sqlite3, "connect", return_value=reader) as connect:
            self.assertIsNone(share_profile.get_cached_profile(URL))
            self.assertEqual(connect.call_args.args[0], self.path.as_uri() + "?mode=ro")
            reader.close.assert_called_once()

    def test_unsafe_sidecars_rejected_before_sqlite_even_with_a_live_wal(self):
        share_profile.record_dead_share(URL)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("UPDATE profiles SET accessed_at=1")
            writer.commit()
            for suffix in ("-shm", "-wal"):
                sidecar = Path(str(self.path) + suffix)
                with self.subTest(suffix=suffix):
                    sidecar.chmod(0o644)
                    try:
                        with self.assertRaises(ValueError):
                            share_profile.get_cached_profile(URL)
                    finally:
                        sidecar.chmod(0o600)

    def test_movie_walk_populates_sanitized_profile_without_another_enumeration(self):
        result = self.inspect()
        self.assertTrue(result["covered"])
        self.assertTrue(result["found"][0]["is_4k"])
        self.service.share_files.assert_called_once_with("fixture", "inventory", [])
        cached = share_profile.get_cached_profile(URL)
        self.assertEqual(cached["status"], "ok")
        self.assertIsNone(cached["scan_season"])
        item, = cached["files"]
        self.assertEqual(item["fid"], "video-42")
        self.assertEqual(item["quality"]["tier"], "4k")
        self.assertFalse(item["quality"]["verified"])
        self.assertEqual(item["season_structure"], [1, 2])
        self.assertNotIn("synthetic-private", json.dumps(cached))
        self.assertIn("share_fid_token", self.files[0])

    def test_native_full_walk_preserves_directory_and_archive_evidence_once(self):
        drive = Mock()
        drive.inventory_scope.return_value = (str(self.root), "synthetic")
        drive.resolve_share.return_value = ("fixture", "inventory", [
            {"dir": True, "fid": "dir-42", "file_name": "Sample"},
        ])
        drive.list_share_children.return_value = [
            {"file_name": "extras.zip", "size": 50}, *self.files,
        ]
        files = source_selection.share_inventory(TransferService(drive), URL, None)
        self.assertEqual(files[0]["parent_fid"], "dir-42")
        self.assertIn("share_fid_token", files[0])
        profile = share_profile.get_cached_profile(URL)
        self.assertEqual(profile["other_counts"]["archives"], 1)
        self.assertEqual(profile["dirs"], ["Sample"])
        self.assertEqual((profile["dir_count"], profile["max_depth_seen"]), (1, 1))
        self.assertNotIn("share_fid_token", profile["files"][0])
        drive.list_share_children.assert_called_once()

    def test_scoped_and_partial_walks_do_not_replace_an_existing_full_inventory(self):
        share_profile.record_full_tree(URL, {"files": self.files})
        expected = share_profile.get_cached_profile(URL)
        calls = []

        def scoped(*args, season=None):
            calls.append(season)
            return []

        self.service.share_files = scoped
        self.assertEqual(source_selection.share_inventory(self.service, URL, 2), [])
        self.assertEqual(calls, [2])
        self.service.share_files = lambda *args: []
        source_selection.share_inventory(self.service, URL, 2)
        for marker in ({"truncated": True}, {"scan_season": 2}, {"extras_skipped": True},
                       {"truncation_reason": "deadline"}):
            share_profile.record_full_tree(URL, {"files": [], **marker})
        self.service.share_files = Mock(side_effect=TransferFailed("分页不完整"))
        with self.assertRaises(TransferFailed):
            source_selection.share_inventory(self.service, URL, None)
        self.assertEqual(share_profile.get_cached_profile(URL), expected)

    def test_inventory_keeps_only_allowed_metadata_and_classifies_archive_and_empty(self):
        for archives, expected in ((1, "zip_only"), (0, "empty_media")):
            share_profile.record_full_tree(URL, {
                "files": [], "dirs": ["Archive"], "dir_count": 1, "max_depth_seen": 1,
                "other_counts": {"archives": archives, "unknown": "synthetic-private"},
                "untrusted": "synthetic-private",
            })
            profile = share_profile.get_cached_profile(URL)
            self.assertEqual(profile["status"], expected)
            self.assertEqual(profile["dirs"], ["Archive"])
            self.assertNotIn("synthetic-private", json.dumps(profile))

    def test_partial_adapter_evidence_never_proves_absence(self):
        class Files(list):
            pass

        share_profile.record_full_tree(URL, {"files": self.files})
        previous = share_profile.get_cached_profile(URL)
        for marker, value in (("status", "truncated"), ("truncation_reason", "deadline"),
                              ("extras_skipped", True), ("scan_season", 2), ("truncated", True)):
            with self.subTest(marker=marker):
                files = Files()
                setattr(files, marker, value)
                self.service.share_files.return_value = files
                with self.assertRaises(TransferFailed):
                    source_selection.share_inventory(self.service, URL, None)
                self.assertEqual(share_profile.get_cached_profile(URL), previous)

    def test_confirmed_dead_is_recorded_but_auth_and_transient_failures_are_not(self):
        for message in (
            "HTTP 429", "登录已过期", "cookie 已失效", "检查任务已取消", "request timed out",
            "request timed out after 41011 ms", "connection refused on port 41012",
            "分享提取码已过期", "分享访问密码已失效",
        ):
            self.service.resolve_share.side_effect = TransferFailed(message)
            self.assertEqual(self.inspect()["errors"], 1)
            self.assertIsNone(share_profile.get_cached_profile(URL))
        failure = TransferFailed("share unavailable")
        failure.business_code = 41011
        self.service.resolve_share.side_effect = failure
        self.assertEqual(self.inspect()["errors"], 1)
        self.assertEqual(share_profile.get_cached_profile(URL)["status"], "dead")
        self.service.share_files.assert_not_called()

    def test_explicit_share_business_errors_still_prove_expiry(self):
        for message in ("41012", "解析分享失败: 41011", "upstream HTTP 404 [bcode=41031]",
                        "分享已过期", "用户已取消了分享"):
            with self.subTest(message=message):
                self.assertTrue(share_profile._confirmed_dead(TransferFailed(message)))

    def test_cache_failures_are_isolated_from_both_success_and_original_failure(self):
        for failure in (OSError(), ValueError(), sqlite3.OperationalError(), sqlite3.IntegrityError()):
            with self.subTest(failure=type(failure)), patch.object(share_profile, "_store_profile", side_effect=failure):
                self.service.resolve_share.side_effect = None
                self.assertTrue(self.inspect()["covered"])
                original = TransferFailed("分享已取消")
                self.service.resolve_share.side_effect = original
                with self.assertRaises(TransferFailed) as caught:
                    source_selection.share_inventory(self.service, URL, 2)
                self.assertIs(caught.exception, original)


class NfoTests(IsolatedTest):
    def metadata(self, kind, title_xml, year="2026"):
        path = self.root / kind / TITLE / (kind + ".nfo")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"<{kind}>{title_xml}<tmdbid>42</tmdbid><year>{year}</year></{kind}>",
            encoding="utf-8",
        )
        info = path.stat()
        return catalog._library_metadata(path, info.st_mtime_ns, info.st_size, info.st_ino)

    def test_missing_blank_and_whitespace_titles_rejected_for_both_kinds(self):
        for kind in ("movie", "tvshow"):
            for title_xml in ("", "<title/>", "<title> \n\t </title>", "<title>Other</title>"):
                with self.subTest(kind=kind, title=title_xml):
                    self.assertIsNone(self.metadata(kind, title_xml))

    def test_valid_normalized_title_still_requires_consistent_years(self):
        for kind in ("movie", "tvshow"):
            with self.subTest(kind=kind):
                self.assertIsNone(self.metadata(kind, "<title>Sample (2025)</title>"))
                self.assertIsNone(self.metadata(kind, "<title>Sample</title>", "2024"))
                item = self.metadata(kind, "<title> ＳＡＭＰＬＥ (2026) </title>")
                self.assertEqual((item["id"], item["year"]), (42, "2026"))

    def test_conflicting_repeated_nfo_fields_do_not_pass_by_order(self):
        for extra in ("<title>Other</title>", "<tmdbid>43</tmdbid>", "<year>2026</year><year>2024</year>"):
            with self.subTest(extra=extra):
                self.assertIsNone(self.metadata("movie", "<title>Sample</title>" + extra))


if __name__ == "__main__":
    unittest.main(verbosity=2)
