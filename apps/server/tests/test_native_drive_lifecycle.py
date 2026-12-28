"""Real native adapters through shared lifecycle, private config and SQLite.

Only HTTP peers and the OpenList transport are synthetic. No cloud credentials,
external service or public API may be contacted by this module.
"""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from quark_vod.application.playback import coordinator
from quark_vod.engine.drives.providers import alipan_drive
from quark_vod.infrastructure.config import config
from quark_vod.engine.drives import drive_settings
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_owners
from quark_vod.engine.drives.drive_common import DriveHttp

from quark_vod.domain.identity import Work
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.engine.transfer.transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK
from test_alipan_drive import NativeFixture, SETTINGS as ALIPAN_SETTINGS
from test_cloud189_baidu_drives import (
    ScriptTransport, baidu_item, cloud_item, cloud_page,
)

TITLE = "合成影片 (2026)"
NAME = TITLE + ".1080p.mkv"
SIZE = 800 * 1024**2


def assert_durable_intent(provider):
    rows = db._conn().execute(
        "SELECT save_target,save_started_at FROM transfers WHERE pan_type=?",
        (provider,),
    ).fetchall()
    if len(rows) != 1 or not rows[0]["save_started_at"] or not rows[0]["save_target"]:
        raise AssertionError("native media submission preceded its durable intent")


class AlipanLifecycleTransport(NativeFixture):
    def __init__(self):
        super().__init__()
        self.share = [{"file_id": "source-file", "name": NAME,
                       "type": "file", "size": SIZE}]
        self.own = {ALIPAN_SETTINGS["root_id"]: []}
        self.mode = "success"
        self.save_count = 0

    def request(self, method, url, *, json=None, data=None, headers=None):
        path = urlsplit(url).path
        if path not in ("/adrive/v2/file/createWithFolders", "/adrive/v2/batch"):
            return super().request(method, url, json=json, data=data, headers=headers)
        self.calls.append({"method": method, "url": url, "json": deepcopy(json),
                           "data": deepcopy(data), "headers": deepcopy(headers)})
        if path == "/adrive/v2/file/createWithFolders":
            ident = "slot-" + str(len(self.own))
            folder = {"file_id": ident, "name": json["name"], "type": "folder"}
            self.own[json["parent_file_id"]].append(folder)
            self.own[ident] = []
            return deepcopy(folder)
        assert_durable_intent("alipan")
        self.save_count += 1
        requests = json["requests"]
        if len(requests) != 1 or requests[0]["body"]["file_id"] != "source-file":
            raise AssertionError("native copy was not the exact selected file")
        destination = requests[0]["body"]["to_parent_file_id"]
        self.own[destination].append({
            "file_id": "saved-file", "name": NAME, "type": "file", "size": SIZE,
        })
        if self.mode == "lost_reply":
            raise TimeoutError("synthetic lost media copy reply")
        return {"responses": [{"id": "source-file", "status": 202, "body": {
            "drive_id": "fixture-drive", "file_id": "saved-file",
            "async_task_id": "save-task",
        }}]}


