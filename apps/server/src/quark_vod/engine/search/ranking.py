"""Candidate values, title/season evidence and scoring without search execution."""

import re
import unicodedata

from quark_vod.domain.candidate_rules import matches_kind, rank_scored_candidates, sanitize_title
from quark_vod.domain.identity import split_title
from quark_vod.domain.media_quality import quality_hint
from quark_vod.domain.season_coverage import (
    CN_NUM, parse_season_number as _parse_cn_or_int, season_coverage as _extract_season_coverage,
    season_number as _extract_season_from_name, season_ranges as _season_ranges,
)
from quark_vod.engine.matching.text_normalization import (
    is_low_information_alias, normalize_title_text, trusted_initial_alias,
)


class SearchResult:
    """统一的搜索结果。"""

    def __init__(self, engine, source, name, year, poster, episodes,
                 share_url=None, pan_type=None, media_type="", names=None, sources=None):
        self.engine = engine          # cms / panshare
        self.source = source          # 源站 key
        self.name = name
        self.year = year or ""
        self.poster = poster or ""
        self.episodes = episodes or []  # [(集号, 直链或分享链接)]
        self.share_url = share_url      # 网盘分享链接（panshare）
        self.names = names or [name]
        self.sources = sources or [source]
        self.pan_type = pan_type
        self.media_type = media_type or ""   # CMS type_name（国产剧/动作片/日韩动漫…）


ROMAN_NUM_MAP = {
    'Ⅰ': '1', 'Ⅱ': '2', 'Ⅲ': '3', 'Ⅳ': '4', 'Ⅴ': '5',
    'Ⅵ': '6', 'Ⅶ': '7', 'Ⅷ': '8', 'Ⅸ': '9', 'Ⅹ': '10',
}


def normalize_keyword(kw, *, direction="t2s"):
    """Normalize full-width/Unicode and standalone ASCII Roman numerals."""
    text = str(kw or "")
    for roman, number in ROMAN_NUM_MAP.items():
        text = text.replace(roman, number)
    text = normalize_title_text(text, direction=direction)
    romans = {"II": "2", "III": "3", "IV": "4", "V": "5",
              "VI": "6", "VII": "7", "VIII": "8", "IX": "9", "X": "10"}
    return re.sub(r"(?<![A-Za-z])(?:VIII|VII|III|VI|IV|IX|II|V|X)(?![A-Za-z])",
                  lambda match: romans[match.group()], text)


def rank_candidates(results, title, season=0, episode=0, cat='', *, aliases=()):
    scored = ((score_search_result(r, title, season=season, episode=episode, aliases=aliases), r)
              for r in results)
    return rank_scored_candidates(scored, cat, lambda name: quality_hint(name)['level'])


STOP_WORDS = {
    "the", "a", "an", "of", "and", "or", "to", "in", "on", "with", "for", "by", "at", "from",
    "season", "part", "ep", "episode", "movie", "animation", "tv", "hd", "4k", "1080p", "720p", "2160p",
    "web-dl", "edr", "hdr", "sdr", "全集", "精选", "国语", "粤语", "中字", "双字", "无删减", "剪辑版", "未删减", "完整版",
}

SERIES_MARKERS = [
    r"[（\(]?\s*\d+\s*集\s*[）\)]?",
    r"全\s*\d+\s*集",
    r"第\s*[0-9一二三四五六七八九十]+\s*[季部期集话]",
    r"[._\-\s]S0*\d+",
    r"[._\-\s]EP?0*\d+",
    r"短剧",
    r"连载",
    r"更新至",
]

TEMPLATE_NOISE_REGEX = re.compile(
    r"(?:全\s*\d+\s*集|[（(]\s*\d+\s*集\s*[）)]|剧情介绍|在线观看|免费观看|高清全集|"
    r"4K\s*[\[【]?臻彩[\]】]?|4K|2160[pP]|1080[pP]|720[pP]|UHD|HDR10\+|HDR10|HDR|SDR|"
    r"DOVI|DV|HQ|REMUX|BluRay|Blu-Ray|WEB-?DL|WEBRip|HEVC|H\.?265|H\.?264|x265|x264|"
    r"10bit|8bit|60fps|120fps|60帧版?|120帧版?|高帧率|iTunes|Netflix|高码率|高码|纯净|"
    r"杜比视界|杜比全景声|杜比环绕声|DTS\s*环绕声|全景声|环绕声|DTS|Atmos|AAC|DDP5\.1|蓝光原盘|蓝光|原盘|臻彩|超清|高清|"
    r"国英双语|国英音轨|国英|国粤双语|国粤|国语|粤语|简繁英|简中|繁中|韩语中字|日语中字|韩英字幕|"
    r"内封|内嵌|外挂字幕|外挂|双语字幕|中文字幕|官方中字|官中|中字|字幕|音轨|生肉|熟肉|"
    r"夸克网盘|迅雷下载|网盘下载|全集|完结|更至?\s*[\d.]+\s*[集期话]?|更新\s*[\d.]+\s*[集期话]?|第\d+集|"
    r"--.*|\s-\s.*$)",
    re.IGNORECASE
)

