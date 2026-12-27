"""Single authoritative deterministic episode parser shared with AI classification."""
import os
import re
from datetime import date

# A date is compact or has both separators. A single separator followed by
# resolution metadata (2026.2160p) must not become an invalid month/day.
_AIR_DATE_RE = re.compile(
    r"(?<!\d)(?P<year>(?:19|20)\d{2})(?P<separator>[._-])?"
    r"(?P<month>\d{2})(?(separator)[._-])(?P<day>\d{2})(?!\d)")
_VARIETY_RE = re.compile(
    r"第\s*([0-9零〇一二两三四五六七八九十百]{1,6})\s*期"
    r"\s*(?:[（(]?\s*([上中下])(?:半)?(?:集|篇|部)?\s*[）)]?)?")


def _parse_cn_number(raw):
    """Parse Arabic or standard Chinese numeral into 1..10000, or return None."""
    if not raw:
        return None
    if raw.isdecimal():
        number = int(raw)
    elif re.fullmatch(
        r'(?:[一二两三四五六七八九]百(?:[零〇][一二三四五六七八九]|'
        r'[一二两三四五六七八九]十[一二三四五六七八九]?)?|'
        r'[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])',
        raw,
    ):
        digits = dict(zip('零〇一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
        number = current = 0
        for char in raw:
            if char in digits:
                current = digits[char]
            else:
                number += (current or 1) * {'十': 10, '百': 100}[char]
                current = 0
        number += current
    else:
        return None
    return number if 0 < number <= 10000 else None


def air_date_markers(text):
    """Return date spans with validated YYYYMMDD values; invalid dates stay explicit."""
    result = []
    for match in _AIR_DATE_RE.finditer(text):
        # Compact release year + height (e.g. 20261080p, 20262160p) is resolution, not calendar date.
        if (
            not match['separator']
            and (match['month'] + match['day']) in {'1080', '1440', '2160'}
            and text[match.end():match.end() + 1] in ('p', 'P', 'i', 'I')
        ):
            continue
        try:
            value = date(int(match['year']), int(match['month']), int(match['day'])).strftime('%Y%m%d')
        except ValueError:
            value = ''
        result.append((match, value))
    return result


def variety_episode_label(text):
    """A programme's issue/part is not its TMDB episode number."""
    matches = list(_VARIETY_RE.finditer(text or ''))
    if len(matches) != 1:
        return None
    match = matches[0]
    number = _parse_cn_number(match.group(1))
    if number is None or re.match(r'\s*[上中下]', text[match.end():]):
        return None
    return number, match.group(2) or ''


def has_variety_label(text):
    return bool(_VARIETY_RE.search(text))


def replace_variety_label(text, marker):
    return _VARIETY_RE.sub(lambda _: marker, text, count=1)

_NOISE_RE = re.compile(
    r"(2160[pP]|1080[pP]|720[pP]|576[pP]|480[pP]|4[kK]|[hH]\.?26[45]|[xX]26[45]|hev[cs]|avc|"
    r"(?<!\d)(?:19|20)\d{2}(?!\d)|"
    r"[dD][dD][pP]?\s?\d(?:\.\d|\s\d)?|"
    r"(?:aac|ac3|eac3|truehd|dts(?:-?hd)?|flac|atmos)\s?\d(?:\.\d|\s\d)?|"
    # Do not treat digits inside explicit episode labels such as E5/E05
    # as an audio channel suffix in E5.1 or E05.1080p.
    r"(?<![A-Za-z0-9])[57]\.1(?!\d)|"
    r"\d{2,3}\s?[fF][pP][sS]|"
    r"8bit|10bit|12bit|"
    r"hdr1[04][pP]?|dv|hdr|dolby\s?vision|sdr|"
    r"web-dl|webrip|bluray|blu-ray|remux|bdrip|hdrip|"
    r"bd|hd|nf|amzn|\bit\b|ma|chte|cht|chs|"
    r"\bd\d+(?=\s+\d))",
    re.IGNORECASE)

# B2 步残留兜底：与 transfer.extract_episode_num 第二段清洗保持一致
_RESIDUE_RE = re.compile(
    r"(?<![A-Za-z0-9])[hH](?:\.\s*)?26[45](?![0-9])|"
    r"(?<![A-Za-z0-9])(?:2160|1080|720|576|480)(?![pP0-9])|"
    r"(?<![A-Za-z0-9])\d{2,3}[fF][pP][sS]|"
    r"(?<![A-Za-z0-9])[hH][dD][rR]1[04][pP]?",
    re.IGNORECASE)

# 集数恰为年份形态（S01E2010 / S01E1910）——清洗层会误剥，需交 AI 复核
_S_YEARLIKE_RE = re.compile(r"(?:[._\-\s]|^)S0*\d+E0*(?:19|20)\d{2}(?!\d)", re.IGNORECASE)

# 规则 D 的宽松模式（5 组）；命中即判为 weak
_WEAK_PATTERNS = (
    r"(?:^|[-_—\s])0*(\d{1,4})(?:[xXvV]\d*|[-_—\[\]\(\)\.\s]|$)",
    r"(?:[-_—]\s*)0*(\d{1,4})(?:\s*[-_—\[\]\(\)\.]|\s*$)",
    r"(?:\[|\()0*(\d{1,4})(?:\]|\))",
    r"(?:^|\s+)0*(\d{1,4})(?:\s+|$)",
    r"(?:[._\-\s]|^)0*(\d{1,4})$",
)


def _clean_stem(path_or_name):
    name = os.path.basename(path_or_name)
    stem, _ = os.path.splitext(name)
    return stem


def classify_by_rules(path_or_name, season=1):
    """按规则给文件名分级。

    返回 (episode_or_None, tier)：
      (集数, 'strong')  规则 A/B(季号相符)/C 命中 —— 硬证据，AI 无权改写
      (None, 'conflict') 规则 B 季号冲突 —— 跨季隔离，AI 无权改写
      (集数, 'weak')    规则 D 宽松匹配命中 —— 可疑，送 AI 复核
      (None, 'none')    完全未命中 —— 送 AI 确认是否为真实集数
    """
    return classify_stem(_clean_stem(path_or_name), season)


def classify_stem(stem, season=1):
    """Classify a release label without treating its final dotted field as an extension."""

    # ── 强证据必须在清洗前判定：清洗会剥掉年月，但 S04E37 不受影响 ──
    #
    # 2026-11-13 补充：_NOISE_RE 里无边界保护的 `19\d\d|20\d\d` 会在
    #   「集数恰好是年份形态」时误伤集数——`某剧.S01E2010.mkv` 被清洗成
    #   `S01E10`，规则退回 None，播放时提示「未找到对应集数」。
    #   此类命名在此处用【未清洗的原始 stem】预判强证据，仅用于 tier 分级，
    #   不改动 transfer.extract_episode_num 的任何既有行为。
    if _S_YEARLIKE_RE.search(stem):
        return None, "weak"   # 交 AI 复核，由模型从原始文件名读出真实集数

    # Mask the whole calendar date before numeric fallbacks: dotted dates
    # otherwise turn their month/day into fictitious episode numbers.
    stem = _AIR_DATE_RE.sub(' ', stem)
    clean = _NOISE_RE.sub(" ", stem)

    # 规则 A：显式目标季 S{season}E{ep}
    # 注意：此处刻意采用与 transfer.extract_episode_num 完全相同的正则与优先级——
    #   ① 前后断言用 (?:[._\-\s]|$) ，因此 "S04E37 - 标题" 这类「集数后接空格」
    #      在现有规则里同样匹配不到（它最终落到规则 B 被季号冲突判 None）。
    #      name_parser 是旁路兜底，必须与主路径口径一致，不得擅自「修好」主路径。
    #   ② transfer 已先判规则 D 再判 A/B（见红线 8），故 "4K_HDR_60" 在现有规则
    #      里仍返回 60。这些已知缺口正是 AI 兜底要覆盖的对象。
    m = re.search(rf"(?:[._\-\s]|^)S0*{season}E0*(\d+)(?:[._\-\s]|$)", clean, re.IGNORECASE)
    if m:
        return int(m.group(1)), "strong"

    # 规则 B：任意季 SxEy —— 季号不符即冲突，绝不交给 AI
    m_any_s = re.search(r"(?:[._\-\s]|^)S0*(\d+)E0*(\d+)(?:[._\-\s]|$)", clean, re.IGNORECASE)
    if m_any_s:
        s_found, ep_found = int(m_any_s.group(1)), int(m_any_s.group(2))
        if season == 0 or s_found == season:
            return ep_found, "strong"
        return None, "conflict"

    if _VARIETY_RE.search(stem):
        return None, "none"

    # B2 残留兜底后再判 C/D
    clean = _RESIDUE_RE.sub(" ", clean)
    clean = re.sub(r"[_\-\.\s]+", " ", clean).strip()

    # 规则 C：第xx集 / 第xx话 / EPxx / 中文数字第N集 —— 强证据
    for pat in (r"(?:第|EP|E)\s*0*(\d+)\s*(?:集|话|回|v\d+)?",
                r"0*(\d+)\s*(?:集|话|回)"):
        m = re.search(pat, clean, re.IGNORECASE)
        if m:
            return int(m.group(1)), "strong"
    m_cn = re.search(r"第\s*([一二两三四五六七八九十百零〇]{1,6})\s*[集话話回]", clean)
    if m_cn:
        cn_val = _parse_cn_number(m_cn.group(1))
        if cn_val and cn_val <= 2500:
            return cn_val, "strong"

    # 规则 D：宽松匹配 —— 这是事故来源，标记 weak 交由 AI 复核
    for pat in _WEAK_PATTERNS:
        m = re.search(pat, clean, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 2500:
                return val, "weak"

    return None, "none"


def extract_episode_num(name, season=1):
    return classify_by_rules(name, season)[0]
