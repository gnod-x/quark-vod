"""Shared transfer exceptions, budgets, media helpers and bounded inventory cache."""

import re
import threading
import unicodedata
from collections import OrderedDict
from quark_vod.engine.matching.text_normalization import strip_neutral_decorations
from quark_vod.infrastructure.config import config

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

VIDEO_EXTS = {".mp4", ".mkv", ".ts", ".m2ts", ".avi", ".mov", ".flv", ".wmv"}
# 规避审查的伪装后缀（"" 表示无后缀），与 sniff_and_fix_file 的兜底扶正口径保持一致
DISGUISE_EXTS = {".mkv1", ".mp41", ".mov1", ".bin", ".dat", ""}
REJECTED_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".iso", ".pdf", ".epub",
                 ".txt", ".apk", ".exe", ".dmg", ".flac", ".mp3", ".wav"}
SUBTITLE_EXTS = {".ass", ".ssa", ".srt"}
DISGUISE_MIN_SIZE = 200 * 1024 * 1024


def pending_save(record):
    """A completed object's standalone fid is evidence, not an outstanding write."""
    if not record:
        return False
    row = dict(record)
    return bool(
        row.get("status") == "saving"
        or row.get("save_started_at")
        or row.get("save_target")
        or row.get("save_task_id")
        or (row.get("status") not in {"done", "cleaned"} and row.get("save_file_fid"))
    )


def incomplete_save(record):
    """A save trace without a start time cannot be safely replayed."""
    if not pending_save(record):
        return False
    started = dict(record).get("save_started_at")
    return type(started) is not int or started <= 0


def is_candidate_video(name, size=0):
    """Allow known containers and large disguised candidates, excluding archives and audio."""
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


_STRUCTURAL_GROUP_RE = re.compile(
    r'(?i)(?:\[|\【)[^\]】]{1,40}?(?:字幕组|字幕組|压制组|壓制組|译制组|譯制組|fansub|sub)'
    r'[^\]】]*(?:\]|\】)|\[(?:ANi|LoliHouse|Sakurato|KitaujiSub|Kitauji|Moozzi2?|Nekomoe|VCB-Studio|NC-Raws|SweetSub|MMSUB)\]'
)
_STRUCTURAL_TECH_RE = re.compile(
    r'(?i)'
    r'4k|2k|2160[pi]?|1440[pi]?|1080[pi]?|720[pi]?|576[pi]?|480[pi]?|'
    r'uhd|fhd|hdr\s*vivid|hdr10\+?|hdr|vivid|cuva|edr|dovi|dv|sdr|hq|hfr|max|'
    r'remux|web[- .]?dl|web[- .]?rip|blu[- .]?ray|bluray|bdrip|hdrip|'
    r'h\.?26[45]|x26[45]|hevc|avc|10bit|8bit|12bit|(?:\d{2,3})\s*(?:fps|帧(?:率版?)?)|'
    r'dts(?:[- .]?hd)?(?:[- .]?ma)?(?:\s*\d(?:\.\d)?)?|'
    r'truehd(?:\s*\d(?:\.\d)?)?|ddp?(?:\s*\d(?:\.\d)?)?|eac3|ac3|aac(?:\s*\d(?:\.\d)?)?|flac(?:\s*\d(?:\.\d)?)?|av3a(?:\s*\d(?:\.\d)?)?|atmos|'
    r'高码率|高码版|高码|臻彩|超清|高清完整版|高清|蓝光|原盘画质|原盘|画质|源码|无损|纯净版|完整版|最新|无水印版?|'
    r'资源防失联|资源防走丢|防失联|防走丢|'
    r'杜比视界|杜比全景声|杜比音效|杜比|'
    r'官方中字|官方|官中|繁转简|简体内嵌|繁体内嵌|简繁内封字幕|简繁内嵌字幕|简日内嵌|简日双语|'
    r'中文字幕|国英双音轨|国粤双语|中英双字|中英字幕|中英|简繁|繁简|简中|繁中|简日|繁日|'
    r'中字|中文|国语|粤语|日语|英语|韩语|泰语|双语|内封|内嵌|外挂|生肉|熟肉|正片|'
    r'\d+\s*集全集?|全\s*\d+\s*集|共\s*\d+\s*集|全集|合集|完结|(?:同步)?更新中|更(?:新)?至?\s*\d+\s*集?|'
    r'\b\d{2,3}\s*[-~～—至到]\s*\d{2,3}\s*集?\b|'
    r'(?:^|[/\s【\[])(?:资源|视频|Fin)(?=$|[/\s\]】])'
)


