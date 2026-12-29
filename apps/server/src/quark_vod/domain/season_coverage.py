"""Deterministic season, episode and programme labels for filenames and directories."""

from datetime import date
import os
import re
import unicodedata


CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def season_number(name):
    """从候选名称中提取季数；无季数标记返回 None。

    覆盖：第二季 / 第2季 / Season 2 / S02 / 2nd Season / 第四季 Part 2。
    注意：返回 None 表示「未标注季数」，通常视为第一季（由调用方决定）。
    """
    t = name or ""
    if len(season_ranges(t)) > 1:
        return None
    m = re.search(r"第\s*([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*季", t)
    if m:
        v = m.group(1)
        return parse_season_number(v)
    m = re.search(r"[Ss]eason\s*([0-9]{1,2})", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:^|[\s._\-\[\(（【「：])S([0-9]{1,2})(?:[E\s._\-\]\)（）【】「」：]|$)", t, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"([0-9]{1,2})(?:st|nd|rd|th)\s*Season", t, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def parse_season_number(token):
    token = (token or "").strip()
    if not token:
        return None
    if token.isdecimal():
        return int(token)
    if token in CN_NUM:
        return CN_NUM[token]
    if "十" in token:
        left, right = token.split("十", 1)
        return CN_NUM.get(left, 1) * 10 + CN_NUM.get(right, 0)
    return None


def season_coverage(name, core="", req_season=0):
    """Extract covered season numbers from single-season and multi-season pack names."""
    t = name or ""
    seasons = season_ranges(t)
    explicit = bool(seasons)

    # 1) Multi-season pack: 全五季 / 全5季 / 五季合集
    for m in re.finditer(r"(?:全\s*([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*季|([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*季合集)", t):
        val = parse_season_number(m.group(1) or m.group(2))
        if val and 1 <= val <= 30:
            seasons.update(range(1, val + 1))
            explicit = True

    # 2) Season ranges: 1-5季 / 1~4季 / 1 3 季 / 一 - 四季 / S01-S05
    for m in re.finditer(r"([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*[-~—至到\s]+\s*([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*季", t):
        a, b = parse_season_number(m.group(1)), parse_season_number(m.group(2))
        if a and b and 1 <= a <= b <= 30 and (b - a) <= 20:
            seasons.update(range(a, b + 1))
            explicit = True
    for m in re.finditer(r"(?i)(?:^|[\s._\-\[\(])S0*(\d{1,2})\s*[-~—至到]\s*S?0*(\d{1,2})(?=[\s._\-\]\)]|$)", t):
        a, b = int(m.group(1)), int(m.group(2))
        if 1 <= a <= b <= 30:
            seasons.update(range(a, b + 1))
            explicit = True

    # 3) Attached single season: 内附第一季 / 附第一季
    for m in re.finditer(r"(?:内?附)\s*第\s*([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*季", t):
        val = parse_season_number(m.group(1))
        if val and 1 <= val <= 30:
            seasons.add(val)
            explicit = True

    # 4) Explicit single season marker
    single = season_number(t)
    if single is not None:
        seasons.add(single)
        explicit = True

    # 5) Compact title+digit for requested season > 1 (e.g. 单身即地狱5 when req_season=5)
    if req_season > 1 and core and not core[-1].isdigit():
        if re.search(re.escape(core) + r"\s*" + str(req_season) + r"(?!\d)", t):
            seasons.add(req_season)
            explicit = True

    return (seasons if explicit else None)


def season_ranges(name):
    """Read ranges without mistaking their first season for a single season."""
    number = r'([0-9]{1,2}|[一二两三四五六七八九十]{1,3})'
    seasons = set()
    patterns = (
        r'第?\s*' + number + r'\s*季?\s*[-~～—至到]\s*第?\s*' + number + r'\s*季',
        r'(?i)(?<![a-z0-9])S0*(\d{1,2})\s*[-~～—至到]\s*S?0*(\d{1,2})(?!\d)',
    )
    for pattern in patterns:
        for match in re.finditer(pattern, name or ''):
            a, b = map(parse_season_number, match.groups())
            if a is not None and b is not None and 0 <= a <= b <= 30:
                seasons.update(range(a, b + 1))
    for match in re.finditer(r'(?:全\s*' + number + r'\s*季|' + number + r'\s*季合集)', name or ''):
        count = parse_season_number(match.group(1) or match.group(2))
        if count and 1 <= count <= 30:
            seasons.update(range(1, count + 1))
    return seasons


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


_KINDS = (
    ("preview", r"先导|预告|抢先看|试看"),
    ("special", r"直播|回看|回顾|会员专享|特别篇|特辑|纯享|彩蛋|陪看|衍生|番外"),
    ("behind", r"花絮|幕后|日记|岛民可见|加载中|未播|采访"),
    ("bonus", r"加更|加码|加长|会员版|PLUS版"),
)
_EXTRA_LABEL = re.compile(r"(?i)(?:" + "|".join(pattern for _, pattern in _KINDS) + r")")
MEDIA_TAGS = r"(?i)(?:[ ._\-（）()【】\[\]]|4k|1080p|2160p|HDR|SDR|HEVC|正片|完整版)*"


def segment(name, season):
    # Descriptive subtitles after the separator can mention other issues or
    # behind-the-scenes events without changing the programme format.
    label = re.split(r"[:：]", unicodedata.normalize("NFKC", name or ""), 1)[0]
    issue = variety_episode_label(label)
    kind = next((k for k, pattern in _KINDS if re.search(pattern, label, re.I)),
                "main" if season else "special")
    return {"issue": issue[0] if issue else None, "part": issue[1] if issue else "",
            "kind": kind}


def named_extra(filename, episode_title, season, aired_date):
    """Consume only the exact official programme label on a matching dated file."""
    dates = air_date_markers(filename)
    if not season or not aired_date or len(dates) != 1 or dates[0][1] != aired_date:
        return ""
    title = re.split(r"[:：]", episode_title or "", 1)[0].strip()
    if not title or not _EXTRA_LABEL.search(title):
        return ""
    if not variety_episode_label(title):
        return ""
    match = dates[0][0]
    stem = (filename[:match.start()] + filename[match.end():]).rsplit(".", 1)[0]
    if stem.count(title) != 1 or not re.fullmatch(MEDIA_TAGS, stem.replace(title, "")):
        return ""
    return title
