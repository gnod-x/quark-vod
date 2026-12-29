"""115 protocol regressions use synthetic credentials and an in-memory transport."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives.providers import p115_drive
from quark_vod.engine.drives.providers.p115_drive import P115Drive, P115ShareSession
from quark_vod.domain.transfer_errors import TransferFailed, TransferNeedsReview, TransferNotReady
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.transfer.transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK

SETTINGS = {
    "enabled": True, "account_id": "123", "root_id": "7",
    "write_mount": "/115网盘", "write_root": "/115网盘/点播",
    "play_mount": "/115播放", "play_root": "/115播放/点播",
    "access_token": "synthetic-open-access", "cookie": "UID=synthetic-cookie",
}
SHARE = "https://115.com/s/syntheticshare?password=abcd"
NAME = "合成影片 (2026).1080p.mkv"
SIZE = 800 * 1024**2


class Synthetic115Transport:
    def __init__(self):
        self.calls = []
        self.open_uid = "123"
        self.cookie_uid = "123"
        self.mode = "success"
        self.receive_count = 0
        self.folders = {"7": []}
        self.source = [{"fc": "1", "fid": "9", "n": NAME, "s": str(SIZE), "pid": "0"}]
        self.list_hook = None
        self.share_hook = None

    def request(self, method, url, *, json=None, data=None, headers=None):
        self.calls.append((method, url, deepcopy(data), deepcopy(headers)))
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if parts.hostname == "my.115.com":
            return {"state": True, "data": {"user_id": self.cookie_uid}}
        if parts.path == "/open/user/info":
            return {"state": True, "data": {
                "user_id": self.open_uid,
                "rt_space_info": {"all_remain": {"size": str(100 * 1024**3)}},
            }}
        if parts.path == "/open/ufile/files":
            parent = query["cid"][0]
            offset, limit = int(query["offset"][0]), int(query["limit"][0])
            rows = self.folders[parent]
            body = {"state": True, "cid": parent, "count": len(rows),
                    "data": deepcopy(rows[offset:offset + limit])}
            return self.list_hook(body, offset) if self.list_hook else body
        if parts.path == "/share/snap":
            offset, limit = int(query["offset"][0]), int(query["limit"][0])
            body = {"state": True, "data": {
                "count": len(self.source), "list": deepcopy(self.source[offset:offset + limit])}}
            return self.share_hook(body, offset) if self.share_hook else body
        if parts.path == "/open/folder/add":
            ident = str(8 + len(self.folders))
            self.folders[data["pid"]].append({
                "fid": ident, "pid": data["pid"], "fn": data["file_name"],
                "fc": "0", "fs": 0,
            })
            self.folders[ident] = []
            return {"state": True, "data": {"file_id": ident, "file_name": data["file_name"]}}
        if parts.path == "/share/receive":
            self.receive_count += 1
            if self.mode != "unknown_empty":
                self.folders[data["cid"]].append({
                    "fid": "99", "pid": data["cid"], "fn": NAME,
                    "fc": "1", "fs": SIZE,
                })
            if self.mode.startswith("unknown"):
                raise TimeoutError("synthetic lost receive reply")
            if self.mode == "rejected":
                return {"state": False, "error_code": 999, "message": "synthetic secret"}
            return {"state": True, "data": {}}
        if parts.path == "/open/ufile/update":
            for rows in self.folders.values():
                for item in rows:
                    if item["fid"] == data["file_id"]:
                        item["fn"] = data["file_name"]
            return {"state": True, "data": {"file_id": data["file_id"]}}
        if parts.path == "/open/ufile/delete":
            parent = data["parent_id"]
            if self.mode != "delete_lag":
                self.folders[parent] = [item for item in self.folders[parent]
                                        if item["fid"] != data["file_ids"]]
            return {"state": True, "data": [data["file_ids"]]}
        raise AssertionError("unexpected synthetic request")

    def mutations(self):
        return [call for call in self.calls if call[0] == "POST"]


class P115ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.transport = Synthetic115Transport()
        self.drive = P115Drive(SETTINGS, transport=self.transport)

    def share(self):
        return self.drive.resolve_share(SHARE)

    def test_credentials_are_confined_to_their_compiled_api_origins(self):
        session, share_id, files = self.share()
        self.drive.prepare_save(SHARE, session, share_id, files[0])
        self.assertEqual(share_id, "syntheticshare")
        self.assertEqual(files[0]["fid"], "9")
        self.assertNotIn("abcd", repr(session))
        for _method, url, _data, headers in self.transport.calls:
            if urlsplit(url).hostname == "proapi.115.com":
                self.assertNotIn("Cookie", headers)
                self.assertEqual(headers["Authorization"], "Bearer synthetic-open-access")
            else:
                self.assertNotIn("Authorization", headers)
                self.assertEqual(headers["Cookie"], "UID=synthetic-cookie")

    def test_access_token_account_mismatch_stops_before_any_mutation(self):
        self.transport.open_uid = "456"
        with self.assertRaises(TransferNotReady):
            self.drive.create_folder("7", "vod_synthetic")
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("7")
        self.assertEqual(self.transport.mutations(), [])

    def test_cookie_account_mismatch_stops_before_any_mutation(self):
        self.transport.cookie_uid = "456"
        with self.assertRaises(TransferNotReady):
            self.drive.create_folder("7", "vod_synthetic")
        self.assertEqual(self.transport.mutations(), [])

    def test_disabled_missing_credentials_and_account_root_are_not_write_ready(self):
        for key, value in (("enabled", False), ("cookie", ""),
                           ("access_token", ""), ("root_id", "0")):
            drive = P115Drive(dict(SETTINGS, **{key: value}), transport=self.transport)
            with self.subTest(key=key), self.assertRaises((TransferNotReady, TransferFailed)):
                drive.check_write_ready()
        self.assertEqual(self.transport.mutations(), [])

    def test_native_file_ids_names_and_sizes_are_normalized(self):
        self.transport.folders["7"] = [
            {"fid": "8", "pid": "7", "fc": "0", "fn": "Season 01"},
            {"fid": "9", "pid": "7", "fc": "1", "fn": NAME, "fs": str(SIZE)},
        ]
        items = self.drive.list_folder("7")
        self.assertEqual([(row["fid"], row["is_dir"], row["size"]) for row in items],
                         [("8", True, 0), ("9", False, SIZE)])

    def test_mismatched_directory_identity_is_unknown(self):
        def wrong_directory(body, _offset):
            body["cid"] = "999"
            return body
        self.transport.list_hook = wrong_directory
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("7")

    def test_native_pagination_reads_every_page_and_rejects_changing_total(self):
        self.transport.folders["7"] = [
            {"fid": str(10 + index), "pid": "7", "fc": "1",
             "fn": str(index) + ".mkv", "fs": 1} for index in range(3)]
        with patch.object(p115_drive, "_PAGE_SIZE", 2):
            self.assertEqual(len(self.drive.list_folder("7")), 3)
            def changed_total(body, offset):
                if offset:
                    body["count"] += 1
                return body
            self.transport.list_hook = changed_total
            with self.assertRaises(TransferNotReady):
                self.drive.list_folder("7")

    def test_missing_total_duplicate_id_or_invalid_types_cannot_prove_empty(self):
        variants = (
            {"fid": "9", "pid": "7", "fc": True, "fn": NAME, "fs": SIZE},
            {"fid": "9", "pid": "7", "fc": "1", "fn": "../escape", "fs": SIZE},
            {"fid": "9", "pid": "7", "fc": "1", "fn": NAME, "fs": True},
        )
        for item in variants:
            self.transport.folders["7"] = [item]
            with self.subTest(item=item), self.assertRaises(TransferNotReady):
                self.drive.list_folder("7")
        self.transport.folders["7"] = []
        self.transport.list_hook = lambda body, _offset: {
            key: value for key, value in body.items() if key != "count"}
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("7")

    def test_share_directory_uses_native_cid_and_not_file_fid(self):
        self.transport.source = [{"fc": 0, "cid": "17", "n": "Season 01", "pid": "345"}]
        _session, _ident, rows = self.share()
        self.assertEqual(rows[0]["fid"], "17")
        self.assertTrue(rows[0]["dir"])
        # The source's real root PID can differ from virtual share root cid=0.
        self.assertEqual(rows[0]["parent_fid"], "0")

    def test_share_missing_total_and_incomplete_page_raise(self):
        self.transport.share_hook = lambda _body, _offset: {
            "state": True, "data": {"list": []}}
        with self.assertRaises(TransferNotReady):
            self.share()
        self.transport.share_hook = lambda _body, _offset: {
            "state": True, "data": {"count": 1, "list": []}}
        with self.assertRaises(TransferNotReady):
            self.share()

    def test_share_pagination_and_duplicate_source_identity_are_checked(self):
        self.transport.source = [
            {"fc": 1, "fid": str(10 + index), "n": str(index) + ".mkv", "s": SIZE}
            for index in range(3)]
        with patch.object(p115_drive, "_PAGE_SIZE", 2):
            self.assertEqual(len(self.share()[2]), 3)
            self.transport.source[2]["fid"] = "10"
            with self.assertRaises(TransferNotReady):
                self.share()

    def test_forged_or_other_account_session_is_rejected_before_io(self):
        session, ident, _rows = self.share()
        before = len(self.transport.calls)
        invalid = P115ShareSession(ident, "other-account", session.scope_key, "abcd")
        with self.assertRaises(TransferFailed):
            self.drive.list_share_children(invalid, ident, "0")
        self.assertEqual(len(self.transport.calls), before)
        with self.assertRaises(TransferFailed):
            self.drive.list_share_children(session, "other-share", "0")

    def test_prepare_refuses_changed_password_and_exact_source_size(self):
        session, ident, rows = self.share()
        with self.assertRaises(TransferFailed):
            self.drive.prepare_save(
                SHARE.replace("abcd", "efgh"), session, ident, rows[0])
        changed = dict(rows[0], size=rows[0]["size"] + 1)
        with self.assertRaises(TransferFailed):
            self.drive.prepare_save(SHARE, session, ident, changed)
        self.assertEqual(self.transport.mutations(), [])

    def test_save_submits_only_one_verified_fid_without_fabricated_task(self):
        session, ident, rows = self.share()
        self.transport.folders["8"] = []
        self.assertIsNone(self.drive.submit_save(session, ident, rows[0], "8"))
        posts = self.transport.mutations()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2], {
            "share_code": ident, "receive_code": "abcd", "file_id": "9", "cid": "8"})
        self.assertNotIn("Authorization", posts[0][3])
        self.assertEqual(self.transport.receive_count, 1)
        with self.assertRaises(TransferNotReady):
            self.drive.wait_task("fabricated-task")

    def test_receive_timeout_has_no_automatic_replay(self):
        session, ident, rows = self.share()
        self.transport.mode = "unknown_empty"
        with self.assertRaises(TransferNotReady) as caught:
            self.drive.submit_save(session, ident, rows[0], "8")
        self.assertEqual(self.transport.receive_count, 1)
        self.assertNotIn("synthetic-open-access", str(caught.exception))

    def test_delete_requires_exact_file_disappearance_and_keeps_lag_unknown(self):
        self.transport.folders["8"] = [
            {"fid": "99", "pid": "8", "fc": 1, "fn": NAME, "fs": SIZE}]
        self.transport.mode = "delete_lag"
        with self.assertRaises(TransferNotReady):
            self.drive.remove_file("99", "8")
        self.transport.mode = "success"
        self.assertIs(self.drive.remove_file("99", "8"), True)
        deletes = [call for call in self.transport.calls
                   if urlsplit(call[1]).path == "/open/ufile/delete"]
        self.assertEqual(deletes[-1][2], {"file_ids": "99", "parent_id": "8"})

    def test_rename_and_create_use_only_official_native_fields(self):
        ident = self.drive.create_folder("7", "vod_synthetic")
        self.assertEqual(self.drive.folder_id(self.drive.paths.root + "/vod_synthetic"), ident)
        self.assertTrue(self.drive.rename_file(ident, "vod_renamed"))
        self.assertEqual(self.transport.mutations()[-1][2],
                         {"file_id": ident, "file_name": "vod_renamed"})

    def test_mutations_require_the_same_object_in_the_receipt(self):
        self.transport.folders["8"] = [
            {"fid": "99", "pid": "8", "fc": 1, "fn": NAME, "fs": SIZE}]
        original = self.transport.request
        for reply in ({"state": True}, {"state": True, "data": {}},
                      {"state": True, "data": {"file_id": "98"}},
                      {"state": True, "data": ["98"]}, {"state": True, "code": False}):
            def peer(method, url, **kwargs):
                if method == "POST":
                    return reply
                return original(method, url, **kwargs)
            with patch.object(self.transport, "request", side_effect=peer):
                with self.assertRaises(TransferNotReady):
                    self.drive.rename_file("99", "new.mkv")
                with self.assertRaises(TransferNotReady):
                    self.drive.remove_file("99", "8")

    def test_capacity_uses_verified_official_uid_and_explicit_free_bytes(self):
        enough, free = self.drive.check_capacity(SIZE)
        self.assertTrue(enough)
        self.assertEqual(free, 100 * 1024**3)
        self.assertFalse(self.drive.check_capacity(free)[0])
        self.transport.open_uid = "456"
        with self.assertRaises(TransferNotReady):
            self.drive.check_capacity()

    def test_unknown_receive_intent_is_recovered_without_second_post(self):
        # Run the public shared lifecycle with this real adapter and the fake
        # HTTP peer; the peer loses a response without publishing a task ID.
        db.close()
        with tempfile.TemporaryDirectory(prefix="vod-p115-intent-") as temporary, ExitStack() as stack:
            root = Path(temporary)
            stack.enter_context(patch.multiple(
                config, DATA_DIR=str(root / "data"), STATE_DB=str(root / "data/state.db"),
                CINEMA2_DIR=str(root / "cinema"), LOG_DIR=str(root / "logs"),
                VOD_JELLYFIN_ENABLED=False, SELFHEAL_ENABLED=False,
            ))
            stack.enter_context(patch("quark_vod.engine.drives.drive_settings.effective", return_value=SETTINGS))
            config.ensure_dirs()
            db.init_db()
            self.transport.mode = "unknown_empty"
            service = TransferService(self.drive)
            with _SHARE_TREE_CACHE_LOCK:
                _SHARE_TREE_CACHE.clear()
            try:
                with self.assertRaises(TransferNotReady):
                    service.transfer("电影", "合成影片 (2026)", 0, 0, SHARE)
                row = db.get_transfer("电影", "合成影片 (2026)", 0, 0)
                self.assertIsNotNone(row["save_started_at"])
                self.assertIsNone(row["save_task_id"])
                self.assertEqual(row["pan_type"], "p115")
                with self.assertRaises(TransferNeedsReview):
                    service.transfer("电影", "合成影片 (2026)", 0, 0, SHARE)
                self.assertEqual(self.transport.receive_count, 1)
                self.assertIsNotNone(db.get_transfer_by_id(row["id"])["save_started_at"])
                # A delayed accepted file can be reconciled even if the
                # original share disappears; no fresh receive is allowed.
                parent_path = row["save_target"].rsplit("/", 1)[0]
                parent_id = self.drive.folder_id(parent_path)
                self.transport.folders[parent_id].append({
                    "fid": "99", "pid": parent_id, "fn": NAME, "fc": 1, "fs": SIZE,
                })
                self.transport.source = []
                tid, remote = service.transfer("电影", "合成影片 (2026)", 0, 0, SHARE)
                self.assertEqual((tid, remote), (row["id"], row["save_target"]))
                self.assertEqual(self.transport.receive_count, 1)
                self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
            finally:
                db.close()
                with _SHARE_TREE_CACHE_LOCK:
                    _SHARE_TREE_CACHE.clear()


if __name__ == "__main__":
    unittest.main()
