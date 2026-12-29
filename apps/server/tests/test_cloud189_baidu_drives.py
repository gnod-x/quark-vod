"""Native web API contracts; synthetic transport only, no cloud accounts."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.engine.drives.providers.baidu_drive import BaiduDrive
from quark_vod.engine.drives.providers.cloud189_drive import Cloud189Drive
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady, TransferTaskFailed


class ScriptTransport:
    def __init__(self, owner):
        self.owner = owner
        self.calls = []
        self.handlers = {}
        self.share_html = 'locals.mset({"shareid":71,"uk":81,"file_list":[]});'

    def request(self, method, url, *, json=None, data=None, headers=None):
        path = urlsplit(url).path
        query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
        self.calls.append((method, path, copy.deepcopy(data), dict(headers or {}), query))
        if path in self.handlers:
            value = self.handlers[path]
            return value(query, data) if callable(value) else copy.deepcopy(value)
        if path == "/v2/getLoginedInfos.action":
            return {"res_code": 0, "userId": self.owner}
        if path == "/api/gettemplatevariable":
            return {"errno": 0, "result": {"uk": self.owner, "bdstoken": "synthetic-operation-token"}}
        raise AssertionError("Unexpected endpoint: " + path)

    def request_text(self, method, url, *, headers=None):
        self.calls.append((method, urlsplit(url).path, None, dict(headers or {}), {}))
        return self.share_html

    def writes(self, endpoint):
        return [row for row in self.calls if row[0] == "POST" and row[1] == endpoint]


def settings(root_id="root"):
    return {"enabled": True, "account_id": "11", "cookie": "login=synthetic; BDCLND=old-share",
            "root_id": root_id, "write_mount": "/write", "write_root": "/write/vod",
            "play_mount": "/read", "play_root": "/read/vod"}


def cloud_item(ident="21", name="Fixture.mkv", size=512*1024**2):
    return {"id": ident, "name": name, "size": size}


def cloud_page(files=(), folders=(), **extra):
    return {"res_code": 0, "fileListAO": {
        "fileList": list(files), "folderList": list(folders),
        "count": len(files)+len(folders), **extra,
    }}


def baidu_item(ident=21, path="/Fixture.mkv", folder=False):
    return {"fs_id": ident, "server_filename": path.rsplit("/", 1)[-1],
            "path": path, "size": 512*1024**2, "isdir": int(folder)}


class Cloud189ContractTests(unittest.TestCase):
    def setUp(self):
        self.transport = ScriptTransport("11")
        self.drive = Cloud189Drive(settings(), transport=self.transport)
        self.transport.handlers.update({
            "/api/open/share/getShareInfoByCodeV2.action": {
                "res_code": 0, "shareId": "71", "fileId": "share-root",
                "isFolder": True, "shareMode": 1,
            },
            "/api/open/share/listShareDir.action": cloud_page([cloud_item()]),
            "/api/open/file/listFiles.action": cloud_page(),
            "/api/open/batch/checkBatchTask.action": {
                "res_code": 0, "taskStatus": 4, "failedCount": 0,
            },
        })

    def resolve(self):
        return self.drive.resolve_share("https://cloud.189.cn/t/fixture?pwd=abcd")

    def test_share_and_single_selected_file_use_native_share_identity(self):
        token, share_id, files = self.resolve()
        self.drive._owned_folders.add("slot-id")
        self.transport.handlers["/api/open/batch/createBatchTask.action"] = {
            "res_code": 0, "taskId": "save-task",
        }
        task = self.drive.submit_save(token, share_id, files[0], "slot-id")
        self.assertEqual(task, "cloud189:SHARE_SAVE:save-task")
        call = self.transport.writes("/api/open/batch/createBatchTask.action")[0]
        self.assertEqual(call[2]["shareId"], "71")
        self.assertEqual(call[2]["targetFolderId"], "slot-id")
        self.assertEqual(json.loads(call[2]["taskInfos"]), [{
            "fileId": "21", "fileName": "Fixture.mkv", "isFolder": 0,
        }])
        self.assertNotIn("abcd", repr(call[2]))
        self.drive.wait_task(task)

    def test_account_mismatch_stops_before_mutation(self):
        self.transport.owner = "different-owner"
        with self.assertRaises(TransferNotReady):
            self.drive.create_folder("root", "vod_fixture")
        self.assertFalse(self.transport.writes("/api/open/file/createFolder.action"))

    def test_missing_or_wrong_listing_count_cannot_prove_missing(self):
        self.transport.handlers["/api/open/file/listFiles.action"] = cloud_page(count=2)
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("root")

    def test_page_budget_and_explicit_terminal_evidence(self):
        for page in (cloud_page(totalCount=1), cloud_page(hasMore=True),
                     cloud_page([cloud_item(size=False)]),
                     cloud_page([cloud_item(str(i+1)) for i in range(101)])):
            self.transport.handlers["/api/open/file/listFiles.action"] = page
            with self.assertRaises(TransferNotReady):
                self.drive.list_folder("root")
        self.transport.handlers["/api/open/batch/checkBatchTask.action"] = {
            "res_code": 0, "taskId": "other", "taskStatus": 4, "failedCount": 0,
        }
        with self.assertRaises(TransferNotReady):
            self.drive.wait_task("cloud189:DELETE:job")

    def test_pagination_reads_final_page_and_rejects_repeated_ids(self):
        self.transport.handlers["/api/open/file/listFiles.action"] = cloud_page([
            cloud_item(str(i), "Video"+str(i)+".mkv") for i in range(1, 101)
        ])
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("root")
        pages = [call[4]["pageNum"] for call in self.transport.calls
                 if call[1] == "/api/open/file/listFiles.action"]
        self.assertEqual(pages, ["1", "2"])

    def test_successful_empty_final_page_proves_listing_complete(self):
        full = cloud_page([cloud_item(str(i), "Video"+str(i)+".mkv") for i in range(1, 101)])
        self.transport.handlers["/api/open/file/listFiles.action"] = (
            lambda query, _: full if query["pageNum"] == "1" else cloud_page())
        self.assertEqual(len(self.drive.list_folder("root")), 100)

    def test_unknown_submit_without_task_id_is_never_resent(self):
        token, share_id, files = self.resolve()
        self.drive._owned_folders.add("slot-id")
        self.transport.handlers["/api/open/batch/createBatchTask.action"] = {"res_code": 0}
        with self.assertRaises(TransferNotReady):
            self.drive.submit_save(token, share_id, files[0], "slot-id")
        self.assertEqual(len(self.transport.writes("/api/open/batch/createBatchTask.action")), 1)

    def test_conflict_remains_unknown_and_terminal_failure_is_explicit(self):
        endpoint = "/api/open/batch/checkBatchTask.action"
        self.transport.handlers[endpoint] = {"res_code": 0, "taskStatus": 2}
        with self.assertRaises(TransferNotReady):
            self.drive.wait_task("cloud189:SHARE_SAVE:task")
        self.transport.handlers[endpoint] = {"res_code": 0, "taskStatus": 4, "failedCount": 1}
        with self.assertRaises(TransferTaskFailed):
            self.drive.wait_task("cloud189:SHARE_SAVE:task")

    def test_finished_task_without_explicit_failure_count_remains_unknown(self):
        endpoint = "/api/open/batch/checkBatchTask.action"
        for count in (None, "", False, -1, "unclassified"):
            with self.subTest(count=count):
                result = {"res_code": 0, "taskStatus": 4}
                if count is not None:
                    result["failedCount"] = count
                self.transport.handlers[endpoint] = result
                with self.assertRaises(TransferNotReady):
                    self.drive.wait_task("cloud189:SHARE_SAVE:task")
        self.assertFalse(self.transport.writes("/api/open/batch/createBatchTask.action"))
        self.transport.handlers[endpoint] = {
            "res_code": 0, "taskStatus": 4, "failedCount": "0",
        }
        self.drive.wait_task("cloud189:SHARE_SAVE:task")

    def test_save_reenumerates_and_rejects_changed_or_ambiguous_sources(self):
        endpoint = "/api/open/share/listShareDir.action"
        changed_pages = [
            cloud_page([cloud_item(size=1)]),
            cloud_page([cloud_item(name="Changed.mkv")]),
            cloud_page([cloud_item("22")]),
            cloud_page(folders=[cloud_item()]),
            cloud_page([cloud_item(), cloud_item("22")]),
        ]
        self.drive._owned_folders.add("slot-id")
        for changed in changed_pages:
            with self.subTest(changed=changed):
                self.transport.handlers[endpoint] = cloud_page([cloud_item()])
                token, share_id, files = self.resolve()
                self.transport.handlers[endpoint] = changed
                with self.assertRaises(TransferNotReady):
                    self.drive.submit_save(token, share_id, files[0], "slot-id")
        self.assertFalse(self.transport.writes("/api/open/batch/createBatchTask.action"))

    def test_source_is_rechecked_after_prepare_and_before_submit(self):
        token, share_id, files = self.resolve()
        _, _, selected = self.drive.prepare_save(
            "https://cloud.189.cn/t/fixture?pwd=abcd", token, share_id, files[0])
        self.drive._owned_folders.add("slot-id")
        self.transport.handlers["/api/open/share/listShareDir.action"] = cloud_page()
        with self.assertRaises(TransferNotReady):
            self.drive.submit_save(token, share_id, selected, "slot-id")
        self.assertFalse(self.transport.writes("/api/open/batch/createBatchTask.action"))

    def test_nested_source_is_rechecked_in_its_original_parent(self):
        endpoint = "/api/open/share/listShareDir.action"
        self.transport.handlers[endpoint] = lambda query, _: (
            cloud_page(folders=[cloud_item("nested", "Nested")])
            if query["fileId"] == "share-root" else cloud_page([cloud_item()]))
        token, share_id, _ = self.resolve()
        selected = self.drive.list_share_children(token, share_id, "nested")[0]
        self.drive._owned_folders.add("slot-id")
        self.transport.handlers["/api/open/batch/createBatchTask.action"] = {
            "res_code": 0, "taskId": "save-task",
        }
        self.drive.submit_save(token, share_id, selected, "slot-id")
        reads = [call[4]["fileId"] for call in self.transport.calls if call[1] == endpoint]
        self.assertEqual(reads, ["share-root", "nested", "nested"])

    def test_single_file_share_is_refetched_before_save(self):
        endpoint = "/api/open/share/getShareInfoByCodeV2.action"
        self.transport.handlers[endpoint] = {
            "res_code": 0, "shareId": "71", "fileId": "21", "isFolder": False,
            "name": "Fixture.mkv", "size": 512*1024**2,
        }
        token, share_id, files = self.resolve()
        self.drive._owned_folders.add("slot-id")
        self.transport.handlers[endpoint]["size"] = 1
        with self.assertRaises(TransferNotReady):
            self.drive.submit_save(token, share_id, files[0], "slot-id")
        self.assertEqual(sum(call[1] == endpoint for call in self.transport.calls), 2)
        self.assertFalse(self.transport.writes("/api/open/batch/createBatchTask.action"))

    def test_mutation_cannot_target_unknown_folder_or_root(self):
        token, share_id, files = self.resolve()
        for ident in ("elsewhere", "root"):
            with self.assertRaises(TransferNotReady):
                self.drive.submit_save(token, share_id, files[0], ident)
        self.assertFalse(self.transport.writes("/api/open/batch/createBatchTask.action"))

    def test_capacity_needs_consistent_explicit_numbers(self):
        endpoint = "/api/portal/getUserSizeInfo.action"
        self.transport.handlers[endpoint] = {
            "res_code": 0, "cloudCapacityInfo": {"totalSize": 1000, "usedSize": 900},
        }
        self.assertEqual(self.drive.check_capacity(101), (False, 100))
        self.transport.handlers[endpoint]["cloudCapacityInfo"]["usedSize"] = -1
        with self.assertRaises(TransferNotReady):
            self.drive.check_capacity()

    def test_rename_rechecks_old_identity_and_conflicting_name(self):
        current = [cloud_item()]
        endpoint = "/api/open/file/listFiles.action"
        self.transport.handlers[endpoint] = lambda *_: cloud_page(current)
        self.drive.list_folder("root")
        def rename(_, data):
            current[0]["name"] = data["destFileName"]
            return {"res_code": 0}
        self.transport.handlers["/api/open/file/renameFile.action"] = rename
        self.assertTrue(self.drive.rename_file("21", "Fixed.mkv"))
        current.append(cloud_item("22", "Occupied.mkv"))
        with self.assertRaises(TransferNotReady):
            self.drive.rename_file("21", "Occupied.mkv")
        self.assertEqual(len(self.transport.writes("/api/open/file/renameFile.action")), 1)

    def test_resuming_task_verifies_account_before_querying_it(self):
        self.transport.owner = "wrong-account"
        with self.assertRaises(TransferNotReady):
            self.drive.wait_task("cloud189:SHARE_SAVE:task")
        self.assertFalse(self.transport.writes("/api/open/batch/checkBatchTask.action"))

    def test_delete_waits_and_reads_back_exact_id(self):
        current = [cloud_item()]
        self.transport.handlers["/api/open/file/listFiles.action"] = lambda *_: cloud_page(current)
        def remove(_, data):
            self.assertEqual(data["type"], "DELETE")
            self.assertEqual(json.loads(data["taskInfos"])[0]["fileId"], "21")
            current.clear()
            return {"res_code": 0, "taskId": "delete-task"}
        self.transport.handlers["/api/open/batch/createBatchTask.action"] = remove
        self.assertTrue(self.drive.remove_file("21", "root"))
        self.assertEqual(len(self.transport.writes("/api/open/batch/createBatchTask.action")), 1)


class BaiduContractTests(unittest.TestCase):
    def setUp(self):
        self.transport = ScriptTransport("11")
        self.drive = BaiduDrive(settings("/Films"), transport=self.transport)
        self.transport.handlers.update({
            "/share/list": {"errno": 0, "list": [baidu_item()]},
            "/share/verify": {"errno": 0, "randsk": "synthetic-share-cookie"},
            "/api/list": {"errno": 0, "list": []},
        })

    def resolve(self, password=False):
        return self.drive.resolve_share(
            "https://pan.baidu.com/s/1fixture"+("?pwd=abcd" if password else ""))

    def test_share_html_is_data_only_and_root_is_paginated(self):
        token, share_id, files = self.resolve()
        self.assertEqual(share_id, "1fixture")
        self.assertEqual(token["share_id"], "71")
        self.assertEqual(files[0]["fid"], "21")
        self.assertTrue(any(call[1] == "/share/list" and call[4]["root"] == "1"
                            for call in self.transport.calls))
        with self.assertRaises(TransferNotReady):
            self.drive._share_data('locals.mset(eval("untrusted"));')

    def test_account_mismatch_blocks_save_before_cloud_write(self):
        self.transport.owner = "22"
        with self.assertRaises(TransferNotReady):
            self.drive.create_folder("/Films", "vod_test")
        self.assertFalse(self.transport.writes("/api/create"))

    def test_password_cookie_isolated_from_config_and_another_share(self):
        original = self.drive.settings["cookie"]
        token, _, _ = self.resolve(password=True)
        self.assertEqual(self.drive.settings["cookie"], original)
        self.assertIn("synthetic-share-cookie", self.drive._headers(token)["Cookie"])
        self.assertNotIn("old-share", self.drive._headers(token)["Cookie"])
        self.assertNotIn("BDCLND", self.drive._headers()["Cookie"])
        self.assertEqual(self.transport.writes("/share/verify")[0][2]["pwd"], "abcd")

    def test_share_transfer_submits_one_native_fid_and_uses_account_token(self):
        token, share_id, files = self.resolve(password=True)
        self.transport.handlers["/api/list"] = {
            "errno": 0, "list": [baidu_item(31, "/Films/vod_test", folder=True)],
        }
        self.transport.handlers["/share/transfer"] = {"errno": 0, "taskid": "123"}
        task = self.drive.submit_save(token, share_id, files[0], "/Films/vod_test")
        self.assertEqual(task, "baidu:share:123")
        call = self.transport.writes("/share/transfer")[0]
        self.assertEqual(json.loads(call[2]["fsidlist"]), [21])
        self.assertEqual(call[4]["from"], "81")
        self.assertEqual(call[4]["shareid"], "71")
        self.assertEqual(call[4]["bdstoken"], "synthetic-operation-token")
        self.assertEqual(call[4]["ondup"], "fail")
        self.assertEqual(call[3]["Referer"], "https://pan.baidu.com/s/1fixture")

    def test_destination_requires_a_single_canonical_and_mapped_slot(self):
        token, share_id, files = self.resolve()
        for destination in ("/Films/vod_test/../outside", "/Films/vod_test/child",
                            "/Films/vod_test//", "/Films/vod_", "/Films/vod_missing",
                            "/Films/vod_test\\outside", "/Other/vod_test"):
            with self.subTest(destination=destination):
                with self.assertRaises(TransferNotReady):
                    self.drive.submit_save(token, share_id, files[0], destination)
        self.assertFalse(self.transport.writes("/share/transfer"))

    def test_duplicate_or_file_instead_of_destination_slot_is_rejected(self):
        token, share_id, files = self.resolve()
        for entries in ([baidu_item(31, "/Films/vod_test")],
                        [baidu_item(31, "/Films/vod_test", folder=True),
                         baidu_item(32, "/Films/vod_test", folder=True)]):
            self.transport.handlers["/api/list"] = {"errno": 0, "list": entries}
            with self.assertRaises(TransferNotReady):
                self.drive.submit_save(token, share_id, files[0], "/Films/vod_test")
        self.assertFalse(self.transport.writes("/share/transfer"))

    def test_save_reenumerates_and_rejects_changed_or_ambiguous_sources(self):
        endpoint = "/share/list"
        smaller = baidu_item()
        smaller["size"] = 1
        variants = [
            [smaller], [baidu_item(path="/Changed.mkv")], [baidu_item(22)],
            [baidu_item(folder=True)], [baidu_item(), baidu_item(22)],
            [baidu_item(path="/Moved/Fixture.mkv")],
        ]
        self.transport.handlers["/api/list"] = {
            "errno": 0, "list": [baidu_item(31, "/Films/vod_test", folder=True)],
        }
        for changed in variants:
            with self.subTest(changed=changed):
                self.transport.handlers[endpoint] = {"errno": 0, "list": [baidu_item()]}
                token, share_id, files = self.resolve()
                self.transport.handlers[endpoint] = {"errno": 0, "list": changed}
                with self.assertRaises(TransferNotReady):
                    self.drive.submit_save(token, share_id, files[0], "/Films/vod_test")
        self.assertFalse(self.transport.writes("/share/transfer"))

    def test_source_is_rechecked_after_prepare_and_before_submit(self):
        token, share_id, files = self.resolve()
        _, _, selected = self.drive.prepare_save(
            "https://pan.baidu.com/s/1fixture", token, share_id, files[0])
        self.transport.handlers["/api/list"] = {
            "errno": 0, "list": [baidu_item(31, "/Films/vod_test", folder=True)],
        }
        self.transport.handlers["/share/list"] = {"errno": 0, "list": []}
        with self.assertRaises(TransferNotReady):
            self.drive.submit_save(token, share_id, selected, "/Films/vod_test")
        self.assertFalse(self.transport.writes("/share/transfer"))

    def test_nested_source_is_rechecked_in_its_original_parent(self):
        endpoint = "/share/list"
        self.transport.handlers[endpoint] = lambda query, _: {
            "errno": 0, "list": ([baidu_item(30, "/Nested", folder=True)]
                if query.get("root") == "1" else [baidu_item(path="/Nested/Fixture.mkv")]),
        }
        token, share_id, _ = self.resolve()
        selected = self.drive.list_share_children(token, share_id, "30")[0]
        self.transport.handlers["/api/list"] = {
            "errno": 0, "list": [baidu_item(31, "/Films/vod_test", folder=True)],
        }
        self.transport.handlers["/share/transfer"] = {"errno": 0, "taskid": "123"}
        self.drive.submit_save(token, share_id, selected, "/Films/vod_test")
        reads = [call[4].get("dir") for call in self.transport.calls if call[1] == endpoint]
        self.assertEqual(reads, [None, "/Nested", "/Nested"])

    def test_missing_listing_and_repeated_page_cannot_prove_absence(self):
        self.transport.handlers["/api/list"] = {"errno": 0}
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("/Films")
        self.transport.handlers["/api/list"] = {"errno": 0, "list": [
            baidu_item(i, "/Films/Video"+str(i)+".mkv") for i in range(1, 101)
        ]}
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("/Films")

    def test_partial_page_with_has_more_continues(self):
        self.transport.handlers["/api/list"] = lambda query, _: (
            {"errno": 0, "list": [baidu_item(path="/Films/a.mkv")], "has_more": 1}
            if query["page"] == "1" else {"errno": 0, "list": [], "has_more": 0})
        result = self.drive.list_folder("/Films")
        self.assertEqual(len(result), 1)
        self.assertEqual(sum(c[1] == "/api/list" for c in self.transport.calls), 2)

    def test_parent_scope_and_invalid_native_path_are_rejected(self):
        with self.assertRaises(TransferFailed):
            self.drive.list_folder("/Other")
        self.transport.handlers["/api/list"] = {
            "errno": 0, "list": [baidu_item(path="/Other/outside.mkv")],
        }
        with self.assertRaises(TransferNotReady):
            self.drive.list_folder("/Films")

    def test_capacity_is_explicit(self):
        self.transport.handlers["/api/quota"] = {"errno": 0, "total": 1000, "used": 600}
        self.assertEqual(self.drive.check_capacity(401), (False, 400))

    def test_task_query_unknown_does_not_resubmit(self):
        self.transport.handlers["/share/taskquery"] = {"errno": 0, "status": "unclassified"}
        with self.assertRaises(TransferNotReady):
            self.drive.wait_task("baidu:share:task")
        self.assertFalse(self.transport.writes("/share/transfer"))
        self.transport.handlers["/share/taskquery"] = {"errno": 0, "status": "failed"}
        with self.assertRaises(TransferTaskFailed):
            self.drive.wait_task("baidu:share:task")

    def test_exact_delete_is_synchronous_and_reads_back(self):
        current = [baidu_item(path="/Films/video.mkv")]
        self.transport.handlers["/api/list"] = lambda *_: {"errno": 0, "list": current[:]}
        def delete(_, data):
            self.assertEqual(json.loads(data["filelist"]), ["/Films/video.mkv"])
            current.clear()
            return {"errno": 0, "info": [{"errno": 0}]}
        self.transport.handlers["/api/filemanager"] = delete
        self.assertTrue(self.drive.remove_file("21", "/Films"))
        self.assertEqual(len(self.transport.writes("/api/filemanager")), 1)

    def test_inconsistent_page_task_and_partial_mutation_evidence(self):
        for update in ({"total": 2}, {"has_more": 1}, {"has_more": None},
                       {"list": [baidu_item(21, "/Films/one"), baidu_item(22, "/Films/one")]}):
            self.transport.handlers["/api/list"] = {"errno": 0, "list": [], **update}
            with self.assertRaises(TransferNotReady):
                self.drive.list_folder("/Films")
        for info in ([], [{}], None, [{"errno": 0}, {"errno": 0}]):
            self.transport.handlers["/api/filemanager"] = {"errno": 0, "info": info}
            with self.assertRaises(TransferNotReady):
                self.drive._filemanager("delete", ["/Films/one"])
        self.transport.handlers["/share/taskquery"] = {"errno": 0, "taskid": "other", "status": "success"}
        with self.assertRaises(TransferNotReady):
            self.drive.wait_task("baidu:share:job")

    def test_rename_uses_recorded_native_path_and_reads_back(self):
        current = [baidu_item(path="/Films/original.dat")]
        self.transport.handlers["/api/list"] = lambda *_: {"errno": 0, "list": copy.deepcopy(current)}
        self.drive.list_folder("/Films")
        def rename(query, data):
            self.assertEqual(query["opera"], "rename")
            self.assertEqual(json.loads(data["filelist"]),
                             [{"path": "/Films/original.dat", "newname": "Fixed.mkv"}])
            current[0].update(server_filename="Fixed.mkv", path="/Films/Fixed.mkv")
            return {"errno": 0}
        self.transport.handlers["/api/filemanager"] = rename
        self.assertTrue(self.drive.rename_file("21", "Fixed.mkv"))

    def test_subtask_delete_failure_is_not_confirmed(self):
        current = [baidu_item(path="/Films/video.mkv")]
        self.transport.handlers["/api/list"] = {"errno": 0, "list": current}
        self.transport.handlers["/api/filemanager"] = {
            "errno": 0, "info": [{"errno": -9}],
        }
        with self.assertRaises(TransferNotReady):
            self.drive.remove_file("21", "/Films")

    def test_http_timeout_is_sanitized_and_not_retried(self):
        def timeout(*_):
            raise TimeoutError("synthetic-cookie-and-token-must-not-leak")
        self.transport.handlers["/api/quota"] = timeout
        with self.assertRaises(TransferNotReady) as caught:
            self.drive.check_capacity()
        self.assertNotIn("synthetic-cookie", str(caught.exception))
        self.assertEqual(sum(call[1] == "/api/quota" for call in self.transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
