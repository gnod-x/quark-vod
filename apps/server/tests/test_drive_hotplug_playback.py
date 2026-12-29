"""Playback integration against the hotplug admission/lease contract.

All identities, media bytes and upstream results are synthetic. The lease
fixture checks host integration; the plugin manager tests own real flock races.
"""
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BOOT = tempfile.TemporaryDirectory(prefix="vod-hotplug-playback-")
for key in tuple(os.environ):
    if key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_")):
        os.environ.pop(key, None)
os.environ.update(
    VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
    VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0",
    VOD_JELLYFIN_ENABLED="0", SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.engine.transfer import strm_activation
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import backend as playback_backend
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.application.playback import media as media_links
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_owners, drive_plugins
from quark_vod.infrastructure.cache import media_cache
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.domain.shares import UnsupportedDriveError
from quark_vod.domain.identity import Work
from quark_vod.engine.transfer.transfer import TransferService

SETTINGS = {
    "enabled": True, "account_id": "fixture-account", "root_id": "7",
    "write_mount": "/fixture-write", "write_root": "/fixture-write/vod",
    "play_mount": "/fixture-play", "play_root": "/fixture-play/vod",
    "cookie": "synthetic-private-cookie",
}


class SyntheticDrive(MountedDrive):
    drive_id = "p115"
    credential_fields = ("cookie",)

    def media_url(self, path):
        return "http://fixture.invalid/d" + self.paths.play(path)


class PlaybackAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.temporary = tempfile.TemporaryDirectory(prefix="vod-hotplug-row-")
        self.addCleanup(self.temporary.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = Path(self.temporary.name)
        self.stack.enter_context(patch.multiple(
            config, DATA_DIR=str(directory / "data"),
            STATE_DB=str(directory / "data" / "state.db"),
            VOD_JELLYFIN_ENABLED=False, PENDING_BASE_URL="http://fixture.invalid",
        ))
        self.stack.enter_context(patch.dict(os.environ, {"VOD_PREFETCH_ENABLED": "0"}))
        db.close()
        db.init_db()
        self.addCleanup(db.close)
        self.runtime.ready.values.clear()
        self.addCleanup(self.runtime.ready.values.clear)
        self.work = Work("电影", "合成热插拔影片 (2026)")
        self.remote = "/fixture-write/vod/vod_fixture/合成影片.mkv"
        self.tid = history.seed(
            *self.work.args, status="done", pan_type="p115",
            remote_path=self.remote, file_size=1024,
        )
        self.service = TransferService(SyntheticDrive(SETTINGS))
        drive_owners.bind(self.tid, self.service)
        self.state = "active"
        self.generation = "first-generation"
        self.local = threading.local()
        self.factory = self.stack.enter_context(patch.object(
            playback_backend.TransferService, "for_row", side_effect=self.local_factory))
        self.openlist = self.stack.enter_context(patch.object(
            self.runtime.backend, "get_openlist", return_value=None))
        self.stack.enter_context(patch.object(
            drive_runtime, "fingerprint", side_effect=self.fingerprint))
        self.stack.enter_context(patch.object(
            drive_runtime, "operation", side_effect=self.operation))
        self.probe = self.stack.enter_context(patch.object(
            self.runtime.backend, "wait_direct_url_ready", return_value=True))
        self.stack.enter_context(patch.object(
            self.runtime.backend.probes, "clean_url_if_obfuscated", side_effect=lambda value: value))
        self.activate = self.stack.enter_context(patch.object(
            strm_activation, "activate"))
        self.stack.enter_context(patch("quark_vod.application.playback.subtitles.SubtitleRecovery.schedule"))

    def row(self):
        return db.get_transfer_by_id(self.tid)

    def fingerprint(self, drive_id):
        return self.state + ":" + self.generation if drive_id == "p115" else ""

    @contextmanager
    def operation(self, service):
        depth = getattr(self.local, "depth", 0)
        if not depth and self.state != "active":
            raise UnsupportedDriveError("synthetic plugin unavailable")
        self.local.depth = depth + 1
        try:
            yield
        finally:
            self.local.depth = depth

    def local_factory(self, row, client=None, capability="inspect", **kwargs):
        if self.state != "active" and not getattr(self.local, "depth", 0):
            raise UnsupportedDriveError("synthetic plugin unavailable")
        drive_owners.require(row, self.service)
        return self.service

    def cache(self, *, generation=None, drive_id="p115"):
        result = playback_outcome.PlaybackResult(
            "http://fixture.invalid/old-media", self.tid, self.remote,
            drive_id, self.fingerprint("p115") if generation is None else generation,
            media_links.version(self.row()),
        )
        self.runtime.ready.values[self.work.key] = (time.monotonic() + 300, result)
        return result

    def test_ready_hit_checks_local_owner_without_cloud_or_openlist_login(self):
        expected = self.cache()
        with patch.object(self.runtime, "_submit", side_effect=AssertionError("cache miss")), \
                patch.object(self.service.drive, "media_url", side_effect=AssertionError("cloud call")):
            actual = self.runtime.resolve_playback(self.work)
        self.assertIs(actual, expected)
        self.openlist.assert_not_called()
        self.factory.assert_called_once()
        self.assertIsNone(self.factory.call_args.args[1])
        self.assertEqual(self.factory.call_args.kwargs["capability"], "playback")
        self.probe.assert_not_called()

    def test_draining_or_unloaded_plugin_cannot_return_cached_ready_url(self):
        for state in ("draining", "unloaded"):
            with self.subTest(state=state):
                self.state = "active"
                self.cache()
                self.state = state
                with patch.object(self.runtime, "_submit") as submit:
                    with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                        self.runtime.resolve_playback(self.work)
                self.assertEqual(caught.exception.code, "unsupported_drive")
                submit.assert_not_called()
                self.assertNotIn(self.work.key, self.runtime.ready.values)

    def test_changed_generation_discards_ready_url_and_reenters_resolution(self):
        original = self.cache()
        self.generation = "second-generation"
        replacement = playback_outcome.PlaybackResult(
            "http://fixture.invalid/new-media", self.tid, self.remote,
            "p115", self.fingerprint("p115"), media_links.version(self.row()),
        )
        future = Future()
        future.set_result(replacement)
        with patch.object(self.runtime, "_submit", return_value=(future, True)) as submit:
            actual = self.runtime.resolve_playback(self.work)
        self.assertIs(actual, replacement)
        self.assertIsNot(actual, original)
        submit.assert_called_once_with(self.work, stamp=self.runtime._stamp(), authorize=None)

    def test_cached_result_with_another_persisted_drive_is_not_reused(self):
        self.cache(drive_id="quark")
        replacement = playback_outcome.PlaybackResult(
            "http://fixture.invalid/verified-native", self.tid, self.remote,
            "p115", self.fingerprint("p115"), media_links.version(self.row()),
        )
        future = Future()
        future.set_result(replacement)
        with patch.object(self.runtime, "_submit", return_value=(future, True)) as submit:
            self.assertIs(self.runtime.resolve_playback(self.work), replacement)
        submit.assert_called_once()

    def test_joined_future_rechecks_lease_generation_and_file_before_return(self):
        result = self.cache()
        self.runtime.ready.clear()
        future = Future()
        future.set_result(result)
        for changed in ("generation", "size", "draining"):
            with self.subTest(changed=changed):
                self.generation = "changed" if changed == "generation" else "first-generation"
                self.state = "draining" if changed == "draining" else "active"
                history.seed(*self.work.args, file_size=4096 if changed == "size" else 1024)
                with patch.object(self.runtime, "_submit", return_value=(future, False)) as submit:
                    with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                        self.runtime.resolve_playback(self.work)
                self.assertEqual(caught.exception.code, "unsupported_drive" if changed == "draining"
                                 else "transfer_result_changed")
                submit.assert_called_once_with(self.work, stamp=self.runtime._stamp(), authorize=None)
                self.assertNotIn(self.work.key, self.runtime.ready.values)
        self.openlist.assert_not_called()
        self.probe.assert_not_called()

    def test_drain_between_media_validation_and_publication_cannot_deliver_old_link(self):
        for cached in (True, False):
            self.state = "active"
            result = self.cache()
            if not cached:
                self.runtime.ready.clear()
            future = Future()
            future.set_result(result)
            version = media_links.version

            def drain(row):
                observed = version(row)
                self.assertEqual(self.local.depth, 1)
                self.state = "draining"
                self.generation = "draining-" + str(cached)
                return observed

            with (
                self.subTest(cached=cached),
                patch.object(media_links, "version", side_effect=drain),
                patch.object(self.runtime, "_submit", return_value=(future, False)),
                self.assertRaises(playback_outcome.PlaybackUnavailable),
            ):
                self.runtime.resolve_playback(self.work)
            self.assertNotIn(self.work.key, self.runtime.ready.values)
            self.assertEqual(self.local.depth, 0)

    def test_joined_success_populates_cache_after_lease_validation(self):
        result = self.cache()
        self.runtime.ready.clear()
        future = Future()
        future.set_result(result)
        observed = []
        version = media_links.version

        def verify(row):
            observed.append(self.local.depth)
            return version(row)

        with patch.object(self.runtime, "_submit", return_value=(future, False)) as submit, \
                patch.object(media_links, "version", side_effect=verify):
            self.assertIs(self.runtime.resolve_playback(self.work), result)
            self.assertIs(self.runtime.resolve_playback(self.work), result)
        self.assertEqual(observed, [1, 1])
        submit.assert_called_once()
        self.openlist.assert_not_called()
        self.probe.assert_not_called()

    def test_missing_owner_blocks_a_durable_cached_record_without_repair(self):
        self.cache()
        directory, name = drive_owners._location(self.tid)
        owner = Path(directory) / name
        owner.unlink()
        with patch.object(self.runtime, "_submit") as submit:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                self.runtime.resolve_playback(self.work)
        self.assertEqual(caught.exception.code, "transfer_owner_unavailable")
        self.assertFalse(owner.exists())
        self.assertEqual(self.row()["status"], "done")
        submit.assert_not_called()
        self.probe.assert_not_called()

    def test_changed_account_or_root_blocks_old_ready_url(self):
        for changes in ({"account_id": "another-account"}, {"root_id": "another-root"}):
            with self.subTest(changes=changes):
                self.cache()
                self.service = TransferService(SyntheticDrive(dict(SETTINGS, **changes)))
                with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                    self.runtime.resolve_playback(self.work)
                self.assertEqual(caught.exception.code, "transfer_owner_unavailable")
                self.assertEqual(self.row()["remote_path"], self.remote)

    def test_corrupt_owner_does_not_leak_or_get_overwritten_by_cache_guard(self):
        self.cache()
        directory, name = drive_owners._location(self.tid)
        owner = Path(directory) / name
        private = '{"synthetic-private-cookie":'
        owner.write_text(private)
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
            self.runtime.resolve_playback(self.work)
        self.assertNotIn("synthetic-private-cookie", str(caught.exception))
        self.assertEqual(owner.read_text(), private)
        self.assertEqual(self.row()["status"], "done")

    def test_finish_holds_one_business_lease_through_probe_activation_and_access(self):
        observed = []
        def observe(stage):
            self.assertGreater(getattr(self.local, "depth", 0), 0, stage)
            observed.append(stage)
        def ready(*args, **kwargs):
            observe("probe")
            self.state = "draining"
            return True
        self.probe.side_effect = ready
        self.activate.side_effect = lambda *args, **kwargs: observe("activation")
        with patch.object(config, "VOD_JELLYFIN_ENABLED", True), \
                patch.object(db, "record_access", side_effect=lambda tid: observe("access")):
            result = self.runtime.finish(self.work, self.tid, self.remote)
        self.assertEqual(observed, ["probe", "activation", "access"])
        self.assertEqual(result.drive_id, "p115")
        self.assertEqual(result.drive_fingerprint, self.fingerprint("p115"))
        self.assertEqual(getattr(self.local, "depth", 0), 0)
        with self.assertRaises(playback_outcome.PlaybackUnavailable):
            with self.runtime.backend.admitted_url(self.row()):
                self.fail("an unverified owner cannot yield a playback URL")

    def test_readiness_failure_releases_publication_lease_without_access(self):
        self.probe.return_value = False
        with patch.object(db, "record_access") as access:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                self.runtime.finish(self.work, self.tid, self.remote)
        self.assertEqual(caught.exception.code, "saved_not_ready")
        self.assertEqual(getattr(self.local, "depth", 0), 0)
        access.assert_not_called()
        self.activate.assert_not_called()
        self.assertEqual(self.row()["status"], "done")

    def test_activation_failure_releases_publication_lease_and_preserves_row(self):
        self.activate.side_effect = OSError("synthetic failure")
        with patch.object(config, "VOD_JELLYFIN_ENABLED", True), \
                patch.object(db, "record_access") as access:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                self.runtime.finish(self.work, self.tid, self.remote)
        self.assertEqual(caught.exception.code, "activation_failed")
        self.assertEqual(getattr(self.local, "depth", 0), 0)
        access.assert_not_called()
        self.assertEqual(self.row()["remote_path"], self.remote)

    def test_finish_refuses_old_remote_result_before_any_upstream_access(self):
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
            self.runtime.finish(self.work, self.tid, self.remote + ".stale")
        self.assertEqual(caught.exception.code, "transfer_result_changed")
        self.factory.assert_not_called()
        self.openlist.assert_not_called()
        self.probe.assert_not_called()

    def test_finish_refuses_result_from_another_work(self):
        other = Work(self.work.cat, "另一合成影片 (2026)")
        with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
            self.runtime.finish(other, self.tid, self.remote)
        self.assertEqual(caught.exception.code, "transfer_result_changed")
        self.factory.assert_not_called()
        self.probe.assert_not_called()

    def test_saved_url_account_verification_failure_is_a_sanitized_playback_error(self):
        from quark_vod.domain.transfer_errors import TransferNotReady
        with patch.object(self.service.drive, "media_url",
                          side_effect=TransferNotReady("synthetic-private-cookie")):
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                with self.runtime.backend.admitted_url(self.row()):
                    self.fail("an unverified owner cannot yield a playback URL")
        self.assertEqual(caught.exception.code, "saved_not_ready")
        self.assertNotIn("synthetic-private-cookie", str(caught.exception))
        self.assertEqual(getattr(self.local, "depth", 0), 0)

    def test_finish_account_verification_failure_cannot_publish_or_record_access(self):
        from quark_vod.domain.transfer_errors import TransferNotReady
        with patch.object(self.service.drive, "media_url",
                          side_effect=TransferNotReady("synthetic-private-cookie")), \
                patch.object(db, "record_access") as access:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                self.runtime.finish(self.work, self.tid, self.remote)
        self.assertEqual(caught.exception.code, "saved_not_ready")
        access.assert_not_called()
        self.probe.assert_not_called()
        self.assertNotIn("synthetic-private-cookie", str(caught.exception))

    def test_saved_url_is_computed_inside_plugin_operation(self):
        def direct(path):
            self.assertEqual(path, self.remote)
            self.assertGreater(getattr(self.local, "depth", 0), 0)
            return "http://fixture.invalid/guarded"
        with patch.object(self.service, "playback_url", side_effect=direct):
            with self.runtime.backend.admitted_url(self.row()) as saved:
                self.assertEqual(saved, "http://fixture.invalid/guarded")
        self.assertEqual(getattr(self.local, "depth", 0), 0)


class MediaGenerationTests(unittest.TestCase):
    def setUp(self):
        self.row = {
            "id": 7, "pan_type": "quark", "remote_path": "/fixture/vod/file.mp4",
            "file_size": 32,
        }

    def test_unmanaged_builtin_version_is_stable_until_backend_changes(self):
        with patch.object(drive_runtime, "fingerprint", return_value=""):
            expected = media_links.version(self.row)
            self.assertEqual(media_links.version(self.row), expected)
            with patch.object(config, 'OPENLIST_PUBLIC', 'https://other-backend.invalid'):
                self.assertNotEqual(media_links.version(self.row), expected)

    def test_state_or_generation_changes_invalidate_the_same_saved_row(self):
        identities = []
        for fingerprint in ("active:first", "draining:first", "unloaded:first", "active:second"):
            with patch.object(drive_runtime, "fingerprint", return_value=fingerprint):
                identities.append(media_links.version(self.row))
        self.assertEqual(len(set(identities)), 4)

    def test_new_generation_cannot_reuse_old_generation_media_blocks(self):
        cache = media_cache.RangeCache(block_size=16, max_bytes=64, prefetch_blocks=0)
        self.addCleanup(cache.close)
        bodies = [b"a" * 32, b"b" * 32]
        calls = []
        def upstream(url, skip, range_header, *, opener=None, on_unavailable=None):
            calls.append(range_header)
            start, end = map(int, range_header[6:].split("-"))
            body = bodies[len(calls) - 1]
            data = body[start:end + 1]
            return cleaner.CleanStream(
                io.BytesIO(data), 206,
                {"Content-Range": f"bytes {start}-{end}/{len(body)}"}, 0, len(data),
            )
        results = []
        with patch.object(cleaner, "open_clean_stream", side_effect=upstream):
            for generation in ("active:first", "active:second"):
                with patch.object(drive_runtime, "fingerprint", return_value=generation):
                    identity = media_links.version(self.row)
                _, _, chunks = cache.open(identity, "http://fixture.invalid/same-path", 0, "bytes=0-3")
                results.append(b"".join(chunks))
        self.assertEqual(results, [b"aaaa", b"bbbb"])
        self.assertEqual(len(calls), 2)


class RealLeaseCase(unittest.TestCase):
    """Use the actual shared-state manager and a separate process for drains."""

    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.temporary = tempfile.TemporaryDirectory(prefix="vod-hotplug-real-")
        self.addCleanup(self.temporary.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.temporary.name) / "data"
        self.stack.enter_context(patch.multiple(
            config, DATA_DIR=str(self.directory),
            STATE_DB=str(self.directory / "state.db"),
            VOD_JELLYFIN_ENABLED=False, PENDING_BASE_URL="http://fixture.invalid",
        ))
        self.stack.enter_context(patch.dict(os.environ, {"VOD_PREFETCH_ENABLED": "0"}))
        db.close()
        db.init_db()
        self.addCleanup(db.close)
        self.runtime.ready.values.clear()
        self.addCleanup(self.runtime.ready.values.clear)
        self.work = Work("电影", "真实租约合成影片 (2026)")
        self.remote = config.QUARK_VOD_ROOT.rstrip("/") + "/vod_fixture/file.mkv"
        self.tid = history.seed(
            *self.work.args, status="done", pan_type="quark",
            remote_path=self.remote, file_size=1024,
        )
        self.openlist = self.stack.enter_context(patch.object(
            self.runtime.backend, "get_openlist", return_value=None))
        self.probe = self.stack.enter_context(patch.object(
            self.runtime.backend, "wait_direct_url_ready", return_value=True))
        self.stack.enter_context(patch.object(
            self.runtime.backend.probes, "clean_url_if_obfuscated", side_effect=lambda value: value))
        self.activate = self.stack.enter_context(patch.object(strm_activation, "activate"))
        self.stack.enter_context(patch("quark_vod.application.playback.subtitles.SubtitleRecovery.schedule"))

    def change_in_other_process(self, *actions, drive_id="quark"):
        script = (
            "import json, sys\n"
            "from quark_vod.infrastructure.config import config; from quark_vod.engine.drives import drive_plugins; from quark_vod.infrastructure.drives import runtime as drive_runtime\n"
            "config.DATA_DIR = sys.argv[1]\n"
            "result = []\n"
            "drive_id = sys.argv[2]\n"
            "for action in sys.argv[3:]:\n"
            "    try:\n"
            "        revision = drive_plugins.public_view()['revision']\n"
            "        drive_plugins.update(drive_id, {'revision': revision, 'action': action})\n"
            "        result.append(200)\n"
            "    except drive_runtime.DrivePluginError as exc:\n"
            "        result.append(exc.status)\n"
            "print(json.dumps(result))\n"
        )
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
        child = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.directory), drive_id, *actions],
            check=True, capture_output=True, text=True, env=env, timeout=15,
        )
        return json.loads(child.stdout.strip().splitlines()[-1])

    def cache(self):
        result = playback_outcome.PlaybackResult(
            "http://fixture.invalid/cached", self.tid, self.remote,
            "quark", drive_runtime.fingerprint("quark"), media_links.version(db.get_transfer_by_id(self.tid)),
        )
        self.runtime.ready.values[self.work.key] = (time.monotonic() + 300, result)
        return result

