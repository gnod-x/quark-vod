"""Baidu Netdisk web Cookie adapter for exact-file share saves.

Share HTML is parsed as JSON data only. No script, CAPTCHA solver, external
download helper, password login or unofficial download service is executed.

Protocol reference (request fields and response shape, no vendored code):
https://github.com/PeterDing/BaiduPCS-Py/tree/e81e9b65c4b35fc8f7f2993a81e25e0bc24608db
"""
from __future__ import annotations

import json
import posixpath
import re
import time
from urllib.parse import quote, urlencode

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.drive_common import MountedDrive, PageEvidence, inventory_size, page_finished, safe_name
from quark_vod.domain.transfer_state import valid_remote_id
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady, TransferTaskFailed


class BaiduDrive(MountedDrive):
    drive_id = "baidu"
    hosts = ("pan.baidu.com",)
    credential_fields = ("cookie",)
    default_mount = "/百度网盘"

    def __init__(self, settings=None, openlist_client=None, *, transport=None):
        super().__init__(settings, openlist_client, transport=transport)
        self._sessions = {}
        self._owned_files = {}
        self._bdstoken = ""

    def _headers(self, session=None):
        cookie = "; ".join(part.strip() for part in self.settings.get("cookie", "").split(";")
                           if part.strip() and part.partition("=")[0].strip() != "BDCLND")
        if session and session.get("randsk"):
            # The share access cookie is isolated per ShareRef/session.
            cookie += "; BDCLND=" + quote(session["randsk"], safe="")
        return {"Cookie": cookie, "Referer": "https://pan.baidu.com/",
                "Accept": "application/json", "User-Agent": "Mozilla/5.0"}

    def _api(self, path, *, params=None, data=None, session=None):
        query = {"channel": "chunlei", "web": "1", "clienttype": "0"}
        if params:
            query.update(params)
        url = "https://pan.baidu.com" + path + "?" + urlencode(query)
        headers = self._headers(session)
        if session:
            headers["Referer"] = session["url"]
        result = self.http.request(
            "POST" if data is not None else "GET", url, data=data, headers=headers)
        if "errno" not in result:
            raise TransferNotReady("百度响应缺少可确认结果")
        if str(result["errno"]) != "0":
            raise TransferNotReady("百度请求被拒绝或需要重新授权，保留原任务")
        return result

    def _authenticate(self):
        self.ensure_ready()
        if (not self.root_id.startswith("/") or "//" in self.root_id
                or any(part in (".", "..") for part in self.root_id.split("/"))
                or "\\" in self.root_id or "\x00" in self.root_id):
            raise TransferNotReady("百度点播目录必须是原生绝对目录路径")
        result = self._api("/api/gettemplatevariable", params={
            "fields": json.dumps(["bdstoken", "uk"]),
        })
        values = result.get("result")
        if not isinstance(values, dict):
            raise TransferNotReady("百度账号身份尚未确认")
        if str(values.get("uk") or "") != str(self.settings["account_id"]):
            raise TransferNotReady("百度授权账号与配置账号不一致")
        token = values.get("bdstoken")
        if not isinstance(token, str) or not token or len(token) > 1024:
            raise TransferNotReady("百度登录会话缺少操作令牌")
        self._bdstoken = token
        return result

    def check_write_ready(self):
        self._authenticate()

    @staticmethod
    def _native_path(value):
        return (isinstance(value, str) and value.startswith("/")
                and (value == "/" or not value.endswith("/"))
                and "//" not in value and "\\" not in value and "\x00" not in value
                and all(part not in (".", "..") for part in value.split("/")))

    @staticmethod
    def _entry(item, *, share=False):
        if not isinstance(item, dict):
            raise TransferNotReady("百度目录条目无法确认")
        ident = str(item.get("fs_id") or "")
        name = item.get("server_filename")
        native_path = item.get("path")
        if (not re.fullmatch(r"[1-9][0-9]{0,29}", ident) or not safe_name(name)
                or not isinstance(native_path, str) or not native_path.startswith("/")
                or "//" in native_path
                or any(part in (".", "..") for part in native_path.split("/"))
                or "\\" in native_path or "\x00" in native_path):
            raise TransferNotReady("百度文件身份或路径无法确认")
        if native_path.rsplit("/", 1)[-1] != name:
            raise TransferNotReady("百度目录文件名与路径不一致")
        folder = item.get("isdir")
        if type(folder) not in (int, bool) or folder not in (0, 1):
            raise TransferNotReady("百度文件类型无法确认")
        size = 0 if folder else inventory_size(item.get("size"))
        if share:
            return {"fid": ident, "file_name": name, "size": size, "dir": bool(folder),
                    "native_path": native_path}
        # Native absolute directory paths are the opaque folder IDs used by Web
        # list/create/transfer. Exact file identity remains its fs_id.
        return {"fid": native_path if folder else ident, "fs_id": ident, "name": name,
                "size": size, "is_dir": bool(folder), "native_path": native_path}

    def _pages(self, endpoint, params, *, share=False, session=None):
        items, seen, paths = [], set(), set()
        evidence = PageEvidence(5000)
        for page in range(1, 51):
            result = self._api(endpoint, params=dict(params, page=page, num=100),
                               session=session)
            part = result.get("list")
            if not isinstance(part, list) or len(part) > 100:
                raise TransferNotReady("百度目录分页不完整")
            normalized = [self._entry(item, share=share) for item in part]
            for item in normalized:
                identity = item["fid"] if share else item["fs_id"]
                if identity in seen or item["native_path"] in paths:
                    raise TransferNotReady("百度目录分页重复")
                seen.add(identity)
                paths.add(item["native_path"])
            items.extend(normalized)
            # Web directory endpoints use a 100 item page and empty/short final
            # page. Contradictory explicit has_more cannot prove completion.
            finished = page_finished(result, len(part), "has_more")
            evidence.check(result, len(items), finished=finished)
            if finished:
                return items
            if not part:
                raise TransferNotReady("百度分页提前中断")
        raise TransferNotReady("百度目录超过分页上限")

    @staticmethod
    def _share_data(html):
        decoder = json.JSONDecoder()
        for match in re.finditer(r"(?:yunData\.setData|locals\.mset)\s*\(\s*", html):
            try:
                value, end = decoder.raw_decode(html[match.end():])
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict):
                return value
        raise TransferNotReady("百度分享页面缺少可确认数据，可能需要验证码")

    def resolve_share(self, share_url, *, account="scout"):
        self._authenticate()
        ref = parse_share(share_url)
        if ref.drive_id != self.drive_id or not ref.share_id.startswith("1"):
            raise TransferFailed("分享与百度驱动不一致")
        session = {"url": ref.canonical_url, "randsk": "", "paths": {},
                   "files": {}, "parents": {},
                   "scope": ref.scope_key}
        if ref.password:
            result = self._api("/share/verify",
                params={"surl": ref.share_id[1:], "bdstoken": "null"},
                data={"pwd": ref.password, "vcode": "", "vcode_str": ""})
            randsk = result.get("randsk")
            if not isinstance(randsk, str) or not randsk:
                raise TransferNotReady("百度分享验证码或访问会话尚未确认")
            session["randsk"] = randsk
        html = self.http.request_text(
            "GET", ref.canonical_url, headers=self._headers(session))
        values = self._share_data(html)
        native = str(values.get("shareid") or "")
        owner = str(values.get("share_uk") or values.get("uk") or "")
        if not native.isdigit() or not owner.isdigit():
            raise TransferNotReady("百度分享身份不完整")
        session.update(share_id=native, owner=owner)
        # Read a complete root listing through the paginated API. The HTML
        # file_list commonly contains only the first page.
        roots = self._pages("/share/list", {
            "uk": owner, "shareid": native, "root": "1",
            "order": "name", "desc": "0", "showempty": "0",
        }, share=True, session=session)
        for item in roots:
            session["paths"][item["fid"]] = item["native_path"]
            session["files"][item["fid"]] = dict(item)
            session["parents"][item["fid"]] = None
        self._sessions[ref.share_id] = session
        self._share_scope = ref.scope_key
        return session, ref.share_id, roots

    def list_share_children(self, token, share_id, parent):
        if token is not self._sessions.get(share_id):
            raise TransferNotReady("百度分享会话失效")
        path = token["paths"].get(str(parent))
        if not path:
            raise TransferNotReady("百度分享目录身份未确认")
        items = self._pages("/share/list", {
            "uk": token["owner"], "shareid": token["share_id"], "dir": path,
            "order": "name", "desc": "0", "showempty": "0",
        }, share=True, session=token)
        for item in items:
            if item["native_path"].rsplit("/", 1)[0] != path.rstrip("/"):
                raise TransferNotReady("百度分享文件不属于已核验的父目录")
            token["paths"][item["fid"]] = item["native_path"]
            token["files"][item["fid"]] = dict(item)
            token["parents"][item["fid"]] = str(parent)
        return items

    def _restore_selected_context(self, token, share_id, selected):
        """Rebuild this session's locators using fresh shared-directory reads."""
        relative = selected.get("relative_path")
        if not isinstance(relative, str):
            raise TransferNotReady("百度缓存文件缺少可重新核验的相对路径")
        parts = relative.split("/")
        if (not 1 <= len(parts) <= 9 or any(not safe_name(part) for part in parts)
                or parts[-1] != selected.get("file_name")):
            raise TransferNotReady("百度缓存文件的目录定位无法确认")
        items = self._pages("/share/list", {
            "uk": token["owner"], "shareid": token["share_id"], "root": "1",
            "order": "name", "desc": "0", "showempty": "0",
        }, share=True, session=token)
        for item in items:
            token["paths"][item["fid"]] = item["native_path"]
            token["files"][item["fid"]] = dict(item)
            token["parents"][item["fid"]] = None
        for name in parts[:-1]:
            matches = [item for item in items if item["file_name"] == name]
            if len(matches) != 1 or not matches[0]["dir"]:
                raise TransferNotReady("百度缓存文件的原目录已变化或不唯一")
            items = self.list_share_children(token, share_id, matches[0]["fid"])
        matches = [item for item in items if item["file_name"] == parts[-1]]
        if len(matches) != 1 or str(matches[0]["fid"]) != str(selected.get("fid")):
            raise TransferNotReady("百度缓存文件的精确身份已变化")

    def _recheck_selected(self, token, share_id, selected):
        if token is not self._sessions.get(share_id):
            raise TransferNotReady("百度分享会话已失效")
        fid = str(selected.get("fid") or "")
        source = token["files"].get(fid)
        if source is None:
            self._restore_selected_context(token, share_id, selected)
            source = token["files"].get(fid)
        if not source or source.get("dir") or fid not in token["parents"]:
            raise TransferNotReady("百度精确源文件身份尚未确认")
        if any(selected.get(key) != source.get(key)
               for key in ("file_name", "size", "dir", "native_path")):
            raise TransferNotReady("百度所选文件与已核验身份不一致")
        parent = token["parents"][fid]
        if parent is None:
            items = self._pages("/share/list", {
                "uk": token["owner"], "shareid": token["share_id"], "root": "1",
                "order": "name", "desc": "0", "showempty": "0",
            }, share=True, session=token)
        else:
            items = self.list_share_children(token, share_id, parent)
        exact = [item for item in items if item["fid"] == fid]
        if (len(exact) != 1 or any(exact[0].get(key) != source.get(key)
                for key in ("file_name", "size", "dir", "native_path"))
                or sum(item["file_name"] == source["file_name"] for item in items) != 1):
            raise TransferNotReady("百度精确源文件已变化或同名身份不唯一")
        return dict(selected, **exact[0])

    def prepare_save(self, share_url, token, share_id, selected):
        self._authenticate()
        if (token is not self._sessions.get(share_id)
                or parse_share(share_url).scope_key != token.get("scope")):
            raise TransferNotReady("百度保存分享与已核验会话不一致")
        return token, share_id, self._recheck_selected(token, share_id, selected)

    def list_folder(self, object_id):
        self._authenticate()
        native = str(object_id)
        if not self._native_path(native):
            raise TransferFailed("百度目录不是规范原生绝对路径")
        if (native != self.root_id.rstrip("/")
                and not native.startswith(self.root_id.rstrip("/")+"/")):
            raise TransferFailed("百度目录不属于配置的原生点播根目录")
        items = self._pages("/api/list", {
            "dir": native, "order": "name", "desc": "0",
            "bdstoken": self._bdstoken,
        })
        for item in items:
            if item["native_path"].rsplit("/", 1)[0] != native:
                raise TransferNotReady("百度枚举对象不属于目标目录")
            if not item["is_dir"]:
                self._owned_files[item["fid"]] = item["native_path"]
        return items

    def folder_identity(self, folder):
        if not folder or not self._native_path(folder):
            raise TransferNotReady("百度原生目录身份无法确认")
        parent = folder.rsplit("/", 1)[0] or "/"
        entries = [item for item in self.list_folder(parent) if item["native_path"] == folder]
        if len(entries) != 1 or not entries[0]["is_dir"]:
            raise TransferNotReady("百度原生目录身份已变化")
        return json.dumps([folder, entries[0]["fs_id"]])

    def create_folder(self, parent_id, name):
        self._authenticate()
        if not safe_name(name):
            raise TransferFailed("百度目录名无效")
        if not self._native_path(str(parent_id)):
            raise TransferFailed("百度上级目录不是规范原生绝对路径")
        native = posixpath.join(str(parent_id), name)
        if not native.startswith(self.root_id.rstrip("/")+"/"):
            raise TransferFailed("百度目录创建越界")
        result = self._api("/api/create",
            params={"a": "commit", "bdstoken": self._bdstoken},
            data={"path": native, "isdir": "1", "block_list": "[]"})
        if result.get("path") != native or not result.get("fs_id"):
            raise TransferNotReady("百度未确认创建的目录身份")
        return native

    def check_capacity(self, need_bytes=0):
        self._authenticate()
        result = self._api("/api/quota", params={"checkfree": 1, "checkexpire": 1})
        try:
            total, used = int(result["total"]), int(result["used"])
        except (KeyError, TypeError, ValueError):
            raise TransferNotReady("百度容量数据无法确认") from None
        if not 0 <= used <= total:
            raise TransferNotReady("百度容量数据不一致")
        return total-used >= need_bytes, total-used

    def submit_save(self, token, share_id, selected, destination_id):
        self._authenticate()
        destination = str(destination_id)
        prefix = self.root_id.rstrip("/") + "/"
        slot = destination[len(prefix):] if destination.startswith(prefix) else ""
        if (not self._native_path(destination) or not safe_name(slot)
                or not slot.startswith("vod_") or len(slot) <= 4):
            raise TransferNotReady("百度保存目标或精确文件身份未确认")
        mapped = self.paths.root.rstrip("/") + "/" + slot
        if self.folder_id(mapped) != destination:
            raise TransferNotReady("百度原生保存目录与点播槽位映射不一致")
        selected = self._recheck_selected(token, share_id, selected)
        fid = str(selected["fid"])
        result = self._api("/share/transfer", params={
            "shareid": token["share_id"], "from": token["owner"],
            "bdstoken": self._bdstoken, "async": "1", "ondup": "fail",
        }, data={"fsidlist": json.dumps([int(fid)]), "path": destination}, session=token)
        # Individual per-file failures must not be mistaken for acceptance.
        for detail in result.get("info") or []:
            if not isinstance(detail, dict) or str(detail.get("errno", 0)) != "0":
                raise TransferNotReady("百度保存文件结果未确认，请核验原任务")
        task_id = result.get("taskid")
        if task_id is not None and not valid_remote_id(task_id):
            raise TransferNotReady("百度任务身份无法确认")
        return "baidu:share:" + str(task_id) if task_id else None

    def wait_task(self, task_id):
        parts = str(task_id).split(":", 2)
        if len(parts) != 3 or parts[:2] != ["baidu", "share"] or not valid_remote_id(parts[2]):
            raise TransferNotReady("百度任务身份无效")
        self._authenticate()
        deadline = time.monotonic()+min(config.TRANSFER_TIMEOUT, 60)
        for _ in range(60):
            if time.monotonic() >= deadline:
                break
            result = self._api("/share/taskquery", params={
                "taskid": parts[2], "bdstoken": self._bdstoken,
            })
            status = result.get("status")
            if str(result.get("taskid", parts[2])) != parts[2]:
                raise TransferNotReady("百度返回了其它任务的状态")
            if status == "success":
                return
            if status == "failed":
                raise TransferTaskFailed("百度任务明确返回失败")
            if status not in ("running", "pending"):
                raise TransferNotReady("百度任务状态不明，请核验精确目标")
            time.sleep(1)
        raise TransferNotReady("百度任务仍待确认，不会重复提交")

    def _filemanager(self, operation, files):
        self._authenticate()
        result = self._api("/api/filemanager", params={
            "opera": operation, "async": "0", "ondup": "fail",
            "bdstoken": self._bdstoken,
        }, data={"filelist": json.dumps(files, ensure_ascii=False)})
        if result.get("taskid"):
            raise TransferNotReady("百度文件操作转为异步，请重新核验原对象")
        info = result.get("info")
        if "info" in result and (not isinstance(info, list) or len(info) != len(files) or any(
                not isinstance(item, dict) or str(item.get("errno")) != "0"
                or item.get("path", path) != path
                for item, path in zip(info, (f["path"] if isinstance(f, dict) else f for f in files)))):
            raise TransferNotReady("百度文件操作结果尚未确认")
        return True

    def rename_file(self, object_id, name):
        native = self._owned_files.get(str(object_id))
        if not native or not safe_name(name):
            raise TransferNotReady("百度重命名文件身份未确认")
        parent = native.rsplit("/", 1)[0]
        entries = self.list_folder(parent)
        exact = [item for item in entries
                 if item["fid"] == str(object_id) and item["native_path"] == native]
        if len(exact) != 1 or any(item["name"] == name and item["fid"] != str(object_id) for item in entries):
            raise TransferNotReady("百度重命名对象已变化")
        self._filemanager("rename", [{"path": native, "newname": name}])
        changed = [item for item in self.list_folder(parent)
                   if item["fid"] == str(object_id) and item["name"] == name]
        return len(changed) == 1

    def remove_file(self, object_id, parent_id):
        expected = self._owned_files.get(str(object_id))
        entries = [item for item in self.list_folder(parent_id)
                   if item["fid"] == str(object_id) and not item["is_dir"]]
        if len(entries) != 1 or (expected and entries[0]["native_path"] != expected):
            raise TransferNotReady("百度删除文件身份未确认")
        self._filemanager("delete", [entries[0]["native_path"]])
        if any(item["fid"] == str(object_id) for item in self.list_folder(parent_id)):
            raise TransferNotReady("百度删除后原文件仍存在")
        return True