_LEADING_TAG_WORDS = (
    "标题", "名称", "片名", "剧名", "资源", "分享", "合集",
    "韩综", "国综", "日综", "综艺", "真人秀", "国产综艺",
    "电影", "剧集", "电视剧", "国剧", "国产剧", "韩剧", "日剧", "美剧", "英剧", "泰剧",
    "港剧", "台剧", "动漫", "国漫", "日漫", "动画", "番剧", "纪录片",
    "4K", "2160P", "1080P", "高码", "高码率", "完结", "全集", "更新", "连载", "夸克", "网盘",
)
_LEADING_BRACKET_RE = re.compile(
    r"^\s*(?:【(" + "|".join(_LEADING_TAG_WORDS) + r")】\s*[:：]?|\[(" + "|".join(_LEADING_TAG_WORDS) + r")\]\s*[:：]?|(" + "|".join(_LEADING_TAG_WORDS) + r")\s*[:：])\s*",
    re.IGNORECASE,
)
_NON_VIDEO_SPAM_RE = re.compile(
    r"(?:^\s*(?:头像|壁纸|电子书|有声书|剧本杀|漫画|小说)\s*[:：]|"
    r"幕后纪录片|系列头像|周边图片|"
    r"\.(?:txt|epub|pdf|mobi|azw3)\b|"
    r"有声剧|有声书|有声小说|多人有声|电子书|全本小说|原著小说|广播剧|TXT全集|txt小说|漫画全集)",
    re.IGNORECASE,
)