class RealLeasePlaybackTests(RealLeaseCase):
    def test_another_process_draining_blocks_a_still_resident_ready_cache(self):
        self.cache()
        self.assertEqual(self.change_in_other_process("drain"), [200])
        self.assertIn(self.work.key, self.runtime.ready.values)
        with patch.object(self.runtime, "_submit") as submit:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                self.runtime.resolve_playback(self.work)
        self.assertEqual(caught.exception.code, "unsupported_drive")
        submit.assert_not_called()
        self.openlist.assert_not_called()
        self.probe.assert_not_called()

    def test_actual_publication_lease_survives_drain_and_blocks_remote_unload(self):
        observed = []
        def ready(url, *, remote_path, transfer, expected_size):
            observed.extend(self.change_in_other_process("drain", "unload"))
            # This nested call must keep the original generation after drain.
            self.assertIn("/d/", transfer.playback_url(remote_path))
            return True
        self.probe.side_effect = ready
        with patch.object(config, "VOD_JELLYFIN_ENABLED", True):
            result = self.runtime.finish(self.work, self.tid, self.remote)
        self.assertEqual(observed, [200, 409])
        self.activate.assert_called_once()
        self.assertEqual(result.drive_id, "quark")
        self.assertEqual(self.change_in_other_process("unload"), [200])
        with self.assertRaises(playback_outcome.PlaybackUnavailable):
            with self.runtime.backend.admitted_url(db.get_transfer_by_id(self.tid)):
                self.fail("an unverified owner cannot yield a playback URL")

    def test_actual_reload_invalidates_ready_and_media_identity_without_cloud_checks(self):
        original = self.cache()
        row = dict(db.get_transfer_by_id(self.tid))
        original_media = media_links.version(row)
        self.assertEqual(self.change_in_other_process("drain", "unload", "load"), [200, 200, 200])
        self.assertNotEqual(media_links.version(row), original_media)
        replacement = playback_outcome.PlaybackResult(
            "http://fixture.invalid/new-generation", self.tid, self.remote,
            "quark", drive_runtime.fingerprint("quark"), media_links.version(db.get_transfer_by_id(self.tid)),
        )
        future = Future()
        future.set_result(replacement)
        with patch.object(self.runtime, "_submit", return_value=(future, True)):
            self.assertIs(self.runtime.resolve_playback(self.work), replacement)
        self.assertNotEqual(original.drive_fingerprint, replacement.drive_fingerprint)
        self.openlist.assert_not_called()
        self.probe.assert_not_called()

    def test_stale_service_rejected_between_factory_and_url_is_a_safe_playback_error(self):
        service = self.runtime.backend.playback_driver(db.get_transfer_by_id(self.tid), local_only=True)
        self.assertEqual(self.change_in_other_process("drain", "unload", "load"), [200, 200, 200])
        with patch.object(self.runtime.backend, "playback_driver", return_value=service):
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                with self.runtime.backend.admitted_url(db.get_transfer_by_id(self.tid)):
                    self.fail("an unverified owner cannot yield a playback URL")
        self.assertEqual(caught.exception.code, "unsupported_drive")
        self.probe.assert_not_called()


