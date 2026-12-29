"""Quark account, share, save-task and file API adapter; no transfer state machine."""

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from quark_vod.infrastructure.http import api_http
from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.drive_common import drive_url, safe_name
from quark_vod.domain.transfer_state import valid_remote_id
from quark_vod.infrastructure.storage import private
from quark_vod.domain.shares import DriveError
from quark_vod.infrastructure.drives.catalogue import parse_share as parse_drive_share
from quark_vod.engine.drives.admission import require_drive
from quark_vod.domain.transfer_errors import TransferNotReady, TransferTaskFailed, TransferFailed, SaveRejected
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.engine.drives.drive_protocol import DrivePaths, LeasedOperations

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
QUARK_SHARE_TOKEN = "https://drive.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc"
QUARK_SHARE_DETAIL = "https://drive.quark.cn/1/clouddrive/share/sharepage/detail?pr=ucpro&fr=pc"
QUARK_SHARE_SAVE = "https://drive.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc"
QUARK_TASK = "https://drive.quark.cn/1/clouddrive/task?pr=ucpro&fr=pc"
QUARK_FILE_RENAME = "https://drive.quark.cn/1/clouddrive/file/rename?pr=ucpro&fr=pc"


class QuarkDrive(LeasedOperations):
    drive_id = "quark"
    QUARK_FILE_SORT = "https://drive.quark.cn/1/clouddrive/file/sort?pr=ucpro&fr=pc"

    def __init__(self, openlist_client=None):
        self.ol = openlist_client
        self._vod_fid = None
        self._vod_fid_at = 0
        self._path_fids = {}


    def get_cookie(self):
        original = config.get_quark_cookie()
        generation = quark_accounts.pool.generation(original)
        if getattr(self, '_cookie_generation', None) != generation:
            self._path_fids.clear()
            self._vod_fid = None
            self._vod_fid_at = 0
            self._cookie_generation = generation
        return quark_accounts.pool.main(original)


    def is_ready(self):
        return bool(self.get_cookie())


    def ensure_ready(self):
        if not self.is_ready():
            raise TransferNotReady(
                "夸克网盘未授权或 Cookie 为空。请在 OpenList 管理面板重新授权夸克网盘。")


    def check_cookie_alive(self):
        if not self.get_cookie():
            from quark_vod.infrastructure.logging.operational_events import emit
            emit('main_cookie_invalid')
            return False, "QUARK_COOKIE is empty"
        try:
            response = self._request(self.QUARK_FILE_SORT + "&pdir_fid=0&_page=1&_size=1", method="GET", timeout=10)
            if response.get("code") != 0:
                raise TransferFailed("Cookie authentication failed")
            return True, "Cookie is valid"
        except Exception as e:
            from quark_vod.infrastructure.logging.operational_events import emit
            emit('main_cookie_invalid',e)
            return False, "Cookie check failed: "+type(e).__name__


    def _official_writer(self):
        """Return the explicitly configured official Open API writer, if any."""
        from quark_vod.engine.drives.providers.quark_official import OfficialQuarkApi, OfficialQuarkError
        try:
            return OfficialQuarkApi.from_config()
        except OfficialQuarkError as exc:
            raise TransferNotReady(str(exc)) from exc


    @staticmethod
    def _official_task_id(task_id):
        return "official:" + str(task_id)


    def _request(self, url, payload=None, method="GET", timeout=60):
        url = drive_url(url, {"drive.quark.cn"})
        deadline = getattr(_request_context, 'deadline', None)
        if deadline is not None:
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise TransferFailed('本轮转存检查超时')
            timeout = min(timeout, remaining)
        from quark_vod.infrastructure.logging.operational_events import emit
        source_generation = quark_accounts.pool.generation(config.get_quark_cookie())
        cookie = self.get_cookie()
        if source_generation != quark_accounts.pool.generation(config.get_quark_cookie()):
            raise TransferNotReady('夸克凭据已更新，请重新解析分享')
        if '/share/sharepage/token' in url or '/share/sharepage/detail' in url:
            generation = getattr(_request_context, 'read_generation', None)
            if generation is not None and generation != quark_accounts.pool.generation(config.get_quark_cookie()):
                raise TransferNotReady('夸克凭据已更新，请重新解析分享')
            cookie = getattr(_request_context, 'read_cookie', None) or cookie
        if not quark_accounts.bucket.acquire(timeout):
            raise TransferNotReady('网盘请求限流，请稍后重试')
        if deadline is not None:
            timeout=min(timeout,deadline-time.monotonic())
            if timeout<=0:raise TransferNotReady('网盘请求检查预算耗尽')
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header("User-Agent", UA)
        req.add_header("Referer", "https://pan.quark.cn/")
        req.add_header("Origin", "https://pan.quark.cn")
        if payload is not None:
            req.add_header("Content-Type", "application/json")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with api_http.urlopen(req, timeout=timeout) as r:
                if source_generation != quark_accounts.pool.generation(config.get_quark_cookie()):
                    raise TransferNotReady('夸克凭据已更新，请重新解析分享')
                headers = getattr(r,'headers',None)
                if headers and hasattr(headers,'get_all'):
                    updated_cookie=quark_accounts.pool.rolling(cookie,headers.get_all('Set-Cookie',[]),config.get_quark_cookie())
                    if getattr(_request_context,'read_cookie',None)==cookie:
                        _request_context.read_cookie=updated_cookie
                body = r.read(8 * 1024**2 + 1)
                if len(body) > 8 * 1024**2:
                    raise TransferFailed('上游响应超过大小限制')
                if source_generation != quark_accounts.pool.generation(config.get_quark_cookie()):
                    raise TransferNotReady('夸克凭据已更新，请重新解析分享')
                result = private.parse_json(body, 8 * 1024**2)
                if result.get('code')==14018:
                    emit('quark_risk_control')
                elif result.get('code') in (401,403) and cookie==self.get_cookie():
                    emit('main_cookie_invalid')
                return result
        except urllib.error.HTTPError as e:
            code=e.code
            if code in (401,403) and cookie==self.get_cookie():emit('main_cookie_invalid',e)
            result = None
            try:
                raw_error = e.read(256 * 1024)
                parsed = json.loads(raw_error.decode('utf-8'))
                result = parsed if isinstance(parsed, dict) else None
            except (OSError, UnicodeError, ValueError):
                pass
            e.close()
            attempt=getattr(_request_context,'rate_attempt',0)
            if code == 429 and attempt < 3 and (method == "GET" or url == QUARK_SHARE_TOKEN):
                delay = min(8, 2**attempt)
                if deadline is None or deadline - time.monotonic() > delay:
                    time.sleep(delay)
                    _request_context.rate_attempt=attempt+1
                    try:return self._request(url,payload,method,timeout)
                    finally:_request_context.rate_attempt=attempt
            from quark_vod.infrastructure.http.upstream_diagnostics import diagnostic
            endpoint = "cookie_token" if '/share/sharepage/token' in url else (
                "cookie_detail" if '/share/sharepage/detail' in url else "cookie_other")
            failure = TransferFailed(f'upstream HTTP {code}')
            failure.code = code
            failure.diagnostic = diagnostic(endpoint, code, result)
            if isinstance(result, dict) and type(result.get('code')) is int:
                failure.business_code = result['code']
            raise failure from None
        except Exception:
            raise TransferFailed("夸克请求未得到可确认响应") from None


    @staticmethod
    def parse_share(share_url):
        """从分享链接提取 pwd_id 与可选的提取码。"""
        try:
            ref = parse_drive_share(share_url)
            require_drive(ref, "inspect")
        except DriveError as exc:
            raise TransferFailed(str(exc)) from None
        if ref.drive_id != "quark":
            raise TransferFailed("当前转存流程仅支持夸克网盘")
        return ref.share_id, ref.password


    def resolve_share(self, share_url, *, account="scout"):
        """解析分享链接，返回 (stoken, pwd_id, items)。"""
        self.ensure_ready()
        pwd_id, pwd = self.parse_share(share_url)
        _request_context.share_scope = (pwd_id, parse_drive_share(share_url).scope_key)
        original = config.get_quark_cookie()
        _request_context.read_generation = quark_accounts.pool.generation(original)
        _request_context.read_cookie = self.get_cookie() if account=='main' else quark_accounts.pool.scout(original)

        # 1. 取 stoken
        resp = self._request(
            QUARK_SHARE_TOKEN,
            payload={"pwd_id": pwd_id, "passcode": pwd, "pwd": pwd},
            method="POST",
            timeout=20
        )
        if type(resp.get("code")) is not int or not isinstance(resp.get("data", {}), dict):
            raise TransferFailed("夸克分享响应无法确认")
        if resp["code"] != 0:
            raise TransferFailed("解析分享失败: " + str(resp["code"]))
        stoken = (resp.get("data") or {}).get("stoken")
        if not stoken:
            raise TransferFailed("分享解析未返回 stoken")

        quark_accounts.pool.remember_token(stoken,_request_context.read_cookie,
                            generation=_request_context.read_generation)
        items = self.list_share_children(stoken, pwd_id, '0')
        if not items:
            raise TransferFailed('分享链接内没有文件')

        return stoken, pwd_id, items


    def ensure_root(self):
        """确保点播根目录存在，并返回夸克侧 fid（带内存缓存，消除重复查询延迟）。"""
        self.get_cookie()
        if getattr(self, "_vod_fid", None) and time.monotonic()-getattr(self,"_vod_fid_at",0)<300:
            return self._vod_fid
        if not self.ol:
            raise TransferNotReady("未注入远程存储后端，无法创建点播目录")
        if self.mkdir(config.QUARK_VOD_ROOT) is not True:
            raise TransferFailed("远程存储后端未确认创建点播目录")
        vod_fid = self.folder_id(config.QUARK_VOD_ROOT)
        if not vod_fid:
            raise TransferFailed(f"无法获取 {config.QUARK_VOD_ROOT} 的夸克 fid")
        self._vod_fid = vod_fid
        self._vod_fid_at = time.monotonic()
        return vod_fid


    def folder_id(self, path):
        """通过夸克 API 获取目录的 fid；挂载名来自显式配置。"""
        self.get_cookie()
        normalized = config.write_path(path or "")
        mount = config.QUARK_MOUNT.rstrip("/")
        if normalized != mount and not normalized.startswith(mount + "/"):
            return None
        relative = normalized[len(mount):].strip("/")
        parts = [p for p in relative.split("/") if p]
        current_fid = "0"
        prefix = mount
        cache = getattr(self, '_path_fids', {})
        for part in parts:
            prefix += '/' + part
            cached = cache.get(prefix)
            if cached and cached[0] > time.monotonic():
                current_fid = cached[1]
                continue
            # Exhaust pages before declaring absence. Network/authentication
            # failures must propagate; treating them as missing deletes state.
            entries = [entry for entry in self.list_folder(current_fid)
                       if entry.get('name') == part]
            if len(entries) > 1 or entries and entries[0].get('is_dir') is not True:
                raise TransferFailed('夸克目录身份无法确认')
            found = entries[0]['fid'] if entries else None
            if not found:
                for key in list(cache):
                    if key == prefix or key.startswith(prefix+'/'):
                        cache.pop(key,None)
                return None
            current_fid = found
            if prefix in (config.QUARK_MOUNT, config.QUARK_VOD_ROOT):
                cache[prefix] = (time.monotonic()+300, found)
        return current_fid


    def list_folder(self, fid, size=200):
        """列出夸克目录内容（权威、实时）。fid="0" 为根目录。

        返回 [{"name", "is_dir", "size", "fid"}]，字段已归一化，
        与 OpenList 的 fs/list 返回结构保持一致的语义。
        """
        if type(size) is not int or not 1 <= size <= 200:
            raise TransferFailed("夸克分页大小超出上限")
        out, names, fids = [], set(), set()
        expected_total = None
        for page in range(1, 51):
            url = (f"{self.QUARK_FILE_SORT}&pdir_fid={urllib.parse.quote(str(fid), safe='')}"
                   f"&_page={page}&_size={size}&_fetch_total=1"
                   f"&_fetch_sub_dirs=0"
                   f"&_sort=file_type:asc,updated_at:desc")
            try:
                resp = self._request(url, method="GET", timeout=25)
            except TransferFailed as failure:
                if '404' in str(failure):
                    for path,record in list(getattr(self,'_path_fids',{}).items()):
                        if str(record[1])==str(fid):self._path_fids.pop(path,None)
                    if str(self._vod_fid)==str(fid):self._vod_fid=None
                raise
            lst, total = self._inventory_page(resp, expected_total, names, fids)
            if len(lst) > size or total > 50 * size:
                raise TransferFailed("夸克目录超过分页上限")
            expected_total = total
            for f in lst:
                out.append({
                    "name": f.get("file_name", ""),
                    "is_dir": bool(f['dir']),
                    "size": f.get("size", 0) or 0,
                    "fid": f.get("fid", ""),
                })
            if len(out) > total:
                raise TransferFailed('夸克目录总数与分页不一致')
            if len(out) == total:
                break
            if not lst or page >= 50:
                raise TransferFailed('夸克目录分页未完整返回，无法判定文件缺失')
        return out


    @staticmethod
    def _inventory_page(response, expected_total, names, fids):
        """Accept only explicit, stable inventories; malformed is never absent."""
        if (not isinstance(response, dict) or type(response.get('code')) is not int
                or response['code'] != 0 or not isinstance(response.get('data'), dict)):
            raise TransferFailed('夸克目录响应无法确认')
        data = response['data']
        entries = data.get('list')
        metadata = response.get('metadata', {})
        if not isinstance(metadata, dict):
            raise TransferFailed('夸克目录分页元数据无法确认')
        # Quark returns pagination beside data, while older transports/fixtures
        # may put it inside data. Every supplied total must still agree.
        totals = [container[key] for container in (data, metadata)
                  for key in ('_total', 'total') if key in container]
        normalized = []
        for value in totals:
            if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 8:
                value = int(value)
            if type(value) is not int or not 0 <= value <= 10000:
                raise TransferFailed('夸克目录总数无法确认')
            normalized.append(value)
        if (not isinstance(entries, list) or not normalized or len(set(normalized)) != 1
                or expected_total is not None and normalized[0] != expected_total):
            raise TransferFailed('夸克目录分页不完整或已变化')
        for entry in entries:
            if not isinstance(entry, dict):
                raise TransferFailed('夸克目录条目无法确认')
            name, fid, kind = entry.get('file_name'), entry.get('fid'), entry.get('dir')
            if (not safe_name(name) or not valid_remote_id(fid) or str(fid) in fids or name in names
                    or not (type(kind) is bool or type(kind) is int and kind in (0, 1))
                    or type(entry.get('size', 0)) is not int or entry.get('size', 0) < 0
                    or not kind and 'size' not in entry):
                raise TransferFailed('夸克目录对象身份不完整或重复')
            names.add(name)
            fids.add(str(fid))
        return entries, normalized[0]


    def list_path(self, remote_path):
        """按 /夸克网盘/... 路径列目录（权威、实时）。

        目录不存在时抛 TransferFailed，调用方可据此判定"确实没有"。
        """
        fid = self.folder_id(remote_path)
        if not fid:
            raise TransferFailed(f"夸克侧不存在该目录: {remote_path}")
        return self.list_folder(fid)


    def exists(self, remote_path):
        return self._exists(remote_path, {})

    def _exists(self, remote_path, listings):
        normalized = self.paths.write(remote_path)
        if not self.paths.contains(normalized):
            raise TransferFailed("远端文件路径超出夸克点播根目录")
        parent, leaf = normalized.rsplit("/", 1)
        if parent not in listings:
            parent_id = self.folder_id(parent)
            listings[parent] = self.list_folder(parent_id) if parent_id else []
        matches = [entry for entry in listings[parent] if entry["name"] == leaf]
        if not matches:
            return False
        if len(matches) != 1 or matches[0]["is_dir"] is not False:
            raise TransferNotReady("夸克远端文件身份无法确认")
        return True

    def exists_many(self, paths):
        """One native listing per parent per pass. Unknown paths stay protected."""
        listings = {}
        presence = {}
        for path in paths:
            try:
                presence[path] = self._exists(path, listings)
            except Exception:
                presence[path] = True
        return presence

    def rename_file(self, fid, new_name):
        """调用夸克官方接口重命名文件。"""
        if not valid_remote_id(fid) or not safe_name(new_name):
            return False
        payload = {"fid": fid, "file_name": new_name}
        try:
            resp = self._request(QUARK_FILE_RENAME, payload=payload, method="POST")
            data = resp.get("data", {})
            return (type(resp.get("code")) is int and resp["code"] == 0
                    and type(resp.get("status", 200)) is int and resp.get("status", 200) == 200
                    and isinstance(data, dict) and str(data.get("fid", fid)) == str(fid)
                    and data.get("file_name", new_name) == new_name
                    and not data.get("task_id") and not resp.get("error"))
        except Exception as e:
            print(f"[QuarkDrive] 重命名失败 {type(e).__name__}", flush=True)
            return False


    def capacity(self):
        data = self._request(
            "https://drive.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc", method="GET"
        ).get("data", {})
        return int(data.get("total_capacity") or 0), int(data.get("use_capacity") or 0)

    def check_capacity(self, need_bytes=0):
        """Reserve space before submitting a save."""
        try:
            total, used = self.capacity()
            free = total - used
            SAFETY = 500 * 1024 * 1024
            enough=free >= SAFETY and free >= need_bytes
            if not enough:
                from quark_vod.infrastructure.logging.operational_events import emit
                emit('quark_quota_exhausted')
            return enough, free
        except Exception:
            # 查询失败不阻断，交给后续真实转存流程处理
            return True, 0


    def list_share_children(self, stoken, pwd_id, parent):
        original = config.get_quark_cookie()
        generation = quark_accounts.pool.generation(original)
        _request_context.read_cookie=quark_accounts.pool.token_cookie(stoken,self.get_cookie())
        if generation != quark_accounts.pool.generation(config.get_quark_cookie()):
            raise TransferNotReady('夸克凭据已更新，请重新解析分享')
        _request_context.read_generation=generation
        items, names, fids = [], set(), set()
        expected_total = None
        for page in range(1, 51):
            query = urllib.parse.urlencode({'pwd_id':pwd_id,'stoken':stoken,'pdir_fid':parent,
                                           '_page':page,'_size':100,'_fetch_total':1})
            response = self._request(QUARK_SHARE_DETAIL + '&' + query, timeout=20)
            part, total = self._inventory_page(response, expected_total, names, fids)
            if len(part) > 100 or total > 5000:
                raise TransferFailed("夸克分享目录超过分页上限")
            expected_total = total
            items.extend(part)
            if len(items) > total:
                raise TransferFailed('分享目录总数与分页不一致')
            if len(items) == total:
                return items
            if not part:
                break
        failure = TransferFailed('分享目录分页不完整')
        failure.partial_items = items
        raise failure


    def wait_task(self, task_id):
        if str(task_id).startswith("official:"):
            from quark_vod.engine.drives.providers.quark_official import OfficialQuarkError
            official = self._official_writer()
            if not official:
                raise TransferNotReady("官方转存任务待确认，但 OAuth token 当前未配置")
            try:
                official.wait_task(str(task_id).split(":", 1)[1], timeout=config.TRANSFER_TIMEOUT)
                return
            except OfficialQuarkError as exc:
                if exc.terminal:
                    raise TransferTaskFailed(str(exc)) from exc
                raise TransferNotReady("官方转存任务状态尚未确认，请勿重复提交") from exc
        from quark_vod.engine.drives.providers.quark_official import _task_identifier
        if not _task_identifier(task_id):
            raise TransferNotReady("夸克任务标识无效")
        deadline = time.monotonic() + config.TRANSFER_TIMEOUT
        for _ in range(180):
            if time.monotonic() >= deadline:
                break
            response = self._request(QUARK_TASK + '&task_id=' + urllib.parse.quote(task_id), timeout=15)
            data = response.get('data')
            if (type(response.get('code')) is not int or response['code'] != 0
                    or not isinstance(data, dict) or type(data.get('status')) is not int
                    or any('task_id' in source and _task_identifier(source['task_id']) != str(task_id)
                           for source in (response, data))):
                raise TransferNotReady('转存任务查询结果无法确认，保留原任务')
            status = data['status']
            if status == 2:
                return
            if status == 3:
                raise TransferTaskFailed('网盘转存任务失败')
            time.sleep(1)
        raise TransferNotReady('网盘转存仍未完成；重试时先核对原任务，不重复提交')



    @property
    def paths(self):
        settings = config.playback_settings()
        return DrivePaths(settings.root, settings.mount, settings.play_mount, settings.play_root)

    def account_scope(self):
        return quark_accounts.account_scope(self.get_cookie(), config.get_quark_cookie())

    def inventory_scope(self, share_id):
        account = getattr(_request_context, "read_cookie", "") or self.get_cookie() or ""
        current = getattr(_request_context, "share_scope", None)
        scope = current[1] if current and current[0] == str(share_id) else str(share_id)
        from quark_vod.infrastructure.drives.runtime import fingerprint
        epoch = fingerprint(self.drive_id)
        scope = (scope, epoch) if epoch else scope
        return (self.drive_id, scope), hashlib.sha256(account.encode()).digest()

    def check_write_ready(self):
        self._official_writer()

    def mkdir(self, path):
        if not self.ol:
            raise TransferNotReady("未注入远程存储后端")
        return self.ol.mkdir(path) is True

    def direct_url(self, playback_path):
        return self.ol.direct_url(playback_path)

    def media_url(self, path):
        settings = config.playback_settings()
        return settings.public + "/d" + urllib.parse.quote(settings.play_path(path))

    def refresh_playback(self, playback_path):
        if self.ol:
            return self.ol.refresh_path_tree(playback_path)
        return False

    def remove(self, path):
        if not self.ol:
            raise TransferNotReady("未注入远程存储后端")
        settings = config.playback_settings()
        paths = self.paths
        if (not paths.contains(path) or paths.write(path) != path
                or not all(safe_name(part) for part in path.split("/")[1:])):
            raise TransferNotReady("删除路径不属于夸克点播写入目录")
        if settings != config.playback_settings():
            raise TransferNotReady("删除前挂载配置已变化")
        for field, expected in (("base", settings.api), ("user", settings.user)):
            current = getattr(self.ol, field, None)
            if isinstance(current, str) and current != expected:
                raise TransferNotReady("删除客户端与当前服务不一致")
        if self.ol.remove(path) is not True:
            raise TransferFailed("远程存储后端未确认删除")
        return True

    def prepare_save(self, share_url, token, share_id, selected):
        # Selection can come from a cached tree. Only the current main account
        # inventory can confirm the exact file and supply its fresh save token.
        parent = str(selected.get("parent_fid", "0"))
        if config.QUARK_SCOUT_COOKIES:
            token, share_id, roots = self.resolve_share(share_url, account="main")
            entries = roots if parent == "0" else self.list_share_children(token, share_id, parent)
        else:
            entries = self.list_share_children(token, share_id, parent)
        matches = [
            item for item in entries
            if not item.get("dir") and item.get("fid")
            and str(item["fid"]) == str(selected.get("fid"))
            and item.get("file_name") == selected.get("file_name")
            and item.get("size") == selected.get("size")
        ]
        if len(matches) != 1:
            raise TransferFailed("主号无法确认已验源文件，停止保存")
        return token, share_id, dict(
            matches[0], parent_fid=parent, relative_path=selected.get("relative_path", "")
        )

    def submit_save(self, token, share_id, selected, destination_id):
        official = self._official_writer()
        if official:
            from quark_vod.engine.drives.providers.quark_official import OfficialQuarkError
            try:
                task_id, _ = official.save_as(pwd_id=share_id, stoken=token,
                    fid=selected["fid"], fid_token="", to_pdir_fid=str(destination_id))
                return self._official_task_id(task_id)
            except OfficialQuarkError as exc:
                if exc.uncertain:
                    raise TransferNotReady("官方转存提交结果尚未确认，稍后重试时先核对目标目录") from exc
                failure = SaveRejected("官方转存请求被拒绝: " + str(exc)[:180])
                failure.code, failure.diagnostic = exc.code, exc.diagnostic
                raise failure from exc
        payload = {"pwd_id": share_id, "stoken": token, "to_pdir_fid": str(destination_id),
                   "fid_list": [selected["fid"]],
                   "fid_token_list": [selected.get("share_fid_token", "")],
                   "pdir_fid": str(selected.get("parent_fid", "0")), "scene": "link"}
        result = self._request(QUARK_SHARE_SAVE, payload=payload, method="POST", timeout=30)
        from quark_vod.engine.drives.providers.quark_official import _task_identifier
        code = result.get("code")
        if (type(code) is int and code in (400, 41020)
                and result.get("data") in (None, {}) and "task_id" not in result):
            raise SaveRejected("转存请求被拒绝: " + str(code))
        if type(code) is not int or code != 0 or not isinstance(result.get("data"), dict):
            raise TransferNotReady("夸克转存响应无法确认，保留原提交")
        # Some successful Cookie saves have no asynchronous task. The caller
        # keeps the intent and confirms the exact destination by listing it.
        if "task_id" not in result["data"] and "task_id" not in result:
            return None
        task_id = _task_identifier(result["data"].get("task_id"))
        if (not task_id or task_id.startswith("official:")
                or "task_id" in result and _task_identifier(result["task_id"]) != task_id):
            raise TransferNotReady("夸克转存任务标识无法确认，保留原提交")
        return task_id
