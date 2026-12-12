"""Quark account, share, save-task and file API adapter; no transfer state machine."""

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import api_http, config
from .drive_common import safe_name
from .drives import DriveError, parse_share as parse_drive_share, require_drive
from .transfer_runtime import (
    UA, TransferNotReady, TransferTaskFailed, TransferFailed,
    SaveRejected, _request_context,
)
from .backends import RemoteStore, openlist_store
from .drive_protocol import DrivePaths

QUARK_SHARE_TOKEN = "https://drive.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc"
QUARK_SHARE_DETAIL = "https://drive.quark.cn/1/clouddrive/share/sharepage/detail?pr=ucpro&fr=pc"
QUARK_SHARE_SAVE = "https://drive.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc"
QUARK_TASK = "https://drive.quark.cn/1/clouddrive/task?pr=ucpro&fr=pc"
QUARK_FILE_RENAME = "https://drive.quark.cn/1/clouddrive/file/rename?pr=ucpro&fr=pc"


class QuarkDrive:
    drive_id = "quark"
    QUARK_FILE_SORT = "https://drive.quark.cn/1/clouddrive/file/sort?pr=ucpro&fr=pc"

    def __init__(self, openlist_client=None, *, storage: RemoteStore | None = None):
        self.ol = openlist_client
        self.storage = storage if storage is not None else (openlist_store(openlist_client) if openlist_client else None)
        self._vod_fid = None
        self._vod_fid_at = 0
        self._path_fids = {}


    def get_cookie(self):
        from .quark_accounts import pool
        original = config.get_quark_cookie()
        generation = pool.generation(original)
        if getattr(self, '_cookie_generation', None) != generation:
            self._path_fids.clear()
            self._vod_fid = None
            self._vod_fid_at = 0
            self._cookie_generation = generation
        return pool.main(original)


    def is_ready(self):
        return bool(self.get_cookie())


    def ensure_ready(self):
        if not self.is_ready():
            raise TransferNotReady(
                "夸克网盘未授权或 Cookie 为空。请在 OpenList 管理面板重新授权夸克网盘。")


    def check_cookie_alive(self):
        if not self.get_cookie():
            from .operational_events import emit
            emit('main_cookie_invalid')
            return False, "QUARK_COOKIE is empty"
        try:
            response = self._request(self.QUARK_FILE_SORT + "&pdir_fid=0&_page=1&_size=1", method="GET", timeout=10)
            if response.get("code") != 0:
                raise TransferFailed("Cookie authentication failed")
            return True, "Cookie is valid"
        except Exception as e:
            from .operational_events import emit
            emit('main_cookie_invalid',e)
            return False, "Cookie check failed: "+type(e).__name__


    def _official_writer(self):
        """Return the explicitly configured official Open API writer, if any."""
        from .quark_official import OfficialQuarkApi, OfficialQuarkError
        try:
            return OfficialQuarkApi.from_config()
        except OfficialQuarkError as exc:
            raise TransferNotReady(str(exc)) from exc


    @staticmethod
    def _official_task_id(task_id):
        return "official:" + str(task_id)


    def _request(self, url, payload=None, method="GET", timeout=60):
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname != 'drive.quark.cn'
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise TransferFailed('夸克接口地址未通过校验')
        deadline = getattr(_request_context, 'deadline', None)
        if deadline is not None:
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise TransferFailed('本轮转存检查超时')
            timeout = min(timeout, remaining)
        from .quark_accounts import pool, bucket
        from .operational_events import emit
        source_generation = pool.generation(config.get_quark_cookie())
        cookie = self.get_cookie()
        if source_generation != pool.generation(config.get_quark_cookie()):
            raise TransferNotReady('夸克凭据已更新，请重新解析分享')
        if '/share/sharepage/token' in url or '/share/sharepage/detail' in url:
            generation = getattr(_request_context, 'read_generation', None)
            if generation is not None and generation != pool.generation(config.get_quark_cookie()):
                raise TransferNotReady('夸克凭据已更新，请重新解析分享')
            cookie = getattr(_request_context, 'read_cookie', None) or cookie
        if not bucket.acquire(timeout):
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
                if source_generation != pool.generation(config.get_quark_cookie()):
                    raise TransferNotReady('夸克凭据已更新，请重新解析分享')
                headers = getattr(r,'headers',None)
                if headers and hasattr(headers,'get_all'):
                    updated_cookie=pool.rolling(cookie,headers.get_all('Set-Cookie',[]),config.get_quark_cookie())
                    if getattr(_request_context,'read_cookie',None)==cookie:
                        _request_context.read_cookie=updated_cookie
                body = r.read(8 * 1024**2 + 1)
                if len(body) > 8 * 1024**2:
                    raise TransferFailed('上游响应超过大小限制')
                if source_generation != pool.generation(config.get_quark_cookie()):
                    raise TransferNotReady('夸克凭据已更新，请重新解析分享')
                result=json.loads(body.decode('utf-8'))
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
            if code==429 and attempt<3:
                delay = min(8, 2**attempt)
                if deadline is None or deadline - time.monotonic() > delay:
                    time.sleep(delay)
                    _request_context.rate_attempt=attempt+1
                    try:return self._request(url,payload,method,timeout)
                    finally:_request_context.rate_attempt=attempt
            from .upstream_diagnostics import diagnostic
            endpoint = "cookie_token" if '/share/sharepage/token' in url else (
                "cookie_detail" if '/share/sharepage/detail' in url else "cookie_other")
            failure = TransferFailed(f'upstream HTTP {code}')
            failure.code = code
            failure.diagnostic = diagnostic(endpoint, code, result)
            if isinstance(result, dict) and type(result.get('code')) is int:
                failure.business_code = result['code']
            raise failure from None
        except Exception as e:
            raise TransferFailed(type(e).__name__) from None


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
        from .quark_accounts import pool
        original = config.get_quark_cookie()
        _request_context.read_generation = pool.generation(original)
        _request_context.read_cookie = self.get_cookie() if account=='main' else pool.scout(original)

        # 1. 取 stoken
        resp = self._request(
            QUARK_SHARE_TOKEN,
            payload={"pwd_id": pwd_id, "passcode": pwd, "pwd": pwd},
            method="POST",
            timeout=20
        )
        if resp.get("code") != 0:
            raise TransferFailed("解析分享失败: " + str(resp.get("code")))
        stoken = (resp.get("data") or {}).get("stoken")
        if not stoken:
            raise TransferFailed("分享解析未返回 stoken")

        pool.remember_token(stoken,_request_context.read_cookie,
                            generation=_request_context.read_generation)
        items = self._share_page_all(stoken, pwd_id, '0')
        if not items:
            raise TransferFailed('分享链接内没有文件')

        return stoken, pwd_id, items


    def save_share(self, share_url, to_pdir_fid="0"):
        """提交转存任务并等待完成，返回转存成功的文件列表。"""
        stoken, pwd_id, items = self.resolve_share(share_url,account="main")

        fid_list = [it["fid"] for it in items]
        fid_token_list = [it.get("share_fid_token", "") for it in items]

        official = self._official_writer()
        if official:
            # The official API accepts the same exact share identity, including
            # a multi-file list for this broad helper; playback submits only its
            # selected item below.
            try:
                task_id, _ = official.save_as_files(
                    pwd_id=pwd_id,
                    stoken=stoken,
                    fids=fid_list,
                    fid_tokens=fid_token_list,
                    to_pdir_fid=str(to_pdir_fid or "0"),
                )
                official.wait_task(task_id, timeout=config.TRANSFER_TIMEOUT)
            except Exception as exc:
                from .quark_official import OfficialQuarkError
                if isinstance(exc, OfficialQuarkError) and exc.uncertain:
                    raise TransferNotReady("官方转存结果尚未确认，稍后核对原任务") from exc
                raise TransferFailed("官方转存失败: " + str(exc)[:180]) from exc
            return items

        save_payload = {
            "pwd_id": pwd_id,
            "stoken": stoken,
            "to_pdir_fid": str(to_pdir_fid or "0"),
            "fid_list": fid_list,
            "fid_token_list": fid_token_list,
            "pdir_fid": "0",
            "scene": "link"
        }

        save_resp = self._request(
            QUARK_SHARE_SAVE,
            payload=save_payload,
            method="POST",
            timeout=config.TRANSFER_TIMEOUT
        )
        if save_resp.get("code") != 0:
            raise TransferFailed(f"转存请求失败: {save_resp.get('message')}")

        task_id = (save_resp.get("data") or {}).get("task_id")
        if not task_id:
            return items

        # 轮询等待任务完成 (首轮立即查，次轮间隔 1s，减少无效盲等)
        start_t = time.time()
        first_poll = True
        while time.time() - start_t < config.TRANSFER_TIMEOUT:
            if not first_poll:
                time.sleep(1)
            first_poll = False
            t_url = f"{QUARK_TASK}&task_id={task_id}"
            t_resp = self._request(t_url, method="GET", timeout=15)
            t_data = t_resp.get("data") or {}
            st = t_data.get("status")
            if st == 2:
                break
            elif st == 3:
                raise TransferFailed(f"网盘转存后台任务失败: {t_data}")
        else:
            raise TransferFailed("网盘转存任务未在超时内完成")

        # 2026-10-15 重构：不再验证根目录出现（已改为直接转存到 /点播）
        # 转存到子目录的延迟更短，由 transfer() 负责验证目标路径

        return items


    def ensure_vod_dir(self):
        """确保点播根目录存在，并返回夸克侧 fid（带内存缓存，消除重复查询延迟）。"""
        self.get_cookie()
        if getattr(self, "_vod_fid", None) and time.monotonic()-getattr(self,"_vod_fid_at",0)<300:
            return self._vod_fid
        if not self.storage:
            raise TransferNotReady("未注入远程存储后端，无法创建点播目录")
        if not self.storage.mkdir(config.QUARK_VOD_ROOT):
            raise TransferFailed("远程存储后端未确认创建点播目录")
        vod_fid = self._get_quark_fid(config.QUARK_VOD_ROOT)
        if not vod_fid:
            raise TransferFailed(f"无法获取 {config.QUARK_VOD_ROOT} 的夸克 fid")
        self._vod_fid = vod_fid
        self._vod_fid_at = time.monotonic()
        return vod_fid


    def _get_quark_fid(self, path):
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
            entries = [entry for entry in self._quark_list_fid(current_fid)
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


    def _quark_list_fid(self, fid, size=200):
        """列出夸克目录内容（权威、实时）。fid="0" 为根目录。

        返回 [{"name", "is_dir", "size", "fid"}]，字段已归一化，
        与 OpenList 的 fs/list 返回结构保持一致的语义。
        """
        out, names, fids = [], set(), set()
        expected_total = None
        page = 1
        while True:
            url = (f"{self.QUARK_FILE_SORT}&pdir_fid={fid}"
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
            page += 1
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
            valid_fid = (isinstance(fid, str) and bool(fid.strip())
                         or type(fid) is int and fid > 0)
            if (not safe_name(name) or not valid_fid or str(fid) in fids or name in names
                    or not (type(kind) is bool or type(kind) is int and kind in (0, 1))
                    or type(entry.get('size', 0)) is not int or entry.get('size', 0) < 0
                    or not kind and 'size' not in entry):
                raise TransferFailed('夸克目录对象身份不完整或重复')
            names.add(name)
            fids.add(str(fid))
        return entries, normalized[0]


    def _quark_list(self, remote_path):
        """按 /夸克网盘/... 路径列目录（权威、实时）。

        目录不存在时抛 TransferFailed，调用方可据此判定"确实没有"。
        """
        fid = self._get_quark_fid(remote_path)
        if not fid:
            raise TransferFailed(f"夸克侧不存在该目录: {remote_path}")
        return self._quark_list_fid(fid)


    def exists(self, remote_path):
        """Check an exact saved leaf; API/read failures remain unknown errors."""
        normalized = config.write_path(remote_path or "").rstrip("/")
        root = config.write_path(config.QUARK_VOD_ROOT).rstrip("/")
        if (not normalized.startswith(root + "/") or ".." in normalized.split("/")
                or not normalized.rsplit("/", 1)[-1]):
            raise TransferFailed("远端文件路径超出夸克点播根目录")
        parent, leaf = normalized.rsplit("/", 1)
        parent_fid = self._get_quark_fid(parent)
        if not parent_fid:
            return False
        entries = [item for item in self._quark_list_fid(parent_fid)
                   if item.get("name") == leaf and not item.get("is_dir")]
        if len(entries) > 1:
            raise TransferFailed("夸克远端叶子名称不唯一")
        return bool(entries)


    def rename_quark_file(self, fid, new_name):
        """调用夸克官方接口重命名文件。"""
        payload = {"fid": fid, "file_name": new_name}
        try:
            resp = self._request(QUARK_FILE_RENAME, payload=payload, method="POST")
            return resp.get("status") == 200 or resp.get("code") == 0
        except Exception as e:
            print(f"[QuarkTransfer] 重命名失败 fid={fid} -> {new_name}: {e}", flush=True)
            return False


    def _check_capacity(self, need_bytes=0):
        """容量预检：返回 (是否可转存, 剩余字节数)。

        2026-10-20 新增：全库实测发现网盘 100% 爆满时，转存不会立即报错，
        而是走到 save_share → task 轮询阶段才以 `remain_capacity: -154444449` 失败，
        导致 22 部电影级联失败且每次白耗 3~8 秒。此处提前拦截并要求至少留 500MB 余量。
        """
        try:
            d = self._request("https://drive.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc",
                              method="GET").get("data", {})
            total = d.get("total_capacity", 0) or 0
            used = d.get("use_capacity", 0) or 0
            free = total - used
            SAFETY = 500 * 1024 * 1024
            enough=free >= SAFETY and free >= need_bytes
            if not enough:
                from .operational_events import emit
                emit('quark_quota_exhausted')
            return enough, free
        except Exception:
            # 查询失败不阻断，交给后续真实转存流程处理
            return True, 0


    def _share_page_all(self, stoken, pwd_id, parent):
        from .quark_accounts import pool
        original = config.get_quark_cookie()
        generation = pool.generation(original)
        _request_context.read_cookie=pool.token_cookie(stoken,self.get_cookie())
        if generation != pool.generation(config.get_quark_cookie()):
            raise TransferNotReady('夸克凭据已更新，请重新解析分享')
        _request_context.read_generation=generation
        items, names, fids = [], set(), set()
        expected_total = None
        for page in range(1, 51):
            query = urllib.parse.urlencode({'pwd_id':pwd_id,'stoken':stoken,'pdir_fid':parent,
                                           '_page':page,'_size':100,'_fetch_total':1})
            response = self._request(QUARK_SHARE_DETAIL + '&' + query, timeout=20)
            part, total = self._inventory_page(response, expected_total, names, fids)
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


    def _wait_saved_task(self, task_id):
        if str(task_id).startswith("official:"):
            from .quark_official import OfficialQuarkError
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
        deadline = time.monotonic() + config.TRANSFER_TIMEOUT
        while time.monotonic() < deadline:
            response = self._request(QUARK_TASK + '&task_id=' + urllib.parse.quote(task_id), timeout=15)
            if response.get('code') != 0:
                raise TransferFailed('转存任务查询失败')
            status = (response.get('data') or {}).get('status')
            if status == 2:
                return
            if status == 3:
                raise TransferTaskFailed('网盘转存任务失败')
            time.sleep(1)
        raise TransferNotReady('网盘转存仍未完成；重试时先核对原任务，不重复提交')



    @property
    def paths(self):
        return DrivePaths(config.QUARK_VOD_ROOT, config.QUARK_MOUNT,
                          config.QUARK_PLAY_MOUNT, config.QUARK_PLAY_ROOT)

    def account_scope(self):
        import re
        cookie = self.get_cookie() or ""
        uid = re.search(r"(?:^|;\s*)__uid=([^;]+)", cookie)
        identity = "uid:"+uid.group(1) if uid else "cookie:"+cookie
        return hashlib.sha256(identity.encode()).hexdigest()

    def inventory_scope(self, share_id):
        account = getattr(_request_context, "read_cookie", "") or self.get_cookie() or ""
        current = getattr(_request_context, "share_scope", None)
        scope = current[1] if current and current[0] == str(share_id) else str(share_id)
        from .drive_plugins import fingerprint
        epoch = fingerprint(self.drive_id)
        scope = (scope, epoch) if epoch else scope
        return (self.drive_id, scope), hashlib.sha256(account.encode()).digest()

    def list_share_children(self, token, share_id, parent):
        return self._share_page_all(token, share_id, parent)

    def folder_id(self, path):
        return self._get_quark_fid(path)

    def list_folder(self, object_id):
        return self._quark_list_fid(object_id)

    def list_path(self, path):
        return self._quark_list(path)

    def rename_file(self, object_id, name):
        return self.rename_quark_file(object_id, name)

    def ensure_root(self):
        return self.ensure_vod_dir()

    def check_capacity(self, need_bytes=0):
        return self._check_capacity(need_bytes)

    def check_write_ready(self):
        self._official_writer()

    def mkdir(self, path):
        if not self.storage:
            raise TransferNotReady("未注入远程存储后端")
        return self.storage.mkdir(path)

    def direct_url(self, playback_path):
        return self.storage.direct_url(playback_path)

    def media_url(self, path):
        return config.OPENLIST_PUBLIC + "/d" + urllib.parse.quote(self.paths.play(path))

    def refresh_playback(self, playback_path):
        if self.storage:
            return self.storage.refresh_path_tree(playback_path)
        return False

    def remove(self, path):
        if not self.storage:
            raise TransferNotReady("未注入远程存储后端")
        if not self.storage.remove(path):
            raise TransferFailed("远程存储后端未确认删除")
        return True

    def prepare_save(self, share_url, token, share_id, selected):
        if not config.QUARK_SCOUT_COOKIES:
            return token, share_id, selected
        main_token, main_id, roots = self.resolve_share(share_url, account="main")
        parent = str(selected.get("parent_fid", "0"))
        entries = roots if parent == "0" else self._share_page_all(main_token, main_id, parent)
        matches = [item for item in entries if str(item.get("fid")) == str(selected.get("fid"))
                   and item.get("file_name") == selected.get("file_name")
                   and int(item.get("size") or 0) == int(selected.get("size") or 0)]
        if len(matches) != 1:
            raise TransferFailed("主号无法确认已验源文件，停止保存")
        return main_token, main_id, dict(matches[0], parent_fid=parent,
                                        relative_path=selected.get("relative_path", ""))

    def submit_save(self, token, share_id, selected, destination_id):
        official = self._official_writer()
        if official:
            from .quark_official import OfficialQuarkError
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
        if result.get("code") != 0:
            raise SaveRejected("转存请求被拒绝: " + str(result.get("code")))
        task_id = (result.get("data") or {}).get("task_id")
        return str(task_id) if task_id else None

    def wait_task(self, task_id):
        return self._wait_saved_task(task_id)