def _is_structural_subdir(parent, season):
    """Only a fully consumed structural label may inherit a work identity."""
    from quark_vod.engine.search.search import _extract_season_coverage
    cleaned_parent = strip_neutral_decorations(
        re.sub(r'[\u200b-\u200f\ufeff]+', '', unicodedata.normalize('NFKC', parent or ''))
    )
    if re.search(
        r'(?i)剧场版|真人版|电影版|动画版|美版|翻拍|重拍|导演|剪辑|删减|加长|番外|花絮|预告|特辑|'
        r'(?<![A-Za-z0-9])(?:OVA|OAD|SP|Special|Part\s*\d+|Director.?s?.?Cut|'
        r'Theatrical|Extended|Uncut|Unrated|Movie|Anime|Live[ ._-]*Action)(?![A-Za-z0-9])|'
        r'第\s*[0-9一二两三四五六七八九十]+\s*部', cleaned_parent,
    ):
        return False
    if season != 0 and _EXTRAS_RE.search(cleaned_parent):
        return False
    coverage = _extract_season_coverage(cleaned_parent)
    if coverage is not None and season not in coverage:
        return False
    text = cleaned_parent
    note = re.fullmatch(r'(?i)((?:S\d{1,2}|Season\s*\d{1,2}|第\s*[0-9一二两三四五六七八九十]{1,3}\s*季)\s*)[（(]([^（）()]*)[）)]', cleaned_parent)
    if note and _extract_season_coverage(note.group(1)) == {season}:
        contents = note.group(2)
        conflict = re.search(r'(?i)番外|花絮|预告|特辑|幕后|电影|剧场版|真人版|OVA|OAD|SP|Movie|Anime', contents)
        covered = _extract_season_coverage(contents)
        if conflict or covered is not None and covered != {season}:
            return False
        safe_note = re.fullmatch(
            r'(?i)\d{1,4}|持续更新|complete|completed|(?:[01]?\d|2[0-3])点后?上传',
            contents.strip(),
        )
        if not safe_note and not _is_structural_subdir(contents, season):
            return False
        text = note.group(1)
    has_group = bool(_STRUCTURAL_GROUP_RE.search(text))
    if has_group:
        text = _STRUCTURAL_GROUP_RE.sub('', text)
        text = re.sub(r'(?i)\b[a-z0-9-]{2,20}\.(?:fun|top|xyz|club|org|cc)\b', '', text)
    number = r'[0-9一二两三四五六七八九十]{1,3}'
    text = re.sub(r'(?i)(?<![a-z0-9])S\d{1,2}(?:\s*[-~～—至到]\s*S?\d{1,2})?|Season\s*\d{1,2}', '', text)
    text = re.sub(r'第?\s*' + number + r'\s*季?\s*[-~～—至到]\s*第?\s*' + number + r'\s*季|第\s*' + number + r'\s*季|全\s*' + number + r'\s*季|' + number + r'\s*季合集', '', text)
    text = _STRUCTURAL_TECH_RE.sub('', text)
    text = re.sub(
        r'(?<![0-9.])(\d{1,3})\s*[-~～—至到]\s*(\d{1,4})(?:\s*集)?(?![0-9.])',
        lambda m: ' ' if int(m.group(2)) >= 10 and int(m.group(2)) > int(m.group(1)) else m.group(0),
        text,
    )
    return not text.strip(' ._-()[]（）【】「」：&+/')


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

