"""Shared, deterministic text normalization for work identity and search."""

import re
import unicodedata
from functools import lru_cache

from opencc import OpenCC

from quark_vod.domain.candidate_rules import sanitize_title


_ZERO_WIDTH = dict.fromkeys((0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0xFEFF), None)
_GLYPH_FIXES = str.maketrans({"亰": "京", "裏": "里", "説": "说", "髮": "发"})
_DECORATION_CONFLICT = re.compile(
    r"(?i)剧场版|真人版|电影版|动画版|美版|导演|剪辑|翻拍|重拍|删减|加长|番外|花絮|预告|特辑|幕后|"
    r"(?<![A-Za-z0-9])(?:OVA|OAD|SP|Special|Part[ ._-]*\d+|Season\s*\d+|S\d{1,2}|"
    r"Movie|Anime|Live[ ._-]*Action|Theatrical|Extended|Uncut|Unrated)(?![A-Za-z0-9])|"
    r"第\s*[0-9一二两三四五六七八九十]+\s*[部季]|(?<!\d)(?:19|20)\d{2}(?!\d)"
)
_DECORATION_TECH = re.compile(
    r"(?:4k|2k|2160p|1440p|1080p|720p|uhd|hdr10|hdr|杜比视界|杜比全景声|杜比音效|"
    r"高码率|高码版|高码|(?:24|25|30|50|60|120)(?:fps|帧)|原盘画质|原盘|无水印版|无水印|"
    r"官方中字|官方字幕|全集|完结|同步更新中|更新中|夸克|建议转存|建议保存|正片|超清|高清|"
    r"夸克网盘|网盘|高帧率|杜比|中字|中英双字|中英字幕|简繁|繁简|简中|繁中|"
    r"内封|内嵌|外挂|国语|粤语|双语|国粤双语|帧率版|蓝光|无损|臻彩|完整版)+"
)
_DECORATION_BLOCK = re.compile(
    r"\[([^\[\]]{1,80})\]|【([^【】]{1,80})】|\(([^()]{1,80})\)|（([^（）]{1,80})）"
)


@lru_cache(maxsize=4)
def _converter(direction):
    return OpenCC(direction)


@lru_cache(maxsize=8192)
def _normalize_cached(text, direction):
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    if text.isascii():
        return text
    text = _converter(direction).convert(text)
    if direction == "t2s":
        text = text.translate(_GLYPH_FIXES)
    return unicodedata.normalize("NFKC", text)


def normalize_title_text(value, *, direction="t2s"):
    """Apply NFKC, remove zero-width controls, convert Chinese glyphs, then fix variants."""
    if direction not in {"t2s", "s2t"}:
        raise ValueError("unsupported Chinese conversion direction")
    raw = str(value or "")
    if len(raw) <= 512:
        return _normalize_cached(raw, direction)
    text = unicodedata.normalize("NFKC", raw).translate(_ZERO_WIDTH)
    if text.isascii():
        return text
    text = _converter(direction).convert(text)
    if direction == "t2s":
        text = text.translate(_GLYPH_FIXES)
    return unicodedata.normalize("NFKC", text)


def _decoration_key(value):
    return "".join(char.casefold() for char in normalize_title_text(value) if char.isalnum())


def is_neutral_decoration(value):
    """Recognize a small allowlist of bracket labels that carry no work identity."""
    text = normalize_title_text(value).strip()
    key = _decoration_key(text)
    if not text or _DECORATION_CONFLICT.search(text) or _DECORATION_CONFLICT.search(key):
        return False
    if re.match(r"^(?:防走丢|防失联|公众号|关注)\s*", text):
        return True
    if re.fullmatch(r"更(?:至|新至)\s*[0-9一二两三四五六七八九十百]+\s*集?", text):
        return True
    return _DECORATION_TECH.fullmatch(key) is not None


def strip_neutral_decorations(value):
    """Remove only allowlisted leading/trailing bracket decorations."""
    text = normalize_title_text(value).strip()
    while True:
        changed = False
        for match in tuple(_DECORATION_BLOCK.finditer(text)):
            if match.start() != 0 and match.end() != len(text):
                continue
            label = next(group for group in match.groups() if group is not None)
            if is_neutral_decoration(label):
                text = (text[:match.start()] + " " + text[match.end():]).strip()
                changed = True
                break
        if not changed:
            return text


def is_low_information_alias(value):
    """Names that need independent year or season/episode evidence."""
    text = normalize_title_text(value).strip().casefold()
    compact = "".join(char for char in text if char.isalnum())
    if not compact:
        return True
    if compact.isdigit():
        return True
    if compact.isascii() and compact.isalpha() and len(compact) <= 3:
        return True
    words = text.split()
    if len(words) == 1 and words[0].isascii() and words[0].isalpha():
        return len(words[0]) <= 5 or words[0] in {
            "a", "an", "the", "it", "her", "him", "his", "our", "your", "one",
            "home", "love", "life", "story", "movie", "film", "show", "world",
            "man", "day", "time", "light", "dark", "secret", "return", "house",
            "last", "king", "queen", "heart", "city", "dream", "night", "family",
        }
    return False


def trusted_initial_alias(title, candidate, *, year=None, season=0, episode=0):
    """Abbreviation is auxiliary evidence: require exact year and SxxExx."""
    if not year or episode < 1:
        return False
    years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", candidate))
    markers = re.findall(r"(?i)(?<![A-Za-z0-9])S(\d{1,2})[ ._-]*E(?:P)?(\d{1,4})(?![A-Za-z0-9])", candidate)
    if years != {str(year)} or markers != [(str(int(season)).zfill(2), str(int(episode)).zfill(2))]:
        # Numeric padding is flexible; duplicate/conflicting markers are not.
        if years != {str(year)} or len(markers) != 1 or tuple(map(int, markers[0])) != (season, episode):
            return False
    core = sanitize_title(title)
    chinese = "".join(re.findall(r"[一-龥]", core))
    if len(chinese) < 2:
        return False
    try:
        from pypinyin import lazy_pinyin, Style
        initials = "".join(lazy_pinyin(chinese, style=Style.FIRST_LETTER)).upper()
    except ImportError:
        return False
    prefix = re.split(r"(?i)(?<![A-Za-z0-9])S\d{1,2}[ ._-]*E", candidate, maxsplit=1)[0]
    prefix = re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", "", prefix).strip(" ._-")
    return bool(re.fullmatch(re.escape(initials) + (r"(?:" + str(season) + r")?" if season > 1 else ""), prefix, re.I))
