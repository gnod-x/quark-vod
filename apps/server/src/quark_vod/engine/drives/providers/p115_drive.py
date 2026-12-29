"""115 Open API file management with the documented Cookie share protocol.

Protocol sources and limitations are recorded in docs/providers/p115.md.
No login, cryptography emulation, credential refresh or whole-share save occurs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from urllib.parse import urlencode

from quark_vod.engine.drives.drive_common import MountedDrive, complete_page, safe_name
from quark_vod.domain.shares import DriveError
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady


_OPEN = "https://proapi.115.com"
_WEB = "https://webapi.115.com"
_USER = "https://my.115.com/?ct=ajax&ac=nav"
_PAGE_SIZE = 200
_MAX_PAGES = 50


@dataclass(frozen=True)
class P115ShareSession:
    """An account-bound share access code kept only in request memory."""

    share_id: str
    account_scope: str
    scope_key: str
    receive_code: str = field(repr=False, default="")


def _integer(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise TransferNotReady("115 数值字段无法确认")
    if not re.fullmatch(r"[0-9]{1,30}", str(value)):
        raise TransferNotReady("115 数值字段无法确认")
    return int(value)


def _fid(value, *, allow_root=True):
    result = str(_integer(value))
    if not allow_root and result == "0":
        raise TransferFailed("115 文件身份不能指向网盘根目录")
    return result


def _confirmed(body):
    if (not isinstance(body, dict) or body.get("state") is not True
            or any(type(body[k]) not in (str, int) for k in ("code", "errno", "error_code") if k in body)
            or body.get("error") or body.get("failed_count", 0) != 0
            or body.get("code") not in (None, 0, 200, "0", "200")
            or body.get("errno") not in (None, 0, "0")
            or body.get("error_code") not in (None, 0, "0")):
        # A failure response does not universally prove that a write was not
        # accepted. Keep the durable intent; never resubmit on this evidence.
        raise TransferNotReady("115 未返回可确认的成功结果，原操作需核验")
    return body


class P115Drive(MountedDrive):
    """One explicitly enabled 115 account, using separately scoped credentials."""

    drive_id = "p115"
    default_mount = "/115网盘"
    hosts = ("proapi.115.com", "webapi.115.com", "my.115.com")
    credential_fields = ("access_token", "cookie")

    def _headers(self, *, web=False, share_id=""):
        key = "cookie" if web else "access_token"
        secret = self.settings.get(key)
        if (not isinstance(secret, str) or not secret
                or len(secret) > 65536 or any(ord(char) < 32 for char in secret)):
            raise TransferNotReady("115 授权尚未正确配置")
        headers = {"Accept": "application/json"}
        if web:
            headers["Cookie"] = secret
            if share_id:
                headers["Referer"] = "https://115.com/s/" + share_id
        else:
            headers["Authorization"] = "Bearer " + secret
        return headers

    def _open(self, method, path, *, query=None, data=None):
        self.ensure_ready()
        url = _OPEN + path
        if query is not None:
            url += "?" + urlencode(query)
        return _confirmed(self.http.request(
            method, url, data=data, headers=self._headers()))

    def _web(self, method, path, *, query=None, data=None, share_id=""):
        self.ensure_ready()
        url = _WEB + path
        if query is not None:
            url += "?" + urlencode(query)
        return _confirmed(self.http.request(
            method, url, data=data, headers=self._headers(web=True, share_id=share_id)))

    def _profile(self):
        body = self._open("GET", "/open/user/info")
        profile = body.get("data")
        if not isinstance(profile, dict):
            raise TransferNotReady("115 账号身份尚未核验")
        expected = _fid(self.settings.get("account_id"), allow_root=False)
        if _fid(profile.get("user_id"), allow_root=False) != expected:
            raise TransferNotReady("115 授权账号与登记账号不一致")
        return profile

    def check_write_ready(self):
        self.ensure_ready()
        _fid(self.root_id, allow_root=False)
        self._profile()
        body = _confirmed(self.http.request(
            "GET", _USER, headers=self._headers(web=True)))
        profile = body.get("data")
        if (not isinstance(profile, dict)
                or _fid(profile.get("user_id"), allow_root=False)
                != _fid(self.settings.get("account_id"), allow_root=False)):
            raise TransferNotReady("115 Cookie 与开放接口账号不一致")

    def check_capacity(self, need_bytes=0):
        required = _integer(need_bytes)
        profile = self._profile()
        try:
            free = _integer(profile["rt_space_info"]["all_remain"]["size"])
        except (KeyError, TypeError):
            raise TransferNotReady("115 可用空间尚未核验") from None
        return free >= required + 500 * 1024**2, free

    def list_folder(self, object_id):
        parent = _fid(object_id)
        self._profile()
        result, seen, expected_total = [], set(), None
        for _page in range(_MAX_PAGES):
            offset = len(result)
            body = self._open("GET", "/open/ufile/files", query={
                "cid": parent, "limit": _PAGE_SIZE, "offset": offset,
                "show_dir": 1, "cur": 1, "o": "file_name", "asc": 1,
            })
            rows = body.get("data")
            total = _integer(body.get("count"))
            if not isinstance(rows, list) or _fid(body.get("cid")) != parent:
                raise TransferNotReady("115 目录响应不完整或目录身份不符")
            if expected_total is not None and expected_total != total:
                raise TransferNotReady("115 目录在分页过程中发生变化")
            expected_total = total
            if len(rows) > _PAGE_SIZE:
                raise TransferNotReady("115 目录响应超过分页边界")
            for row in rows:
                if (not isinstance(row, dict) or isinstance(row.get("fc"), bool)
                        or row.get("fc") not in (0, 1, "0", "1")):
                    raise TransferNotReady("115 文件类型无法确认")
                ident = _fid(row.get("fid"), allow_root=False)
                name = row.get("fn")
                is_dir = str(row["fc"]) == "0"
                if (ident in seen or not safe_name(name)
                        or _fid(row.get("pid")) != parent):
                    raise TransferNotReady("115 目录文件身份重复或不完整")
                size = _integer(row.get("fs")) if not is_dir else 0
                seen.add(ident)
                result.append({"fid": ident, "name": name, "is_dir": is_dir,
                               "size": size, "parent_fid": parent})
            if complete_page(rows, total, offset):
                return result
            if not rows:
                raise TransferNotReady("115 目录分页未完成")
        raise TransferNotReady("115 目录超出完整枚举边界")

    def create_folder(self, parent, name):
        if not safe_name(name):
            raise TransferFailed("115 目录名无效")
        parent = _fid(parent)
        self.check_write_ready()
        body = self._open("POST", "/open/folder/add", data={
            "pid": parent, "file_name": name,
        })
        value = body.get("data")
        if not isinstance(value, dict) or value.get("file_name") != name:
            raise TransferNotReady("115 未确认目标目录身份")
        return _fid(value.get("file_id"), allow_root=False)

    def remove_file(self, fid, parent):
        ident, parent = _fid(fid, allow_root=False), _fid(parent)
        self.check_write_ready()
        exact = [item for item in self.list_folder(parent) if item["fid"] == ident]
        if len(exact) != 1 or exact[0]["is_dir"]:
            raise TransferNotReady("115 删除对象不是唯一文件")
        result = self._open("POST", "/open/ufile/delete", data={
            "file_ids": ident, "parent_id": parent,
        })
        deleted = result.get("data")
        if not isinstance(deleted, list) or len(deleted) != 1 or _fid(deleted[0]) != ident:
            raise TransferNotReady("115 删除回执与目标文件不一致")
        if any(item["fid"] == ident for item in self.list_folder(parent)):
            raise TransferNotReady("115 尚未确认精确文件已删除")
        return True

    def rename_file(self, object_id, name):
        if not safe_name(name):
            raise TransferFailed("115 文件名无效")
        ident = _fid(object_id, allow_root=False)
        self.check_write_ready()
        result = self._open("POST", "/open/ufile/update", data={
            "file_id": ident, "file_name": name,
        })
        updated = result.get("data")
        if (not isinstance(updated, dict) or _fid(updated.get("file_id")) != ident
                or updated.get("file_name", name) != name):
            raise TransferNotReady("115 重命名回执与目标不一致")
        return True

    def _session(self, session, share_id):
        if (not isinstance(session, P115ShareSession)
                or session.share_id != str(share_id)
                or session.account_scope != self.account_scope()):
            raise TransferFailed("115 分享会话与账号或分享身份不一致")
        return session

    def resolve_share(self, share_url, *, account="scout"):
        self.ensure_ready()
        if account not in ("scout", "main"):
            raise TransferFailed("115 分享读取账号无效")
        try:
            ref = parse_share(share_url)
        except DriveError:
            raise TransferFailed("115 分享链接无效") from None
        if ref.drive_id != self.drive_id:
            raise TransferFailed("分享链接不属于 115")
        if ref.password and not re.fullmatch(r"[A-Za-z0-9]{4}", ref.password):
            raise TransferFailed("115 分享访问码格式无效")
        session = P115ShareSession(
            ref.share_id, self.account_scope(), ref.scope_key, ref.password)
        self._share_scope = ref.scope_key
        roots = self.list_share_children(session, ref.share_id, "0")
        return session, ref.share_id, roots

    def list_share_children(self, session, share_id, parent):
        session = self._session(session, share_id)
        parent = _fid(parent)
        result, seen, expected_total = [], set(), None
        for _page in range(_MAX_PAGES):
            offset = len(result)
            body = self._web("GET", "/share/snap", share_id=share_id, query={
                "share_code": share_id, "receive_code": session.receive_code,
                "cid": parent, "limit": _PAGE_SIZE, "offset": offset,
                "asc": 1, "o": "file_name",
            })
            payload = body.get("data")
            if not isinstance(payload, dict) or not isinstance(payload.get("list"), list):
                raise TransferNotReady("115 分享目录响应不完整")
            rows = payload["list"]
            total = _integer(payload.get("count"))
            if expected_total is not None and total != expected_total:
                raise TransferNotReady("115 分享目录在分页过程中发生变化")
            expected_total = total
            if len(rows) > _PAGE_SIZE:
                raise TransferNotReady("115 分享目录超过分页边界")
            for row in rows:
                if (not isinstance(row, dict) or isinstance(row.get("fc"), bool)
                        or row.get("fc") not in (0, 1, "0", "1")):
                    raise TransferNotReady("115 分享文件类型无法确认")
                is_dir = str(row["fc"]) == "0"
                ident = _fid(row.get("cid") if is_dir else row.get("fid"), allow_root=False)
                name = row.get("n")
                if ident in seen or not safe_name(name):
                    raise TransferNotReady("115 分享文件身份重复或不完整")
                if parent != "0" and row.get("pid") is not None and _fid(row["pid"]) != parent:
                    raise TransferNotReady("115 分享文件不属于请求目录")
                size = 0 if is_dir else _integer(row.get("s"))
                seen.add(ident)
                result.append({"fid": ident, "file_name": name, "dir": is_dir,
                               "size": size, "parent_fid": parent})
            if complete_page(rows, total, offset):
                return result
            if not rows:
                raise TransferNotReady("115 分享目录分页未完成")
        raise TransferNotReady("115 分享目录超出完整枚举边界")

    def _selected(self, session, share_id, selected):
        if (not isinstance(selected, dict) or selected.get("dir")
                or not safe_name(selected.get("file_name"))):
            raise TransferFailed("115 仅允许转存经过核验的精确单文件")
        ident = _fid(selected.get("fid"), allow_root=False)
        parent = _fid(selected.get("parent_fid", "0"))
        size = _integer(selected.get("size"))
        exact = [row for row in self.list_share_children(session, share_id, parent)
                 if not row["dir"] and row["fid"] == ident
                 and row["file_name"] == selected["file_name"] and row["size"] == size]
        if len(exact) != 1:
            raise TransferFailed("115 源文件身份发生变化，停止转存")
        return dict(exact[0], relative_path=selected.get("relative_path", ""))

    def prepare_save(self, share_url, session, share_id, selected):
        session = self._session(session, share_id)
        try:
            ref = parse_share(share_url)
        except DriveError:
            raise TransferFailed("115 分享链接无效") from None
        if ref.drive_id != self.drive_id or ref.scope_key != session.scope_key:
            raise TransferFailed("115 分享访问码或分享身份发生变化")
        self.check_write_ready()
        return session, share_id, self._selected(session, share_id, selected)

    def submit_save(self, session, share_id, selected, destination_id):
        session = self._session(session, share_id)
        destination = _fid(destination_id, allow_root=False)
        self.check_write_ready()
        checked = self._selected(session, share_id, selected)
        self._web("POST", "/share/receive", share_id=share_id, data={
            "share_code": share_id, "receive_code": session.receive_code,
            "file_id": checked["fid"], "cid": destination,
        })
        # This web endpoint has no documented pollable task ID. The caller
        # confirms the exact destination file and retains an unknown intent.
        return None

    def wait_task(self, task_id):
        raise TransferNotReady("115 分享接收没有可核验的任务查询协议，请核对原目标文件")