class CloudLifecycleTransport(ScriptTransport):
    def __init__(self):
        super().__init__("11")
        self.folders = {"cloud-root": []}
        self.source = [cloud_item("21", NAME, SIZE)]
        self.mode = "success"
        self.save_count = 0
        self.handlers.update({
            "/api/open/share/getShareInfoByCodeV2.action": {
                "res_code": 0, "shareId": "71", "fileId": "share-root",
                "isFolder": True, "shareMode": 1,
            },
            "/api/open/share/listShareDir.action": lambda *_: cloud_page(self.source),
            "/api/open/file/listFiles.action": self.list_files,
            "/api/open/file/createFolder.action": self.create_folder,
            "/api/portal/getUserSizeInfo.action": {
                "res_code": 0, "cloudCapacityInfo": {
                    "totalSize": 100*1024**3, "usedSize": 10*1024**3,
                },
            },
            "/api/open/batch/createBatchTask.action": self.batch,
            "/api/open/batch/checkBatchTask.action": {
                "res_code": 0, "taskStatus": 4, "failedCount": 0,
            },
        })

    def list_files(self, query, _data):
        entries = self.folders[query["folderId"]]
        return cloud_page(
            [deepcopy(row) for row in entries if not row.get("fixture_folder")],
            [deepcopy(row) for row in entries if row.get("fixture_folder")],
        )

    def create_folder(self, _query, data):
        ident = "cloud-slot-" + str(len(self.folders))
        self.folders[data["parentFolderId"]].append({
            "id": ident, "name": data["folderName"], "fixture_folder": True,
        })
        self.folders[ident] = []
        return {"res_code": 0, "id": ident}

    def batch(self, _query, data):
        entries = json.loads(data["taskInfos"])
        if len(entries) != 1:
            raise AssertionError("cloud batch changed more than one file")
        if data["type"] == "DELETE":
            for rows in self.folders.values():
                rows[:] = [row for row in rows if row["id"] != entries[0]["fileId"]]
            return {"res_code": 0, "taskId": "delete-task"}
        if data["type"] != "SHARE_SAVE" or entries[0]["fileId"] != "21":
            raise AssertionError("cloud batch saved an unselected file")
        assert_durable_intent("cloud189")
        self.save_count += 1
        self.folders[data["targetFolderId"]].append(cloud_item("99", NAME, SIZE))
        if self.mode == "lost_reply":
            raise TimeoutError("synthetic lost batch reply")
        return {"res_code": 0, "taskId": "save-task"}


class BaiduLifecycleTransport(ScriptTransport):
    def __init__(self):
        super().__init__("11")
        self.folders = {"/Films": []}
        self.source = [dict(baidu_item(21, "/" + NAME), size=SIZE)]
        self.mode = "success"
        self.save_count = 0
        self.handlers.update({
            "/share/list": lambda *_: {"errno": 0, "list": deepcopy(self.source)},
            "/api/list": lambda query, _: {
                "errno": 0, "list": deepcopy(self.folders[query["dir"]]),
            },
            "/api/create": self.create_folder,
            "/api/quota": {"errno": 0, "total": 100*1024**3, "used": 10*1024**3},
            "/share/transfer": self.save,
            "/share/taskquery": {"errno": 0, "status": "success"},
            "/api/filemanager": self.delete,
        })

    def create_folder(self, _query, data):
        native = data["path"]
        ident = 100 + len(self.folders)
        self.folders[native.rsplit("/", 1)[0]].append(baidu_item(ident, native, folder=True))
        self.folders[native] = []
        return {"errno": 0, "path": native, "fs_id": ident}

    def save(self, _query, data):
        if json.loads(data["fsidlist"]) != [21]:
            raise AssertionError("Baidu saved an unselected file")
        assert_durable_intent("baidu")
        self.save_count += 1
        self.folders[data["path"]].append(dict(
            baidu_item(99, data["path"] + "/" + NAME), size=SIZE))
        if self.mode == "lost_reply":
            raise TimeoutError("synthetic lost share transfer reply")
        return {"errno": 0, "taskid": "save-task"}

    def delete(self, query, data):
        if query["opera"] != "delete":
            raise AssertionError("standard MKV needs no file rename")
        entries = json.loads(data["filelist"])
        if len(entries) != 1:
            raise AssertionError("Baidu delete must target a single file")
        for rows in self.folders.values():
            rows[:] = [row for row in rows if row["path"] != entries[0]]
        return {"errno": 0, "info": [{"errno": 0}]}


class SyntheticOpenList:
    def __init__(self):
        self.base = config.OPENLIST_API
        self.reads = []
        self.refreshes = []

    def direct_url(self, path):
        self.reads.append(path)
        return "https://fixture-media.invalid" + quote(path)

    def refresh_path_tree(self, path):
        self.refreshes.append(path)
        return True


class NativeDriveLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temporary = self.stack.enter_context(
            tempfile.TemporaryDirectory(prefix="vod-native-lifecycle-"))
        root = Path(self.temporary)
        self.stack.enter_context(patch.multiple(
            config, DATA_DIR=str(root / "data"), STATE_DB=str(root / "data/state.db"),
            CINEMA2_DIR=str(root / "cinema"), LOG_DIR=str(root / "logs"),
            VOD_JELLYFIN_ENABLED=False, SELFHEAL_ENABLED=False,
            OPENLIST_API="http://fixture-openlist.invalid",
            OPENLIST_PUBLIC="https://fixture-openlist.invalid", OPENLIST_ADMIN_USER="fixture",
        ))
        self.stack.enter_context(patch("httpx.Client", side_effect=AssertionError("network forbidden")))
        self.stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")))
        # Do not inherit any enabled provider or credential from the runner.
        self.stack.enter_context(patch.dict("os.environ", {
            "VOD_DRIVE_" + ident + "_ENABLED": "0"
            for ident in ("ALIPAN", "P115", "CLOUD189", "BAIDU")
        }))
        self.addCleanup(db.close)
        self.clear_caches()
        self.addCleanup(self.clear_caches)
        config.ensure_dirs()
        db.init_db()
        self.work = Work("电影", TITLE, 0, 0)
        self.openlist = SyntheticOpenList()
        self.stack.enter_context(patch.object(self.runtime.backend, "get_openlist", return_value=self.openlist))

    @staticmethod
    def clear_caches():
        with _SHARE_TREE_CACHE_LOCK:
            _SHARE_TREE_CACHE.clear()
        with alipan_drive._AUTH_LOCK:
            alipan_drive._AUTH_SESSIONS.clear()

    def configure(self, provider):
        if provider == "alipan":
            values = dict(ALIPAN_SETTINGS)
            values.pop("enabled")
            transport = AlipanLifecycleTransport()
            url = "https://www.alipan.com/s/fixture-share"
        else:
            values = {
                "account_id": "11", "root_id": "cloud-root" if provider == "cloud189" else "/Films",
                "cookie": "login=synthetic-only",
            }
            transport = CloudLifecycleTransport() if provider == "cloud189" else BaiduLifecycleTransport()
            url = ("https://cloud.189.cn/t/fixture" if provider == "cloud189"
                   else "https://pan.baidu.com/s/1fixture")
        values.update({
            "write_mount": "/native-" + provider,
            "write_root": "/native-" + provider + "/vod",
            "play_mount": "/play-" + provider,
            "play_root": "/play-" + provider + "/vod",
        })
        drive_settings.update(provider, {"revision": 0, "enabled": True, "values": values})
        original_init = DriveHttp.__init__

        def fixture_http(client, hosts, transport_argument=None):
            original_init(client, hosts, transport)

        self.stack.enter_context(patch.object(DriveHttp, "__init__", fixture_http))
        service = TransferService.for_share(url, self.openlist, capability="save")
        self.assertIs(type(service), TransferService)
        self.assertEqual(service.drive_id, provider)
        return service, transport, url

    def assert_saved_lifecycle(self, provider, lost_reply=False):
        service, transport, url = self.configure(provider)
        if lost_reply:
            transport.mode = "lost_reply"
            with self.assertRaises(TransferNotReady):
                service.transfer(*self.work.args, url)
            previous = dict(db.get_transfer(*self.work.args))
            self.assertIsNotNone(previous["save_started_at"])
            self.assertIsNone(previous["save_task_id"])
            self.assertEqual(previous["pan_type"], provider)
            # Simulate a new worker, with the source no longer available. Resume
            # must inspect the persisted target instead of browsing/saving again.
            if provider == "alipan":
                transport.share = []
            else:
                transport.source = []
            service = TransferService.for_row(previous, self.openlist, capability="resume")
        tid, remote = service.transfer(*self.work.args, url)
        row = dict(db.get_transfer_by_id(tid))
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["pan_type"], provider)
        self.assertEqual(row["remote_path"], remote)
        self.assertEqual(row["file_size"], SIZE)
        self.assertIsNone(row["save_started_at"])
        self.assertIsNone(row["save_task_id"])
        self.assertEqual(transport.save_count, 1)
        queue = db._conn().execute(
            "SELECT transfer_id,remote_path FROM cleanup_queue").fetchall()
        self.assertEqual([(entry["transfer_id"], entry["remote_path"]) for entry in queue],
                         [(tid, remote)])
        directory, name = drive_owners._location(tid)
        owner_path = Path(directory) / name
        self.assertEqual(owner_path.stat().st_mode & 0o777, 0o600)
        owner = json.loads(owner_path.read_text())
        self.assertEqual(owner["drive_id"], provider)
        self.assertNotIn("synthetic", owner_path.read_text())
        revision = drive_settings.public_view()["revision"]
        self.assertEqual(revision, 1)  # Native token rotation is private CAS.
        restored = TransferService.for_row(row, self.openlist, capability="playback")
        self.assertIsNot(restored, service)
        self.assertEqual(restored.drive_id, provider)
        self.assertTrue(restored.remote_exists(remote))
        expected = config.OPENLIST_PUBLIC + "/d" + quote(restored.paths.play(remote))
        with self.runtime.backend.admitted_url(row) as saved:
            self.assertEqual(saved, expected)
        self.assertEqual(restored.drive.direct_url(restored.paths.play(remote)),
                         "https://fixture-media.invalid" + quote(restored.paths.play(remote)))
        self.assertEqual(self.openlist.reads[-1], restored.paths.play(remote))
        self.assertIn(restored.paths.play(remote), self.openlist.refreshes)
        cleaner = TransferService.for_row(row, self.openlist, capability="remove")
        self.assertTrue(cleaner.delete_remote(remote))
        self.assertFalse(cleaner.remote_exists(remote))
        self.assertEqual(transport.save_count, 1)
        self.assertTrue(owner_path.is_file())  # Deletion never drops the binding.

    def assert_persistent_owner_guards(self, provider):
        service, transport, url = self.configure(provider)
        tid, remote = service.transfer(*self.work.args, url)
        row = dict(db.get_transfer_by_id(tid))
        directory, name = drive_owners._location(tid)
        owner_path = Path(directory) / name
        owner_bytes = owner_path.read_bytes()
        original = drive_settings.effective(provider)
        changes = [
            {"account_id": "other-user" if provider == "alipan" else "12"},
            {"root_id": "/Other" if provider == "baidu" else "other-root"},
            {"write_mount": "/other-write", "write_root": "/other-write/vod"},
            {"play_mount": "/other-play", "play_root": "/other-play/vod"},
        ]
        if provider == "alipan":
            changes.append({"drive_id": "other-native-drive"})
        for changed in changes:
            with self.subTest(provider=provider, changed=list(changed)):
                drive_settings.update(provider, {
                    "revision": drive_settings.public_view()["revision"], "values": changed,
                })
                calls_before = len(transport.calls)
                for capability in ("resume", "playback", "remove"):
                    with self.assertRaises(TransferNotReady):
                        TransferService.for_row(row, self.openlist, capability=capability)
                with self.assertRaises(TransferNotReady):
                    service.transfer(*self.work.args, url)
                self.assertEqual(len(transport.calls), calls_before)
                self.assertEqual(dict(db.get_transfer_by_id(tid)), row)
                self.assertEqual(owner_path.read_bytes(), owner_bytes)
                drive_settings.update(provider, {
                    "revision": drive_settings.public_view()["revision"],
                    "values": {key: original[key] for key in changed},
                })
        # Missing, malformed and untrusted sidecars cannot be regenerated by
        # constructing another adapter or retrying a durable transfer.
        for damage in (None, b"{invalid json", b"{}"):
            with self.subTest(provider=provider, damaged_owner=damage):
                if damage is None:
                    owner_path.unlink()
                else:
                    owner_path.write_bytes(damage)
                calls_before = len(transport.calls)
                for capability in ("resume", "playback", "remove"):
                    with self.assertRaises(TransferNotReady):
                        TransferService.for_row(row, self.openlist, capability=capability)
                with self.assertRaises(TransferNotReady):
                    service.transfer(*self.work.args, url)
                self.assertEqual(len(transport.calls), calls_before)
                self.assertEqual(dict(db.get_transfer_by_id(tid)), row)
                self.assertEqual(owner_path.read_bytes() if owner_path.exists() else None, damage)
                owner_path.write_bytes(owner_bytes)
                owner_path.chmod(0o600)
        restored = TransferService.for_row(row, self.openlist, capability="playback")
        self.assertTrue(restored.remote_exists(remote))
        self.assertEqual(transport.save_count, 1)

    def test_alipan_save_restore_playback_and_exact_delete(self):
        self.assert_saved_lifecycle("alipan")

    def test_cloud189_save_restore_playback_and_exact_delete(self):
        self.assert_saved_lifecycle("cloud189")

    def test_baidu_save_restore_playback_and_exact_delete(self):
        self.assert_saved_lifecycle("baidu")

    def test_alipan_lost_reply_recovers_original_target_without_copy(self):
        self.assert_saved_lifecycle("alipan", lost_reply=True)

    def test_cloud189_lost_reply_recovers_original_target_without_batch(self):
        self.assert_saved_lifecycle("cloud189", lost_reply=True)

    def test_baidu_recreated_folder_at_same_path_blocks_reconciliation(self):
        service, transport, url = self.configure("baidu")
        transport.mode = "lost_reply"
        with self.assertRaises(TransferNotReady):
            service.transfer(*self.work.args, url)
        before = dict(db.get_transfer(*self.work.args))
        transport.folders["/Films"][0]["fs_id"] += 1
        with self.assertRaises(TransferNotReady):
            service.transfer(*self.work.args, url)
        self.assertEqual(dict(db.get_transfer(*self.work.args)), before)
        self.assertEqual(transport.save_count, 1)

    def test_native_delete_rechecks_last_fid_and_size_before_removal(self):
        from quark_vod.workers.cleanup import cleanup
        service, transport, url = self.configure("baidu")
        tid, remote = service.transfer(*self.work.args, url)
        row = dict(db.get_transfer_by_id(tid))
        for key, value in (("fs_id", 404), ("size", SIZE + 1)):
            with self.subTest(key=key):
                self.assertTrue(cleanup._registered_leaf(service, remote, [row]))
                leaf = next(rows[0] for path, rows in transport.folders.items() if path != "/Films")
                with patch.dict(leaf, {key: value}), self.assertRaises(TransferNotReady):
                    cleanup.delete_verified(service, remote, [row])
        self.assertTrue(service.remote_exists(remote))
        self.assertFalse(transport.writes("/api/filemanager"))

    def test_baidu_lost_reply_recovers_original_target_without_transfer(self):
        self.assert_saved_lifecycle("baidu", lost_reply=True)

    def test_alipan_real_record_rejects_changed_or_missing_owner_before_io(self):
        self.assert_persistent_owner_guards("alipan")

    def test_cloud189_real_record_rejects_changed_or_missing_owner_before_io(self):
        self.assert_persistent_owner_guards("cloud189")

    def test_baidu_real_record_rejects_changed_or_missing_owner_before_io(self):
        self.assert_persistent_owner_guards("baidu")


if __name__ == "__main__":
    unittest.main()
