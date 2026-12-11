"""Shared transfer exceptions, budgets, media helpers and bounded inventory cache."""

import re
import threading
from collections import OrderedDict
from . import config

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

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
    """网盘未授权或写能力未就绪。"""


class TransferTaskFailed(Exception):
    """The official task explicitly reported a terminal failure."""


class TransferNeedsReview(TransferNotReady):
    """An unidentifiable submission needs an explicit administrator decision."""


class TransferFailed(Exception):
    """转存过程失败。"""


class SaveRejected(TransferFailed):
    """The provider proved that the submission was not accepted."""


class ConfirmedNonVideo(TransferFailed):
    """A successful bounded read proved the saved object is not a video."""

