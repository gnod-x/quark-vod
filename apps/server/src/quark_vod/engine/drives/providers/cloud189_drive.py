"""Tianyi Cloud web API adapter, using an explicitly supplied login Cookie.

Only one exact file is submitted by the shared TransferService. Cookie renewal,
CAPTCHA and account login remain explicit administration work.

Protocol reference (request fields and response shape, no vendored code):
https://github.com/1307super/cloud189-auto-save/tree/b5f47ef7571c79c9cb98119f303719d69225aef2
"""
from __future__ import annotations

import json
import time
from urllib.parse import urlencode

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.drive_common import MountedDrive, PageEvidence, inventory_size, page_finished, safe_name
from quark_vod.domain.transfer_state import valid_remote_id
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady, TransferTaskFailed


class Cloud189Drive(MountedDrive):
    drive_id = "cloud189"
    hosts = ("cloud.189.cn",)
    credential_fields = ("cookie",)
    default_mount = "/天翼云盘"

    def __init__(self, settings=None, openlist_client=None, *, transport=None):
        super().__init__(settings, openlist_client, transport=transport)
        self._sessions = {}
        self._owned_files = {}
        self._owned_folders = {self.root_id}

    def _api(self, path, *, params=None, data=None):
        headers = {
            "Cookie": self.settings.get("cookie", ""),
            "Referer": "https://cloud.189.cn/",
            "Accept": "application/json;charset=UTF-8",
        }
        url = "https://cloud.189.cn" + path
        if params:
            url += "?" + urlencode(params)
        result = self.http.request(
            "POST" if data is not None else "GET", url, data=data, headers=headers)
        if "res_code" not in result:
            raise TransferNotReady("天翼响应缺少可确认的结果")
        if str(result["res_code"]) != "0":
            # Error text may contain credentials, filenames or private share URLs.
            raise TransferNotReady("天翼接口拒绝或需要重新授权，原状态已保留")
        return result

    def _authenticate(self):
        self.ensure_ready()
        result = self._api("/v2/getLoginedInfos.action")
        if str(result.get("userId") or "") != str(self.settings["account_id"]):
            raise TransferNotReady("天翼授权账号与配置账号不一致")
        return result

    def check_write_ready(self):
        self._authenticate()

    @staticmethod
    def _entry(item, *, folder=False, share=False):
        if not isinstance(item, dict):
            raise TransferNotReady("天翼目录条目无法确认")
        ident = item.get("id", item.get("fileId"))
        name = item.get("name") or item.get("fileName") or ""
        if not valid_remote_id(ident) or not safe_name(name):
            raise TransferNotReady("天翼文件身份或名称无法确认")
        ident = str(ident)
        size = 0 if folder else inventory_size(item.get("size", item.get("fileSize")))
        if share:
            result = {"fid": ident, "file_name": name, "size": size, "dir": folder}
            if item.get("md5"):
                result["md5"] = str(item["md5"])
            return result
        return {"fid": ident, "name": name, "size": size, "is_dir": folder}

    def _listing(self, path, params, *, share=False):
        collected = []
        seen = set()
        evidence = PageEvidence(5000)
        for page in range(1, 51):
            result = self._api(path, params=dict(params, pageNum=page, pageSize=100))
            ao = result.get("fileListAO")
            if not isinstance(ao, dict):
                raise TransferNotReady("天翼目录响应不完整")
            files, folders = ao.get("fileList"), ao.get("folderList")
            if (not isinstance(files, list) or not isinstance(folders, list)
                    or len(files) + len(folders) > 100):
                raise TransferNotReady("天翼目录分页不完整")
            part = [self._entry(item, folder=True, share=share) for item in folders]
            part += [self._entry(item, share=share) for item in files]
            count = ao.get("count")
            if isinstance(count, bool) or str(count) != str(len(part)):
                raise TransferNotReady("天翼目录分页数量不一致")
            for item in part:
                if item["fid"] in seen:
                    raise TransferNotReady("天翼分页重复，不能证明枚举完整")
                seen.add(item["fid"])
            collected.extend(part)
            finished = page_finished(ao, len(part), "hasMore")
            evidence.check(ao, len(collected), finished=finished, keys=("total", "totalCount"))
            evidence.check(result, len(collected), finished=finished, keys=("total", "totalCount"))
            if finished:
                return collected
        raise TransferNotReady("天翼目录超过分页上限")

    def resolve_share(self, share_url, *, account="scout"):
        self._authenticate()
        ref = parse_share(share_url)
        if ref.drive_id != self.drive_id:
            raise TransferFailed("分享与天翼驱动不一致")
        info = self._api("/api/open/share/getShareInfoByCodeV2.action",
                         params={"shareCode": ref.share_id})
        if info.get("needAccessCode") in (True, 1, "1", "true"):
            if not ref.password:
                raise TransferNotReady("天翼分享需要访问码")
            self._api("/api/open/share/checkAccessCode.action",
                      params={"shareCode": ref.share_id, "accessCode": ref.password})
        native = str(info.get("shareId") or "")
        file_id = str(info.get("fileId") or "")
        if (not valid_remote_id(info.get("shareId")) or not valid_remote_id(info.get("fileId"))
                or str(info.get("isFolder")).lower() not in ("false", "true", "0", "1")):
            raise TransferNotReady("天翼分享身份不完整")
        token = {"share_id": native, "access_code": ref.password,
                 "mode": info.get("shareMode", 1), "scope": ref.scope_key,
                 "share_code": ref.share_id, "root_id": file_id,
                 "files": {}, "parents": {}}
        self._sessions[ref.share_id] = token
        self._share_scope = ref.scope_key
        if info["isFolder"] in (True, 1, "1", "true"):
            roots = self.list_share_children(token, ref.share_id, file_id)
        else:
            roots = [self._entry(dict(info, id=file_id), share=True)]
            token["files"].update({item["fid"]: dict(item) for item in roots})
            token["parents"].update({item["fid"]: None for item in roots})
        return token, ref.share_id, roots

    def list_share_children(self, token, share_id, parent):
        if token is not self._sessions.get(share_id):
            raise TransferNotReady("天翼分享会话已失效")
        items = self._listing("/api/open/share/listShareDir.action", {
            "shareId": token["share_id"], "fileId": str(parent), "isFolder": "true",
            "shareMode": token["mode"], "accessCode": token["access_code"],
            "orderBy": "name", "descending": "false",
        }, share=True)
        token["files"].update({item["fid"]: dict(item) for item in items})
        token["parents"].update({item["fid"]: str(parent) for item in items})
        return items

    def _restore_selected_context(self, token, share_id, selected):
        """Rebuild source locators after a shared inventory cache hit.

        Cached metadata never authorizes a save. Descend again from the current
        share root by exact directory names; every ID comes from this session's
        fresh listings and the final file still passes the normal recheck.
        """
        relative = selected.get("relative_path")
        if not isinstance(relative, str):
            raise TransferNotReady("天翼缓存文件缺少可重新核验的相对路径")
        parts = relative.split("/")
        if (not 1 <= len(parts) <= 9 or any(not safe_name(part) for part in parts)
                or parts[-1] != selected.get("file_name")):
            raise TransferNotReady("天翼缓存文件的目录定位无法确认")
        items = self.list_share_children(token, share_id, token["root_id"])
        for name in parts[:-1]:
            matches = [item for item in items if item["file_name"] == name]
            if len(matches) != 1 or not matches[0]["dir"]:
                raise TransferNotReady("天翼缓存文件的原目录已变化或不唯一")
            items = self.list_share_children(token, share_id, matches[0]["fid"])
        matches = [item for item in items if item["file_name"] == parts[-1]]
        if len(matches) != 1 or str(matches[0]["fid"]) != str(selected.get("fid")):
            raise TransferNotReady("天翼缓存文件的精确身份已变化")

    def _recheck_selected(self, token, share_id, selected):
        if token is not self._sessions.get(share_id):
            raise TransferNotReady("天翼分享会话已失效")
        fid = str(selected.get("fid") or "")
        source = token["files"].get(fid)
        if source is None:
            self._restore_selected_context(token, share_id, selected)
            source = token["files"].get(fid)
        if not source or source.get("dir") or fid not in token["parents"]:
            raise TransferNotReady("天翼精确源文件身份尚未确认")
        if any(selected.get(key) != source.get(key)
               for key in ("file_name", "size", "dir", "md5")):
            raise TransferNotReady("天翼所选文件与已核验身份不一致")
        parent = token["parents"][fid]
        if parent is None:
            info = self._api("/api/open/share/getShareInfoByCodeV2.action",
                             params={"shareCode": token["share_code"]})
            if (str(info.get("shareId") or "") != token["share_id"]
                    or str(info.get("fileId") or "") != fid
                    or info.get("isFolder") not in (False, 0, "0", "false")):
                raise TransferNotReady("天翼单文件分享身份已变化")
            items = [self._entry(dict(info, id=fid), share=True)]
        else:
            items = self.list_share_children(token, share_id, parent)
        exact = [item for item in items if item["fid"] == fid]
        if (len(exact) != 1 or any(exact[0].get(key) != source.get(key)
                for key in ("file_name", "size", "dir", "md5"))
                or sum(item["file_name"] == source["file_name"] for item in items) != 1):
            raise TransferNotReady("天翼精确源文件已变化或同名身份不唯一")
        return dict(selected, **exact[0])

    def prepare_save(self, share_url, token, share_id, selected):
        self._authenticate()
        if (token is not self._sessions.get(share_id)
                or parse_share(share_url).scope_key != token.get("scope")):
            raise TransferNotReady("天翼保存分享与已核验会话不一致")
        return token, share_id, self._recheck_selected(token, share_id, selected)

    def list_folder(self, object_id):
        self._authenticate()
        if str(object_id) not in self._owned_folders:
            raise TransferFailed("天翼目录不属于已核验的点播目录树")
        result = self._listing("/api/open/file/listFiles.action", {
            "folderId": str(object_id), "mediaType": 0,
            "orderBy": "name", "descending": "false", "iconOption": 5,
        })
        for item in result:
            if item["is_dir"]:
                self._owned_folders.add(item["fid"])
            else:
                self._owned_files[item["fid"]] = (str(object_id), item["name"])
        return result

    def create_folder(self, parent_id, name):
        self._authenticate()
        if not safe_name(name) or str(parent_id) not in self._owned_folders:
            raise TransferFailed("天翼目录名或上级范围无效")
        result = self._api("/api/open/file/createFolder.action",
                           data={"parentFolderId": str(parent_id), "folderName": name})
        ident = result.get("id") or result.get("folderId")
        if not valid_remote_id(ident):
            raise TransferNotReady("天翼未返回目录身份")
        self._owned_folders.add(str(ident))
        return str(ident)

    def check_capacity(self, need_bytes=0):
        self._authenticate()
        result = self._api("/api/portal/getUserSizeInfo.action")
        info = result.get("cloudCapacityInfo")
        if not isinstance(info, dict):
            raise TransferNotReady("天翼容量尚未确认")
        try:
            total, used = int(info["totalSize"]), int(info["usedSize"])
        except (KeyError, TypeError, ValueError):
            raise TransferNotReady("天翼容量尚未确认") from None
        if not 0 <= used <= total:
            raise TransferNotReady("天翼容量数据不一致")
        return total-used >= need_bytes, total-used

    def submit_save(self, token, share_id, selected, destination_id):
        self._authenticate()
        if (str(destination_id) not in self._owned_folders
                or str(destination_id) == self.root_id):
            raise TransferNotReady("天翼分享或精确文件身份尚未确认")
        selected = self._recheck_selected(token, share_id, selected)
        item = {"fileId": str(selected["fid"]),
                "fileName": selected["file_name"], "isFolder": 0}
        if selected.get("md5"):
            item["md5"] = selected["md5"]
        result = self._api("/api/open/batch/createBatchTask.action", data={
            "type": "SHARE_SAVE", "taskInfos": json.dumps([item], ensure_ascii=False),
            "targetFolderId": str(destination_id), "shareId": token["share_id"],
        })
        task_id = result.get("taskId")
        if not valid_remote_id(task_id):
            # The server may still execute the submission; never clear its intent.
            raise TransferNotReady("天翼未返回任务 ID，请核验原保存意图")
        return "cloud189:SHARE_SAVE:" + str(task_id)

    def wait_task(self, task_id):
        parts = str(task_id).split(":", 2)
        if len(parts) != 3 or not valid_remote_id(parts[2]) or parts[:2] not in (
                ["cloud189", "SHARE_SAVE"], ["cloud189", "DELETE"]):
            raise TransferNotReady("天翼任务身份无效")
        self._authenticate()
        deadline = time.monotonic() + min(config.TRANSFER_TIMEOUT, 60)
        for _ in range(60):
            if time.monotonic() >= deadline:
                break
            result = self._api("/api/open/batch/checkBatchTask.action",
                               data={"type": parts[1], "taskId": parts[2]})
            status = result.get("taskStatus")
            if (type(status) is not int or str(result.get("taskId", parts[2])) != parts[2]
                    or result.get("type", parts[1]) != parts[1]):
                raise TransferNotReady("天翼任务状态或身份无法确认")
            if status == 4:
                failed = result.get("failedCount")
                if inventory_size(failed):
                    raise TransferTaskFailed("天翼任务已终止但有文件失败")
                return
            if status not in (1, 3):
                raise TransferNotReady("天翼任务冲突或状态不明，保留原任务")
            time.sleep(1)
        raise TransferNotReady("天翼任务尚未确认完成，请接续原任务")

    def rename_file(self, object_id, name):
        self._authenticate()
        context = self._owned_files.get(str(object_id))
        if context is None or not safe_name(name):
            raise TransferNotReady("天翼重命名文件身份未核验")
        parent, old_name = context
        entries = self.list_folder(parent)
        exact = [item for item in entries
                 if not item["is_dir"] and item["fid"] == str(object_id) and item["name"] == old_name]
        if len(exact) != 1 or any(
                item["name"] == name and item["fid"] != str(object_id) for item in entries):
            raise TransferNotReady("天翼重命名对象已变化或目标已被占用")
        result = self._api("/api/open/file/renameFile.action",
                           data={"fileId": str(object_id), "destFileName": name})
        if str(result.get("fileId", object_id)) != str(object_id) or result.get("taskId"):
            raise TransferNotReady("天翼重命名回执无法确认")
        return len([item for item in self.list_folder(parent)
                    if not item["is_dir"] and item["fid"] == str(object_id) and item["name"] == name]) == 1

    def remove_file(self, object_id, parent_id):
        self._authenticate()
        entries = [item for item in self.list_folder(parent_id)
                   if item["fid"] == str(object_id) and not item["is_dir"]]
        if len(entries) != 1:
            raise TransferNotReady("天翼删除对象身份不唯一")
        result = self._api("/api/open/batch/createBatchTask.action", data={
            "type": "DELETE", "taskInfos": json.dumps([{
                "fileId": str(object_id), "fileName": entries[0]["name"], "isFolder": 0,
            }]),
        })
        task_id = result.get("taskId")
        if not valid_remote_id(task_id):
            raise TransferNotReady("天翼未确认删除任务")
        self.wait_task("cloud189:DELETE:" + str(task_id))
        if any(item["fid"] == str(object_id) for item in self.list_folder(parent_id)):
            raise TransferNotReady("天翼删除任务完成后文件仍存在")
        return True
