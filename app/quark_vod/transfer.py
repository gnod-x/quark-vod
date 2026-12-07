#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
夸克网盘转存层

职责：把第三方分享链接转存到自己网盘的点播目录，并通过 OpenList 暴露为直链。

调用链路（2026-10-15 实测打通）：
  1. POST https://drive.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc
     输入 pwd_id/passcode 换取 stoken
  2. GET  https://drive.quark.cn/1/clouddrive/share/sharepage/detail?pr=ucpro&fr=pc&pwd_id=...&stoken=...
     获取待转存文件的 fid 与 share_fid_token
  3. POST https://drive.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc
     提交转存任务，返回 task_id
  4. GET  https://drive.quark.cn/1/clouddrive/task?pr=ucpro&fr=pc&task_id=...
     轮询直到 status=2 (已完成)
  5. OpenList move
     将落盘在根目录的内容原子移动到 /夸克网盘/点播/
  6. 扫描视频文件并推导直链，入库并排队 7 天后自动清理
"""

import copy
import hashlib
import heapq
import itertools
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from collections import OrderedDict
from dataclasses import dataclass
from . import config, download_http
from . import db
from . import strm_manager
from . import name_parser
from .backends import RemoteStore, openlist_store

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

QUARK_SHARE_TOKEN = "https://drive.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc"
QUARK_SHARE_DETAIL = "https://drive.quark.cn/1/clouddrive/share/sharepage/detail?pr=ucpro&fr=pc"
QUARK_SHARE_SAVE = "https://drive.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc"
QUARK_TASK = "https://drive.quark.cn/1/clouddrive/task?pr=ucpro&fr=pc"
QUARK_FILE_RENAME = "https://drive.quark.cn/1/clouddrive/file/rename?pr=ucpro&fr=pc"

VIDEO_EXTS = {".mp4", ".mkv", ".ts", ".m2ts", ".avi", ".mov", ".flv", ".wmv"}
# 规避审查的伪装后缀（"" 表示无后缀），与 sniff_and_fix_file 的兜底扶正口径保持一致
DISGUISE_EXTS = {".mkv1", ".mp41", ".mov1", ".bin", ".dat", ""}
REJECTED_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".iso", ".pdf", ".epub",
                 ".txt", ".apk", ".exe", ".dmg", ".flac", ".mp3", ".wav"}
SUBTITLE_EXTS = {".ass", ".ssa", ".srt"}
DISGUISE_MIN_SIZE = 200 * 1024 * 1024


def is_candidate_video(name, size=0):
    """验票/预检阶段判定分享包内条目是否为候选视频。

    2026-11-04 修复：原实现只认 VIDEO_EXTS，分享包把正片伪装成 E28.mp3 (1.5GB) 时，
    验票直接判「未找到 S01E28」拒绝转存，转存后的 sniff_and_fix_file 扶正逻辑根本没机会执行
    （实测《嫁金钗》E27~E30 必现 503）。伪装后缀且体积 > 200MB 一律视为候选视频放行，
    真实格式由转存后的魔数嗅探扶正。
    """
    ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
    if ext in REJECTED_EXTS:
        return False
    if ext in VIDEO_EXTS:
        return True
    return ext in DISGUISE_EXTS and (size or 0) > DISGUISE_MIN_SIZE


def is_poisoned_fake_header(header_bytes):
    """检测是否为恶意拼接假头的投毒文件（如前8字节硬拼PNG魔数避审查，导致播放器OOM崩溃）。"""
    if not header_bytes or len(header_bytes) < 16:
        return False
    # 假 PNG 缝合怪: \x89PNG\r\n\x1a\n 后面紧跟 MKV (1a45dfa3) 或 MP4 (ftyp)
    if header_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        rest = header_bytes[8:]
        if rest.startswith(b"\x1a\x45\xdf\xa3") or b"ftyp" in rest[:16]:
            return True
    return False


def detect_video_magic(header_bytes):
    """根据文件头前 16 字节检测真实视频格式魔数 (Magic Number)。"""
    if not header_bytes or len(header_bytes) < 4:
        return None
    # MKV / WebM
    if header_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return ".mkv"
    # MP4 / MOV (包含 ftyp)
    if b"ftyp" in header_bytes[:16]:
        return ".mp4"
    # MPEG-TS (以 0x47 同步字节开头)
    if header_bytes[0] == 0x47:
        return ".ts"
    if header_bytes.startswith(b"\x00\x00\x01\xba") or header_bytes.startswith(b"\x00\x00\x01\xb3"):
        return ".mpg"
    if header_bytes.startswith(b"\x30\x26\xb2\x75"):
        return ".wmv"
    # FLV
    if header_bytes.startswith(b"FLV"):
        return ".flv"
    # AVI
    if header_bytes.startswith(b"RIFF") and len(header_bytes) >= 12 and b"AVI " in header_bytes[8:12]:
        return ".avi"
    return None


# 全局并发限制信号量（防短时并发轰炸网盘触发风控）
_transfer_semaphore = threading.Semaphore(config.TRANSFER_CONCURRENCY)


_request_context = threading.local()
_SHARE_TREE_CACHE = OrderedDict()
_SHARE_TREE_CACHE_LOCK = threading.RLock()
_SHARE_TREE_CACHE_LIMIT = 128
_EXTRAS_RE = re.compile(r'番外|花絮|预告|特辑|幕后|采访|纯享|原声带|(?i:\b(?:Extras?|SPs?|OST|Fonts?)\b)')


def _is_structural_subdir(parent, season):
    """Only a fully consumed structural label may inherit a work identity."""
    from .search import _extract_season_coverage
    if season != 0 and _EXTRAS_RE.search(parent):
        return False
    coverage = _extract_season_coverage(parent)
    if coverage is not None and season not in coverage:
        return False
    text = parent
    note = re.fullmatch(r'(?i)((?:S\d{1,2}|Season\s*\d{1,2}|第\s*[0-9一二两三四五六七八九十]{1,3}\s*季)\s*)[（(]([^（）()]*)[）)]', parent)
    if note and _extract_season_coverage(note.group(1)) == {season}:
        contents = note.group(2)
        conflict = re.search(r'(?i)番外|花絮|预告|特辑|幕后|电影|剧场版|真人版|OVA|OAD|SP|Movie|Anime', contents)
        covered = _extract_season_coverage(contents)
        if conflict or covered is not None and covered != {season}:
            return False
        text = note.group(1)
    number = r'[0-9一二两三四五六七八九十]{1,3}'
    text = re.sub(r'(?i)(?<![a-z0-9])S\d{1,2}(?:\s*[-~～—至到]\s*S?\d{1,2})?|Season\s*\d{1,2}', '', text)
    text = re.sub(r'第?\s*' + number + r'\s*季?\s*[-~～—至到]\s*第?\s*' + number + r'\s*季|第\s*' + number + r'\s*季|全\s*' + number + r'\s*季|' + number + r'\s*季合集', '', text)
    text = re.sub(r'(?i)4K|2160[PI]?|2K|1440[PI]?|1080[PI]?|720[PI]?|576[PI]|480[PI]|UHD|FHD|HDR\d*|SDR|REMUX|WEB[- .]?DL|HEVC|AAC|高码率|高码|臻彩|高清|超清|蓝光|原盘|杜比视界|官方中字|官中|繁转简|简繁|中字|国语|粤语|双语|内封|生肉|熟肉|正片|全集|合集|完结|更新至\s*\d+\s*集?', '', text)
    return not text.strip(' ._-()[]（）【】「」：')


class TransferNotReady(Exception):
    """Cookie 未配置或写能力未就绪。"""


class TransferTaskFailed(Exception):
    """The official task explicitly reported a terminal failure."""


class TransferNeedsReview(TransferNotReady):
    """An unidentifiable submission needs an explicit administrator decision."""


class TransferFailed(Exception):
    """转存过程失败。"""


class ConfirmedNonVideo(TransferFailed):
    """A successful bounded read proved the saved object is not a video."""

class QuarkTransfer:
    def inspect_share_video(self, share_url, title, season=0, episode=0, timeout=60, *, aliases=(), variant="", selected_fid="", preferred_dir="", preferred_tier=""):
        """Read-only bounded share inspection; reuse the real transfer selector."""
        previous = getattr(_request_context, 'deadline', None)
        _request_context.deadline = min(previous, time.monotonic()+timeout) if previous else time.monotonic()+timeout
        try:
            token, pwd_id, roots = self.resolve_share(share_url)
            files = self.share_files(token, pwd_id, roots, season=season if episode else None)
            return self.select_share_video(files, title, season, episode, aliases=aliases, variant=variant,
                                           selected_fid=selected_fid, preferred_dir=preferred_dir,
                                           preferred_tier=preferred_tier, share_title='')
        finally:
            _request_context.deadline = previous

    def __init__(self, openlist_client=None, *, storage: RemoteStore | None = None):
        self.ol = openlist_client
        self.storage = storage if storage is not None else (openlist_store(openlist_client) if openlist_client else None)
        self._vod_fid = None
        self._vod_fid_at = 0
        self._path_fids = {}

    def get_cookie(self):
        from .quark_accounts import pool
        return pool.main(config.get_quark_cookie())

    # ── 就绪检查 ──────────────────────────────────────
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

    # ── HTTP 基础调用 ─────────────────────────────────
    def _request(self, url, payload=None, method="GET", timeout=60):
        deadline = getattr(_request_context, 'deadline', None)
        if deadline is not None:
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise TransferFailed('本轮转存检查超时')
            timeout = min(timeout, remaining)
        from .quark_accounts import pool, bucket
        from .operational_events import emit
        cookie = self.get_cookie()
        if '/share/sharepage/token' in url or '/share/sharepage/detail' in url:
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
            with urllib.request.urlopen(req, timeout=timeout) as r:
                headers = getattr(r,'headers',None)
                if headers and hasattr(headers,'get_all'):
                    updated_cookie=pool.rolling(cookie,headers.get_all('Set-Cookie',[]),self.get_cookie())
                    if getattr(_request_context,'read_cookie',None)==cookie:
                        _request_context.read_cookie=updated_cookie
                body = r.read(8 * 1024**2 + 1)
                if len(body) > 8 * 1024**2:
                    raise TransferFailed('上游响应超过大小限制')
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

    # ── 分享链接解析 ──────────────────────────────────
    @staticmethod
    def parse_share(share_url):
        """从分享链接提取 pwd_id 与可选的提取码。"""
        if not share_url:
            raise TransferFailed("分享链接为空")
        u = share_url.strip()
        parsed = urllib.parse.urlparse(u)
        values = urllib.parse.parse_qs(parsed.query)
        values.update(urllib.parse.parse_qs(parsed.fragment.lstrip('?')))
        pwd = (values.get('pwd') or values.get('passcode') or [''])[0]
        m = re.search(r"/s/([A-Za-z0-9]+)", u)
        if not m:
            raise TransferFailed("无法解析分享链接")
        return m.group(1), pwd

    def resolve_share(self, share_url, *, account="scout"):
        """解析分享链接，返回 (stoken, pwd_id, items)。"""
        self.ensure_ready()
        pwd_id, pwd = self.parse_share(share_url)
        from .quark_accounts import pool
        _request_context.read_cookie = self.get_cookie() if account=='main' else pool.scout(self.get_cookie())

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

        pool.remember_token(stoken,_request_context.read_cookie)
        items = self._share_page_all(stoken, pwd_id, '0')
        if not items:
            raise TransferFailed('分享链接内没有文件')

        return stoken, pwd_id, items

    # ── 转存任务 ──────────────────────────────────────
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

    # ── 目标目录管理 ──────────────────────────────────
    def ensure_vod_dir(self):
        """确保点播根目录存在，并返回夸克侧 fid（带内存缓存，消除重复查询延迟）。"""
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
            found = next((f.get("fid") for f in self._quark_list_fid(current_fid)
                          if f.get("name") == part), None)
            if not found:
                for key in list(cache):
                    if key == prefix or key.startswith(prefix+'/'):
                        cache.pop(key,None)
                return None
            current_fid = found
            if prefix in (config.QUARK_MOUNT, config.QUARK_VOD_ROOT):
                cache[prefix] = (time.monotonic()+300, found)
        return current_fid

    # ── 夸克侧权威列表（绕过 OpenList 目录缓存）────────
    #
    # Why（2026-10-16 狼犬丹尼故障根因）：
    #   OpenList 对夸克驱动的 fs/list 带【目录缓存】，转存后长时间不刷新
    #   （实测不带 refresh 永远读旧缓存，带 refresh 又可能被权限拒绝）。
    #   原 _scan() 正是读这个缓存来判定"转存是否成功"，于是：
    #     文件已真实转存到 /点播 → 缓存里没有 → 轮询 180s 仍没有
    #     → 判定 failed → find_done_transfer 查不到 done → 播放退回搜索
    #     → 重复转存 → 网盘堆出 (1)(2) 副本 → 死循环。
    #   实测铁证：夸克官方 file/sort 直查能看到目录，OpenList 列表看不到，
    #   而 OpenList 加 refresh 后又能看到 → 证明是缓存而非数据问题。
    #   故转存结果判定必须改用夸克官方接口（实时、无缓存）。
    QUARK_FILE_SORT = "https://drive.quark.cn/1/clouddrive/file/sort?pr=ucpro&fr=pc"

    def _quark_list_fid(self, fid, size=200):
        """列出夸克目录内容（权威、实时）。fid="0" 为根目录。

        返回 [{"name", "is_dir", "size", "fid"}]，字段已归一化，
        与 OpenList 的 fs/list 返回结构保持一致的语义。
        """
        out = []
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
            if resp.get("code") != 0:
                raise TransferFailed(
                    f"夸克列目录失败: code={resp.get('code')} {resp.get('message')}")
            data = resp.get("data") or {}
            lst = data.get("list") or []
            for f in lst:
                out.append({
                    "name": f.get("file_name", ""),
                    "is_dir": bool(f.get("dir")),
                    "size": f.get("size", 0) or 0,
                    "fid": f.get("fid", ""),
                })
            total = data.get('_total', data.get('total'))
            if total is not None and len(out) >= int(total):
                break
            if total is None and len(lst) < size:
                break
            if not lst or page >= 50:
                raise TransferFailed('夸克目录分页未完整返回，无法判定文件缺失')
            page += 1
        return out

    def _quark_list(self, remote_path):
        """按 /夸克网盘/... 路径列目录（权威、实时）。

        目录不存在时抛 TransferFailed，调用方可据此判定"确实没有"。
        """
        fid = self._get_quark_fid(remote_path)
        if not fid:
            raise TransferFailed(f"夸克侧不存在该目录: {remote_path}")
        return self._quark_list_fid(fid)

    def rename_quark_file(self, fid, new_name):
        """调用夸克官方接口重命名文件。"""
        payload = {"fid": fid, "file_name": new_name}
        try:
            resp = self._request(QUARK_FILE_RENAME, payload=payload, method="POST")
            return resp.get("status") == 200 or resp.get("code") == 0
        except Exception as e:
            print(f"[QuarkTransfer] 重命名失败 fid={fid} -> {new_name}: {e}", flush=True)
            return False

    def sniff_and_fix_file(self, it, parent_path):
        """嗅探伪装格式视频（如 >50MB 的 .mp3/.pdf/.apk 或无后缀大文件），自动识别真实视频魔数并重命名扶正。"""
        fid = it.get("fid")
        name = it.get("name", "")
        size = it.get("size", 0)

        # 仅对大于 50MB 的非标准视频后缀文件进行嗅探
        if size < 50 * 1024 * 1024 or not fid:
            return None

        ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
        if ext in VIDEO_EXTS:
            return None

        # 优先通过 OpenList 直链（Range 0-15）低开销读取前 16 字节
        correct_ext = None
        head = b""
        real_path = f"{parent_path}/{name}"
        play_path = config.play_path(real_path)
        try:
            if self.storage:
                # OpenList may cache the destination slot immediately after save.
                self.storage.refresh_path_tree(config.play_path(parent_path))
            url = self.storage.direct_url(play_path) if self.storage else None
            if url:
                req = urllib.request.Request(url, headers={"Range": "bytes=0-63", "User-Agent": "Mozilla/5.0"})
                with download_http.urlopen(req, timeout=5) as resp:
                    head = resp.read(64)
                    if len(head) >= 16:
                        correct_ext = detect_video_magic(head)
                        if is_poisoned_fake_header(head):
                            correct_ext = detect_video_magic(head[8:])
                        if not correct_ext:
                            raise ConfirmedNonVideo("文件头确认不是视频容器")
        except ConfirmedNonVideo:
            raise
        except Exception:
            pass

        # An unreadable header is transient even for .mkv1/.mp41.
        # The extension must never fabricate successful magic verification.
        if correct_ext:
            if ext:
                new_name = name[:len(name) - len(ext)] + correct_ext
            else:
                new_name = name + correct_ext

            ok = self.rename_quark_file(fid, new_name)
            if ok:
                print(f"[QuarkTransfer] [格式扶正] 发现伪装视频: {name} ({size/1024/1024:.1f}MB) -> 自动重命名为: {new_name}", flush=True)
                if self.storage:
                    try:
                        self.storage.refresh_path_tree(config.play_path(parent_path))
                    except Exception:
                        pass
                return {"path": f"{parent_path}/{new_name}", "name": new_name, "size": size, "fid": fid}
        return None

    # ── 视频检索与集数匹配 ────────────────────────────
    def scan_videos(self, remote_dir, max_depth=3):
        """递归扫描目录下所有视频文件，返回 [{path, name, size, fid}]。

        2026-10-16 重构：改用夸克官方 API 列目录（实时），
        不再依赖 OpenList 的缓存列表（后者会误判转存失败）。
        集成伪装格式（如大体积 .mp3/.pdf 等）自动嗅探与重命名扶正。
        2026-10-19 修复：若传入的本身即为单个视频文件（非目录），直接返回自身，
        杜绝单片电影转存后因调用 _quark_list 误报“未在目录下找到任何视频文件”。
        """
        results = []

        # 1. 若 remote_dir 自身扩展名已是标准视频文件，直接作为单视频项返回
        ext_direct = ("." + remote_dir.rsplit(".", 1)[1].lower()) if "." in remote_dir else ""
        if ext_direct in VIDEO_EXTS:
            fname = remote_dir.rsplit("/", 1)[-1]
            return [{"path": remote_dir, "name": fname, "size": 0, "fid": None}]

        def _walk(path, depth):
            try:
                entries = self._quark_list(path)
            except Exception:
                return
            for it in entries:
                name = it["name"]
                p = f"{path}/{name}"
                if it["is_dir"]:
                    if depth < max_depth:
                        _walk(p, depth + 1)
                else:
                    ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
                    if ext in VIDEO_EXTS:
                        results.append({"path": p, "name": name, "size": it["size"], "fid": it.get("fid")})
                    elif it.get("size", 0) > 50 * 1024 * 1024:
                        fixed = self.sniff_and_fix_file(it, path)
                        if fixed:
                            results.append(fixed)

        _walk(remote_dir, 1)
        return results

    @staticmethod
    def extract_episode_num(path_or_name, season=1):
        from .episode_rules import extract_episode_num
        return extract_episode_num(path_or_name, season)

    @classmethod
    def prefetch_episodes(cls, names, season=1):
        """AI 文件名解析预热（2026-11-13 试点）。

        对一组文件名做「一次批量」AI 复核并回填缓存，返回 {name: episode}。
        之后同一组文件在各处调用 extract_episode_num 时会直接命中缓存，
        不再逐条触发模型请求——这正是本设计避免 N×RT 的关键。

        AI 不可用/关闭/熔断时自动退回纯规则结果，语义与 extract_episode_num 一致。
        """
        if getattr(_request_context, 'profile_read_only', False):
            return {}
        try:
            return name_parser.parse_names_batch(names, season)
        except Exception as e:
            print(f"[{config.SERVICE_NAME}] [NameParser] 预热异常，回落规则: {e}", flush=True)
            return {}

    @classmethod
    def _lookup_ep(cls, path_or_name, season, prefetched=None):
        """供批量上下文使用：优先取预热结果，否则回退原规则。"""
        if prefetched:
            base = os.path.basename(path_or_name)
            if base in prefetched:
                return prefetched[base]
        return cls.extract_episode_num(path_or_name, season)

    @classmethod
    def match_episode_video(cls, vids, season=0, episode=0):
        matched = cls.match_episode_videos(vids, season, episode)
        return matched[0] if matched else None

    @classmethod
    def match_episode_videos(cls, vids, season=0, episode=0):
        """从视频列表中精确挑选目标剧集/电影（杜绝张冠李戴）。"""
        from .quality import video_rank
        if not vids:
            return []
        # 电影：选体积最大的最高画质正片
        if not episode:
            # 严格防范短剧/剧集冒充电影：
            # 如果转存的目录包含多个不同集数的剧集特征（如 70 集短剧或 10 集电视剧），
            # 坚决拒绝从中随机抽一集充当电影！
            #
            # 2026-11-08：与 transfer 验票同口径的「强证据优先」。
            #   优先保底：只要存在 >= 500MB 且无集数标记的正片，即认定为本片电影，
            #   取其中体积最大者（杜绝 52GB 4K 正片被同包 d3 1/d3 2 分卷信号拖累）。
            # 2026-11-13：整组一次性 AI 复核（只复核规则 weak/none 分区），
            # 避免下面三处循环逐文件触发模型请求。
            ep1 = cls.prefetch_episodes([v["path"] for v in vids], season=1)
            big_unmarked = [v for v in vids
                            if (v.get("size") or 0) >= 500 * 1024 * 1024
                            and cls._lookup_ep(v["path"], 1, ep1) is None]
            if big_unmarked:
                return sorted(big_unmarked, key=video_rank, reverse=True)
            if len(vids) > 1:
                ep_counts = 0
                for v in vids:
                    ep_val = cls._lookup_ep(v["path"], 1, ep1)
                    if ep_val is not None and ep_val > 0:
                        ep_counts += 1
                if ep_counts >= 2 or (len(vids) >= 3 and ep_counts >= 1):
                    # 检测到明显的剧集/短剧大包特征，拒绝冒充单部电影
                    return []
            return sorted(vids, key=video_rank, reverse=True)

        # 剧集：必须精确匹配集数，同集多版本优先选体积最大的（如 4K HDR > 4K SDR）
        ep_s = cls.prefetch_episodes([v["path"] for v in vids if '_confirmed_episode' not in v], season=season)
        matched = []
        for v in vids:
            ep = (v['_confirmed_episode'] if '_confirmed_episode' in v
                  else cls._lookup_ep(v["path"], season, ep_s))
            if ep == episode:
                matched.append(v)

        # Every returned candidate must satisfy the original TV size floor.
        return sorted((v for v in matched if season == 0 or v['size'] >= 80*1024**2),
                      key=video_rank, reverse=True)

    @classmethod
    def match_all_episodes(cls, vids, season=1):
        """扫描多集视频列表，提取出同季每一集最佳画质视频映射 {episode: video_dict}。"""
        ep_map = {}
        ep_all = cls.prefetch_episodes([v["path"] for v in vids], season=season)
        for v in vids:
            ep = cls._lookup_ep(v["path"], season, ep_all)
            if ep and ep > 0:
                # 剔除小于 80MB 的超小片头/短剧视频，保障整季批量激活全部为高清正片
                if v.get("size", 0) < 80 * 1024 * 1024:
                    continue
                if ep not in ep_map or v["size"] > ep_map[ep]["size"]:
                    ep_map[ep] = v
        return ep_map

    # ── 高层：一次完整转存 ────────────────────────────
    def transfer(self, cat, title, season, episode, share_url, share_pwd="", *, variant='', selected_fid='', transfer_id=None,
                 preferred_dir="", preferred_tier=""):
        """完整转存流程：转存 -> 移入点播目录 -> 匹配视频文件 -> 入库排队清理。

        返回 (transfer_id, video_remote_path)。
        """
        from .coordination import playback_lease, file_lock
        from .identity import Work
        work = Work(cat, title, season, episode, variant)
        _request_context.last_selected_video = None
        name = 'work:' + repr(work.key)
        with playback_lease(), file_lock(name, timeout=config.TRANSFER_TIMEOUT), _transfer_semaphore:
            prior_deadline = getattr(_request_context, 'deadline', None)
            _request_context.deadline = time.monotonic() + config.TRANSFER_TIMEOUT
            try:
                return self._do_transfer(*work.args, share_url, share_pwd, variant=variant, selected_fid=selected_fid,
                                         _transfer_id=transfer_id, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier)
            finally:
                _request_context.deadline = prior_deadline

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

    def walk_share_tree(self, stoken, pwd_id, items, *, max_entries=5000, max_depth=8,
                        max_dirs=120, season=None, priority_terms=(), allow_truncated=False,
                        include_extras=None):
        """Read a bounded inventory. Partial results never become strict snapshots."""
        from .search import _extract_season_coverage
        from .quality import quality_hint
        account = getattr(_request_context, 'read_cookie', '') or self.get_cookie() or ''
        key = (str(pwd_id), hashlib.sha256(account.encode()).digest(), season)
        now = time.monotonic()
        include_extras = season is None if include_extras is None else include_extras
        with _SHARE_TREE_CACHE_LOCK:
            for cache_key in ((key[0], key[1], None), key):
                cached = _SHARE_TREE_CACHE.get(cache_key)
                if cached and cached[0] > now:
                    tree = cached[1]
                    if (tree['entry_count'] <= max_entries and tree['dir_count'] <= max_dirs
                            and tree['max_depth_seen'] <= max_depth
                            and (not include_extras or not tree.get('extras_skipped'))):
                        _SHARE_TREE_CACHE.move_to_end(cache_key)
                        return copy.deepcopy(tree)
                elif cached:
                    _SHARE_TREE_CACHE.pop(cache_key, None)
        result = {'files': [], 'other_counts': {'archives': 0, 'images': 0, 'other': 0},
                  'dirs': [], 'dir_count': 0, 'max_depth_seen': 0, 'entry_count': 0,
                  'truncated': False, 'truncation_reason': '', 'scan_season': season,
                  'extras_skipped': False}
        seen, season_structure = set(), set()
        pending, sequence = [], itertools.count()
        terms = tuple(str(term).casefold() for term in priority_terms if term)
        priority_seasons = set().union(*(_extract_season_coverage(term) or set() for term in terms)) if terms else set()
        if season is not None:
            priority_seasons = {season}

        def truncate(reason):
            if not allow_truncated:
                raise TransferFailed('分享目录检查不完整: ' + reason)
            result['truncated'] = True
            if not result['truncation_reason']:
                result['truncation_reason'] = reason

        def near_deadline():
            deadline = getattr(_request_context, 'deadline', None)
            return deadline is not None and deadline - time.monotonic() <= 0.15

        def collect(entries, parent, path, depth):
            for item in entries:
                if result['entry_count'] >= max_entries:
                    truncate('max_entries')
                    return
                result['entry_count'] += 1
                name = item.get('file_name', '')
                if not isinstance(name, str) or not name or '/' in name or '\\' in name or name in ('.', '..'):
                    continue
                relative = '/'.join((*path, name))
                if item.get('dir'):
                    covered = _extract_season_coverage(name)
                    if covered:
                        season_structure.update(covered)
                    if season is not None and covered is not None and season not in covered:
                        continue
                    extra = bool(_EXTRAS_RE.search(name))
                    if extra and not include_extras and season != 0:
                        result['extras_skipped'] = True
                        continue
                    fid = str(item.get('fid') or '')
                    if not fid or fid in seen:
                        continue
                    seen.add(fid)
                    if depth >= max_depth:
                        truncate('max_depth')
                        continue
                    priority = (int(extra), -int(any(term in relative.casefold() for term in terms)),
                                -int(bool(covered and priority_seasons.intersection(covered))),
                                -int(quality_hint(name)['tier'] != 'unknown'), depth)
                    heapq.heappush(pending, (priority, next(sequence), fid, (*path, name), depth + 1))
                elif (is_candidate_video(name, item.get('size') or 0)
                      or os.path.splitext(name)[1].lower() in SUBTITLE_EXTS
                      and 0 < (item.get('size') or 0) < 15*1024**2):
                    result['files'].append(dict(item, parent_fid=parent, relative_path=relative))
                else:
                    ext = os.path.splitext(name)[1].lower()
                    kind = ('archives' if ext in {'.zip', '.rar', '.7z', '.tar', '.gz', '.iso', '.bz2'}
                            else 'images' if ext in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'} else 'other')
                    result['other_counts'][kind] += 1

        collect(items, '0', (), 0)
        while pending:
            if result['entry_count'] >= max_entries:
                truncate('max_entries')
                break
            if result['dir_count'] >= max_dirs:
                truncate('max_dirs')
                break
            if near_deadline():
                truncate('deadline')
                break
            _, _, fid, path, depth = heapq.heappop(pending)
            try:
                entries = self._share_page_all(stoken, pwd_id, fid)
            except (TransferFailed, TransferNotReady) as exc:
                if near_deadline():
                    truncate('deadline')
                    break
                if '分页不完整' in str(exc):
                    truncate('pagination')
                    collect(getattr(exc, 'partial_items', ()), fid, path, depth)
                    continue
                raise
            result['dirs'].append('/'.join(path))
            result['dir_count'] += 1
            result['max_depth_seen'] = max(result['max_depth_seen'], depth)
            collect(entries, fid, path, depth)
        for item in result['files']:
            item['season_structure'] = sorted(season_structure)
        if not result['truncated']:
            with _SHARE_TREE_CACHE_LOCK:
                _SHARE_TREE_CACHE[key] = (time.monotonic() + 600, copy.deepcopy(result))
                _SHARE_TREE_CACHE.move_to_end(key)
                while len(_SHARE_TREE_CACHE) > _SHARE_TREE_CACHE_LIMIT:
                    _SHARE_TREE_CACHE.popitem(last=False)
        return result

    def share_files(self, stoken, pwd_id, items, max_entries=3000, max_depth=8, *, season=None):
        """Strict complete snapshot used by transfer and auditor callers."""
        return self.walk_share_tree(stoken, pwd_id, items, max_entries=max_entries,
                                    max_depth=max_depth, season=season)['files']

    def _share_page_all(self, stoken, pwd_id, parent):
        from .quark_accounts import pool
        _request_context.read_cookie=pool.token_cookie(stoken,self.get_cookie())
        items = []
        for page in range(1, 51):
            query = urllib.parse.urlencode({'pwd_id':pwd_id,'stoken':stoken,'pdir_fid':parent,
                                           '_page':page,'_size':100,'_fetch_total':1})
            response = self._request(QUARK_SHARE_DETAIL + '&' + query, timeout=20)
            if response.get('code') != 0:
                raise TransferFailed('分享目录读取失败: ' + str(response.get('code')))
            data = response.get('data') or {}
            part = data.get('list') or []
            items.extend(part)
            total = data.get('_total', data.get('total'))
            if (total is not None and len(items) >= int(total)) or (total is None and len(part) < 100):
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

    def _resume_save(self, work, previous, *, _transfer_id=None):
        """Resolve persisted save intent even if the public share later disappears."""
        state_options = dict(work.options)
        if _transfer_id is not None:
            state_options["_transfer_id"] = _transfer_id
        target = previous['save_target']
        if not target or not target.startswith(config.QUARK_VOD_ROOT + '/') or '..' in target.split('/'):
            raise TransferNotReady('转存目标记录无效，停止自动重试')
        parent, name = target.rsplit('/',1)
        fid = self._get_quark_fid(parent)
        if not fid:
            raise TransferNotReady('原转存目录缺失，需核对原任务状态')
        saved_fid = previous.get("save_file_fid")
        def lookup():
            matches = [f for f in self._quark_list_fid(fid) if not f["is_dir"]
                       and (str(f.get("fid")) == str(saved_fid) if saved_fid else f["name"] == name)]
            if len(matches) > 1:
                raise TransferNotReady("原转存文件身份不唯一，停止自动覆盖")
            return matches[0] if matches else None
        item = lookup()
        if item is None and previous.get('save_task_id'):
            try:
                self._wait_saved_task(previous['save_task_id'])
            except TransferTaskFailed:
                db.upsert_transfer(*work.args, **state_options,status='failed',save_target=None,save_task_id=None,save_started_at=None,save_file_fid=None)
                raise
            deadline = time.monotonic()+min(30,config.PROBE_VERIFY_TIMEOUT)
            while item is None and time.monotonic()<deadline:
                item=lookup()
                if item is None:
                    time.sleep(1)
        if item is None:
            if not previous.get('save_task_id'):
                raise TransferNeedsReview('原提交缺少任务 ID 且目标文件不存在，请在转存任务页核验并人工恢复')
            raise TransferNotReady('上次提交尚未确认，未重复转存；请稍后重试')
        expected = previous.get('file_size') or 0
        if expected and item['size'] != expected:
            raise TransferNotReady('原任务文件大小不符，停止自动覆盖')
        current_name = item.get("name", name)
        if not current_name or "/" in current_name or current_name in (".", ".."):
            raise TransferNotReady("原转存文件名无效")
        target = parent + "/" + current_name
        if os.path.splitext(current_name)[1].lower() not in VIDEO_EXTS:
            # A successful rename may precede a process crash or failed DB commit.
            # Persist the stable Quark file identity before changing its name.
            if not item.get("fid"):
                raise TransferNotReady("原转存文件身份尚未确认")
            db.upsert_transfer(*work.args, **state_options, save_file_fid=str(item["fid"]))
            try:
                fixed = self.sniff_and_fix_file(item, parent)
            except ConfirmedNonVideo:
                self._discard_confirmed_nonvideo(work, previous, item, parent, _transfer_id=_transfer_id)
                raise
            if not fixed:
                raise TransferNotReady("原转存文件格式尚未确认，请稍后重试")
            target = fixed["path"]
        tid = db.complete_transfer(*work.args, target, item['size'], db.now()+config.KEEP_DAYS*86400, _staged=_transfer_id is not None, **state_options)
        try:
            self.storage.refresh_path_tree(config.play_path(target))
        except Exception:
            pass
        return tid,target

    def select_share_video(self, files, title, season, episode, *, aliases=(), variant="",
                           selected_fid="", episode_offset=0, aired="", share_title="",
                           preferred_dir="", preferred_tier=""):
        matches = self.match_share_videos(files, title, season, episode, aliases=aliases,
                                         variant=variant, selected_fid=selected_fid,
                                         episode_offset=episode_offset, aired=aired,
                                         share_title=share_title, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier)
        return matches[0] if matches else None

    def match_share_videos(self, files, title, season, episode, *, aliases=(), variant="",
                           selected_fid="", episode_offset=0, aired="", share_title="",
                           preferred_dir="", preferred_tier=""):
        from .search import (SearchResult, score_search_result, _extract_season_from_name,
                             _extract_season_coverage)
        from .identity import split_title

        def trusted_parent(parent):
            core, year = split_title(title)
            label = re.sub(r'^[A-Za-z]\s+', '', parent).strip()
            label = re.sub(r'^(?:(?:\d+[-_ ]+)|(?:\[\d+\]\s*)|(?:[【\[](?:韩综|剧集|综艺|真人秀|韩剧|日剧|美剧|英剧|电影|动漫)[】\]]\s*))+', '', label)
            if not label.startswith(core):
                return False
            rest = label[len(core):]
            years = re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)', rest)
            if year and any(value != year for value in years):
                return False
            rest = re.sub(r'(?<!\d)(?:19|20)\d{2}(?!\d)', '', rest)
            rest = re.sub(r'(?i)\b(?:Part\s*\d+|Remaster(?:ed)?)\b|单集\s*\d+(?:\.\d+)?\s*[GM]B?|全\s*\d+\s*集|德剧|美剧|英剧|韩剧|日剧|国产剧|泰剧|港剧|台剧|动漫|番剧|韩综|综艺|真人秀', '', rest)
            return _is_structural_subdir(rest, season)

        structure = set()
        for item in files:
            structure.update(item.get('season_structure') or ())
            for part in (item.get('relative_path') or item.get('file_name') or '').split('/'):
                structure.update(_extract_season_coverage(part) or ())
        from .quality import parse_media_tags, matches_variant
        videos=[]
        has_local_number = any(self.extract_episode_num(item.get('file_name',''),season)==episode
                               for item in files)
        for item in files:
            if item.get('dir') or item.get('ban') is True or item.get('bad_content') is True:
                continue
            if not is_candidate_video(item.get('file_name', ''), item.get('size') or 0):
                continue
            from .quality import _positive
            duration = _positive(item.get('duration') or item.get('video_duration'))
            if season > 0 and 0 < duration < 300 and (item.get('size') or 0) < 200*1024**2:
                continue
            if os.path.splitext(item.get('file_name',''))[1].lower() in SUBTITLE_EXTS:
                continue
            if selected_fid and str(item.get('fid','')) != str(selected_fid):
                continue
            if variant and not matches_variant(parse_media_tags(item.get('file_name',''),item.get('size') or 0,'tv' if episode else 'movie', meta=item, relative_path=item.get('relative_path', '')),variant):
                continue
            confirmed_episode = None
            path=item.get('relative_path') or item['file_name']
            file_title = item['file_name']
            episode_name=file_title
            date_match=re.search(r'(?<!\d)(20\d{6})(?!\d)',file_title)
            if date_match:
                if not aired or date_match.group(1)!=aired:continue
                episode_name=file_title[:date_match.start()]+f'S{season:02d}E{episode:02d}'+file_title[date_match.end():]
                file_title=episode_name
                confirmed_episode=episode
            # Absolute anime numbering is only safe in an explicitly matching
            # season/full-package directory, with no local-numbered target.
            absolute=self.extract_episode_num(file_title,season)
            parent_labels=(item.get('relative_path') or '').split('/')[:-1]
            if season != 0 and _EXTRAS_RE.search(path):
                continue
            trusted_indexes = [i for i, parent in enumerate(parent_labels) if trusted_parent(parent)]
            identity_parents = parent_labels[trusted_indexes[-1] + 1:] if trusted_indexes else parent_labels
            if episode and any(re.match(r'(?i)^(?:S\d{1,2}|Season\s*\d{1,2})\s*[（(]', p)
                               and not _is_structural_subdir(p, season) for p in parent_labels):
                continue
            if episode and trusted_indexes and any(re.search(r'[一-龥]', p)
                               and not _is_structural_subdir(p, season) for p in identity_parents):
                continue
            if (season > 1 and re.fullmatch(r'0*\d{1,4}(?:中字)?', os.path.splitext(file_title)[0])
                    and not any(_extract_season_from_name(p) == season for p in (*parent_labels, file_title))
                    and any(value != season for value in structure)):
                continue
            group = re.match(r'^[【\[]([^】\]]+)[】\]](?=(?i:S\d+E\d+|EP?\d+)|第\d+集)', file_title)
            if group:
                if not trusted_indexes or not any(_extract_season_from_name(p) == season for p in parent_labels):
                    continue
                tag = group.group(1)
                safe_group = (re.fullmatch(r'[A-Za-z0-9._-]{2,24}', tag)
                              or re.search(r'压制组|字幕组|译制组|综合吧|剧吧|影院|影视|资源|(?i:TV|Sub|Fansub)', tag))
                if (not safe_group or re.search(r'花絮|番外|预告|特辑|真人版|电影|剧场版|其他', tag)):
                    continue
                file_title = file_title[group.end():]
                file_title = re.sub(r'^第(\d+)集', r'E\1', file_title)
                episode_name = file_title
                if self.extract_episode_num(file_title, season) == episode:
                    confirmed_episode = episode
            if (episode and season>1 and episode_offset>0 and not has_local_number
                    and absolute==episode_offset+episode
                    and not re.search(r'(?i)S\d+[ ._-]*E',file_title)
                    and any(trusted_parent(parent) for parent in parent_labels)
                    and any(_extract_season_from_name(parent)==season or '全集' in parent for parent in parent_labels)):
                episode_name=re.sub(r'(?i)(?:EP?|第)?0*'+str(absolute)+r'(?:集|话)?',f'S{season:02d}E{episode:02d}',file_title,count=1)
                file_title=episode_name
                confirmed_episode=episode
            wanted_year=split_title(title)[1]
            named_years=re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)',item['file_name'])
            # Later seasons may carry their own release year, distinct from series premiere.
            parents=path.split('/')[:-1]
            indicated=[_extract_season_from_name(parent) for parent in parents]
            explicit_season = _extract_season_from_name(item['file_name'])
            season_year_allowed = season > 1 and (explicit_season == season or season in indicated)
            if wanted_year and named_years and wanted_year not in named_years and not season_year_allowed:
                continue
            if wanted_year and named_years and wanted_year not in named_years and season_year_allowed:
                file_years = {int(value) for value in named_years}
                if max(file_years) < 2010 or abs(max(file_years) - int(wanted_year)) > 10:
                    continue
            if episode and any((covered := _extract_season_coverage(parent)) is not None and season not in covered for parent in parents):
                continue
            if episode and explicit_season is not None and explicit_season != season:
                continue
            if episode:
                # Variant subdirectories belong to the same file's identity;
                # an exact ancestor must not hide a conflicting descendant.
                variant_parent = False
                for parent in parents:
                    if re.search(r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|Special|Live[ ._-]*Action)(?![A-Za-z])', parent):
                        variant_parent = True
                    sequel_parent = re.sub(r'(?i)(?<!\d)(?:19|20)\d{2}(?!\d)|\b(?:Season\s*\d+|S\d+|2160p?|1080p?|720p?|4k)\b', '', parent)
                    if re.search(r'(?i)[A-Za-z][ ._-]+[1-9]\d?\s*$', sequel_parent):
                        variant_parent = True
                if variant_parent and season != 0:
                    continue
                wanted_part = re.search(r'(?i)\bPart[ ._-]*(\d+)\b', title)
                parts_found = re.findall(r'(?i)\bPart[ ._-]*(\d+)\b', path)
                if wanted_part and any(int(value)!=int(wanted_part.group(1)) for value in parts_found):
                    continue
                file_title = os.path.splitext(file_title)[0]
                # Reject combined episodes before trimming any identity text.
                episode_tokens = re.findall(r'(?i)(?<![A-Za-z])EP?0*\d{1,4}\b|(?<=\d)EP?0*\d{1,4}\b', file_title)
                if len(episode_tokens) > 1:
                    continue
                release_suffix = ''
                token = re.search(r'(?i)S0*(\d{1,2})[ ._-]*EP?0*(\d{1,4})\b', file_title)
                if token:
                    if (int(token.group(1)), int(token.group(2))) != (season, episode):
                        continue
                    if re.match(r'(?i)[ ._-]*EP?0*\d{1,4}\b', file_title[token.end():]):
                        continue
                    release_suffix = file_title[token.end():]
                    file_title = file_title[:token.start()]
                else:
                    episode_match = re.search(r'(?i)\bEP?0*(\d{1,4})\b', file_title)
                    if episode_match and int(episode_match.group(1)) != episode:
                        continue
                    if episode_match:
                        release_suffix = file_title[episode_match.end():]
                        file_title = file_title[:episode_match.start()]
                if re.match(r'\s*[-~～+]\s*\d{1,4}\b', release_suffix):
                    continue
                # An explicit edition is identity evidence, not a release group.
                # Check before generic group removal, including spaced/bracketed
                # labels and possessives such as "Director's Cut".
                if re.search(
                    r"(?i)(?<![A-Za-z0-9])(?:Director(?:[ ._-]*['’]?s)?[ ._-]*Cut"
                    r"|Theatrical(?:[ ._-]*(?:Cut|Edition|Version))?"
                    r"|Extended(?:[ ._-]*(?:Cut|Edition|Version))?"
                    r"|Uncut|Unrated"
                    r"|Version[ ._-]*\d+)(?![A-Za-z0-9])",
                    release_suffix,
                ):
                    continue
                if re.search(r'花絮|预告|特辑|采访|幕后|番外|彩蛋|纯享|看点|解说|速看|试看|(?i:\b(?:MV|OP|ED|NCOP|NCED|PV|CM)\b)', release_suffix):
                    continue
                if season != 0 and re.search(r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|SP|Special|Live[ ._-]*Action)(?![A-Za-z])', release_suffix):
                    continue
                season_match = re.search(r'(?i)(?:第\s*\d+\s*季|Season\s*\d{1,2}|\bS0*\d{1,2}\b)', file_title)
                if season_match:
                    file_title = file_title[:season_match.start()] + file_title[season_match.end():]
                file_title = re.sub(r'(?i)(?:^|[ ._-])(?:20\d{2}|19\d{2})(?=$|[ ._-])', ' ', file_title)
                file_title = re.sub(r'(?i)(?:\b4k\b|\b2160p?\b|\b1080p?\b|\b720p?\b|\bhdr\d*\b|\bweb[- ]?dl\b|\bbluray\b|\bremux\b)', '', file_title)
                file_title = file_title.strip(' ._-()[]')
                if not file_title and not any(trusted_parent(p) for p in parents):
                    continue
                if file_title:
                    score = SearchResult(engine='panshare', source='filename', name=file_title,
                                         year='', poster='', episodes=[])
                    if score_search_result(score, title, year=wanted_year, season=season,
                                           episode=episode, aliases=aliases) < 30:
                        # Unknown Latin translation or numeric episode labels
                        # may inherit an exact directory's identity. Known
                        # conflicting Chinese names/versions never do.
                        unknown_name = not re.search(r'[一-龥\uac00-\ud7af\u3040-\u30ff]', file_title)
                        from .search import trusted_initial_alias
                        alias_identity=trusted_initial_alias(title, path, year=wanted_year,season=season,episode=episode)
                        explicit_variant = re.search(r'(?i)\b(?:OVA|OAD|SP|Special|Movie|Anime|Live[ ._-]*Action)\b|\d', file_title)
                        numeric_episode = re.fullmatch(r'0*\d{1,4}', file_title)
                        if numeric_episode:
                            unknown_name = int(file_title) == episode
                            explicit_variant = False
                        parent_identity = any(trusted_parent(p) for p in parents)
                        conflicting_parent = any(re.search(r'[一-龥]', p) and not trusted_parent(p)
                                                 and not _is_structural_subdir(p, season) for p in identity_parents)
                        # A translated basename loses its title at the episode
                        # token, but its tail must still be technical metadata.
                        # Do not silently discard another work/adaptation/part.
                        safe_suffix = re.sub(
                            r'(?i)-(?!(?:Part\d*|Movie|OVA|OAD|SP|Special|Anime|Extended|Uncut|Remastered)$)[A-Za-z0-9]{2,14}$',
                            '', release_suffix)
                        safe_suffix = re.sub(r'(?i)(?<![A-Za-z0-9])(?:WEB[- ]?DL|WEBRIP|BLURAY|REMUX|2160p?|1080p?|720p?|4k|HDR\d*|HEVC|AVC|AAC|H\.?26[45]|X26[45]|DDP?\d?(?:\.\d)?)(?![A-Za-z0-9])', '', safe_suffix)
                        suffix_is_metadata = not safe_suffix.strip(' ._-()[]') or parent_identity
                        if not (alias_identity or unknown_name and not explicit_variant and parent_identity and not conflicting_parent and suffix_is_metadata):
                            continue
                        if numeric_episode:
                            # The exact parent and numeric leaf already prove
                            # this episode. Do not let the weak-name AI stage
                            # overwrite that deterministic context later.
                            confirmed_episode = episode
            video={'path':path,'name':item['file_name'],'size':item.get('size') or 0,'share':item,'media_type':'tv' if episode else 'movie'}
            if confirmed_episode is not None:
                video['_confirmed_episode'] = confirmed_episode
            videos.append(video)
        if not episode:
            features=[v for v in videos if v['size']>=350*1024**2]
            matched=[]
            for video in features:
                candidate=SearchResult(engine='panshare',source='filename',name=video['name'],year='',poster='',episodes=[])
                if score_search_result(candidate, title, season=0, episode=0, aliases=aliases) >= 30:
                    matched.append(video)
            if matched:
                videos=matched
            elif len(features)>1:
                raise TransferFailed('电影分享含多个无法确认身份的正片，拒绝按体积猜选')
        matches = self.match_episode_videos(videos,season,episode)
        if not selected_fid and (preferred_dir or preferred_tier) and matches:
            from .quality import video_quality_hint, video_rank
            from .season_preferences import dir_affinity, tier_preference_key
            matches = sorted(matches, key=lambda video: (
                dir_affinity(video.get('path') or video.get('relative_path') or video.get('file_name', ''), preferred_dir),
                tier_preference_key(video_quality_hint(video.get('share') or video,
                    relative_path=video.get('path') or video.get('relative_path', ''),
                    share_title=share_title).get('tier', 'unknown'), preferred_tier),
                video_rank(video)), reverse=True)
        return matches

    def _do_transfer(self, cat, title, season, episode, share_url, share_pwd='', *, variant='', selected_fid='',
                     _transfer_id=None, preferred_dir='', preferred_tier=''):
        """Save one selected video into a deterministic work/source directory.

        A durable save intent plus task ID prevents blind duplicate saves after a
        timeout/restart. Readback uses exact names inside this work's directory.
        No whole-package copying, filename prefix guesses or speculative sibling
        activation. Repeated requests reuse the saved leaf before any write.
        """
        import hashlib
        from .identity import Work
        work = Work(cat, title, season, episode, variant)
        if season > 0 and not selected_fid and not (preferred_dir or preferred_tier):
            try:
                from . import season_preferences
                from .panshare_matrix import canonical_share
                pref = season_preferences.get_season_preference(cat, title, season, variant=variant)
                if pref and not db.is_dead_source(pref.get('share_url', '')):
                    preferred_tier = pref.get('preferred_tier') or ''
                    if canonical_share(share_url) == pref.get('share_url'):
                        preferred_dir = pref.get('dir_prefix') or ''
            except Exception:
                preferred_dir = preferred_tier = ''
        self.ensure_ready()
        state_options = dict(work.options)
        if _transfer_id is not None:
            state_options["_transfer_id"] = _transfer_id
        previous = (db.get_transfer_by_id(_transfer_id) if _transfer_id is not None
                    else db.get_transfer(*work.args, **work.options))
        if previous and (previous["cat"],previous["title"],previous["season"],previous["episode"],previous["variant"]) != (*work.args,work.variant):
            raise ValueError("transfer id does not match the requested work")
        previous = dict(previous) if previous else {}
        if previous.get('save_started_at'):
            return self._resume_save(work, previous, _transfer_id=_transfer_id)
        tid = db.upsert_transfer(*work.args, **state_options, status='searching', share_url=share_url, share_pwd=share_pwd,
                                 pan_type='quark', error=None)
        phase = 'inspect_source'
        try:
            from .transfer_recovery import recovery_selection
            selected_fid = recovery_selection(work, tid, selected_fid)
            stoken, pwd_id, root_items = self.resolve_share(share_url)
            files = self.share_files(stoken, pwd_id, root_items, season=season if episode else None)
            search_title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
            episode_offset,aired=strm_manager.episode_context(work.cat,work.title,season,episode) if episode else (0,'')
            best = self.select_share_video(files, search_title, season, episode, aliases=aliases, variant=variant,
                selected_fid=selected_fid, episode_offset=episode_offset, aired=aired,
                preferred_dir=preferred_dir, preferred_tier=preferred_tier, share_title='')
            if not best or (not episode and best['size'] < 350 * 1024**2):
                raise TransferFailed('分享内没有匹配的正片或目标集')
            selected = best['share']
            _request_context.last_selected_video = best
            if config.QUARK_SCOUT_COOKIES:
                main_token, main_pwd, main_roots = self.resolve_share(share_url, account='main')
                main_parent = str(selected.get('parent_fid','0'))
                parent_items = main_roots if main_parent=='0' else self._share_page_all(main_token,main_pwd,main_parent)
                verified = [item for item in parent_items if str(item.get('fid'))==str(selected.get('fid'))
                            and item.get('file_name')==selected.get('file_name')
                            and int(item.get('size') or 0)==int(selected.get('size') or 0)]
                if len(verified)!=1: raise TransferFailed('主号无法确认已验源文件，停止保存')
                selected=dict(verified[0],parent_fid=main_parent,relative_path=selected.get('relative_path',''))
                stoken,pwd_id=main_token,main_pwd
            identity = repr((work.cat, work.title, season, episode, variant, pwd_id, selected.get('fid'))).encode()
            from .transfer_recovery import isolated_identity
            identity = isolated_identity(work, tid, identity)
            slot = config.QUARK_VOD_ROOT + '/vod_' + hashlib.sha256(identity).hexdigest()[:24]
            phase = 'prepare_target'
            self.ensure_vod_dir()
            if not self.storage.mkdir(slot):
                raise TransferFailed('远程存储后端未确认创建转存目录')
            fid = self._get_quark_fid(slot)
            if not fid:
                raise TransferFailed('无法确认转存目标目录')
            target = slot + '/' + selected['file_name']

            def existing():
                found = [f for f in self._quark_list_fid(fid) if not f['is_dir'] and f['name'] == selected['file_name']]
                if len(found) > 1:
                    raise TransferFailed('转存目录同名文件不唯一')
                if found and int(found[0].get('size') or 0) == int(selected.get('size') or 0):
                    return found[0]
                if found:
                    raise TransferFailed('已有同名文件大小不符，保留并停止自动覆盖')
                return None

            saved = existing()
            if not saved:
                official = self._official_writer()
                ok, _ = self._check_capacity(best['size'])
                if not ok:
                    raise TransferFailed('网盘剩余空间不足以保存所选视频')
                db.upsert_transfer(*work.args, **state_options,status='saving',save_target=target,save_started_at=db.now(),save_task_id=None,save_file_fid=None,file_size=best['size'])
                phase = 'submit_save'
                from .transfer_audit import record
                record(tid, phase, outcome='started')
                if official:
                    from .quark_official import OfficialQuarkError
                    try:
                        task_id, _ = official.save_as(
                            pwd_id=pwd_id,
                            stoken=stoken,
                            fid=selected['fid'],
                            # Cookie share_fid_token is not an OAuth file token.
                            # The official API permits omitting this field.
                            fid_token='',
                            to_pdir_fid=str(fid),
                        )
                    except OfficialQuarkError as exc:
                        record(tid, phase, outcome='unknown' if exc.uncertain else 'rejected', code=exc.code,
                               diagnostic=exc.diagnostic)
                        if exc.uncertain:
                            raise TransferNotReady('官方转存提交结果尚未确认，稍后重试时先核对目标目录') from exc
                        db.upsert_transfer(*work.args, **state_options,save_started_at=None,save_target=None,save_task_id=None,save_file_fid=None)
                        raise TransferFailed('官方转存请求被拒绝: ' + str(exc)[:180]) from exc
                    stored_task_id = self._official_task_id(task_id)
                    db.upsert_transfer(*work.args, **state_options,save_task_id=stored_task_id)
                    phase = 'query_task'
                    record(tid, phase, outcome='accepted')
                    self._wait_saved_task(stored_task_id)
                else:
                    payload = {'pwd_id':pwd_id,'stoken':stoken,'to_pdir_fid':str(fid),
                               'fid_list':[selected['fid']], 'fid_token_list':[selected.get('share_fid_token','')],
                               'pdir_fid':str(selected.get('parent_fid','0')), 'scene':'link'}
                    response = self._request(QUARK_SHARE_SAVE,payload=payload,method='POST',timeout=30)
                    if response.get('code') != 0:
                        db.upsert_transfer(*work.args, **state_options,save_started_at=None,save_target=None,save_task_id=None,save_file_fid=None)
                        raise TransferFailed('转存请求被拒绝: ' + str(response.get('code')))
                    task_id = (response.get('data') or {}).get('task_id')
                    if task_id:
                        db.upsert_transfer(*work.args, **state_options,save_task_id=str(task_id))
                    if task_id:
                        phase = 'query_task'
                        self._wait_saved_task(str(task_id))
                phase = 'verify_target'
                deadline = time.monotonic() + min(30, config.PROBE_VERIFY_TIMEOUT)
                while time.monotonic() < deadline:
                    saved = existing()
                    if saved:
                        break
                    time.sleep(1)
                if not saved:
                    raise TransferNotReady('任务已提交，目标视频尚未可见；稍后重试将只核对原任务')
            # A disguised filename may be corrected only after inspecting it.
            ext = os.path.splitext(saved['name'])[1].lower()
            if ext not in VIDEO_EXTS:
                if not saved.get("fid"):
                    raise TransferNotReady("转存文件身份尚未确认")
                db.upsert_transfer(*work.args, **state_options, status="saving", save_target=target,
                                   save_started_at=previous.get("save_started_at") or db.now(),
                                   save_file_fid=str(saved["fid"]), file_size=best["size"])
                try:
                    fixed = self.sniff_and_fix_file(saved, slot)
                except ConfirmedNonVideo:
                    self._discard_confirmed_nonvideo(work, dict(db.get_transfer_by_id(tid)), saved, slot, _transfer_id=_transfer_id)
                    raise
                if not fixed:
                    raise TransferNotReady("转存文件格式尚未确认，请稍后重试")
                target = fixed["path"]
            tid = db.complete_transfer(*work.args, target, best['size'], db.now()+config.KEEP_DAYS*86400, _staged=_transfer_id is not None, **state_options)
            from .transfer_audit import record
            record(tid, 'verify_target', outcome='saved')
            try:
                from .subtitles import queue_companions
                queue_companions(self,work,tid,files,selected,share_url,slot)
            except Exception as subtitle_error:
                print(f'[{config.SERVICE_NAME}] 外挂字幕暂缓: {type(subtitle_error).__name__}',flush=True)
            try:
                self.storage.refresh_path_tree(config.play_path(target))
            except Exception:
                pass
            return tid,target
        except Exception as exc:
            from .transfer_audit import record
            record(tid, phase, outcome='failed', code=getattr(exc, 'code', None), error_type=type(exc).__name__,
                   diagnostic=getattr(exc, 'diagnostic', None))
            if isinstance(exc, TransferTaskFailed):
                db.upsert_transfer(*work.args, **state_options,save_started_at=None,save_target=None,save_task_id=None,save_file_fid=None)
            db.upsert_transfer(*work.args, **state_options,status='failed',error=type(exc).__name__ + ': ' + str(exc)[:180])
            raise

    def _discard_confirmed_nonvideo(self, work, previous, item, slot, *, _transfer_id=None):
        """Terminal invalid media may fall back only after exact cleanup succeeds."""
        from . import cleanup
        state_options = dict(work.options)
        if _transfer_id is not None:
            state_options["_transfer_id"] = _transfer_id
        expected=config.QUARK_VOD_ROOT+'/vod_'
        if not slot.startswith(expected) or '/' in slot[len(config.QUARK_VOD_ROOT)+1:]:
            raise TransferNotReady('伪装文件槽位边界无法确认')
        slot_fid=self._get_quark_fid(slot)
        if not slot_fid:raise TransferNotReady('伪装文件目录身份无法确认')
        entries=self._quark_list_fid(slot_fid)
        if (len(entries)!=1 or entries[0].get('is_dir')
                or str(entries[0].get('fid'))!=str(item.get('fid'))):
            raise TransferNotReady('伪装文件槽位含未确认内容，需管理员核查')
        con=db._conn()
        refs=con.execute("SELECT id FROM transfers WHERE id<>? AND "
                         "(remote_path LIKE ? OR save_target LIKE ?)",
                         (previous.get('id',-1),slot+'/%',slot+'/%')).fetchall()
        if refs: raise TransferNotReady('伪装文件槽位仍有共享引用')
        if previous.get('id') and not cleanup._restore_all(previous,verbose=False):
            raise TransferNotReady('伪装文件入口恢复失败')
        self.delete_remote(slot)
        db.upsert_transfer(*work.args,**state_options,save_started_at=None,save_target=None,
                           save_task_id=None,save_file_fid=None,remote_path=None,status='failed',
                           error='分享内为非视频伪装文件')
        if previous.get('share_url'):
            db.mark_dead_source(previous['share_url'],'panshare','分享内为非视频伪装文件')

    # ── 删除 ──────────────────────────────────────────
    def delete_remote(self, remote_path):
        if not self.storage:
            raise TransferNotReady("未注入远程存储后端")
        if not self.storage.remove(remote_path):
            raise TransferFailed("远程存储后端未确认删除")
        return True
