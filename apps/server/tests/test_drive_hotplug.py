"""Offline hot-plug lifecycle, shared admission and durable owner regressions."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import asyncio
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import threading
from types import MethodType
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_owners, drive_plugin_bundle, drive_plugins
from quark_vod.engine.drives import drive_settings
from quark_vod.domain.shares import UnsupportedDriveError
from quark_vod.infrastructure.drives import catalogue
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.infrastructure.drives.runtime import DrivePluginError
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.engine.transfer.transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK

IDENT = "fixture_hot"
TITLE = "合成影片 (2026)"
NAME = TITLE + ".1080p.mkv"
SIZE = 800 * 1024**2
URL = "https://share.hotplug.invalid/s/fixture"
MANIFEST = {
    "schema": 1, "api_version": 1, "id": IDENT, "name": "合成热插拔网盘", "version": "1.0.0",
    "share_hosts": ["share.hotplug.invalid"], "api_hosts": ["api.hotplug.invalid"],
    "share_prefix": "/s/", "entry": "adapter:FixtureDrive",
    "fields": {"cookie": {"label": "授权", "secret": True, "help": "仅合成凭据"}},
    "capabilities": ["inspect", "save", "resume", "playback", "remove"],
}
SOURCE = '''from copy import deepcopy
import json
from pathlib import Path
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.transfer_errors import TransferNotReady

NAME = "合成影片 (2026).1080p.mkv"
SIZE = 800 * 1024**2

def cloud():
    path = Path(config.DATA_DIR) / "synthetic-plugin-cloud.json"
    return json.loads(path.read_text()) if path.exists() else {"root": []}

def publish(value):
    path = Path(config.DATA_DIR) / "synthetic-plugin-cloud.json"
    path.write_text(json.dumps(value))
    path.chmod(0o600)

class FixtureDrive(MountedDrive):
    drive_id = "fixture_hot"
    hosts = ("api.hotplug.invalid",)
    credential_fields = ("cookie",)

    def check_write_ready(self):
        self.ensure_ready()

    def resolve_share(self, share_url, *, account="scout"):
        self.ensure_ready()
        ref = parse_share(share_url)
        self._share_scope = ref.scope_key
        return "session", ref.share_id, [
            {"fid": "source", "file_name": NAME, "size": SIZE, "dir": False}]

    def list_share_children(self, token, share_id, parent):
        return []

    def prepare_save(self, share_url, token, share_id, selected):
        self.ensure_ready()
        return token, share_id, selected

    def check_capacity(self, need_bytes=0):
        self.ensure_ready()
        return True, 100 * 1024**3

    def list_folder(self, object_id):
        self.ensure_ready()
        folders = cloud()
        if object_id not in folders:
            raise TransferNotReady("synthetic folder unknown")
        return deepcopy(folders[object_id])

    def create_folder(self, parent_id, name):
        self.ensure_ready()
        folders = cloud()
        ident = "slot-" + str(len(folders))
        folders[parent_id].append({"fid": ident, "name": name, "is_dir": True, "size": 0})
        folders[ident] = []
        publish(folders)
        return ident

    def submit_save(self, token, share_id, selected, destination_id):
        self.ensure_ready()
        rows = db._conn().execute("SELECT save_started_at FROM transfers WHERE pan_type=?", (self.drive_id,)).fetchall()
        if not rows or not rows[0]["save_started_at"]:
            raise AssertionError("cloud save preceded durable intent")
        folders = cloud()
        folders[destination_id].append({"fid": "saved", "name": NAME, "size": SIZE, "is_dir": False})
        publish(folders)
        return "fixture-task"

    def wait_task(self, task_id):
        self.ensure_ready()

    def rename_file(self, object_id, name):
        raise AssertionError("standard fixture never renames")

    def remove_file(self, object_id, parent_id):
        self.ensure_ready()
        folders = cloud()
        exact = [row for row in folders[parent_id] if row["fid"] == object_id and not row["is_dir"]]
        if len(exact) != 1:
            raise TransferNotReady("synthetic delete identity unknown")
        folders[parent_id].remove(exact[0])
        publish(folders)
        return True
'''


class DriveHotplugTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        temporary = tempfile.TemporaryDirectory(prefix="vod-drive-hotplug-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.plugins = self.base / "plugins"
        self.plugins.mkdir(mode=0o700)
        self.data = self.base / "data"
        self.patches = []
        self.start(patch.multiple(
            config, BASE_DIR=str(self.base), DATA_DIR=str(self.data),
            STATE_DB=str(self.data / "state.db"), CINEMA2_DIR=str(self.base / "cinema"),
            LOG_DIR=str(self.base / "logs"), VOD_JELLYFIN_ENABLED=False,
            SELFHEAL_ENABLED=False, OPENLIST_API="http://synthetic-openlist.invalid",
            OPENLIST_PUBLIC="https://synthetic-openlist.invalid"))
        self.start(patch.dict(os.environ, {
            "VOD_DRIVE_PLUGIN_DIR": str(self.plugins),
            **{"VOD_DRIVE_" + ident + "_ENABLED": "0"
               for ident in ("ALIPAN", "P115", "CLOUD189", "BAIDU", "FIXTURE_HOT")},
        }))
        self.start(patch("httpx.Client", side_effect=AssertionError("network forbidden")))
        self.start(patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")))
        self.start(patch.object(drive_runtime, "_local", threading.local()))
        self.addCleanup(db.close)
        self.addCleanup(self.clear_caches)
        self.clear_caches()
        self.bundle = self.plugins / "fixture"
        self.bundle.mkdir(mode=0o700)
        self.write_bundle()

    def start(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    @staticmethod
    def clear_caches():
        with drive_plugin_bundle._LOCK:
            for key in list(drive_plugin_bundle._CACHE):
                drive_plugin_bundle._drop(key)
        with _SHARE_TREE_CACHE_LOCK:
            _SHARE_TREE_CACHE.clear()

    def write_bundle(self, manifest=None, source=SOURCE, directory=None):
        target = directory or self.bundle
        (target / "manifest.json").write_text(json.dumps(manifest or MANIFEST, ensure_ascii=False))
        (target / "adapter.py").write_text(source)
        for path in target.iterdir():
            path.chmod(0o600)
        return drive_plugin_bundle.read_bundle(target.name)

    def state(self, ident=IDENT):
        return next(row for row in drive_plugins.public_view()["plugins"] if row["id"] == ident)

    def change(self, action, ident=IDENT, **extra):
        return drive_plugins.update(ident, {
            "revision": drive_plugins.public_view()["revision"], "action": action, **extra})

    def load(self, candidate=None, ident=IDENT):
        candidate = candidate or drive_plugin_bundle.read_bundle("fixture")
        return self.change("load", ident, bundle=candidate["bundle"], digest=candidate["digest"])

    def configure(self):
        drive_settings.update(IDENT, {
            "revision": drive_settings.public_view()["revision"], "enabled": True,
            "values": {"account_id": "synthetic-user", "root_id": "root",
                       "cookie": "synthetic-private-cookie"},
        })

    def service(self):
        return TransferService.for_share(URL, capability="save")

    def ready(self):
        self.load()
        self.configure()
        return self.service()

    def assert_status(self, expected, operation, *args, **kwargs):
        with self.assertRaises(DrivePluginError) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.status, expected)
        self.assertNotIn("synthetic-private-cookie", str(caught.exception))

    def process(self, script, *args):
        environment = dict(os.environ)
        environment.update(
            PYTHONPATH=str(ROOT / "src"), VOD_BASE_DIR=str(self.base),
            VOD_DATA_DIR=str(self.data), VOD_STATE_DB=str(self.data / "state.db"),
            VOD_DRIVE_PLUGIN_DIR=str(self.plugins), PYTHONDONTWRITEBYTECODE="1")
        process = subprocess.Popen([sys.executable, "-B", "-c", script, *args],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=environment)
        self.addCleanup(self.stop_process, process)
        return process

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream:
                stream.close()

    def line(self, process):
        ready, _, _ = select.select([process.stdout], [], [], 5)
        self.assertTrue(ready, "child process did not reach the requested barrier")
        value = process.stdout.readline().strip()
        self.assertTrue(value, "child process exited before the requested barrier")
        return value

    def release(self, process):
        process.stdin.write("continue\n")
        process.stdin.flush()

    def request(self, method, path, *, body=None, headers=None, token="synthetic-admin-token"):
        import httpx
        from quark_vod import main
        app = main.create_app()
        app.state.playback = self.runtime
        async def call():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://synthetic-api.invalid") as client:
                return await client.request(method, path, content=body, headers=headers or {})
        with patch.object(config, "get_admin_token", return_value=token):
            return asyncio.run(call())

    def api_update(self, ident, payload):
        return self.request("PUT", "/api/admin/drive-plugins/" + ident,
                            body=json.dumps(payload),
                            headers={"Authorization": "Bearer synthetic-admin-token"})

    def test_api_requires_bearer_before_discovery_or_state_changes(self):
        for headers in ({}, {"Authorization": "Bearer incorrect"}):
            with self.subTest(headers=bool(headers)):
                self.assertEqual(self.request("GET", "/api/admin/drive-plugins", headers=headers).status_code, 401)
                self.assertEqual(self.request("PUT", "/api/admin/drive-plugins/quark",
                                              body='{"revision":0,"action":"drain"}',
                                              headers=headers).status_code, 401)
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins", token="").status_code, 503)
        response = self.request("GET", "/api/admin/drive-plugins",
                                headers={"Authorization": "Bearer synthetic-admin-token"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revision"], 0)
        self.assertFalse(self.data.exists())
        self.assertFalse(drive_plugin_bundle._CACHE)

    def test_api_rejects_duplicate_json_oversize_and_remote_code_inputs(self):
        documents = [
            b'{"revision":0,"revision":0,"action":"drain"}',
            b'{"revision":0,"action":"drain","adapter":"synthetic-private-code"}',
            b'{"revision":0,"action":"drain","url":"https://untrusted.invalid/adapter.py"}',
            b'{"revision":NaN,"action":"drain"}', b'[]', b'\xff', b'x' * 8193,
        ]
        for raw in documents:
            with self.subTest(raw=raw[:60]):
                response = self.request("PUT", "/api/admin/drive-plugins/quark", body=raw,
                                        headers={"Authorization": "Bearer synthetic-admin-token"})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["code"], "drive_plugin_invalid")
                self.assertNotIn("synthetic-private", response.text)
                self.assertEqual(drive_plugins.public_view()["revision"], 0)

    def test_api_load_config_cas_and_busy_unload_keep_credentials_private(self):
        candidate = drive_plugin_bundle.read_bundle("fixture")
        response = self.api_update(IDENT, {
            "revision": 0, "action": "load", "bundle": "fixture", "digest": candidate["digest"],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revision"], 1)
        self.assertEqual(self.api_update(IDENT, {"revision": 0, "action": "drain"}).status_code, 409)
        config_response = self.request("PUT", "/api/admin/drives/" + IDENT,
            body=json.dumps({"revision": 0, "enabled": True, "values": {
                "account_id": "synthetic-user", "root_id": "root", "cookie": "synthetic-private-cookie",
            }}), headers={"Authorization": "Bearer synthetic-admin-token"})
        self.assertEqual(config_response.status_code, 200)
        self.assertNotIn("synthetic-private-cookie", config_response.text)
        item = next(row for row in config_response.json()["drives"] if row["id"] == IDENT)
        self.assertTrue(item["secrets"]["cookie"])
        self.assertTrue(self.service().is_ready())
        with drive_runtime.lease(drive_runtime.token(IDENT)):
            response = self.api_update(IDENT, {"revision": 1, "action": "drain"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(next(row for row in response.json()["plugins"] if row["id"] == IDENT)["busy"])
            self.assertEqual(self.api_update(IDENT, {"revision": 2, "action": "unload"}).status_code, 409)
        self.assertEqual(self.api_update(IDENT, {"revision": 2, "action": "unload"}).status_code, 200)
        self.assertEqual(self.state()["state"], "unloaded")
        self.assertEqual(drive_settings.effective(IDENT)["cookie"], "synthetic-private-cookie")
        self.assertFalse((self.data / "synthetic-plugin-cloud.json").exists())


    def test_runtime_record_limit_rejects_before_persisting_unreadable_state(self):
        self.load()
        document = drive_runtime.read()
        for index in range(68):
            ident = "synthetic_" + str(index)
            manifest = deepcopy(MANIFEST)
            manifest["id"] = ident
            manifest["share_hosts"] = ["p" + str(index) + ".synthetic.invalid"]
            document["plugins"][ident] = {
                "state": "unloaded", "generation": "1" * 32, "manifest": manifest,
                "bundle": "fixture", "digest": "a" * 64,
            }
        with private.locked(drive_runtime.path()) as directory:
            for ident in document["plugins"]:
                gate = drive_runtime._ensure_gate(directory, ident, document)
                os.close(gate)
            private.write_bytes(directory, drive_runtime.FILE,
                                                json.dumps(document).encode(), drive_runtime.MAX_BYTES)
        self.assertEqual(len(drive_runtime.read()["plugins"]), 69)
        path = self.data / "drive-runtime/plugins.json"
        before = path.read_bytes()
        self.assert_status(400, drive_plugins.update, "quark", {
            "revision": document["revision"], "action": "drain",
        })
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(drive_runtime.read()["plugins"]), 69)
        self.assertEqual(drive_plugins.public_view()["revision"], document["revision"])

    def test_invalid_persisted_json_field_types_fail_closed_without_rewriting(self):
        self.load()
        path = self.data / "drive-runtime/plugins.json"
        original = path.read_bytes()
        document = json.loads(original)
        variants = []
        for key, value in (("generation", None), ("generation", 7), ("generation", []),
                           ("manifest", False), ("manifest", []), ("digest", 7),
                           ("digest", []), ("bundle", 7), ("bundle", []), ("state", {})):
            altered = deepcopy(document)
            altered["plugins"][IDENT][key] = value
            variants.append(altered)
        for key, value in (("schema", True), ("revision", False), ("plugins", [])):
            altered = deepcopy(document)
            altered[key] = value
            variants.append(altered)
        for key, value in (("fields", []), ("capabilities", ["inspect", {}]),
                           ("share_hosts", [None])):
            altered = deepcopy(document)
            altered["plugins"][IDENT]["manifest"][key] = value
            variants.append(altered)
        try:
            for index, altered in enumerate(variants):
                with self.subTest(variant=index):
                    raw = json.dumps(altered).encode()
                    path.write_bytes(raw)
                    self.assert_status(503, drive_plugins.public_view)
                    with self.assertRaises(drive_settings.DriveSettingsError) as caught:
                        drive_settings.public_view()
                    self.assertEqual(caught.exception.status, 503)
                    self.assertEqual(path.read_bytes(), raw)
        finally:
            path.write_bytes(original)

    def test_api_rejects_unsafe_lock_files_and_fifo_without_blocking(self):
        self.load()
        lock = self.data / "drive-runtime/quark.lock"
        headers = {"Authorization": "Bearer synthetic-admin-token"}
        lock.symlink_to(self.bundle / "adapter.py")
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins",
                                      headers=headers).status_code, 503)
        lock.unlink()
        lock.write_text("synthetic lock")
        lock.chmod(0o644)
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins",
                                      headers=headers).status_code, 503)
        lock.unlink()
        os.mkfifo(lock, 0o600)
        process = self.process("""import asyncio