def _strip_leading_tags(text):
    """Strip known platform prefixes, category brackets, emojis and #hashtags without removing real title words."""
    s = (text or "").strip()
    while s:
        before = s
        while s and unicodedata.category(s[0]) in ("So", "Cf"):
            s = s[1:].lstrip()
        s = re.sub(r"^\s*#(?:[^\s#【\[]+?)(?=\s|$|#|【|\[)", "", s).lstrip()
        s = _LEADING_BRACKET_RE.sub("", s, count=1).lstrip()
        if s == before:
            break
    # Also drop standalone hashtag labels elsewhere inside the title string.
    s = re.sub(r"(?:^|\s)#(?:综艺|韩综|国综|电影|剧集|电视剧|国剧|韩剧|美剧|动漫|动画|纪录片|4K|夸克)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _strip_template_noise(text):
    return TEMPLATE_NOISE_REGEX.sub(" ", text or "").strip()


def _clean_title_text(text):
    return re.sub(r"[\s\.\-_:：~～!！?？\(\)\[\]（）【】\'\"`]+", "",
                  normalize_title_text(text)).lower()


# ── 合法片名限定后缀白名单（2026-10-20 全库校对新增）──
# 国产正片常在主片名后追加「限定语」以区分版本/篇章，这类后缀属于同一部作品；
# 而「恶人传记」「功夫旋风儿」这类把主片名当作词根另起新名的，才是真异名。
LEGAL_SUFFIX_TOKENS = [
    # 发行形态
    "剧版", "影版", "电影版", "电视剧版", "网络版", "电视版", "完整版", "未删减版",
    "导演剪辑版", "加长版", "精华版", "纯享版", "60帧", "120帧",
    "中配版", "英配版", "国配版", "日配版", "粤配版", "配音版", "原声版", "双语版",
    # 篇章 / 续作标识
    "篇", "部", "季", "章", "卷", "篇终章", "合集",
    # 画质/音轨/字幕规格（常见于盘搜/TG标题）
    "臻彩", "4k", "4K", "2160", "1080", "高清", "超清", "hd", "HD",
    "高码率", "高码", "杜比视界", "杜比全景声", "全景声", "杜比环绕声", "环绕声",
    "纯净", "高帧率", "内封", "内嵌", "外挂", "简繁英", "简中", "繁中",
    "中字", "音轨", "国英", "国粤", "国语", "粤语", "韩语", "日语",
    "生肉", "熟肉", "官中", "韩综", "综艺", "真人秀", "爱情", "悬疑", "喜剧",
    # 年份（《凡人修仙传2025》《繁花1990》）
]


def _is_legal_title_suffix(suffix):
    """判断片名主标题之后的后缀是否为「合法限定语」而非「另起新名」。

    合法示例（应判同一作品，85 分）：
      苍兰诀(剧版)      → suffix='剧版'     → 合法
      唐朝诡事录之长安   → suffix='之长安'   → 篇章地名，合法
      凡人修仙传2025     → suffix='2025'     → 年份，合法
      繁花1990          → suffix='1990'      → 年份，合法
      长相思第二季       → suffix='第二季'    → 季数，合法
    非法示例（应判不同作品，20 分）：
      恶人传记          → suffix='传记'      → 另起新名
      功夫旋风儿        → suffix='旋风儿'    → 另起新名
    """
    if not suffix:
        return True
    sfx = suffix.strip()

    # 1) 纯年份
    if re.fullmatch(r"(?:19|20)\d{2}", sfx):
        return True
    # 2) 纯季数（第二季/第2季/2/S02）
    if re.fullmatch(r"第?\s*[0-9一二三四五六七八九十]+\s*[季部]?", sfx):
        return True
    # 3) 篇章地名：「之长安」「之月升沧海」「外海风云」等
    if sfx.startswith("之"):
        return True
    # 4) 白名单词缀命中（画质规格/发行形态）
    low = sfx.lower()
    if any(tok.lower() in low for tok in LEGAL_SUFFIX_TOKENS):
        return True
    # 5) 括号包裹的限定语整体视为合法：(剧版)/(臻彩)/(2025)
    if re.fullmatch(r"[(（].{1,12}[)）]", sfx):
        return True
    return False


_RELEASE_MARKER = re.compile(r'(?:19\d{2}|20\d{2}|[0-9]{3,4}[pi]|[48]k|uhd|hdr\d*|'
                             r's\d{1,2}(?:e\d{1,4})?|ep?\d{1,4}|season|'
                             r'第\d{1,3}[季集]|全\d{1,3}集|remux|bluray|bdrip|webrip|webdl|web)')


def _matches_full_alias(name, alias, *, year="", season=0, episode=0, metadata_year=""):
    def words(text):
        normalized = normalize_title_text(text).casefold()
        normalized = re.sub(r"(?<=[a-z])['’](?=s\b)", '', normalized)
        return ''.join(c if unicodedata.category(c)[0] in 'LMN' else ' ' for c in normalized).split()

    target, actual = words(alias), words(name)
    if not target or actual[:len(target)] != target:
        return False
    tail = actual[len(target):]
    if tail and not _RELEASE_MARKER.fullmatch(tail[0]):
        return False
    if not is_low_information_alias(alias):
        return True
    years = set(re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", name or ""))
    if str(metadata_year or "").isdigit():
        years.add(str(metadata_year))
    if year and str(year) in years:
        return True
    if not season:
        return False
    text = normalize_title_text(name).casefold()
    evidence = []
    for pattern in (
        r"(?i)(?<![a-z0-9])s0*(\d{1,2})[ ._-]*e(?:p)?0*(\d{1,4})(?!\d)",
        r"(?i)season\s*(\d{1,2})\s*episode\s*(\d{1,4})",
    ):
        evidence.extend((int(match.group(1)), int(match.group(2)))
                        for match in re.finditer(pattern, text))
    evidence.extend(
        (_parse_cn_or_int(match.group(1)), _parse_cn_or_int(match.group(2)))
        for match in re.finditer(
            r"第\s*([0-9一二两三四五六七八九十]+)\s*季.*?第\s*([0-9一二两三四五六七八九十]+)\s*[集话話回]",
            text,
        )
    )
    if any(found_season == int(season) and
           (not episode or found_episode == int(episode))
           for found_season, found_episode in evidence if found_season is not None):
        return True
    return bool(not episode and re.search(
        rf"(?i)(?<![a-z0-9])s0*{int(season)}(?![a-z0-9])", text
    ))


def _strip_season_phrases(rn, core="", req_season=0):
    s = rn or ""
    s = re.sub(r"第\s*[0-9一二两三四五六七八九十]+\s*季", " ", s)
    s = re.sub(r"[Ss]eason\s*[0-9]{1,2}", " ", s)
    s = re.sub(r"[0-9]{1,2}(?:st|nd|rd|th)\s*Season", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"(?i)(?:^|[ ._-])S0*\d{1,2}(?:\s*[-~—至到]\s*S?0*\d{1,2})?(?=[ ._-]|$)", " ", s)
    s = re.sub(r"(?:[\[\【(（]?\s*(?:内?附|全)\s*[0-9一二两三四五六七八九十]+\s*(?:[-~—至到\s]+\s*[0-9一二两三四五六七八九十]+\s*)?季[\]】)）]?|[0-9一二两三四五六七八九十]+\s*[-~—至到\s]+\s*[0-9一二两三四五六七八九十]+\s*季(?:全集)?|[0-9一二两三四五六七八九十]+\s*季合集)", " ", s)
    if req_season > 1 and core and not core[-1].isdigit():
        s = re.sub(re.escape(core) + r"\s*" + str(req_season) + r"(?!\d)", core, s)
    return re.sub(r"\s+", " ", s).strip()


def score_search_result(r, title, year=None, season=0, episode=0, *, aliases=()):
    import copy
    year = year or split_title(title)[1]
    primary_key = _clean_title_text(sanitize_title(title))
    distinct_aliases = [
        alias for alias in aliases
        if alias and _clean_title_text(sanitize_title(alias)) != primary_key
    ]
    scores = []
    for raw_name in getattr(r, 'names', [r.name]):
        candidate = copy.copy(r)
        candidate.name = raw_name
        scores.append(_score_name(candidate, title, year, season, episode))
        scores.extend(_score_name(candidate, alias, year, season, episode, full_alias=True)
                      for alias in distinct_aliases)
        # Support slash-separated aliases in PanSou/TG titles (e.g. "哪吒2 / 哪吒之魔童闹海 (2025) 4K...")
        # while inheriting full-string year/season constraints to preserve anti-misrouting safety.
        if "/" in (raw_name or ""):
            stripped = _strip_leading_tags(raw_name)
            parts = [p.strip() for p in re.split(r"\s*/\s*", stripped) if p.strip()]
            if len(parts) > 1:
                full_years = re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", raw_name or "")
                want_y = year or (re.search(r"[(（](\d{4})[)）]\s*$", title or "") and re.search(r"[(（](\d{4})[)）]\s*$", title or "").group(1))
                covered = _extract_season_coverage(raw_name, normalize_keyword(sanitize_title(title)), int(season or 0)) if (season or episode) else None
                season_year_ok = bool(season > 1 and covered is not None and int(season) in covered)
                year_ok = True
                if want_y and str(want_y).isdigit() and not season_year_ok and full_years:
                    if all(int(y) != int(want_y) for y in full_years):
                        year_ok = False
                if year_ok and not _NON_VIDEO_SPAM_RE.search(raw_name or "") and "短剧" not in (raw_name or "") and "微短剧" not in (raw_name or ""):
                    if not (re.search(r"OAD|OVA|特别篇|番外篇|剧场版|总集篇|特典", raw_name or "", re.IGNORECASE) and not re.search(r"OAD|OVA|特别篇|番外篇|剧场版|总集篇|特典", title or "", re.IGNORECASE)):
                        spec_tail = ""
                        m_year_tail = re.search(r"([(（](?:19|20)\d{2}[)）].*)$", stripped)
                        if m_year_tail:
                            spec_tail = " " + m_year_tail.group(1)
                        for part in parts:
                            sub = copy.copy(r)
                            sub.name = part if re.search(r"(?:19|20)\d{2}", part) else (part + spec_tail).strip()
                            scores.append(_score_name(sub, title, year, season, episode))
                            scores.extend(_score_name(sub, alias, year, season, episode, full_alias=True)
                                          for alias in distinct_aliases)
    return max(scores, default=-1)


def _score_name(r, title, year=None, season=0, episode=0, *, full_alias=False):
    """计算搜索结果与目标标题的相关度得分。完全不相关或弱匹配返回 -1。"""
    core = normalize_keyword(sanitize_title(title))
    if not core:
        return -1
    raw_cand = normalize_keyword(sanitize_title(r.name or ""))
    if not raw_cand:
        return -1

    # 非视频垃圾词硬拦截（头像/壁纸/电子书/幕后纪录片）
    if _NON_VIDEO_SPAM_RE.search(raw_cand) and not _NON_VIDEO_SPAM_RE.search(core):
        return -1

    # ── 分季覆盖识别与年份豁免 ──
    covered_seasons = _extract_season_coverage(raw_cand, core, int(season or 0))
    season_year_allowed = bool(season > 1 and covered_seasons is not None and int(season) in covered_seasons)

    # ── 年份硬校验 ──
    want_year = None
    if year:
        want_year = str(year).strip()
    else:
        m_wy = re.search(r"[(（](\d{4})[)）]\s*$", title or "")
        if m_wy:
            want_year = m_wy.group(1)
    if want_year and want_year.isdigit() and not season_year_allowed:
        cand_years = re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", r.name or "")
        if cand_years:
            try:
                if all(int(y) != int(want_year) for y in cand_years):
                    return -1
            except ValueError:
                pass
        ry = str(getattr(r, "year", "") or "").strip()
        if ry.isdigit() and int(ry) != int(want_year):
            return -1

    # ── 影视类型硬隔离 ──
    mt = getattr(r, "media_type", "") or ""
    if mt:
        if mt.endswith("片") or "电影" in mt:
            is_movie_meta, is_tv_meta = True, False
        elif re.search(r"剧集|电视剧|剧$|动漫|动画|综艺|番", mt):
            is_movie_meta, is_tv_meta = False, True
        else:
            is_movie_meta = is_tv_meta = False
        want_tv = (season > 0 or episode > 0)
        if want_tv and is_movie_meta:
            return -1
        if (not want_tv) and is_tv_meta:
            return -1

    # ── 全时段短剧拦截（在剥离【短剧】前缀前执行！）──
    if "短剧" in raw_cand or "微短剧" in raw_cand:
        if "短剧" not in core and not re.search(r"\d{2,3}\s*集", core):
            return -1

    # 特别篇 / OAD / 番外 / 剧场版 隔离
    _sp_re = r"OAD|OVA|特别篇|番外篇|剧场版|总集篇|特典"
    if re.search(_sp_re, raw_cand, re.IGNORECASE):
        if not re.search(_sp_re, core, re.IGNORECASE) and not (season == 0 and episode > 0):
            return -1

    # 电影形态硬隔离
    is_movie = (season == 0 and episode == 0)
    if is_movie:
        for sm in SERIES_MARKERS:
            if re.search(sm, raw_cand, re.IGNORECASE) and not re.search(sm, core, re.IGNORECASE):
                return -1

    rn = _strip_leading_tags(raw_cand)

    # ── 分季硬隔离（支持单季及全五季/1-4季/附一-四季合集）──
    if season > 0 or episode > 0:
        req_season = int(season)
        if covered_seasons is not None:
            if req_season not in covered_seasons:
                return -1
            rn = _strip_season_phrases(rn, core, req_season)

    if full_alias:
        return 100.0 if _matches_full_alias(
            r.name, core, year=want_year, season=season, episode=episode,
            metadata_year=getattr(r, "year", ""),
        ) else -1

    # 剥离网页抓取模板噪音（如 "剧情介绍-"、"4K[臻彩]"、"高码率"、"杜比视界" 等）
    clean_core = _strip_template_noise(core)
    clean_rn = _strip_template_noise(rn)

    c_core = _clean_title_text(clean_core)
    c_rn = _clean_title_text(clean_rn)
    if not c_core or not c_rn:
        return -1

    zh_in_core = "".join(re.findall(r"[一-龥]+", clean_core))
    zh_in_rn = "".join(re.findall(r"[一-龥]+", clean_rn))

    # 清理盘搜/TG 常见重复标题（如 "单身即地狱 单身即地狱5..." -> "单身即地狱..."）
    if zh_in_core and len(zh_in_core) >= 2 and zh_in_rn.startswith(zh_in_core + zh_in_core):
        while zh_in_rn.startswith(zh_in_core + zh_in_core):
            zh_in_rn = zh_in_rn[len(zh_in_core):]

    # 前缀篡改双向硬拦截
    if zh_in_core and zh_in_rn:
        if zh_in_core != zh_in_rn and zh_in_core in zh_in_rn and not zh_in_rn.startswith(zh_in_core):
            return -1
        if zh_in_core != zh_in_rn and zh_in_rn in zh_in_core and not zh_in_core.startswith(zh_in_rn):
            return -1

    # Chinese character equality must not collapse numbered sequels (沙丘/沙丘2).
    if zh_in_core and zh_in_core == zh_in_rn:
        def sequel(text):
            text = re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", "", text)
            text = re.sub(r"(?i)2160p?|1080p?|720p?|4k|s\d+e?\d*|第\s*\d+\s*[季集]|全\s*\d+\s*集", "", text)
            match = re.search(r"[一-龥]\s*([1-9]\d?)(?!\d)", text)
            return int(match.group(1)) if match else None
        cand_seq = sequel(clean_rn)
        core_seq = sequel(clean_core)
        if core_seq != cand_seq:
            if not (season > 1 and core_seq is None and cand_seq == int(season)):
                return -1

    # 1. 严格相等或纯中文核心完全一致
    if c_core == c_rn or (zh_in_core and zh_in_core == zh_in_rn):
        s = 100.0
    else:
        # 2. 提取主标题（剔除副标题 ～、: 等）
        main_title = re.split(r"[\s~～:：\-—_]+", clean_core)[0].strip()
        c_main = _clean_title_text(main_title)

        # 若 r_name 以 c_main 前缀匹配（例如 "功夫.Kung.Fu.Hustle.2004..."），符合高质量电影资源命名
        if c_main and (c_main == c_rn or c_rn.startswith(c_main)):
            if zh_in_core and zh_in_rn and zh_in_rn != zh_in_core and len(zh_in_rn) > len(zh_in_core):
                # 2026-10-20 分级制：不再一刀切判 20 分。
                # 国产正片名常带【合法限定后缀】，与真正的异名作品混在一起无法用长度区分，
                # 故拆成白名单/黑名单两级：
                #   白名单（合法限定）→ 85 分：如 苍兰诀(剧版)、唐朝诡事录之长安、凡人修仙传2025
                #   黑名单（真异名）  → 20 分：如 恶人传记、功夫旋风儿、功夫女足
                suffix = zh_in_rn[len(zh_in_core):] if zh_in_rn.startswith(zh_in_core) else ""
                if _is_legal_title_suffix(suffix):
                    s = 85.0
                else:
                    s = 20.0
            else:
                s = 85.0
        elif zh_in_core and zh_in_rn and zh_in_core == zh_in_rn:
            s = 80.0
        elif c_main and c_main in c_rn:
            # 只有在非前缀匹配时，严格限制中文长度比率，杜绝短词被泛词短剧/综艺弱命中
            ratio_zh = len(zh_in_core) / len(zh_in_rn) if zh_in_rn else 0
            if ratio_zh >= 0.4:
                s = 50.0 + ratio_zh * 30.0
            else:
                return -1
        # 3. 互相为子串
        elif c_core in c_rn:
            ratio = len(c_core) / len(c_rn)
            # 2026-10-20：子串命中且长度占比过低（如「功夫」命中「功夫女足之外星人篇」）
            # 属于不同作品，必须低于 30 分门槛，杜绝同名不同片串播。
            s = (60.0 + ratio * 20.0) if ratio >= 0.5 else 20.0
        elif c_rn in c_core:
            ratio = len(c_rn) / len(c_core)
            if ratio >= 0.4:
                s = 50.0 + ratio * 20.0
            else:
                return -1
        else:
            # 4. 中文核心词命中校验（严禁仅靠英文停用词如 THE 弱匹配）
            zh_words = [w for w in re.findall(r"[一-龥]{2,}", core) if w not in STOP_WORDS]
            en_words = [w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", core) if w.lower() not in STOP_WORDS]
            if zh_words:
                matched_zh = [w for w in zh_words if _clean_title_text(w) in c_rn]
                if not matched_zh:
                    return -1
                total_zh_len = sum(len(w) for w in zh_words)
                matched_zh_len = sum(len(w) for w in matched_zh)
                if matched_zh_len / total_zh_len < 0.4:
                    return -1
                s = 30.0 + (matched_zh_len / total_zh_len) * 20.0
            elif en_words:
                matched_en = [w for w in en_words if w in c_rn]
                if not matched_en:
                    return -1
                total_en_len = sum(len(w) for w in en_words)
                matched_en_len = sum(len(w) for w in matched_en)
                if matched_en_len / total_en_len < 0.5:
                    return -1
                s = 30.0 + (matched_en_len / total_en_len) * 20.0
            else:
                return -1

    if year and str(year) == str(getattr(r, "year", "")):
        s += 30.0
    s += min(len(getattr(r, "episodes", ()) or ()), 50) / 100.0
    return s
