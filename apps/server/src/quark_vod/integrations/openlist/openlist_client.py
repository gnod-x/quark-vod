#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenList 客户端

封装点播服务需要的网盘操作：登录、建目录、列目录、删除、生成直链。
所有写操作在驱动不具备写能力时明确报错（不会假装成功）。

认证方式（2026-10-15 实测）：
  Authorization: <token>        —— 不要加 Bearer，加了会 401
  响应体的 code 字段才是结果     —— HTTP 200 也可能是 {"code":500}
"""

import json
import re
import time
import threading
import uuid
import urllib.error
import urllib.parse
import urllib.request

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.http.request_context import request_context as _request_context


class OpenListError(Exception):
    pass


MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_LIST_ENTRIES = 10000
LIST_PAGE_SIZE = 500


class _NoAPIRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        # Login bodies and Authorization tokens belong only to the configured API.
        # Even same-origin redirects can change a write request into a GET.
        return None


def _api_urlopen(request, timeout=60):
    return urllib.request.build_opener(_NoAPIRedirect()).open(request, timeout=timeout)


def _read_json(response):
    raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise OpenListError("OpenList response exceeds size limit")
    return json.loads(raw.decode("utf-8"))


class OpenListClient:
    def __init__(self, base=None, user=None, password=None):
        settings = config.playback_settings()
        self.base = settings.api if base is None else base
        self.user = settings.user if user is None else user
        self.password = settings.password if password is None else password
        self.token = ""
        self._login_lock = threading.Lock()
        self._write_probe_lock = threading.Lock()
        self._write_probe_cache = None
        self._login()

    # ── 基础请求 ──────────────────────────────────────
    def _request(self, path, data=None, method="POST", timeout=60, retry=True):
        deadline = getattr(_request_context, 'deadline', None)
        if deadline is not None:
            timeout = min(timeout, deadline-time.monotonic())
            if timeout <= 0:
                raise OpenListError('OpenList request budget exhausted')
        url = self.base + path
        body = json.dumps(data).encode() if data is not None else None
        headers = {"Content-Type": "application/json"}
        requested_token = self.token
        if requested_token:
            headers["Authorization"] = requested_token
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _api_urlopen(req, timeout=timeout) as r:
                result = _read_json(r)
            # OpenList also reports expired tokens as HTTP 200 / JSON code 401.
            if isinstance(result, dict) and result.get("code") == 401 and retry:
                self._refresh_login(requested_token)
                return self._request(path, data, method, timeout, retry=False)
            return result
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            if code == 401 and retry:
                self._refresh_login(requested_token)
                return self._request(path, data, method, timeout, retry=False)
            raise OpenListError(f"HTTP {code}") from None
        except OpenListError:
            raise
        except Exception as e:
            # Responses and exception text can contain credentials or signed URLs.
            raise OpenListError(f"OpenList request failed: {type(e).__name__}") from None

    def _refresh_login(self, rejected_token):
        deadline = getattr(_request_context, 'deadline', None)
        acquired = (self._login_lock.acquire() if deadline is None else
                    self._login_lock.acquire(timeout=max(0, deadline-time.monotonic())))
        if not acquired:
            raise OpenListError('OpenList request budget exhausted')
        try:
            if self.token == rejected_token:
                self._login()
        finally:
            self._login_lock.release()

    def _ok(self, resp, action):
        """统一校验：HTTP 200 不代表成功，必须看 code。"""
        if not isinstance(resp, dict):
            raise OpenListError(f"{action}: invalid response")
        code = resp.get("code")
        if type(code) is not int:
            raise OpenListError(f"{action}: invalid response code")
        if code == 200:
            return resp.get("data")
        raise OpenListError(f"{action}: code={code}")

    def _login(self):
        resp = self._request("/api/auth/login",
                             {"username": self.user, "password": self.password},
                             retry=False)
        data = self._ok(resp, "登录")
        if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not data["token"]:
            raise OpenListError("OpenList login returned no token")
        self.token = data["token"]

    # ── 读操作 ────────────────────────────────────────
    def list(self, path, password="", refresh=False):
        # Explicit bounded pages avoid relying on per_page=0 semantics. A
        # directory snapshot is accepted only when every advertised entry was
        # returned exactly once and total stayed stable across pages.
        result, names, expected_total = [], set(), None
        for page in range(1, MAX_LIST_ENTRIES // LIST_PAGE_SIZE + 1):
            payload = {"path":path,"password":password,"page":page,"per_page":LIST_PAGE_SIZE}
            if page == 1 and refresh:
                try:
                    resp = self._request("/api/fs/list",dict(payload,refresh=True))
                except OpenListError as exc:
                    if not re.fullmatch(r'HTTP (?:400|403|405|501)',str(exc)):
                        raise
                    resp = self._request("/api/fs/list",payload)
                if isinstance(resp,dict) and type(resp.get('code')) is int and resp['code'] != 200:
                    resp = self._request("/api/fs/list",payload)
            else:
                resp = self._request("/api/fs/list",payload)
            data = self._ok(resp,"list")
            if not isinstance(data,dict) or type(data.get('total')) is not int:
                raise OpenListError("list: missing directory inventory")
            total, entries = data['total'], data.get('content')
            if total == 0 and 'content' in data and entries is None:
                entries = []
            if not isinstance(entries,list) or not 0 <= total <= MAX_LIST_ENTRIES:
                raise OpenListError("list: incomplete directory inventory")
            if expected_total is None:
                expected_total = total
            if total != expected_total:
                raise OpenListError("list: directory changed while enumerating")
            offset = len(result)
            remaining = total-offset
            expected_page = min(LIST_PAGE_SIZE,remaining)
            # Some OpenList builds ignore pagination and return the full list;
            # accept that only on page one and only when it exactly matches total.
            full_snapshot = page == 1 and len(entries) == total
            if len(entries) != expected_page and not full_snapshot:
                raise OpenListError("list: incomplete directory inventory")
            for entry in entries:
                if not isinstance(entry,dict):
                    raise OpenListError("list: invalid entry")
                name=entry.get('name')
                if (not isinstance(name,str) or not name or name in ('.','..')
                        or any(c in name for c in ('/','\\','\x00')) or name in names
                        or type(entry.get('is_dir')) is not bool
                        or type(entry.get('size')) is not int or entry['size']<0):
                    raise OpenListError("list: invalid entry identity")
                names.add(name)
            result.extend(entries)
            if full_snapshot or len(result) == total:
                return result
            if not entries or page == MAX_LIST_ENTRIES // LIST_PAGE_SIZE:
                raise OpenListError("list: directory exceeds safe enumeration boundary")
        raise OpenListError("list: incomplete directory inventory")

    def get(self, path, password=""):
        resp = self._request("/api/fs/get", {"path": path, "password": password})
        return self._ok(resp, f"get {path}")

    def refresh_path_tree(self, path):
        """自顶向下逐级刷新目录缓存，确保新转存的子目录与文件立即可见。

        支持传入目录或视频文件路径，自动剔除文件名逐级 refresh 父目录。
        """
        clean = path.strip("/")
        parts = [p for p in clean.split("/") if p]
        if not parts:
            return True
        # 若末尾带有常见视频后缀，视为文件，仅刷新其父目录
        video_exts = {".mp4", ".mkv", ".ts", ".m2ts", ".avi", ".mov", ".flv", ".wmv"}
        last = parts[-1].lower()
        if any(last.endswith(ext) for ext in video_exts):
            parts = parts[:-1]

        cur = ""
        for p in parts:
            deadline = getattr(_request_context, 'deadline', None)
            if deadline is not None and time.monotonic() >= deadline:
                raise OpenListError('OpenList refresh budget exhausted')
            cur += "/" + p
            try:
                self.list(cur, refresh=True)
            except Exception:
                pass
        return True

    # ── 写操作 ────────────────────────────────────────
    def mkdir(self, path):
        """建目录（含父级不存在时逐级创建）。"""
        if not path.startswith("/"):
            raise OpenListError(f"非法路径: {path}")
        parts = [p for p in path.split("/") if p]
        cur = ""
        for p in parts:
            cur += "/" + p
            try:
                resp = self._request("/api/fs/mkdir", {"path": cur})
                self._ok(resp, f"mkdir {cur}")
            except OpenListError:
                # 已存在则继续；真实失败向上抛
                try:
                    items = self.list(cur.rsplit("/", 1)[0] or "/")
                except OpenListError:
                    raise
                if not any(x.get("name") == p for x in items):
                    raise
        return True

    def move(self, src_path, dst_dir):
        """移动文件或目录到目标目录。"""
        src_parent = src_path.rsplit("/", 1)[0] or "/"
        name = src_path.rsplit("/", 1)[1]
        resp = self._request("/api/fs/move", {"src_dir": src_parent, "dst_dir": dst_dir, "names": [name]})
        self._ok(resp, f"move {src_path} -> {dst_dir}")
        return True

    def remove(self, path):
        """删除文件或目录。

        契约（2026-10-15 读源码确认，server/handles/fsmanage.go:351 FsRemove）：
          字段名是 **dir** 不是 path；names 是待删的文件名数组。
        用错字段名的症状：`storage not found; rawPath: /.wtest`。
        """
        parent = path.rsplit("/", 1)[0] or "/"
        name = path.rsplit("/", 1)[1]
        # Never replay a path deletion after re-authentication. Re-enter the
        # ownership and inventory checks on the next explicit cleanup pass.
        resp = self._request("/api/fs/remove", {"dir": parent, "names": [name]}, retry=False)
        self._ok(resp, f"remove {path}")
        return True

    def rename(self, path, new_name):
        """重命名。契约同 remove：字段名为 dir/name。"""
        parent = path.rsplit("/", 1)[0] or "/"
        name = path.rsplit("/", 1)[1]
        resp = self._request("/api/fs/rename",
                             {"dir": parent, "name": name, "new_name": new_name})
        self._ok(resp, f"rename {path}")
        return True

    def put(self, path, data, timeout=300):
        """上传文件（流式）。

        契约（2026-10-15 读源码确认，server/handles/fsup.go:47 FsStream）：
          PUT /api/fs/put，路径在 **File-Path 请求头**（URL 转义），
          不是 query 参数；body 为原始字节。
        放 query 的症状：返回前端 HTML / `storage not found`。
        """
        import urllib.parse
        req = urllib.request.Request(self.base + "/api/fs/put", data=data, method="PUT")
        req.add_header("Authorization", self.token)
        req.add_header("File-Path", urllib.parse.quote(path, safe=""))
        if isinstance(data, (bytes, bytearray)):
            req.add_header("X-File-Size", str(len(data)))
        try:
            with _api_urlopen(req, timeout=timeout) as r:
                resp = _read_json(r)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            raise OpenListError(f"put HTTP {code}") from None
        except OpenListError:
            raise
        except Exception as e:
            raise OpenListError(f"put failed: {type(e).__name__}") from None
        self._ok(resp, f"put {path}")
        return True

    def exists(self, path):
        try:
            self.get(path)
            return True
        except OpenListError:
            return False

    # ── 直链 ──────────────────────────────────────────
    def direct_url(self, path):
        """Use the configured playback mount for OpenList downloads."""
        route = config.playback_settings()
        enc = urllib.parse.quote(route.play_path(path))
        return f"{route.public}/d{enc}"

    # ── 自检 ──────────────────────────────────────────
    def check_write_capable(self):
        """创建独立临时目录、刷新回读、删除；结果缓存 60 秒。

        此方法有云端写副作用，不能用于只读存活检测。每次使用唯一名称，
        清理只针对本次成功创建的目录；回读失败也会尝试清理。
        """
        with self._write_probe_lock:
            cached = self._write_probe_cache
            if cached and time.monotonic() - cached[0] < 60:
                return cached[1]
            name = "vod_write_probe_" + uuid.uuid4().hex
            root = config.playback_settings().root
            probe = f"{root}/{name}"
            created = False
            result = (False, "写能力未验证")
            try:
                self._ok(self._request('/api/fs/mkdir', {'path': probe}), 'probe mkdir')
                created = True
                listing = self._ok(self._request('/api/fs/list', {'path': root, 'refresh': True}), 'probe list')
                if any(x.get('name') == name and x.get('is_dir') for x in (listing or {}).get('content', [])):
                    result = (True, "写能力就绪")
                else:
                    result = (False, "创建后刷新回读未找到目录")
            except OpenListError as exc:
                result = (False, str(exc))
            finally:
                if created:
                    try:
                        self.remove(probe)
                    except OpenListError as exc:
                        result = (False, f"探针目录清理失败 {name}: {exc}")
            self._write_probe_cache = (time.monotonic(), result)
            return result