import httpx
from quark_vod import main
from quark_vod.infrastructure.config import config
config.get_admin_token = lambda: "synthetic-admin-token"
async def call():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.create_app(), raise_app_exceptions=False),
                                 base_url="http://synthetic-api.invalid") as client:
        response = await client.get("/api/admin/drive-plugins",
                                    headers={"Authorization": "Bearer synthetic-admin-token"})
        print(response.status_code, flush=True)
asyncio.run(call())
""")
        output, error = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, error[-1000:])
        self.assertEqual(output.strip(), "503")


    def default_quark_service(self):
        writer = Mock(return_value="synthetic-task")
        def factory(_client=None):
            drive = MountedDrive({
                "enabled": True, "account_id": "synthetic-user", "root_id": "root",
                "write_mount": "/synthetic-write", "write_root": "/synthetic-write/vod",
                "play_mount": "/synthetic-play", "play_root": "/synthetic-play/vod",
            })
            drive.drive_id = "quark"
            drive.submit_save = writer
            return TransferService(drive)
        with patch.object(TransferService, "_create", side_effect=lambda entry, client: factory(client)):
            return TransferService.for_row({"pan_type": "quark"}), writer

    def test_initialized_state_file_loss_cannot_revive_zero_generation(self):
        headers = {"Authorization": "Bearer synthetic-admin-token"}
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins",
                                      headers=headers).status_code, 200)
        self.assertFalse(self.data.exists())
        old_entry = catalogue.current().lookup("quark")
        old_handle = drive_runtime.token("quark")
        self.assertEqual(old_handle.generation, "0" * 32)
        self.assertFalse(self.data.exists())
        old_service, old_writer = self.default_quark_service()
        self.assertTrue(old_service.is_ready())
        marker = self.data / drive_runtime.MARKER
        path = self.data / "drive-runtime/plugins.json"
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(marker.read_bytes(), b"1")
        before = path.read_bytes()
        marker.chmod(0o644)
        self.assert_status(503, drive_runtime.token, "quark")
        self.assert_status(503, old_service.drive.submit_save, "token", "share", {}, "target")
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins",
                                      headers=headers).status_code, 503)
        self.assertEqual(path.read_bytes(), before)
        marker.chmod(0o600)
        for invalid in (b"", b"broken", b"11"):
            with self.subTest(marker=invalid):
                marker.write_bytes(invalid)
                self.assert_status(503, drive_plugins.public_view)
                self.assert_status(503, old_service.drive.submit_save, "token", "share", {}, "target")
                self.assertEqual(marker.read_bytes(), invalid)
                self.assertEqual(path.read_bytes(), before)
        marker.write_bytes(b"1")
        self.change("drain", "quark")
        self.change("unload", "quark")
        self.change("load", "quark")
        new_service, new_writer = self.default_quark_service()
        self.assertNotEqual(drive_runtime.token("quark"), old_handle)
        self.assert_status(409, old_service.drive.submit_save, "token", "share", {}, "target")
        path.unlink()
        self.assert_status(503, drive_runtime.lease(old_handle).__enter__)
        self.assert_status(503, old_service.drive.submit_save, "token", "share", {}, "target")
        self.assert_status(503, new_service.drive.submit_save, "token", "share", {}, "target")
        factory = Mock()
        with patch.object(TransferService, "_create", factory):
            self.assert_status(503, TransferService._mount, old_entry, None, None)
        self.assert_status(503, drive_runtime.token, "quark")
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins",
                                      headers=headers).status_code, 503)
        self.assertFalse(path.exists())
        self.assertEqual(marker.read_bytes(), b"1")
        factory.assert_not_called()
        old_writer.assert_not_called()
        new_writer.assert_not_called()

    def test_runtime_tree_loss_with_marker_preserved_cannot_reinitialize_drives(self):
        old_entry = catalogue.current().lookup("quark")
        old_handle = drive_runtime.token("quark")
        self.assertEqual(old_handle.generation, "0" * 32)
        old_service, old_writer = self.default_quark_service()
        self.change("drain", "quark")
        self.change("unload", "quark")
        self.change("load", "quark")
        new_service, new_writer = self.default_quark_service()
        self.assertNotEqual(drive_runtime.token("quark"), old_handle)
        runtime = self.data / "drive-runtime"
        marker = self.data / drive_runtime.MARKER
        shutil.rmtree(runtime)
        self.assertTrue(marker.is_file())
        self.assertFalse(runtime.exists())
        self.assert_status(503, drive_plugins.public_view)
        self.assert_status(503, drive_runtime.token, "quark")
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins",
            headers={"Authorization": "Bearer synthetic-admin-token"}).status_code, 503)
        self.assertFalse(runtime.exists())
        self.assert_status(503, drive_runtime.lease(old_handle).__enter__)
        self.assert_status(503, old_service.drive.submit_save, "token", "share", {}, "target")
        self.assert_status(503, new_service.drive.submit_save, "token", "share", {}, "target")
        factory = Mock()
        with patch.object(TransferService, "_create", factory):
            self.assert_status(503, TransferService._mount, old_entry, None, None)
        self.assert_status(503, self.change, "load", "quark")
        self.assertFalse((runtime / "plugins.json").exists())
        self.assertEqual(marker.read_bytes(), b"1")
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        factory.assert_not_called()
        old_writer.assert_not_called()
        new_writer.assert_not_called()

    def test_lost_marker_does_not_relabel_a_persisted_runtime(self):
        service = self.ready()
        path = self.data / "drive-runtime" / drive_runtime.FILE
        original = path.read_bytes()
        marker = self.data / drive_runtime.MARKER
        marker.unlink()
        self.assert_status(503, service.is_ready)
        self.assert_status(503, drive_plugins.public_view)
        self.assertFalse(marker.exists())
        self.assertEqual(path.read_bytes(), original)

    def test_initial_status_discovers_without_creating_runtime_state_or_importing(self):
        view = drive_plugins.public_view()
        self.assertEqual(view["revision"], 0)
        self.assertEqual({row["id"] for row in view["plugins"]}, set(drive_runtime.BUILTINS))
        self.assertTrue(all(row["state"] == "active" and not row["busy"] for row in view["plugins"]))
        self.assertEqual(len(view["candidates"]), 1)
        self.assertFalse(view["errors"])
        self.assertFalse(self.data.exists())
        self.assertFalse(drive_plugin_bundle._CACHE)

    def test_load_registers_adapter_but_does_not_enable_its_account_or_media_writes(self):
        view = self.load()
        self.assertEqual(view["revision"], 1)
        self.assertEqual(self.state()["state"], "active")
        self.assertEqual(self.state()["origin"], "plugin")
        self.assertFalse(drive_settings.effective(IDENT)["enabled"])
        self.assertFalse((self.data / "synthetic-plugin-cloud.json").exists())
        with self.assertRaises(UnsupportedDriveError):
            self.service()
        self.assertEqual((self.data / "drive-runtime/plugins.json").stat().st_mode & 0o777, 0o600)

    def test_cas_conflict_and_invalid_transition_leave_persisted_state_untouched(self):
        self.load()
        path = self.data / "drive-runtime/plugins.json"
        original = path.read_bytes()
        self.assert_status(409, drive_plugins.update, IDENT, {"revision": 0, "action": "drain"})
        self.assert_status(409, self.change, "unload")
        self.assert_status(409, self.change, "resume")
        self.assertEqual(path.read_bytes(), original)

    def test_load_digest_cas_rejects_changed_candidate_before_import(self):
        candidate = drive_plugin_bundle.read_bundle("fixture")
        manifest = deepcopy(MANIFEST)
        manifest["version"] = "1.0.1"
        self.write_bundle(manifest)
        self.assert_status(409, self.load, candidate)
        self.assertEqual(drive_plugins.public_view()["revision"], 0)
        self.assertFalse(drive_plugin_bundle._CACHE)

    def test_drain_blocks_new_calls_but_retains_raw_service_and_bound_method_guards(self):
        service = self.ready()
        self.assertIsInstance(service, TransferService)
        self.assertIsInstance(service.drive, MountedDrive)
        captured = service.drive.check_capacity
        self.change("drain")
        for operation in (service.is_ready, captured, lambda: service.drive.list_folder("root")):
            self.assert_status(409, operation)
        with self.assertRaises(UnsupportedDriveError):
            self.service()
        self.assertEqual(self.state()["state"], "draining")

    def test_same_generation_registration_drift_precedes_factory_and_keeps_evidence(self):
        service = self.ready()
        config.ensure_dirs()
        db.init_db()
        tid, _ = service.transfer("电影", TITLE, 0, 0, URL)
        row = dict(db.get_transfer_by_id(tid))
        owner = Path(*drive_owners._location(tid))
        path = self.data / "drive-runtime" / drive_runtime.FILE
        original = json.loads(path.read_bytes())
        entry = catalogue.current().lookup(IDENT)
        retained = service.drive.list_folder
        files = (owner, self.data / "drive-settings.json", self.data / "synthetic-plugin-cloud.json")
        before = [file.read_bytes() for file in files]
        for field, value in (
            ("name", "变更后的登记名称"),
            ("bundle", "other_bundle"),
            ("digest", "f" * 64),
            ("capabilities", ["inspect"]),
        ):
            with self.subTest(field=field):
                changed = deepcopy(original)
                record = changed["plugins"][IDENT]
                target = record if field in record else record["manifest"]
                target[field] = value
                raw = json.dumps(changed, indent=2).encode()
                path.write_bytes(raw)
                inode = path.stat().st_ino
                current = catalogue.current().lookup(IDENT)
                self.assertEqual(current.handle.generation, entry.handle.generation)
                self.assertNotEqual(current.handle, entry.handle)
                with patch.object(TransferService, "_create") as factory:
                    self.assert_status(409, TransferService._mount, entry, None, None, row=row)
                    self.assert_status(409, retained, "root")
                    self.assert_status(409, TransferService._mount, current, None, service, row=row)
                    factory.assert_not_called()
                self.assertEqual(drive_runtime.object_token(service), entry.handle)
                self.assertEqual(drive_runtime.object_token(service.drive), entry.handle)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(path.stat().st_ino, inode)
                self.assertEqual([file.read_bytes() for file in files], before)
                self.assertEqual(dict(db.get_transfer_by_id(tid)), row)

    def test_capabilities_are_part_of_nested_and_outer_lease_identity(self):
        self.ready()
        original = drive_runtime.token(IDENT)
        changed = replace(original, capabilities=frozenset({"inspect"}))
        self.assert_status(409, drive_runtime.lease(changed).__enter__)
        with drive_runtime.lease(original):
            self.assert_status(409, drive_runtime.lease(changed).__enter__)
            self.assertFalse(drive_runtime.admitted(changed))
            self.assertTrue(drive_runtime.admitted(original))

    def test_dynamic_operations_captured_before_and_after_mount_recheck_the_lease(self):
        drive = QuarkDrive()
        service = TransferService(drive)
        observed = []

        def dynamic(instance, value):
            observed.append((value, drive_runtime.admitted(drive_runtime.object_token(instance))))

        drive.submit_save = MethodType(dynamic, drive)
        service.remote_exists = MethodType(dynamic, service)
        drive.remove_file = Mock(side_effect=lambda value: dynamic(drive, value))
        before = [drive.submit_save, service.remote_exists, drive.remove_file]
        self.assertIs(TransferService.for_row({"pan_type": "quark"}, preferred=service), service)
        after = [drive.submit_save, service.remote_exists, drive.remove_file]
        for index, invoke in enumerate(before + after):
            invoke(index)
        self.assertEqual(observed, [(i, True) for i in range(6)])
        self.change("drain", "quark")
        for invoke in before + after:
            self.assert_status(409, invoke, "drained")
        self.change("unload", "quark")
        self.change("load", "quark")
        for invoke in before + after:
            self.assert_status(409, invoke, "stale")
        self.assertEqual(len(observed), 6)

    def test_quark_resources_stay_intact_and_retained_operations_obey_drain(self):
        import inspect

        def client():
            raise AssertionError("a client attribute is not a drive operation")

        drive = QuarkDrive(client)
        service = TransferService(drive)
        # The preferred service can already have a bound method in use.
        check = service.is_ready
        capacity = drive.capacity
        self.assertIs(TransferService.for_row({"pan_type": "quark"}, preferred=service), service)
        self.assertIsInstance(service.drive, QuarkDrive)
        self.assertIs(service.drive.ol, client)
        self.assertIs(service.ol, client)
        self.assertTrue(inspect.ismethod(service.transfer))
        self.assertIs(service.transfer.__self__, service)
        self.assertEqual(check, service.is_ready)
        self.assertIn("preferred_dir", inspect.signature(service.transfer).parameters)
        writer = Mock()
        drive.submit_save = writer
        submit = drive.submit_save
        self.change("drain", "quark")
        for operation in (check, capacity, submit, service.is_ready, drive.exists_many):
            self.assert_status(409, operation)
        writer.assert_not_called()
        self.change("unload", "quark")
        self.change("load", "quark")
        self.assert_status(409, check)
        self.assert_status(409, capacity)
        self.assert_status(409, submit)
        self.assert_status(409, TransferService._mount, catalogue.current().lookup("quark"), None,
                           preferred=TransferService(drive))
        writer.assert_not_called()

    def test_anonymous_or_foreign_preference_cannot_replace_the_quark_driver(self):
        for preferred in (Mock(), Mock(drive_id="p115")):
            service = TransferService.for_share("https://pan.quark.cn/s/synthetic",
                                              preferred=preferred)
            self.assertIsInstance(service.drive, QuarkDrive)
            self.assertIsNot(service, preferred)
            preferred.is_ready.assert_not_called()
        for value in (False, 0, " ", "unknown"):
            with self.subTest(value=value), self.assertRaises(UnsupportedDriveError):
                TransferService.for_row({"pan_type": value})
        for value in (None, ""):
            self.assertIsInstance(TransferService.for_row({"pan_type": value}).drive, QuarkDrive)

    def test_nested_inflight_work_continues_after_drain_and_prevents_unload(self):
        service = self.ready()
        handle = drive_runtime.token(IDENT)
        with drive_runtime.lease(handle):
            self.change("drain")
            with drive_runtime.operation(service), drive_runtime.lease(handle):
                self.assertTrue(service.is_ready())
                self.assertEqual(service.drive.check_capacity(1), (True, 100*1024**3))
            self.assertTrue(self.state()["busy"])
            self.assert_status(409, self.change, "unload")
        self.assertFalse(self.state()["busy"])
        self.change("unload")
        self.assertEqual(self.state()["state"], "unloaded")

    def test_resume_reopens_same_generation_without_stealing_inflight_calls(self):
        service = self.ready()
        handle = drive_runtime.token(IDENT)
        with drive_runtime.lease(handle):
            self.change("drain")
            self.change("resume")
            self.assertEqual(drive_runtime.token(IDENT), handle)
            self.assertTrue(service.is_ready())
        self.assertTrue(service.is_ready())
        self.assertEqual(self.state()["state"], "active")

    def test_unload_then_same_digest_reload_invalidates_old_instances_and_keeps_config(self):
        service = self.ready()
        old_handle = drive_runtime.token(IDENT)
        old_class = type(service.drive)
        config_path = self.data / "drive-settings.json"
        original = config_path.read_bytes()
        self.change("drain")
        self.change("unload")
        self.assertFalse(drive_plugin_bundle._CACHE)
        self.assertNotIn(old_class.__module__, sys.modules)
        self.load()
        self.assertNotEqual(drive_runtime.token(IDENT), old_handle)
        self.assert_status(409, service.is_ready)
        self.assertTrue(self.service().is_ready())
        self.assertEqual(config_path.read_bytes(), original)

    def test_new_digest_requires_unload_and_rejects_stale_preferred_service(self):
        service = self.ready()
        next_manifest = deepcopy(MANIFEST)
        next_manifest["version"] = "2.0.0"
        candidate = self.write_bundle(next_manifest, SOURCE + "\nVERSION = 2\n")
        self.assert_status(409, self.load, candidate)
        self.change("drain")
        self.change("unload")
        self.load(candidate)
        self.assertEqual(self.state()["version"], "2.0.0")
        self.assert_status(409, TransferService._mount, catalogue.current().lookup(IDENT), None, preferred=service)
        with self.assertRaises(UnsupportedDriveError):
            TransferService.for_share(URL, capability="save", preferred=service)
        self.assertTrue(self.service().is_ready())

    def test_protocol_change_under_same_id_is_rejected_after_unload(self):
        self.ready()
        self.change("drain")
        self.change("unload")
        manifest = deepcopy(MANIFEST)
        manifest["version"] = "2.0.0"
        manifest["share_hosts"] = ["other.hotplug.invalid"]
        candidate = self.write_bundle(manifest)
        self.assert_status(400, self.load, candidate)
        self.assertEqual(self.state()["state"], "unloaded")

    def test_another_plugin_cannot_claim_registered_share_domain(self):
        self.load()
        directory = self.plugins / "other"
        directory.mkdir(mode=0o700)
        manifest = deepcopy(MANIFEST)
        manifest["id"] = "fixture_other"
        candidate = self.write_bundle(manifest, SOURCE.replace(IDENT, "fixture_other"), directory)
        self.assert_status(400, self.load, candidate, "fixture_other")
        self.assertEqual([row["id"] for row in drive_plugins.public_view()["plugins"] if row["origin"] == "plugin"], [IDENT])

    def test_builtin_drive_can_drain_unload_and_reload_without_plugin_bundle(self):
        handle = drive_runtime.token("quark")
        with drive_runtime.lease(handle):
            self.change("drain", "quark")
            self.assert_status(409, self.change, "unload", "quark")
        self.change("unload", "quark")
        self.assert_status(409, drive_runtime.lease(handle).__enter__)
        self.change("load", "quark")
        self.assertEqual(self.state("quark")["state"], "active")
        self.assertNotEqual(drive_runtime.token("quark"), handle)
        self.assertFalse(drive_plugin_bundle._CACHE)

    def test_bad_payload_and_builtin_bundle_fields_are_rejected(self):
        for payload in (None, {}, {"revision": True, "action": "drain"},
                        {"revision": 0, "action": "download"},
                        {"revision": 0, "action": "drain", "url": "https://untrusted.invalid"}):
            with self.subTest(payload=payload):
                self.assert_status(400 if not isinstance(payload, dict) or payload.get("revision") is not True else 409,
                                   drive_plugins.update, "quark", payload)
        self.change("drain", "quark")
        self.change("unload", "quark")
        self.assert_status(400, self.change, "load", "quark", bundle="fixture", digest="0"*64)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_forked_child_cannot_borrow_parent_admission_or_keep_unload_busy(self):
        handle = drive_runtime.token("quark")
        read_fd, write_fd = os.pipe()
        release, finish = os.pipe()
        child = None
        try:
            with drive_runtime.lease(handle):
                self.change("drain", "quark")
                child = os.fork()
                if child == 0:
                    try:
                        try:
                            with drive_runtime.lease(handle):
                                result = b"admitted"
                        except DrivePluginError:
                            result = b"blocked"
                        os.write(write_fd, result)
                        select.select([release], [], [], 5)
                    finally:
                        os._exit(0)
                self.assertTrue(select.select([read_fd], [], [], 3)[0])
                self.assertEqual(os.read(read_fd, 16), b"blocked")
                self.assertTrue(self.state("quark")["busy"])
            self.change("unload", "quark")
            self.assertEqual(self.state("quark")["state"], "unloaded")
        finally:
            if child:
                os.write(finish, b"1")
                os.waitpid(child, 0)
            for fd in (read_fd, write_fd, release, finish):
                os.close(fd)

    def test_parallel_leases_are_shared_and_drain_rejects_other_thread_admission(self):
        self.ready()
        handle = drive_runtime.token(IDENT)
        entered = threading.Event()
        release = threading.Event()
        def hold():
            with drive_runtime.lease(handle):
                entered.set()
                if not release.wait(5):
                    raise AssertionError("test did not release the held lease")
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(hold)
            self.assertTrue(entered.wait(5))
            try:
                with drive_runtime.lease(handle):
                    self.assertTrue(self.state()["busy"])
                self.change("drain")
                self.assert_status(409, drive_runtime.lease(handle).__enter__)
                self.assert_status(409, self.change, "unload")
            finally:
                release.set()
            future.result(timeout=5)
        self.change("unload")

    def assert_gate_failure(self, ident, handle, path):
        before = (self.data / "drive-runtime/plugins.json").read_bytes()
        original_inode = path.stat().st_ino if path.exists() else None
        with self.assertRaises(DrivePluginError) as caught:
            with drive_runtime.lease(handle):
                self.fail("damaged gate admitted a new operation")
        self.assertEqual(caught.exception.status, 503)
        self.assert_status(503, drive_plugins.public_view)
        self.assertEqual(self.request("GET", "/api/admin/drive-plugins", headers={
            "Authorization": "Bearer synthetic-admin-token"}).status_code, 503)
        for action in ("drain", "unload", "load", "resume"):
            payload = {"revision": drive_runtime.read()["revision"], "action": action}
            if ident == IDENT and action == "load":
                candidate = drive_plugin_bundle.read_bundle("fixture")
                payload.update(bundle=candidate["bundle"], digest=candidate["digest"])
            response = self.api_update(ident, payload)
            # Actions rejected by the prior state still cannot change it.
            self.assertIn(response.status_code, (409, 503))
            self.assertNotIn("synthetic-private-cookie", response.text)
        self.assertEqual((self.data / "drive-runtime/plugins.json").read_bytes(), before)
        self.assertEqual(path.stat().st_ino if path.exists() else None, original_inode)

    def test_runtime_schema_rejects_legacy_state_without_gate_identities(self):
        self.load()
        path = self.data / "drive-runtime/plugins.json"
        original = path.read_bytes()
        doc = json.loads(original)
        self.assertEqual(doc["schema"], 2)
        self.assertIn(drive_runtime.CONTROL, doc["gates"])
        for variant in (
            {key: value for key, value in doc.items() if key != "gates"},
            {**doc, "schema": 1},
            {**doc, "gates": {}},
            {**doc, "gates": {**doc["gates"], IDENT: [True, 7]}},
            {**doc, "gates": {**doc["gates"], "unregistered": [1, 7]}},
        ):
            with self.subTest(variant=variant.get("schema")):
                raw = json.dumps(variant).encode()
                path.write_bytes(raw)
                self.assert_status(503, drive_plugins.public_view)
                self.assertEqual(path.read_bytes(), raw)
        path.write_bytes(original)

    def test_oversized_runtime_load_does_not_create_an_orphan_gate(self):
        candidate = drive_plugin_bundle.read_bundle("fixture")
        baseline = drive_runtime._empty()
        baseline["plugins"][IDENT] = {
            "state": "active", "generation": "a" * 32, **candidate}
        before_gate_bytes = len(json.dumps(baseline, ensure_ascii=False).encode())
        with patch.object(drive_runtime, "MAX_BYTES", before_gate_bytes + 1):
            self.assert_status(400, drive_plugins.update, IDENT, {
                "revision": 0, "action": "load",
                "bundle": candidate["bundle"], "digest": candidate["digest"]})
        self.assertFalse((self.data / "drive-runtime" / (IDENT + ".lock")).exists())
        self.assertFalse((self.data / "drive-runtime/plugins.json").exists())
        self.assertFalse((self.data / drive_runtime.MARKER).exists())
        self.assertFalse(drive_plugin_bundle._CACHE)
        self.assertFalse(any(candidate["digest"] in name for name in sys.modules))
        # A normal subsequent load still succeeds without manual cleanup.
        self.load(candidate)

    def test_resume_rechecks_original_installation_without_accepting_new_bytes(self):
        self.load()
        self.change("drain")
        before = drive_runtime.read()
        self.write_bundle(source=SOURCE + "\nSECOND = True\n")
        with self.assertRaises(drive_plugin_bundle.PluginBundleError):
            self.change("resume")
        self.assertEqual(drive_runtime.read(), before)
        self.write_bundle()
        self.change("resume")
        self.assertEqual(self.state()["state"], "active")

    def test_other_worker_same_digest_generation_drops_old_module_state(self):
        service = self.ready()
        original = type(service.drive)
        # Simulate a worker whose local cache outlives the admin process's unload.
        with patch.object(drive_plugin_bundle, "forget"):
            self.change("drain")
            self.change("unload")
        self.load()
        self.assertIsNot(type(self.service().drive), original)
        self.assert_status(409, service.is_ready)

    def test_registration_rejects_duplicate_gate_identities(self):
        self.load()
        doc = drive_runtime.read()
        doc["gates"][IDENT] = doc["gates"][drive_runtime.CONTROL]
        with self.assertRaises(DrivePluginError):
            drive_runtime.parse_document(json.dumps(doc).encode())

    def test_builtin_first_lease_records_gate_once_without_changing_generation_or_revision(self):
        handle = drive_runtime.token("quark")
        self.assertFalse(self.data.exists())
        with drive_runtime.lease(handle):
            pass
        path = self.data / "drive-runtime/plugins.json"
        original = path.read_bytes()
        doc = json.loads(original)
        self.assertEqual(doc["schema"], 2)
        self.assertEqual(set(doc["gates"]), {"quark", drive_runtime.CONTROL})
        self.assertEqual(doc["revision"], 0)
        self.assertEqual(drive_runtime.token("quark"), handle)
        with drive_runtime.lease(handle):
            self.assertTrue(next(row for row in drive_plugins.public_view()["plugins"]
                                 if row["id"] == "quark")["busy"])
        self.assertEqual(path.read_bytes(), original)

    def test_active_cross_process_gate_loss_or_replacement_never_proves_idle(self):
        self.ready()
        for ident in (IDENT, "quark"):
            for replacement in (False, True):
                with self.subTest(ident=ident, replacement=replacement):
                    # A fresh gate is required after each intentionally destructive
                    # scenario; never repair an actual persisted binding.
                    process = self.process("""import sys