class RealRangeAdmissionTests(RealLeaseCase):
    """Route admission ends when its existing host stream has been handed off."""

    def setUp(self):
        super().setUp()
        from quark_vod.api.media import media_api
        self.main = media_api
        self.stack.enter_context(patch.object(
            config, "OPENLIST_PUBLIC", "http://fixture.invalid"))
        self.stack.enter_context(patch(
            "quark_vod.engine.drives.drive_common.DriveHttp.request",
            side_effect=AssertionError("native HTTP is forbidden in route fixtures"),
        ))
        self.stack.enter_context(patch.object(self.runtime.media, "record_access"))

    def request(self, path="/media/fixture", method="GET"):
        from starlette.requests import Request
        return Request({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "scheme": "http",
            "method": method, "path": path, "raw_path": path.encode(),
            "query_string": b"", "headers": [(b"range", b"bytes=0-3")],
            "server": ("fixture.invalid", 80), "client": ("127.0.0.1", 12345),
        })

    def render(self, response):
        if getattr(response, "_fixture_rendered", False):
            return b""
        response._fixture_rendered = True
        messages = []
        async def send(message):
            messages.append(message)
        async def receive():
            return {"type": "http.disconnect"}
        async def consume():
            await response(self.request().scope, receive, send)
        asyncio.run(consume())
        return b"".join(message.get("body", b"") for message in messages)

    def remember(self, response):
        # A failed assertion must not leak the response's stream semaphore.
        self.addCleanup(self.render, response)
        return response

    def row(self):
        return db.get_transfer_by_id(self.tid)

    def current_version(self):
        return media_links.version(self.row())

    def native_owner(self):
        from quark_vod.engine.drives import drive_settings
        settings = dict(SETTINGS, access_token="synthetic-private-access")
        self.stack.enter_context(patch.object(
            drive_settings, "effective", return_value=settings))
        self.remote = settings["write_root"] + "/vod_fixture/file.mkv"
        with db._conn() as con:
            con.execute("UPDATE transfers SET pan_type='p115',remote_path=? WHERE id=?",
                        (self.remote, self.tid))
        service = TransferService(SyntheticDrive(settings))
        drive_owners.bind(self.tid, service)
        return service

    def expected_url(self, service=None):
        service = service or self.runtime.backend.playback_driver(self.row(), local_only=True)
        return config.OPENLIST_PUBLIC + "/d" + urllib.parse.quote(
            service.paths.play(self.row()["remote_path"]))

    def corrupt_state(self):
        runtime = self.directory / "drive-runtime"
        runtime.mkdir(mode=0o700, exist_ok=True)
        state = runtime / drive_runtime.FILE
        state.write_text('{"synthetic-private-state":')
        state.chmod(0o600)

    def host_chunks(self):
        yield b"ab"
        yield b"cd"

    def media_response(self, version=None, method="GET"):
        response = self.main.cached_media(
            self.request(method=method), self.tid,
            self.current_version() if version is None else version, 0,
            playback=self.runtime,
        )
        return self.remember(response)

    def clean_response(self, url, version, method="GET", transfer_id=None):
        response = self.main.clean_stream(
            self.request("/clean", method), url=url, skip=8,
            transfer_id=self.tid if transfer_id is None else transfer_id, v=version,
            playback=self.runtime,
        )
        return self.remember(response)

    def test_media_version_check_and_first_block_share_one_cross_process_lease(self):
        version = self.current_version()
        original_version = media_links.version
        observed = []
        def change_after_read(row):
            value = original_version(row)
            observed.extend(self.change_in_other_process("drain", "unload"))
            return value
        def first_block(identity, url, skip, range_header, *, known_total, content_type, epoch):
            self.assertEqual(epoch, self.runtime.media.generation().epoch)
            self.assertEqual(identity, version)
            self.assertTrue(drive_runtime._held())
            self.assertIn("/d/", url)
            self.assertEqual((skip, range_header), (0, "bytes=0-3"))
            self.assertEqual(known_total, 1024)
            self.assertEqual(content_type, "video/x-matroska")
            return 206, {"Content-Length": "4"}, self.host_chunks()
        with patch.object(media_links, "version", side_effect=change_after_read), \
                patch.object(self.runtime.media.cache, "open", side_effect=first_block) as opened:
            response = self.media_response(version)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(observed, [200, 409])
        opened.assert_called_once()
        self.assertEqual(self.change_in_other_process("unload"), [200])
        self.assertEqual(self.render(response), b"abcd")

    def test_media_new_ranges_reject_draining_and_unloaded_before_upstream(self):
        version = self.current_version()
        with patch.object(self.runtime.media.cache, "open") as opened:
            for action in ("drain", "unload"):
                self.assertEqual(self.change_in_other_process(action), [200])
                for method in ("GET", "HEAD"):
                    with self.subTest(action=action, method=method):
                        response = self.media_response(version, method)
                        self.assertEqual(response.status_code, 503)
                        self.assertNotIn(b"synthetic-private", response.body)
        opened.assert_not_called()
        self.openlist.assert_not_called()

    def test_media_factory_to_operation_drain_is_a_503_without_upstream(self):
        version = self.current_version()
        factory = self.runtime.backend.playback_driver
        def drain_after_factory(*args, **kwargs):
            service = factory(*args, **kwargs)
            self.assertEqual(self.change_in_other_process("drain"), [200])
            return service
        with patch.object(self.runtime.backend, "playback_driver", side_effect=drain_after_factory), \
                patch.object(self.runtime.media.cache, "open") as opened:
            response = self.media_response(version)
        self.assertEqual(response.status_code, 503)
        opened.assert_not_called()

    def test_corrupt_state_blocks_new_media_and_bound_clean_ranges_without_echo(self):
        version = self.current_version()
        url = self.expected_url()
        self.corrupt_state()
        with patch.object(self.runtime.media.cache, "open") as media, \
                patch.object(cleaner, "open_clean_stream") as clean:
            for response in (self.media_response(version),
                             self.clean_response(url, version)):
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(b"synthetic-private-state", response.body)
        media.assert_not_called()
        clean.assert_not_called()

    def test_media_state_corruption_after_admission_is_a_503_without_upstream(self):
        version = self.current_version()
        operation = drive_runtime.operation
        @contextmanager
        def admitted_then_corrupt(service):
            with operation(service):
                self.corrupt_state()
                yield
        with patch.object(drive_runtime, "operation", side_effect=admitted_then_corrupt), \
                patch.object(self.runtime.media.cache, "open") as opened:
            response = self.media_response(version)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"synthetic-private-state", response.body)
        opened.assert_not_called()

    def test_existing_media_host_stream_finishes_after_unload_without_plugin_calls(self):
        version = self.current_version()
        with patch.object(self.runtime.media.cache, "open", return_value=(
                206, {"Content-Length": "4"}, self.host_chunks())):
            response = self.media_response(version)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(self.change_in_other_process("drain", "unload"), [200, 200])
        with patch.object(drive_runtime, "lease", side_effect=AssertionError("plugin lease")), \
                patch.object(drive_runtime, "guard_callable", side_effect=AssertionError("plugin code")), \
                patch.object(self.runtime.backend, "playback_driver", side_effect=AssertionError("plugin factory")):
            self.assertEqual(self.render(response), b"abcd")

    def test_bound_clean_new_ranges_reject_stopped_native_owner_before_upstream(self):
        service = self.native_owner()
        version = self.current_version()
        url = self.expected_url(service)
        with patch.object(cleaner, "open_clean_stream") as opened:
            for action in ("drain", "unload"):
                self.assertEqual(self.change_in_other_process(action, drive_id="p115"), [200])
                for method in ("GET", "HEAD"):
                    with self.subTest(action=action, method=method):
                        response = self.clean_response(url, version, method)
                        self.assertEqual(response.status_code, 503)
        opened.assert_not_called()
        self.openlist.assert_not_called()

    def test_bound_clean_rejects_other_files_traversal_and_stale_versions_before_upstream(self):
        service = self.native_owner()
        version = self.current_version()
        url = self.expected_url(service)
        for request_url, request_version, expected_status in (
            (url + ".another-file", version, 409),
            (url.replace("file.mkv", "%2e%2e/file.mkv"), version, 403),
            (url, "stale-version", 409), (url, "", 409),
        ):
            with self.subTest(url=request_url, version=request_version), \
                    patch.object(cleaner, "open_clean_stream") as opened:
                response = self.clean_response(request_url, request_version)
                self.assertEqual(response.status_code, expected_status)
                opened.assert_not_called()

    def test_bound_clean_missing_native_owner_is_503_and_is_not_repaired(self):
        service = self.native_owner()
        version = self.current_version()
        url = self.expected_url(service)
        directory, name = drive_owners._location(self.tid)
        owner = Path(directory) / name
        owner.unlink()
        with patch.object(cleaner, "open_clean_stream") as opened:
            response = self.clean_response(url, version)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(owner.exists())
        self.assertEqual(self.row()["status"], "done")
        opened.assert_not_called()

    def test_bound_clean_factory_to_operation_drain_is_503_before_upstream(self):
        version = self.current_version()
        url = self.expected_url()
        factory = self.runtime.backend.playback_driver
        def drain_after_factory(*args, **kwargs):
            service = factory(*args, **kwargs)
            self.assertEqual(self.change_in_other_process("drain"), [200])
            return service
        with patch.object(self.runtime.backend, "playback_driver", side_effect=drain_after_factory), \
                patch.object(cleaner, "open_clean_stream") as opened:
            response = self.clean_response(url, version)
        self.assertEqual(response.status_code, 503)
        opened.assert_not_called()

    def test_bound_clean_existing_host_stream_finishes_after_native_unload(self):
        service = self.native_owner()
        version = self.current_version()
        url = self.expected_url(service)
        body = io.BytesIO(b"abcd")
        stream = cleaner.CleanStream(body, 206, {"Content-Length": "4"}, 0, 4)
        with patch.object(cleaner, "open_clean_stream", return_value=stream):
            response = self.clean_response(url, version)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(self.change_in_other_process("drain", "unload", drive_id="p115"), [200, 200])
        with patch.object(drive_runtime, "lease", side_effect=AssertionError("plugin lease")), \
                patch.object(drive_runtime, "guard_callable", side_effect=AssertionError("plugin code")), \
                patch.object(self.runtime.backend, "playback_driver", side_effect=AssertionError("plugin factory")):
            self.assertEqual(self.render(response), b"abcd")
        self.assertTrue(body.closed)

    def test_legacy_unbound_clean_proxy_remains_an_independent_host_stream(self):
        url = self.expected_url()
        self.assertEqual(self.change_in_other_process("drain", "unload"), [200, 200])
        body = io.BytesIO(b"abcd")
        stream = cleaner.CleanStream(body, 206, {"Content-Length": "4"}, 0, 4)
        with patch.object(cleaner, "open_clean_stream", return_value=stream), \
                patch.object(self.runtime.backend, "playback_driver", side_effect=AssertionError("plugin factory")):
            response = self.remember(self.main.clean_stream(
                self.request("/clean"), url=url, skip=8, transfer_id=None, v="", playback=self.runtime))
        self.assertEqual(response.status_code, 206)
        self.assertEqual(self.render(response), b"abcd")
        self.assertTrue(body.closed)

    def test_finish_binds_clean_route_before_activation_and_result_publication(self):
        url = self.expected_url()
        clean_url = config.PENDING_BASE_URL + "/clean?" + urllib.parse.urlencode({
            "url": url, "skip": 8,
        })
        with patch.object(self.runtime.backend.probes, "clean_url_if_obfuscated", return_value=clean_url), \
                patch.object(config, "VOD_JELLYFIN_ENABLED", True):
            result = self.runtime.finish(self.work, self.tid, self.remote)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(result.url).query)
        self.assertEqual(query["transfer_id"], [str(self.tid)])
        self.assertEqual(query["v"], [self.current_version()])
        self.assertEqual(query["url"], [url])
        self.activate.assert_called_once()
        self.assertEqual(self.activate.call_args.args[4], result.url)


