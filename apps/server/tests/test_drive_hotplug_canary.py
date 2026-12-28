"""Saved-media canaries use persisted drive ownership and real hotplug leases."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
BOOT = tempfile.TemporaryDirectory(prefix="vod-hotplug-canary-")
for key in tuple(os.environ):
    if key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_")):
        os.environ.pop(key, None)
os.environ.update(
    VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
    VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0",
    VOD_JELLYFIN_ENABLED="0", SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives import drive_settings
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.http import download_http
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_owners, drive_plugins
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.integrations.hometheater import daily_update_and_prune as daily
from quark_vod.engine.transfer.transfer import TransferService

SETTINGS = {
    "enabled": True, "account_id": "synthetic-account", "root_id": "7",
    "write_mount": "/fixture-write", "write_root": "/fixture-write/vod",
    "play_mount": "/fixture-play", "play_root": "/fixture-play/vod",
    "access_token": "synthetic-private-access", "cookie": "synthetic-private-cookie",
}


class CanaryDrive(MountedDrive):
    drive_id = "p115"
    credential_fields = ("access_token", "cookie")

    def __init__(self):
        super().__init__(SETTINGS)
        self.calls = []
        self._on_exists = None

    def exists(self, path):
        if not drive_runtime._held():
            raise AssertionError("existence check escaped the canary lease")
        self.calls.append(("exists", path))
        if self._on_exists:
            self._on_exists()
        return True

    def media_url(self, path):
        if not drive_runtime._held():
            raise AssertionError("playback resolution escaped the canary lease")
        self.calls.append(("playback", path))
        return config.OPENLIST_PUBLIC + "/d" + quote(self.paths.play(path))


class CanaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="vod-canary-case-")
        self.addCleanup(self.temporary.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.data = Path(self.temporary.name) / "data"
        self.stack.enter_context(patch.multiple(
            config, DATA_DIR=str(self.data), STATE_DB=str(self.data / "state.db"),
            OPENLIST_PUBLIC="https://fixture.invalid/proxy",
        ))
        db.close()
        db.init_db()
        self.addCleanup(db.close)
        self.stack.enter_context(patch.object(daily, "log"))
        self.stack.enter_context(patch.object(
            drive_settings, "effective", return_value=dict(SETTINGS)))
        self.drive = CanaryDrive()
        self.service = TransferService(self.drive)
        self.factory = Mock(return_value=self.service)

        def create_session(entry, client):
            self.assertEqual(entry.descriptor.drive_id, "p115")
            return self.factory(client)

        self.stack.enter_context(patch.object(
            DriveSession, "_create", side_effect=create_session))
        self.quark = self.stack.enter_context(patch(
            "quark_vod.engine.drives.providers.quark_drive.QuarkDrive.__init__",
            side_effect=AssertionError("the default Quark service must not be used"),
        ))
        self.stack.enter_context(patch(
            "urllib.request.urlopen", side_effect=AssertionError("raw network is forbidden")))
        self.stack.enter_context(patch(
            "quark_vod.engine.drives.drive_common.DriveHttp.request",
            side_effect=AssertionError("native network is forbidden")))
        self.upstream = self.stack.enter_context(patch.object(
            download_http, "urlopen", side_effect=self.read_range))
        self.response = None
        self.range_reads = []
        self.remote = SETTINGS["write_root"] + "/vod_canary/合成影片.mkv"

    def add_row(self, title="采样合成影片", pan_type="p115", bind=True):
        tid = history.seed(
            "电影", title, 0, 0, status="done", pan_type=pan_type,
            remote_path=self.remote, file_size=1000,
        )
        if bind and pan_type == "p115":
            drive_owners.bind(tid, self.service)
        return tid

    def read_range(self, request, timeout):
        self.assertTrue(drive_runtime._held())
        self.assertEqual(request.get_header("Range"), "bytes=0-63")
        self.assertEqual(timeout, 10)
        expected = config.OPENLIST_PUBLIC + "/d" + quote(self.drive.paths.play(self.remote))
        self.assertEqual(request.full_url, expected)
        self.response = Mock()
        self.response.status = 206
        self.response.headers = {"Content-Range":"bytes 0-63/1000","Content-Length":"64"}
        self.response.read.side_effect = self.read_bytes
        self.response.__enter__ = Mock(return_value=self.response)
        self.response.__exit__ = Mock(return_value=False)
        return self.response

    def read_bytes(self, count):
        self.assertTrue(drive_runtime._held())
        self.range_reads.append(count)
        return b"\x1aE\xdf\xa3synthetic-media".ljust(64, b"\0")

    def change_in_other_process(self, *actions, drive_id="quark"):
        code = (
            "import json, sys\n"
            "from quark_vod.infrastructure.config import config; from quark_vod.engine.drives import drive_plugins; from quark_vod.infrastructure.drives import runtime as drive_runtime\n"
            "config.DATA_DIR = sys.argv[1]\n"
            "result = []\n"
            "for action in sys.argv[3:]:\n"
            "    try:\n"
            "        revision = drive_plugins.public_view()['revision']\n"
            "        drive_plugins.update(sys.argv[2], {'revision': revision, 'action': action})\n"
            "        result.append(200)\n"
            "    except drive_runtime.DrivePluginError as exc:\n"
            "        result.append(exc.status)\n"
            "print(json.dumps(result))\n"
        )
        child = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.data), drive_id, *actions],
            capture_output=True, check=True, text=True, timeout=15,
            env=dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1"),
        )
        return json.loads(child.stdout.strip().splitlines()[-1])

    def assert_read_only(self, before):
        self.assertEqual(tuple(db._conn().iterdump()), before)
        self.quark.assert_not_called()

    def test_active_native_uses_owner_and_exact_playback_path_without_business_writes(self):
        tid = self.add_row()
        before = tuple(db._conn().iterdump())
        self.assertEqual(daily.run_vod_canary_test(10), {"sampled": 1, "readable": 1, "unknown":0})
        self.assertEqual(self.drive.calls, [
            ("exists", self.remote), ("playback", self.remote),
        ])
        self.assertEqual(self.range_reads, [65])
        self.factory.assert_called_once_with(None)
        self.response.__exit__.assert_called_once()
        drive_owners.require(db.get_transfer_by_id(tid), self.service)
        self.assert_read_only(before)

    def test_unloaded_quark_has_no_cloud_probe_or_default_service(self):
        self.add_row(pan_type="quark", bind=False)
        self.assertEqual(self.change_in_other_process("drain", "unload"), [200, 200])
        before = tuple(db._conn().iterdump())
        self.assertEqual(daily.run_vod_canary_test(10), {"sampled": 1, "readable": 0, "unknown":1})
        self.upstream.assert_not_called()
        self.factory.assert_not_called()
        self.assertEqual(self.drive.calls, [])
        self.assert_read_only(before)

    def test_missing_native_owner_is_not_repaired_or_sent_to_cloud(self):
        tid = self.add_row(bind=False)
        directory, name = drive_owners._location(tid)
        before = tuple(db._conn().iterdump())
        self.assertEqual(daily.run_vod_canary_test(10), {"sampled": 1, "readable": 0, "unknown":1})
        self.assertFalse((Path(directory) / name).exists())
        self.upstream.assert_not_called()
        self.assertEqual(self.drive.calls, [])
        self.assert_read_only(before)

    def test_same_path_on_distinct_rows_cannot_hide_unknown_drive_or_missing_owner(self):
        self.add_row("正常记录")
        self.add_row("未知网盘记录", pan_type="unregistered-drive", bind=False)
        self.add_row("缺失绑定记录", bind=False)
        before = tuple(db._conn().iterdump())
        self.assertEqual(daily.run_vod_canary_test(10), {"sampled": 3, "readable": 1, "unknown":2})
        self.upstream.assert_called_once()
        self.assertEqual(self.range_reads, [65])
        self.assert_read_only(before)

    def test_stopped_native_drive_has_no_probe_even_with_valid_owner(self):
        self.add_row()
        for action in ("drain", "unload"):
            self.assertEqual(self.change_in_other_process(action, drive_id="p115"), [200])
            before = tuple(db._conn().iterdump())
            with self.subTest(action=action):
                self.assertEqual(daily.run_vod_canary_test(10), {"sampled": 1, "readable": 0, "unknown":1})
                self.upstream.assert_not_called()
                self.assertEqual(self.drive.calls, [])
                self.assert_read_only(before)

    def test_native_sample_keeps_lease_through_range_read_while_other_process_drains(self):
        self.add_row()
        observed = []
        self.drive._on_exists = lambda: observed.extend(
            self.change_in_other_process("drain", "unload", drive_id="p115"))
        before = tuple(db._conn().iterdump())
        self.assertEqual(daily.run_vod_canary_test(10), {"sampled": 1, "readable": 1, "unknown":0})
        self.assertEqual(observed, [200, 409])
        self.assertEqual(self.range_reads, [65])
        self.assertEqual(self.change_in_other_process("unload", drive_id="p115"), [200])
        self.assert_read_only(before)


if __name__ == "__main__":
    unittest.main()