from quark_vod.infrastructure.drives.runtime import token, lease
with lease(token(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.readline()
    print("completed", flush=True)
""", ident)
                    self.assertEqual(self.line(process), "held")
                    handle = drive_runtime.token(ident)
                    path = self.data / "drive-runtime" / (ident + ".lock")
                    held_path = path.with_suffix(".held")
                    path.rename(held_path)
                    if replacement:
                        path.write_text("synthetic replacement gate")
                        path.chmod(0o600)
                    try:
                        self.assert_gate_failure(ident, handle, path)
                        self.release(process)
                        self.assertEqual(self.line(process), "completed")
                        self.assertEqual(process.wait(timeout=5), 0)
                    finally:
                        if path.exists():
                            path.unlink()
                        held_path.rename(path)

    def test_control_gate_replacement_cannot_admit_another_manager(self):
        self.ready()
        process = self.process("""import sys
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.infrastructure.storage import private
with private.locked(drive_runtime.path()):
    print("held", flush=True)
    sys.stdin.readline()
    print("completed", flush=True)
""")
        self.assertEqual(self.line(process), "held")
        path = self.data / "drive-runtime" / private.CONTROL_LOCK
        before = (self.data / "drive-runtime/plugins.json").read_bytes()
        revision = drive_runtime.read()["revision"]
        held_path = path.with_suffix(".held")
        path.rename(held_path)
        try:
            # The generic lock helper may create the new path, but its inode
            # must fail verification before any state or cloud operation runs.
            with self.assertRaises(DrivePluginError) as caught:
                drive_plugins.update(IDENT, {"revision": revision, "action": "drain"})
            self.assertEqual(caught.exception.status, 503)
            self.assert_status(503, drive_plugins.public_view)
            self.assertEqual((self.data / "drive-runtime/plugins.json").read_bytes(), before)
            self.release(process)
            self.assertEqual(self.line(process), "completed")
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            if path.exists():
                path.unlink()
            held_path.rename(path)

    def test_concurrent_updates_with_one_revision_commit_exactly_once(self):
        self.load()
        revision = drive_plugins.public_view()["revision"]
        barrier = threading.Barrier(2)
        def drain():
            barrier.wait(timeout=5)
            try:
                drive_plugins.update(IDENT, {"revision": revision, "action": "drain"})
                return "saved"
            except DrivePluginError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [future.result(timeout=5) for future in (executor.submit(drain), executor.submit(drain))]
        self.assertCountEqual(results, ["saved", 409])
        self.assertEqual(drive_plugins.public_view()["revision"], revision + 1)

    def test_exception_releases_lease_and_does_not_leave_thread_admitted(self):
        self.ready()
        handle = drive_runtime.token(IDENT)
        with self.assertRaisesRegex(ValueError, "synthetic"):
            with drive_runtime.lease(handle):
                raise ValueError("synthetic")
        self.assertFalse(self.state()["busy"])
        self.change("drain")
        self.change("unload")
        self.assert_status(409, drive_runtime.lease(handle).__enter__)

    def test_cross_process_lease_blocks_unload_and_nested_work_survives_drain(self):
        self.ready()
        process = self.process('''import sys
from quark_vod.infrastructure.drives.runtime import token, lease
handle = token(sys.argv[1])
with lease(handle):
    print("held", flush=True)
    sys.stdin.readline()
    with lease(handle):
        print("nested", flush=True)
print("released", flush=True)
''', IDENT)
        self.assertEqual(self.line(process), "held")
        self.change("drain")
        self.assertTrue(self.state()["busy"])
        self.assert_status(409, self.change, "unload")
        self.release(process)
        self.assertEqual(self.line(process), "nested")
        self.assertEqual(self.line(process), "released")
        self.assertEqual(process.wait(timeout=5), 0)
        self.change("unload")

    def test_cross_process_stale_token_and_new_admission_are_rejected_after_reload(self):
        self.ready()
        process = self.process('''import sys
from quark_vod.infrastructure.drives.runtime import token, lease, DrivePluginError
handle = token(sys.argv[1])
print("captured", flush=True)
sys.stdin.readline()
try:
    with lease(handle):
        print("incorrectly-admitted", flush=True)
except DrivePluginError as error:
    print(str(error.status), flush=True)
with lease(token(sys.argv[1])):
    print("new-admitted", flush=True)
''', IDENT)
        self.assertEqual(self.line(process), "captured")
        self.change("drain")
        self.change("unload")
        self.load()
        self.release(process)
        self.assertEqual(self.line(process), "409")
        self.assertEqual(self.line(process), "new-admitted")
        self.assertEqual(process.wait(timeout=5), 0)

    def test_saved_transfer_owner_survives_same_digest_reload_and_exact_cleanup(self):
        service = self.ready()
        config.ensure_dirs()
        db.init_db()
        tid, remote = service.transfer("电影", TITLE, 0, 0, URL)
        row = dict(db.get_transfer_by_id(tid))
        directory, name = drive_owners._location(tid)
        original = (Path(directory) / name).read_bytes()
        self.assertEqual(json.loads(original)["implementation"], drive_runtime.implementation(IDENT))
        self.change("drain")
        self.change("unload")
        self.load()
        restored = TransferService.for_row(row, capability="resume")
        self.assertTrue(restored.remote_exists(remote))
        self.assertTrue(restored.delete_remote(remote))
        self.assertFalse(restored.remote_exists(remote))
        self.assertEqual((Path(directory) / name).read_bytes(), original)
        self.assertEqual(dict(db.get_transfer_by_id(tid)), row)

    def test_saved_transfer_owner_rejects_changed_implementation_without_touching_cloud(self):
        service = self.ready()
        config.ensure_dirs()
        db.init_db()
        tid, remote = service.transfer("电影", TITLE, 0, 0, URL)
        row = dict(db.get_transfer_by_id(tid))
        cloud_path = self.data / "synthetic-plugin-cloud.json"
        cloud_bytes = cloud_path.read_bytes()
        self.change("drain")
        self.change("unload")
        manifest = deepcopy(MANIFEST)
        manifest["version"] = "2.0.0"
        candidate = self.write_bundle(manifest, SOURCE + "\nIMPLEMENTATION = 2\n")
        self.load(candidate)
        for capability in ("resume", "playback", "remove"):
            with self.subTest(capability=capability), self.assertRaises(TransferNotReady):
                TransferService.for_row(row, capability=capability)
        self.assertEqual(dict(db.get_transfer_by_id(tid)), row)
        self.assertEqual(cloud_path.read_bytes(), cloud_bytes)
        cloud = json.loads(cloud_bytes)
        self.assertTrue(any(row["name"] == remote.rsplit("/", 1)[-1]
                            for rows in cloud.values() for row in rows))

    def test_corrupt_runtime_state_or_symlink_fails_closed_without_overwrite(self):
        self.load()
        path = self.data / "drive-runtime/plugins.json"
        original = path.read_bytes()
        for raw in (b"{}", b'{"schema":1,"schema":1}', b"not-json"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assert_status(503, drive_plugins.public_view)
                self.assert_status(503, drive_plugins.update, IDENT, {"revision": 1, "action": "drain"})
                self.assertEqual(path.read_bytes(), raw)
        path.write_bytes(original)
        outside = self.base / "outside.json"
        outside.write_bytes(original)
        outside.chmod(0o600)
        path.unlink()
        path.symlink_to(outside)
        self.assert_status(503, drive_plugins.public_view)
        self.assertEqual(outside.read_bytes(), original)

    def test_token_from_another_data_directory_is_not_reinterpreted(self):
        self.ready()
        handle = drive_runtime.token(IDENT)
        other = self.base / "other-data"
        with patch.object(config, "DATA_DIR", str(other)):
            self.assert_status(409, drive_runtime.lease(handle).__enter__)
        self.assertFalse(other.exists())


if __name__ == "__main__":
    unittest.main()