class IndependentProviderPlaybackTests(RealLeaseCase):
    def prepare_active_native_source_with_quark_unloaded(self):
        from quark_vod.engine.drives import drive_settings
        from quark_vod.engine.drives.admission import require_drive_id
        self.work = Work("电影", "夸克停止后独立片源 (2026)")
        self.share_url = "https://115.com/s/synthetic-independent-source"
        self.remote = SETTINGS["write_root"] + "/vod_independent/file.mkv"
        self.service = TransferService(SyntheticDrive(
            dict(SETTINGS, access_token="synthetic-native-access")))
        self.saved = Mock(side_effect=self.complete_native_transfer)
        self.service.transfer = self.saved
        self.factory = Mock(return_value=self.service)

        def create_session(entry, client):
            self.assertEqual(entry.descriptor.drive_id, "p115")
            return self.factory(client)

        self.stack.enter_context(patch.object(
            DriveSession, "_create", side_effect=create_session))
        self.stack.enter_context(patch.object(
            drive_settings, "effective", return_value=self.service.drive.settings))
        self.stack.enter_context(patch.object(self.runtime.backend, "_transfer", None))
        self.openlist.return_value = Mock(name="synthetic-local-openlist")
        self.stack.enter_context(patch(
            "quark_vod.engine.drives.drive_common.DriveHttp.request",
            side_effect=AssertionError("native network is forbidden in isolation fixtures"),
        ))
        self.assertEqual(self.change_in_other_process("drain", "unload"), [200, 200])
        with self.assertRaises(UnsupportedDriveError):
            require_drive_id("quark", "save")
        require_drive_id("p115", "save")

    def complete_native_transfer(self, *args, **options):
        self.assertEqual(args[:4], self.work.args)
        self.assertEqual(args[4], self.share_url)
        tid = history.seed(
            *self.work.args, status="done", pan_type="p115",
            share_url=self.share_url, remote_path=self.remote, file_size=800 * 1024**2,
        )
        drive_owners.bind(tid, self.service)
        return tid, self.remote

    def assert_saved_native_playback(self, transfer_id):
        row = db.get_transfer_by_id(transfer_id)
        self.assertEqual(row["pan_type"], "p115")
        self.assertEqual(row["status"], "done")
        with self.runtime.backend.admitted_url(row) as saved:
            self.assertEqual(saved, self.service.drive.media_url(self.remote))
        drive_owners.require(row, self.service)
        self.saved.assert_called_once()
        self.factory.assert_called()
        self.assertIsNone(self.runtime.backend._transfer)

    def test_fresh_server_source_and_native_saved_url_survive_quark_unload(self):
        from quark_vod.engine.search import search
        self.prepare_active_native_source_with_quark_unloaded()
        candidate = search.SearchResult(
            engine="panshare", source="synthetic-native", name=self.work.title,
            year="2026", poster="", episodes=[], share_url=self.share_url,
            pan_type="p115", media_type="movie",
        )
        profile = {"status": "ok", "truncated": False}
        summary = {
            "resolution_state": "verified",
            "matched_files": [{
                "name": "file.mkv", "path": "file.mkv", "size": 800 * 1024**2,
                "share": {"file_name": "file.mkv", "size": 800 * 1024**2},
            }],
        }
        with patch.object(self.runtime.backend, "get_transfer", wraps=self.runtime.backend.get_transfer) as default, \
                patch.object(search, "search_report", return_value={
                    "results": [candidate], "configured": True, "partial": False,
                }), \
                patch.object(playback_resolution.share_profile, "get_cached_profile", return_value=profile), \
                patch.object(playback_resolution.share_profile, "summarize_profile", return_value=summary):
            result = playback_resolution.resolve_once(self.runtime._plan(), self.work)
        default.assert_called()
        self.assertEqual(result.remote_path, self.remote)
        self.assert_saved_native_playback(result.transfer_id)

    def test_explicit_native_source_and_saved_url_survive_quark_unload(self):
        from quark_vod.api.admin import transfer_admin_api
        self.prepare_active_native_source_with_quark_unloaded()
        request = transfer_admin_api.ResolveRequest(
            cat=self.work.cat, title=self.work.title, season=0, episode=0,
            share_url=self.share_url, selected_fid="synthetic-selected-file",
        )
        result = transfer_admin_api.admin_resolve(request, playback=self.runtime)
        self.assertIsInstance(result, dict)
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "ready")
        self.assertEqual(self.saved.call_args.kwargs["selected_fid"], "synthetic-selected-file")
        self.assert_saved_native_playback(result["transfer_id"])


if __name__ == "__main__":
    unittest.main()
