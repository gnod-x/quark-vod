"""One deterministic source identity engine for inspection, audit and cloud save.

Names are evidence, never authority to write. This module does no network or I/O.
The caller retains the original file objects and all cloud save/locking protocols.
"""
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import os
import re
import threading
import unicodedata

from quark_vod.engine.matching import release_tokens
from quark_vod.engine.matching.text_normalization import (
    is_low_information_alias,
    normalize_title_text,
    strip_neutral_decorations,
)

PARSER_VERSION = 4
_INDEX_LOCK = threading.RLock()
_INDEXES = OrderedDict()
_MAX_INDEXES = 8
_MOVIE_TRAILER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:trailers?\d*|teasers?\d*|promos?\d*|previews?\d*"
    r"|featurettes?|pv\d*|cm\d*)(?![A-Za-z0-9])"
    r"|(?:官方|终极|先导|定档|首支|最新|国际版?|中文版?|剧场版?)?预告片?"
    r"|宣传片|花絮|特辑|幕后|片花|彩蛋"
)


@lru_cache(maxsize=4096)
def _is_movie_trailer_cached(path, names):
    norm_names = sorted(
        (normalize_identity_text(name) for name in names if name),
        key=len, reverse=True,
    )
    name_patterns = []
    for name in norm_names:
        parts = [re.escape(part) for part in re.split(r'[\s._\-:：]+', name.strip()) if part]
        if parts:
            name_patterns.append(re.compile(r'[\s._\-:：]+'.join(parts), re.I))
    for segment in (path or '').split('/'):
        if not segment:
            continue
        text = normalize_identity_text(os.path.splitext(segment)[0])
        for pat in name_patterns:
            text = pat.sub(' ', text)
        if _MOVIE_TRAILER_RE.search(text):
            return True
    return False


def _is_movie_trailer(path, context):
    return _is_movie_trailer_cached(path, context.names)
_ZERO_WIDTH_RE = re.compile(r'[\u200b\u200c\u200d\u200e\u200f\ufeff]+')
_GLYPH_PAIRS = (
    ('愛', '爱'), ('戀', '恋'), ('傳', '传'), ('宮', '宫'), ('後', '后'),
    ('兩', '两'), ('亰', '京'), ('劇', '剧'), ('場', '场'), ('國', '国'),
    ('風', '风'), ('雲', '云'), ('萬', '万'), ('與', '与'), ('長', '长'),
    ('書', '书'), ('夢', '梦'), ('紅', '红'), ('歲', '岁'), ('戰', '战'),
    ('龍', '龙'), ('劍', '剑'), ('聖', '圣'), ('無', '无'), ('這', '这'),
    ('來', '来'), ('時', '时'), ('見', '见'), ('門', '门'), ('開', '开'),
    ('關', '关'), ('電', '电'), ('視', '视'), ('語', '语'), ('樂', '乐'),
    ('聲', '声'), ('實', '实'), ('體', '体'), ('學', '学'), ('會', '会'),
    ('動', '动'), ('畫', '画'), ('話', '话'), ('雙', '双'), ('單', '单'),
    ('號', '号'), ('題', '题'), ('經', '经'), ('記', '记'), ('錄', '录'),
    ('總', '总'), ('結', '结'), ('終', '终'), ('續', '续'), ('飛', '飞'),
    ('機', '机'), ('車', '车'), ('馬', '马'), ('鳥', '鸟'), ('魚', '鱼'),
    ('說', '说'), ('説', '说'), ('導', '导'), ('獸', '兽'), ('嬰', '婴'),
    ('兒', '儿'), ('屍', '尸'), ('輕', '轻'), ('鄰', '邻'), ('妳', '你'),
    ('盡', '尽'), ('頭', '头'), ('尋', '寻'), ('閑', '闲'), ('謹', '谨'),
    ('製', '制'), ('裡', '里'), ('裏', '里'), ('發', '发'), ('點', '点'),
    ('為', '为'), ('們', '们'), ('個', '个'), ('從', '从'), ('進', '进'),
    ('對', '对'), ('還', '还'), ('過', '过'), ('當', '当'), ('讓', '让'),
    ('給', '给'), ('將', '将'), ('師', '师'), ('親', '亲'), ('殺', '杀'),
    ('變', '变'), ('異', '异'), ('惡', '恶'), ('靈', '灵'), ('歸', '归'),
    ('離', '离'), ('陰', '阴'), ('陽', '阳'), ('間', '间'), ('難', '难'),
    ('舊', '旧'), ('邊', '边'), ('遠', '远'), ('塵', '尘'), ('滅', '灭'),
    ('絕', '绝'), ('網', '网'), ('監', '监'), ('獄', '狱'), ('襲', '袭'),
    ('擊', '击'), ('選', '选'), ('擇', '择'), ('昇', '升'), ('晉', '晋'),
    ('寫', '写'), ('歷', '历'), ('氣', '气'), ('業', '业'), ('義', '义'),
    ('藝', '艺'), ('鐵', '铁'), ('銀', '银'), ('鎮', '镇'), ('鳳', '凤'),
    ('鶴', '鹤'), ('獅', '狮'), ('貓', '猫'), ('豬', '猪'), ('雞', '鸡'),
    ('寶', '宝'), ('貝', '贝'), ('財', '财'), ('貧', '贫'), ('貴', '贵'),
    ('買', '买'), ('賣', '卖'), ('賞', '赏'), ('賜', '赐'), ('贏', '赢'),
    ('綠', '绿'), ('藍', '蓝'), ('黃', '黄'), ('紙', '纸'), ('線', '线'),
    ('維', '维'), ('紀', '纪'), ('約', '约'), ('純', '纯'), ('級', '级'),
    ('細', '细'), ('織', '织'), ('繞', '绕'), ('繪', '绘'), ('羅', '罗'),
    ('罰', '罚'), ('區', '区'), ('醫', '医'), ('華', '华'), ('葉', '叶'),
    ('藥', '药'), ('蘇', '苏'), ('處', '处'), ('虛', '虚'), ('衛', '卫'),
    ('衝', '冲'), ('裝', '装'), ('補', '补'), ('複', '复'), ('觀', '观'),
    ('覺', '觉'), ('覽', '览'), ('計', '计'), ('討', '讨'), ('訓', '训'),
    ('託', '托'), ('訪', '访'), ('設', '设'), ('許', '许'), ('訴', '诉'),
    ('診', '诊'), ('證', '证'), ('評', '评'), ('詞', '词'), ('試', '试'),
    ('詩', '诗'), ('誠', '诚'), ('詳', '详'), ('認', '认'), ('誕', '诞'),
    ('誘', '诱'), ('誤', '误'), ('誰', '谁'), ('課', '课'), ('調', '调'),
    ('談', '谈'), ('請', '请'), ('論', '论'), ('謎', '谜'), ('講', '讲'),
    ('謝', '谢'), ('識', '识'), ('譜', '谱'), ('譯', '译'), ('議', '议'),
    ('護', '护'), ('讀', '读'), ('讚', '赞'), ('賽', '赛'), ('贈', '赠'),
    ('贊', '赞'), ('趙', '赵'), ('趕', '赶'), ('趨', '趋'), ('躍', '跃'),
    ('軍', '军'), ('軒', '轩'), ('軟', '软'), ('較', '较'), ('載', '载'),
    ('輔', '辅'), ('輛', '辆'), ('輝', '辉'), ('輩', '辈'), ('輪', '轮'),
    ('輯', '辑'), ('輸', '输'), ('轉', '转'), ('轟', '轰'), ('辦', '办'),
    ('辭', '辞'), ('農', '农'), ('連', '连'), ('週', '周'), ('運', '运'),
    ('達', '达'), ('違', '违'), ('遙', '遥'), ('適', '适'), ('遲', '迟'),
    ('遷', '迁'), ('遺', '遗'), ('遼', '辽'), ('邁', '迈'), ('邏', '逻'),
    ('鄉', '乡'), ('鄧', '邓'), ('鄭', '郑'), ('釋', '释'), ('鐘', '钟'),
    ('鏡', '镜'), ('鑑', '鉴'), ('閃', '闪'), ('閉', '闭'), ('閣', '阁'),
    ('閥', '阀'), ('閱', '阅'), ('闖', '闯'), ('闡', '阐'), ('隊', '队'),
    ('階', '阶'), ('際', '际'), ('陸', '陆'), ('陳', '陈'), ('雜', '杂'),
    ('霧', '雾'), ('靜', '静'), ('響', '响'), ('頁', '页'), ('頂', '顶'),
    ('項', '项'), ('順', '顺'), ('須', '须'), ('預', '预'), ('領', '领'),
    ('頗', '颇'), ('頻', '频'), ('額', '额'), ('顏', '颜'), ('願', '愿'),
    ('類', '类'), ('顧', '顾'), ('顯', '显'), ('飯', '饭'), ('飲', '饮'),
    ('飾', '饰'), ('飽', '饱'), ('餅', '饼'), ('養', '养'), ('館', '馆'),
    ('駐', '驻'), ('駕', '驾'), ('駛', '驶'), ('駝', '驼'), ('駭', '骇'),
    ('驗', '验'), ('騎', '骑'), ('騙', '骗'), ('騷', '骚'), ('驅', '驱'),
    ('驚', '惊'), ('髮', '发'), ('鬥', '斗'), ('鬧', '闹'), ('魯', '鲁'),
    ('鮮', '鲜'), ('鯨', '鲸'), ('鳴', '鸣'), ('鴉', '鸦'), ('鴨', '鸭'),
    ('鴻', '鸿'), ('鵝', '鹅'), ('鷹', '鹰'), ('麗', '丽'), ('麥', '麦'),
    ('黨', '党'), ('齊', '齐'), ('齒', '齿'), ('齡', '龄'), ('龜', '龟'),
)
_GLYPHS = str.maketrans(dict(_GLYPH_PAIRS))
_SEPARATORS = re.compile(r'[\W_]+', re.UNICODE)
_TECH = re.compile(
    r'(?i)2160[pi]?|1440[pi]?|1080[pi]?|720[pi]?|576[pi]?|480[pi]?|'
    r'4k|2k|uhd|fhd|hdrvivid|hdr10p?|hdr|vivid|cuva|edr|sdr|sd|dovi|dv|hq|hfr|'
    r'remux|bluray|webrip|webdl|bdrip|hdrip|'
    r'hevc|avc|h26[45]|x26[45]|aac(?:[257][01])?|eac3|ac3|ddp?(?:[257][01])?|'
    r'dts(?:hd)?(?:ma)?(?:[257][01])?|truehd(?:[257][01])?|flac(?:[257][01])?|'
    r'av3a(?:[257][01])?|atmos|(?:\d+)audios?|'
    r'10bit|8bit|12bit|(?:24|25|30|50|60|120)(?:fps|帧率版|帧)|(?:60|120)帧(?:率版)?|高帧率|'
    r'withheader|fixed|'
    r'高码率|高码版|高码|臻彩|高清完整版|高清|超清|蓝光|原盘|源码|无损|纯净版|完整版|最新|'
    r'杜比视界|杜比全景声|杜比音效|杜比|'
    r'官方中字|官方|官中|繁转简|简繁中字|繁简中字|简繁英|简繁|繁简|简中|繁中|简日内嵌|简日双语|'
    r'中文字幕|中英双字|中英字幕|中英|日语中字|英语中字|国语中字|韩语中字|泰语中字|'
    r'国英双音轨|国粤双语|特效字幕|内封简繁|中字|简体中字|繁体中字|简体|繁体|国语|粤语|双语|内封|内嵌|外挂|生肉|熟肉|'
    r'正片|全集|合集|完结|大结局|'
    r'\d+集全集?|全\d+集|共\d+集|单集\d+(?:g|gb|m|mb)|更新至?\d+集|同步更新中|更新中|'
    r'韩综|综艺|真人秀|国产剧|德剧|美剧|英剧|韩剧|日剧|泰剧|港剧|台剧|国剧|国漫|日漫')


def _strip_zero_width(value):
    return _ZERO_WIDTH_RE.sub('', value or '')


@lru_cache(maxsize=8192)
def _compact_cached(value):
    value = strip_neutral_decorations(normalize_identity_text(value)).casefold()
    value = value.replace('亻扁', '偏').translate(_GLYPHS)
    return _SEPARATORS.sub('', value)


def _compact(value):
    raw = value or ''
    if len(raw) <= 512:
        return _compact_cached(raw)
    text = strip_neutral_decorations(normalize_identity_text(raw)).casefold()
    text = text.replace('亻扁', '偏').translate(_GLYPHS)
    return _SEPARATORS.sub('', text)


@lru_cache(maxsize=8192)
def _normalize_identity_cached(value):
    text = normalize_title_text(_strip_zero_width(value))
    return re.sub(r'亻[\W_]*扁', '偏', text).translate(_GLYPHS)


def normalize_identity_text(value):
    """Normalize a work label with OpenCC t2s and the identity exception table."""
    raw = value or ''
    if len(raw) <= 512:
        return _normalize_identity_cached(raw)
    text = normalize_title_text(_strip_zero_width(raw))
    return re.sub(r'亻[\W_]*扁', '偏', text).translate(_GLYPHS)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class WorkContext:
    title: str
    season: int = 0
    episode: int = 0
    aliases: tuple = ()
    variant: str = ''
    aired: str = ''
    episode_title: str = ''
    media_type: str = ''
    tmdb_id: int = 0
    episode_offset: int = 0
    episode_table: tuple = ()
    # Only the bounded NFO reader supplies a library location. The resolver
    # always checks the dated title, even for a legacy yearless folder.
    library_location: tuple = ()
    metadata_issue: str = ""
    runtime_minutes: int = 0

    @property
    def names(self):
        from quark_vod.engine.matching.identity import split_title
        return tuple(dict.fromkeys([split_title(self.title)[0], *self.aliases]))

    @property
    def revision(self):
        # Episode-independent identity, usable for directory and season indexes.
        return fingerprint([self.tmdb_id, self.media_type, self.title, self.names,
                            self.season, self.variant, self.episode_table, self.metadata_issue,
                            self.runtime_minutes, PARSER_VERSION])

    def with_episode(self, episode):
        from dataclasses import replace
        row = next((row for row in self.episode_table if row[0] == episode), None)
        return replace(self, episode=episode,
                       episode_title=row[1] if row else self.episode_title,
                       aired=row[2] if row else self.aired)


@dataclass(frozen=True)
class TitleEvidence:
    matched: bool
    aliases: tuple = ()
    remainder: str = ''


def label_identity(value, context, *, parent=False, evidence_text=''):
    return _label_identity(value, context.title, context.season, context.names, parent,
                           context.episode, evidence_text=evidence_text)


@lru_cache(maxsize=4096)
def _name_span_pattern(compact_name):
    return re.compile(
        r"(?<![A-Za-z0-9])[\W_]*" + r"[\W_]*".join(
            re.escape(char) for char in compact_name
        ) + r"[\W_]*(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


@lru_cache(maxsize=4096)
def _known_name_spans_cached(text, names):
    spans = []
    for name in names:
        compact_name = _compact(name)
        if not compact_name:
            continue
        spans.extend(match.span() for match in _name_span_pattern(compact_name).finditer(text))
    return tuple(spans)


def _known_name_spans(text, names):
    key = names if isinstance(names, tuple) else tuple(names)
    if len(text) <= 512:
        return _known_name_spans_cached(text, key)
    spans = []
    for name in key:
        compact_name = _compact(name)
        if not compact_name:
            continue
        spans.extend(match.span() for match in _name_span_pattern(compact_name).finditer(text))
    return tuple(spans)


_RELEASE_YEAR_RE = re.compile(
    r'(?<!\d)(?:19|20)\d{2}(?:(?!\d)|(?=(?:2160|1440|1080|720)[pPiI](?![A-Za-z0-9])))'
)


def _release_years(value, names):
    text = normalize_identity_text(value)
    if not _RELEASE_YEAR_RE.search(text):
        return []
    title_spans = _known_name_spans(text, names)
    return [match.group(0) for match in _RELEASE_YEAR_RE.finditer(text)
            if not any(start <= match.start() and match.end() <= end for start, end in title_spans)]


def _without_release_years(value, names):
    text = normalize_identity_text(value)
    if not _RELEASE_YEAR_RE.search(text):
        return text
    title_spans = _known_name_spans(text, names)
    return _RELEASE_YEAR_RE.sub(
        lambda match: match.group(0) if any(
            start <= match.start() and match.end() <= end for start, end in title_spans
        ) else ' ',
        text,
    )


def _year_conflict(value, context, *, season_evidence=False):
    """Apply exact movie years, TV ±1 drift and the existing later-season rule."""
    from quark_vod.engine.matching.identity import split_title
    from quark_vod.engine.search.search import _extract_season_coverage

    wanted_year = split_title(context.title)[1]
    years = _release_years(value, context.names)
    if not wanted_year or not years or all(year == wanted_year for year in years):
        return False
    if context.season <= 0 or _edition_conflict(value, context):
        return True
    coverage = _extract_season_coverage(normalize_identity_text(value))
    explicit_tv_evidence = bool(
        context.episode > 0
        or season_evidence
        or coverage is not None and context.season in coverage
    )
    if not explicit_tv_evidence:
        return True
    target = int(wanted_year)
    # Preserve the existing later-season release-year rule, with explicit
    # target-season evidence and its original modern-year/distance bounds.
    if context.season > 1 and (season_evidence or coverage and context.season in coverage):
        if all(int(found) >= 2010 and abs(int(found) - target) <= 10 for found in years):
            return False
    return any(abs(int(found) - target) > 1 for found in years)


def _same_work_parent_year_conflict(value, context, *, season_evidence=False):
    from quark_vod.engine.matching.episode_rules import air_date_markers
    text = normalize_identity_text(value)
    for match, valid in reversed(air_date_markers(text)):
        if valid:
            text = text[:match.start()] + text[match.end():]
    if not _year_conflict(text, context, season_evidence=season_evidence):
        return False
    title_only = _without_release_years(text, context.names)
    evidence = _label_identity(
        title_only, context.title, context.season, context.names, True
    )
    return evidence.matched


@lru_cache(maxsize=4096)
def _label_identity_core(value, title, season, names, parent, episode=0):
    """Consume whole known title/alias spans, in any language or order.

    Unknown prefix/suffix text is retained. No substring/fuzzy acceptance occurs.
    """
    from quark_vod.engine.matching.episode_rules import air_date_markers
    from quark_vod.engine.matching.identity import split_title
    from quark_vod.engine.search.search import _extract_season_coverage
    text = strip_neutral_decorations(normalize_identity_text(value))
    while True:
        prev = text
        numbered = re.match(r'^\d+[、._\- ]+', text)
        if numbered:
            token_end = numbered.start() + len(numbered.group(0).rstrip(' 、._-'))
            title_prefix = any(
                start == 0 and end >= token_end
                for start, end in _known_name_spans(text, names)
            )
            if not title_prefix:
                text = text[numbered.end():]
        text = re.sub(
            r'^(?:\[\d+\]\s*|'
            r'(?:[A-Z]{1,2}[._\-]+(?=[一-龥【\[])|[A-Za-z]\s+(?=[\W_一-龥【\[])|[A-Za-z](?=[【\[]))+)',
            '', text,
        )
        text = re.sub(
            r'^(?:[【\[](?:韩综|综艺|剧集|真人秀|韩剧|日剧|美剧|英剧|电影|动漫|'
            r'国剧|国产剧|国漫|日漫|泰剧|港剧|台剧|港片|美漫|动画|动画片|番剧|短剧|纪录片|海外剧)[】\]]\s*)+',
            '', text,
        )
        if text == prev:
            break
    if parent:
        # A full date decorating an ancestor is an upload note, not premiere year.
        for match, valid in reversed(air_date_markers(text)):
            if valid:
                text = text[:match.start()] + text[match.end():]
    year = split_title(title)[1]
    context = WorkContext(title, season, episode, names[1:] if names else ())
    years = _release_years(text, names)
    coverage = _extract_season_coverage(text)
    if year and years and _year_conflict(
        text, context,
        season_evidence=bool(coverage is not None and season in coverage),
    ):
        return TitleEvidence(False, remainder=text), False, text
    identity_evidence_text = text
    text = release_tokens.strip_specs(text, _known_name_spans(text, names))
    text = _without_release_years(text, names)
    text = re.sub(r'(?i)(?<![A-Za-z])S\d{1,2}(?:[ ._-]*EP?\d{1,4})?|Season\s*\d{1,2}|'
                  r'第\s*[0-9一二两三四五六七八九十]+\s*季|全\s*[0-9一二两三四五六七八九十]+\s*季', '', text)
    rest = _compact(text)
    names_sorted = sorted(((_compact(name), name) for name in names if name), reverse=True,
                          key=lambda pair: len(pair[0]))
    consumed = []
    while rest:
        known = next(((key, name) for key, name in names_sorted if key and rest.startswith(key)), None)
        if known:
            key, name = known
            rest = rest[len(key):]
            consumed.append(name)
            continue
        technical = _TECH.match(rest)
        if consumed and technical:
            rest = rest[technical.end():]
            continue
        break
    primary_keys = {_compact(split_title(title)[0])}
    low_alias_only = bool(consumed) and all(
        is_low_information_alias(name) and _compact(name) not in primary_keys
        for name in consumed
    )
    return TitleEvidence(bool(consumed) and not rest, tuple(consumed), rest), low_alias_only, identity_evidence_text


def _label_identity(value, title, season, names, parent, episode=0, *, evidence_text=''):
    evidence, low_alias_only, identity_evidence_text = _label_identity_core(
        value, title, season, names, parent, episode
    )
    if low_alias_only and not _low_alias_has_identity_evidence(
        evidence_text or identity_evidence_text, title, season, episode
    ):
        return TitleEvidence(False, evidence.aliases, identity_evidence_text)
    return evidence


def _low_alias_has_identity_evidence(value, title, season, episode=0):
    """Require an exact year or an exact season/episode marker for a short alias."""
    from quark_vod.engine.matching.identity import split_title

    wanted_year = split_title(title)[1]
    years = set(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', normalize_identity_text(value)))
    if wanted_year and wanted_year in years:
        return True
    if season <= 0:
        return False
    text = normalize_identity_text(value)
    # SxxExx, Season xx Episode yy, and 第 x 季第 y 集 are explicit combined proof.
    for match in re.finditer(
        r'(?i)(?<![A-Za-z0-9])S0*(\d{1,2})[ ._-]*E(?:P)?0*(\d{1,4})(?!\d)', text
    ):
        if int(match.group(1)) == season and (not episode or int(match.group(2)) == episode):
            return True
    for match in re.finditer(r'(?i)Season\s*(\d{1,2})\s*Episode\s*(\d{1,4})', text):
        if int(match.group(1)) == season and (not episode or int(match.group(2)) == episode):
            return True
    season_episode = re.search(
        r'第\s*([0-9一二两三四五六七八九十]+)\s*季.*?第\s*([0-9一二两三四五六七八九十]+)\s*[集话話回]',
        text,
    )
    if season_episode:
        from quark_vod.engine.search.search import _parse_cn_or_int
        return (_parse_cn_or_int(season_episode.group(1)) == season
                and (not episode or _parse_cn_or_int(season_episode.group(2)) == episode))
    return False


@dataclass(frozen=True)
class ParsedRelease:
    name: str
    episode: int | None
    episode_strength: str
    season: int | None
    years: tuple
    dates: tuple
    issue: tuple | None


@lru_cache(maxsize=4096)
def parse_release(name, season=1):
    from quark_vod.engine.matching.episode_rules import classify_by_rules, air_date_markers, variety_episode_label
    from quark_vod.engine.search.search import _extract_season_from_name
    episode, strength = classify_by_rules(name, season)
    return ParsedRelease(name, episode, strength, _extract_season_from_name(name),
        tuple(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', name)),
        tuple(value for _, value in air_date_markers(name)), variety_episode_label(name))


@dataclass
class DirectoryIndex:
    revision: str
    parsed: dict
    episodes: dict = field(default_factory=dict)
    episode_numbers: dict = field(default_factory=dict)
    structure: frozenset = field(default_factory=frozenset)
    decisions: OrderedDict = field(default_factory=OrderedDict)
    season_profiles: OrderedDict = field(default_factory=OrderedDict)


def _transfer_parser_key(transfer):
    if transfer is None:
        return None
    fn = getattr(transfer, 'extract_episode_num', None)
    return getattr(fn, '__func__', fn)


def inventory_fingerprint(files):
    # Tokens/cookies are deliberately absent even from the in-memory index.
    keys = ('fid', 'parent_fid', 'file_name', 'relative_path', 'video_width', 'video_height',
            'video_max_resolution', 'dir')
    rows = []
    for item in files:
        row = {key: item.get(key) for key in keys}
        row.update(size=int(item.get('size') or 0),
                   duration=float(item.get('duration') or item.get('video_duration') or 0),
                   ban=item.get('ban') is True, bad_content=item.get('bad_content') is True,
                   season_structure=sorted(item.get('season_structure') or []))
        rows.append(row)
    return fingerprint(sorted(rows, key=lambda row: (str(row.get('fid', '')),
                                                     row.get('relative_path', ''))))


def directory_index(files, context, *, transfer=None, revision=None):
    revision = revision or inventory_fingerprint(files)
    parser_key = _transfer_parser_key(transfer)
    key = (revision, context.season, parser_key)
    with _INDEX_LOCK:
        cached = _INDEXES.get(key)
        if cached is not None:
            _INDEXES.move_to_end(key)
            return cached
    parsed = {item.get('file_name', ''): parse_release(item.get('file_name', ''), context.season)
              for item in files}
    episodes = {}
    for name, release in parsed.items():
        if release.episode is not None:
            episodes.setdefault(release.episode, []).append(name)
    episode_numbers = {}
    structure = set()
    from quark_vod.engine.search.search import _extract_season_coverage
    for item in files:
        name = item.get('file_name', '')
        if transfer is not None:
            episode_numbers[file_key(item)] = transfer.extract_episode_num(name, context.season)
        structure.update(item.get('season_structure') or ())
        for part in (item.get('relative_path') or name).split('/'):
            structure.update(_extract_season_coverage(part) or ())
    index = DirectoryIndex(revision, parsed, episodes, episode_numbers, frozenset(structure))
    with _INDEX_LOCK:
        existing = _INDEXES.get(key)
        if existing is not None:
            _INDEXES.move_to_end(key)
            return existing
        _INDEXES[key] = index
        while len(_INDEXES) > _MAX_INDEXES or sum(len(idx.parsed) for idx in _INDEXES.values()) > 12000:
            _INDEXES.popitem(last=False)
    return index


REASONS = {
    'blocked': ('conflict', '文件已封禁'),
    'not_video': ('conflict', '不是视频文件'),
    'short': ('conflict', '时长或体积不足'),
    'metadata_conflict': ('conflict', '片库目录或作品资料不一致'),
    'selection_stale': ('conflict', '所选文件已变化，请重新查包'),
    'unknown_platform': ('needs_resolution', '发行平台尚未识别，请核对该文件'),
    'ambiguous_edition': ('needs_resolution', '无法确认版本，请单独核对该文件'),
    'multiple_unproven_features': ('needs_resolution', '包内有多个未能确认身份的正片，请逐个核对'),
    'variant': ('conflict', '版本不符'),
    'ambiguous_episode': ('conflict', '文件包含冲突或合并集数'),
    'issue': ('conflict', '期数或分段不符'),
    'issue_unknown': ('needs_resolution', '缺少正式期数映射'),
    'date': ('conflict', '播出日期不符'),
    'extras': ('conflict', '番外/花絮'),
    'directory': ('conflict', '作品目录含冲突内容'),
    'season': ('conflict', '季号不符'),
    'season_unknown': ('needs_resolution', '缺少目标季的明确证据'),
    'year': ('conflict', '年份不符'),
    'edition': ('conflict', '改编或剪辑版本不符'),
    'episode': ('conflict', '集数不符'),
    'episode_unknown': ('needs_resolution', '集数尚待确认'),
    'identity': ('needs_resolution', '作品身份尚待确认'),
}


@dataclass(frozen=True)
class MatchDecision:
    state: str
    code: str
    message: str


@dataclass
class Resolution:
    matches: list
    decisions: dict
    state: str
    inventory_revision: str
    ai_identity: dict | None = None
    selection_code: str = ""


def file_key(item):
    return (str(item.get('fid', '')), item.get('relative_path') or item.get('file_name', ''))


_EDITION_CONFLICT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:Director(?:[ ._-]*['’]?s)?[ ._-]*Cut"
    r"|Theatrical(?:[ ._-]*(?:Cut|Edition|Version))?"
    r"|Extended(?:[ ._-]*(?:Cut|Edition|Version))?"
    r"|Uncut|Unrated|Version[ ._-]*\d+"
    r"|Anime|Movie|OVA|OAD|SP|Special|Live[ ._-]*Action)(?![A-Za-z0-9])"
    r"|真人版|电影版|電影版|剧场版|劇場版|动画版|動畫版"
    r"|美版|翻拍版|重拍版"
    r"|导演剪辑版|導演剪輯版|剪辑版|剪輯版|加长版|加長版|未分级版|未分級版"
)


@lru_cache(maxsize=4096)
def _edition_conflict_cached(value, names):
    text = normalize_identity_text(value)
    if not _EDITION_CONFLICT_RE.search(text):
        return False
    norm_names = sorted(
        (normalize_identity_text(name) for name in names if name),
        key=len, reverse=True,
    )
    for name in norm_names:
        parts = [re.escape(part) for part in re.split(r'[\s._\-:：]+', name.strip()) if part]
        if parts:
            text = re.sub(r'[\s._\-:：]+'.join(parts), '', text, flags=re.I)
    return bool(_EDITION_CONFLICT_RE.search(text))


def _edition_conflict(value, context):
    # Known work names can legitimately contain an adaptation label. Additional
    # labels elsewhere in the release remain conflicting identity evidence.
    return _edition_conflict_cached(value, context.names)


def _part_conflict(value, context):
    from quark_vod.engine.matching.identity import split_title

    text = normalize_identity_text(value)
    title_part = re.search(r'(?i)\bPart[ ._-]*(\d+)\b', split_title(context.title)[0])
    for start, end in sorted(_known_name_spans(text, context.names), reverse=True):
        text = text[:start] + ' ' * (end - start) + text[end:]
    found_parts = [int(number) for number in re.findall(
        r'(?i)(?<![A-Za-z0-9])Part[ ._-]*(\d{1,4})(?![A-Za-z0-9])', text
    )]
    wanted = int(title_part.group(1)) if title_part else None
    if found_parts and any(number != wanted for number in found_parts):
        return True
    if re.search(r'第\s*[0-9一二两三四五六七八九十]+\s*部|(?i:\b(?:sequel|续集)\b)', text):
        return True
    return False


@lru_cache(maxsize=4096)
def _numeric_sequel(text, names):
    spans = _known_name_spans(text, names)
    rightmost = 0
    for start, end in sorted(spans, key=lambda pair: (pair[0], -pair[1])):
        if end <= rightmost:
            continue
        rightmost = end
        if re.match(r"[ ._-]*(?:[2-9]|[1-9]\d)(?![A-Za-z0-9])", text[end:]):
            return True
    return False


def _movie_sequel(value, context):
    """A numeric sequel following a known name is not an audio channel."""
    return _numeric_sequel(normalize_identity_text(value), context.names)


def _movie_episode_conflict(label, context):
    """Reject explicit TV evidence before movie ranking or title inheritance."""
    from quark_vod.engine.matching.episode_rules import classify_stem
    from quark_vod.engine.search.search import _extract_season_coverage

    stem = normalize_identity_text(label)
    # A title such as 第20条 or Movie 43 is not an episode number.
    for start, end in _known_name_spans(stem, context.names):
        stem = stem[:start] + " " * (end - start) + stem[end:]
    # TV parsing deliberately treats year-shaped episode numbers as weak.
    # For a movie the explicit season/episode pair itself is disqualifying.
    if re.search(r"(?i)S\d+[ ._-]*EP?\d+|(?<![a-z])Episode[ ._-]*\d+", stem):
        return True
    return (_extract_season_coverage(stem) is not None
            or classify_stem(stem, 0)[1] in ("strong", "conflict"))


def _share_title_trusted(share_title, context):
    """Accept only deterministic, same-work outer labels after harmless decoration."""
    text = strip_neutral_decorations(normalize_identity_text(share_title)).strip()
    if not text or _edition_conflict(text, context) or _part_conflict(text, context):
        return False
    if _year_conflict(text, context):
        return False
    if context.season == 0 and context.episode == 0 and _movie_episode_conflict(text, context):
        return False
    if context.season > 0:
        from quark_vod.engine.search.search import _extract_season_coverage
        coverage = _extract_season_coverage(text)
        if coverage is not None and context.season not in coverage:
            return False
    return label_identity(text, context, parent=True).matched


_NUMBERED_EPISODE = re.compile(
    r'^(?:(?P<prefix>[0-9]{1,4})[ ._-]+)?第\s*(?P<number>[0-9]{1,4})\s*[集话話回](?P<tail>.*)$'
)


def _numbered_metadata(tail, episode_title):
    """Separate a verified episode title from the technical suffix."""
    tail = normalize_identity_text(tail).strip(' ._-')
    title = normalize_identity_text(episode_title or '').strip()
    titled = bool(title and tail.startswith(title))
    if titled:
        tail = tail[len(title):]
        if re.search(r'(?i)(?:AVC|HEVC|H\.?26[45])_clean$', tail):
            tail = tail[:-6]
    # Do not consume an arbitrary release group or another work's name here.
    rest = _compact(tail)
    while rest:
        tag = _TECH.match(rest)
        if not tag:
            return None
        rest = rest[tag.end():]
    return tail


def _release_suffix_known(value, context):
    text = normalize_identity_text(value)
    text = release_tokens.strip_specs(text, _known_name_spans(text, context.names))
    text = re.sub(r'\(\d+\)\s*$', '', text.strip())
    text = re.sub(r'\[[0-9A-Fa-f]{8}\]\s*$', '', text.strip())
    # Release groups must occupy the last delimited segment. They do not
    # authorize any unknown title or edition elsewhere in the suffix.
    if context.episode:
        text = re.sub(r'(?i)(?<!WEB)-[A-Za-z0-9]{2,24}$', '', text.strip())
    text = re.sub(r'[-【\[][^/【】\[\]]{1,32}(?:字幕组|字幕組|压制组|壓制組)[】\]]?$', '', text)
    if context.episode_title:
        norm_ep = normalize_identity_text(context.episode_title)
        if norm_ep:
            text = text.replace(norm_ep, '')
    text = _without_release_years(text, context.names)
    for name in sorted(context.names, key=len, reverse=True):
        norm_name = normalize_identity_text(name)
        if norm_name:
            text = re.sub(re.escape(norm_name).replace(r'\ ', r'[ ._-]+'), '', text, flags=re.I)
    rest = _compact(text)
    if context.season == 0:
        rest = re.sub(r'(?i)special|ova|oad|sp', '', rest)
    extra_metadata = re.compile(
        r'(?i)remastered|remaster|part\d{1,2}|'
        r'truehd(?:[257][01])?|dtshdma(?:[257][01])?|aac(?:[257][01])?|ddp?(?:[257][01])?|'
        r'flac(?:[257][01])?|opus|max|friday|amzn|baha|atvp|dsnp|hbo|hulu|nf|yk|mgtv|iq|'
        r'chs|cht|jpsc|jptc|eng|jpn|kor|multi|fin|v[2-9]|'
        r'国粤双语|國粵雙語|多音轨|多音軌|双音轨|雙音軌|简中|簡中|繁中|简繁|簡繁|特效字幕|内封简繁|內封簡繁'
    )
    while rest:
        match = extra_metadata.match(rest) or _TECH.match(rest)
        if not match:
            return False
        rest = rest[match.end():]
    return True


def _movie_parent_tech_match(video, context, share_title=''):
    """Allow pure-tech movie leaves under an unambiguously trusted work parent."""
    parent_labels = (video.get('path') or '').split('/')[:-1]
    trusted_indexes = [
        i for i, parent in enumerate(parent_labels)
        if label_identity(parent, context, parent=True).matched
    ]
    share_trusted = _share_title_trusted(share_title, context)
    share_path_safe = share_trusted and all(
        not parent.strip() or label_identity(parent, context, parent=True).matched
        or _is_structural_subdir(parent, 0)
        for parent in parent_labels
    )
    if not trusted_indexes and not share_path_safe:
        return False
    identity_parents = parent_labels[trusted_indexes[-1] + 1:] if trusted_indexes else parent_labels
    if any(
        not _is_structural_subdir(parent, 0)
        and not label_identity(parent, context, parent=True).matched
        for parent in identity_parents
    ):
        return False
    stem = os.path.splitext(video['name'])[0]
    if not trusted_indexes and _part_conflict(stem, context):
        return False
    cleaned = _without_release_years(stem, context.names)
    cleaned = re.sub(r'\[[0-9A-Fa-f]{8}\]\s*$', '', cleaned.strip())
    cleaned = re.sub(r'\(\d+\)\s*$', '', cleaned.strip())
    cleaned = release_tokens.strip_specs(cleaned, _known_name_spans(cleaned, context.names))
    if not _compact(cleaned):
        return False
    return _release_suffix_known(cleaned, context)


def resolve_inventory(transfer, files, context, *, selected_fid='', share_title='',
                      preferred_dir='', preferred_tier='', complete=True, bindings=None,
                      inventory_revision=None):
    from dataclasses import replace

    result = _classify_inventory(
        transfer, files, context, share_title=share_title, preferred_dir=preferred_dir,
        preferred_tier=preferred_tier, complete=complete, bindings=bindings,
        inventory_revision=inventory_revision,
    )
    if not selected_fid:
        return result
    # Filtering a package must never create evidence of uniqueness. Decisions
    # are about the full inventory even when no matching file can be returned.
    targets = [item for item in files if str(item.get("fid", "")) == str(selected_fid)]
    if len(targets) != 1:
        return replace(result, matches=[], state="conflict", selection_code="selection_stale")
    key = file_key(targets[0])
    decision = result.decisions[key]
    return replace(result, matches=[m for m in result.matches if file_key(m["share"]) == key],
                   state=decision.state, selection_code=decision.code)


def _classify_inventory(transfer, files, context, *, share_title, preferred_dir,
                        preferred_tier, complete, bindings, inventory_revision):
    index = directory_index(files, context, transfer=transfer, revision=inventory_revision)
    if context.metadata_issue:
        decision = MatchDecision("conflict", "metadata_conflict", REASONS["metadata_conflict"][1])
        return Resolution([], {file_key(item): decision for item in files}, "conflict", index.revision)
    decision_key = fingerprint([context.revision, context.episode, context.aired,
                       context.episode_title, context.episode_offset,
                       complete, share_title, preferred_dir, preferred_tier,
                       sorted((str(key), value) for key, value in (bindings or {}).items())])
    with _INDEX_LOCK:
        cached = index.decisions.get(decision_key)
    if cached is not None:
        chosen, decisions = cached
        actual = {file_key(item): item for item in files}
        matches = []
        for item_key, episode in chosen:
            item = actual[item_key]
            video = {'path': item.get('relative_path') or item['file_name'], 'name': item['file_name'],
                     'size': item.get('size') or 0, 'share': item, 'media_type': 'tv' if context.episode else 'movie'}
            if episode is not None:
                video['_confirmed_episode'] = episode
            matches.append(video)
        return Resolution(matches, dict(decisions), _resolution_state(matches, decisions, complete), index.revision)
    rejected = {}
    matches = _select_candidates(transfer, files, context.title, context.season, context.episode,
        aliases=context.aliases, variant=context.variant, complete=complete,
        episode_offset=context.episode_offset, aired=context.aired, share_title=share_title,
        preferred_dir=preferred_dir, preferred_tier=preferred_tier,
        episode_title=context.episode_title, _rejected=rejected, _context=context,
        _index=index,
        _bindings=bindings or {})
    matched = {file_key(video['share']) for video in matches}
    decisions = {}
    for item in files:
        key = file_key(item)
        code = rejected.get(key, 'identity')
        state, message = REASONS[code]
        decisions[key] = MatchDecision('matched', 'matched', '') if key in matched else MatchDecision(state, code, message)
    # Cache exact row references and decisions, never upstream file tokens. Each
    # use attaches freshly enumerated file objects for save-time validation.
    if len(decisions) <= 2000:
        with _INDEX_LOCK:
            index.decisions[decision_key] = ([(file_key(video['share']), video.get('_confirmed_episode'))
                                     for video in matches], dict(decisions))
            while len(index.decisions) > 8 or sum(len(value[1]) for value in index.decisions.values()) > 2000:
                index.decisions.popitem(last=False)
    return Resolution(matches, decisions, _resolution_state(matches, decisions, complete), index.revision)


def _resolution_state(matches, decisions, complete):
    if matches:
        return 'matched'
    if not complete:
        return 'incomplete'
    if any(decision.state == 'needs_resolution' for decision in decisions.values()):
        return 'needs_resolution'
    if any(decision.code in {'year', 'edition', 'blocked', 'variant', 'season', 'directory',
                            'ambiguous_episode', 'date', 'issue', 'selection_stale'} for decision in decisions.values()):
        return 'conflict'
    return 'missing'


# Structural gates retained from the existing selector; every rejection now
# emits its real decision through the shared resolution result.
from quark_vod.engine.transfer.transfer_runtime import TransferFailed, SUBTITLE_EXTS, _EXTRAS_RE, _is_structural_subdir, is_candidate_video


@dataclass(frozen=True)
class _StaticFileFact:
    static_reject: str | None = None
    exact_episode: int | None = None


@dataclass(frozen=True)
class _SeasonProfile:
    parent_trusted: dict
    facts: dict


def _season_profile(files, context, index, variant, structure, share_trusted=False):
    """Precompute episode-independent gates once per (inventory, work-context)."""
    profile_key = (context.revision, variant, bool(share_trusted))
    with _INDEX_LOCK:
        cached = index.season_profiles.get(profile_key)
        if cached is not None:
            index.season_profiles.move_to_end(profile_key)
            return cached
    from quark_vod.engine.search.search import _extract_season_from_name, _extract_season_coverage
    from quark_vod.engine.matching.episode_rules import air_date_markers, has_variety_label, _parse_cn_number
    from quark_vod.engine.quality.quality import parse_media_tags, matches_variant, _positive

    season = context.season
    title = context.title
    wanted_part = re.search(r'(?i)\bPart[ ._-]*(\d+)\b', title)
    parent_trusted = {}

    def is_trusted_parent(parent):
        hit = parent_trusted.get(parent)
        if hit is None:
            hit = label_identity(parent, context, parent=True).matched
            parent_trusted[parent] = hit
        return hit

    facts = {}
    for item in files:
        fk = file_key(item)
        if item.get('dir') or item.get('ban') is True or item.get('bad_content') is True:
            facts[fk] = _StaticFileFact('blocked')
            continue
        file_name = item.get('file_name', '')
        size = item.get('size') or 0
        if not is_candidate_video(file_name, size):
            facts[fk] = _StaticFileFact('not_video')
            continue
        duration = _positive(item.get('duration') or item.get('video_duration'))
        if season > 0 and 0 < duration < 300 and size < 200 * 1024**2:
            facts[fk] = _StaticFileFact('short')
            continue
        if os.path.splitext(file_name)[1].lower() in SUBTITLE_EXTS:
            facts[fk] = _StaticFileFact('not_video')
            continue
        if variant and not matches_variant(
            parse_media_tags(file_name, size, 'tv', meta=item,
                             relative_path=item.get('relative_path', '')),
            variant,
        ):
            facts[fk] = _StaticFileFact('variant')
            continue
        path = item.get('relative_path') or file_name
        ancestors = path.split('/')[:-1]
        explicit_season = _extract_season_from_name(file_name)
        indicated = [_extract_season_from_name(parent) for parent in ancestors]
        season_evidence = season > 0 and (explicit_season == season or season in indicated)
        if any(_same_work_parent_year_conflict(parent, context, season_evidence=season_evidence)
               for parent in ancestors):
            facts[fk] = _StaticFileFact('year')
            continue
        if season != 0 and _edition_conflict(file_name, context):
            facts[fk] = _StaticFileFact('edition')
            continue
        if air_date_markers(file_name) or has_variety_label(file_name):
            # Date/variety files depend on per-episode aired date or issue label.
            continue
        parent_labels = (item.get('relative_path') or '').split('/')[:-1]
        if any((covered := _extract_season_coverage(parent)) is not None
               and season not in covered for parent in parent_labels):
            facts[fk] = _StaticFileFact('season')
            continue
        stem = os.path.splitext(file_name)[0]
        if _NUMBERED_EPISODE.fullmatch(stem):
            # Numbered prefix files may consult episode_title.
            continue
        if season != 0 and _EXTRAS_RE.search(path):
            facts[fk] = _StaticFileFact('extras')
            continue
        trusted_indexes = [i for i, parent in enumerate(parent_labels) if is_trusted_parent(parent)]
        identity_parents = parent_labels[trusted_indexes[-1] + 1:] if trusted_indexes else parent_labels
        if any(re.match(r'(?i)^(?:S\d{1,2}|Season\s*\d{1,2})\s*[（(]', p)
               and not _is_structural_subdir(p, season) for p in parent_labels):
            facts[fk] = _StaticFileFact('edition')
            continue
        if trusted_indexes and any(not _is_structural_subdir(p, season)
                                   and not is_trusted_parent(p) for p in identity_parents):
            facts[fk] = _StaticFileFact('directory')
            continue
        if (season > 1 and re.fullmatch(r'0*\d{1,4}(?:中字)?', stem)
                and not any(_extract_season_from_name(p) == season for p in (*parent_labels, file_name))
                and any(value != season for value in structure)):
            facts[fk] = _StaticFileFact('season_unknown')
            continue
        if re.match(r'^[【\[]([^】\]]+)[】\]](?=(?i:S\d+E\d+|EP?\d+)|第\d+集)', file_name):
            # Group-prefixed files mutate file_title before episode matching.
            continue
        if _year_conflict(
            file_name, context,
            season_evidence=season > 0 and (explicit_season == season or season in indicated),
        ):
            facts[fk] = _StaticFileFact('year')
            continue
        if explicit_season is not None and explicit_season != season:
            facts[fk] = _StaticFileFact('season')
            continue
        variant_parent = False
        for parent in ancestors:
            if season != 0 and _edition_conflict(parent, context):
                variant_parent = True
            if re.search(r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|Special|Live[ ._-]*Action)(?![A-Za-z])', parent):
                variant_parent = True
            sequel_parent = re.sub(r'(?i)(?<!\d)(?:19|20)\d{2}(?!\d)|\b(?:Season\s*\d+|S\d+|2160p?|1080p?|720p?|4k)\b', '', parent)
            if re.search(r'(?i)[A-Za-z][ ._-]+[1-9]\d?\s*$', sequel_parent):
                variant_parent = True
        if variant_parent and season != 0:
            facts[fk] = _StaticFileFact('edition')
            continue
        if wanted_part:
            parts_found = re.findall(r'(?i)\bPart[ ._-]*(\d+)\b', path)
            if any(int(value) != int(wanted_part.group(1)) for value in parts_found):
                facts[fk] = _StaticFileFact('edition')
                continue
        episode_tokens = re.findall(r'(?i)(?<![A-Za-z])EP?0*\d{1,4}\b|(?<=\d)EP?0*\d{1,4}\b', stem)
        if len(episode_tokens) > 1:
            facts[fk] = _StaticFileFact('ambiguous_episode')
            continue
        token = re.search(r'(?i)S0*(\d{1,2})[ ._-]*EP?0*(\d{1,4})\b', stem)
        if token:
            if int(token.group(1)) != season:
                facts[fk] = _StaticFileFact('episode')
            elif re.match(r'(?i)[ ._-]*EP?0*\d{1,4}\b', stem[token.end():]):
                facts[fk] = _StaticFileFact('ambiguous_episode')
            else:
                facts[fk] = _StaticFileFact(exact_episode=int(token.group(2)))
            continue
        episode_match = re.search(r'(?i)\bEP?0*(\d{1,4})\b', stem)
        if episode_match:
            facts[fk] = _StaticFileFact(exact_episode=int(episode_match.group(1)))
            continue
        cn_match = re.search(r'第\s*([0-9零〇一二两三四五六七八九十百]{1,6})\s*[集话話回]', stem)
        cn_ep = _parse_cn_number(cn_match.group(1)) if cn_match else None
        if cn_match and cn_ep:
            facts[fk] = _StaticFileFact(exact_episode=cn_ep)
    profile = _SeasonProfile(parent_trusted, facts)
    with _INDEX_LOCK:
        index.season_profiles[profile_key] = profile
        while len(index.season_profiles) > 8:
            index.season_profiles.popitem(last=False)
    return profile


def _select_candidates(self, files, title, season, episode, *, aliases=(), variant="",
                       complete=True, episode_offset=0, aired="", share_title="",
                       preferred_dir="", preferred_tier="", episode_title="", _rejected=None,
                       _context=None, _index=None, _bindings=None):
    from quark_vod.engine.search.search import _extract_season_from_name, _extract_season_coverage
    from quark_vod.engine.matching.identity import split_title
    from quark_vod.engine.matching.episode_rules import (air_date_markers, variety_episode_label, has_variety_label,
                                replace_variety_label)

    target_issue = variety_episode_label(episode_title)
    wanted_year = split_title(title)[1]
    aired_dates = air_date_markers(aired)
    aired_date = aired_dates[0][1] if len(aired_dates) == 1 else ''

    structure = _index.structure if _index is not None else set()
    if _index is None:
        for item in files:
            structure.update(item.get('season_structure') or ())
            for part in (item.get('relative_path') or item.get('file_name') or '').split('/'):
                structure.update(_extract_season_coverage(part) or ())
    from quark_vod.engine.quality.quality import parse_media_tags, matches_variant
    videos=[]
    episode_numbers = _index.episode_numbers if _index is not None else {
        file_key(item): self.extract_episode_num(item.get('file_name', ''), season)
        for item in files
    }
    has_local_number = any(number == episode for number in episode_numbers.values())
    share_trusted = bool(_context and _share_title_trusted(share_title, _context))
    profile = (
        _season_profile(files, _context, _index, variant, structure, share_trusted)
        if episode and _index is not None and _context is not None
        else None
    )
    can_fast_reject = bool(
        profile is not None
        and not target_issue
        and not (episode_title and episode_title.startswith('幕后'))
        and not (episode_offset > 0 and not has_local_number)
    )

    def trusted_parent(parent):
        if profile is not None:
            hit = profile.parent_trusted.get(parent)
            if hit is not None:
                return hit
        return label_identity(parent, _context, parent=True).matched

    def reject(item, code):
        _rejected[file_key(item)] = code

    from collections import Counter
    keys = Counter(file_key(item) for item in files)
    for item in files:
        fk = file_key(item)
        if keys[fk] > 1:
            reject(item, 'selection_stale')
            continue
        if can_fast_reject and fk not in _bindings:
            fact = profile.facts.get(fk)
            if fact is not None:
                if fact.static_reject is not None:
                    reject(item, fact.static_reject)
                    continue
                if fact.exact_episode is not None and fact.exact_episode != episode:
                    reject(item, 'episode')
                    continue
        if item.get('dir') or item.get('ban') is True or item.get('bad_content') is True:
            reject(item, 'blocked')
            continue
        if not is_candidate_video(item.get('file_name', ''), item.get('size') or 0):
            reject(item, 'not_video')
            continue
        from quark_vod.engine.quality.quality import _positive
        duration = _positive(item.get('duration') or item.get('video_duration'))
        if season > 0 and 0 < duration < 300 and (item.get('size') or 0) < 200*1024**2:
            reject(item, 'short')
            continue
        if os.path.splitext(item.get('file_name',''))[1].lower() in SUBTITLE_EXTS:
            reject(item, 'not_video')
            continue
        if variant and not matches_variant(parse_media_tags(item.get('file_name',''),item.get('size') or 0,'tv' if episode else 'movie', meta=item, relative_path=item.get('relative_path', '')),variant):
            reject(item, 'variant')
            continue
        confirmed_episode = None
        path=item.get('relative_path') or item['file_name']
        file_title = item['file_name']
        episode_name=file_title
        binding = _bindings.get(file_key(item))
        ancestors = path.split('/')[:-1]
        season_evidence = season > 0 and (
            _extract_season_from_name(file_title) == season
            or any(_extract_season_from_name(parent) == season for parent in ancestors)
        )
        if any(_same_work_parent_year_conflict(parent, _context, season_evidence=season_evidence)
               for parent in ancestors):
            reject(item, 'year')
            continue
        if (not episode or season != 0) and _edition_conflict(file_title, _context):
            reject(item, 'edition')
            continue
        if not episode and (
            _movie_sequel(os.path.splitext(file_title)[0], _context)
            or _part_conflict(os.path.splitext(file_title)[0], _context)
            or any(_edition_conflict(parent, _context) or _part_conflict(parent, _context)
                   or _movie_sequel(parent, _context) for parent in ancestors)
        ):
            reject(item, 'edition')
            continue
        if season == 0 and episode == 0 and (
            _movie_episode_conflict(os.path.splitext(file_title)[0], _context)
            or any(_movie_episode_conflict(parent, _context) for parent in ancestors)
        ):
            reject(item, "ambiguous_episode")
            continue
        if binding and binding['episode'] != episode:
            reject(item, 'episode')
            continue
        if binding:
            # Manual confirmation fills missing identity; it cannot suppress
            # explicit adaptations, cuts or a known title's numbered sequel.
            if season != 0 and re.search(
                    r'(?i)(?<![A-Za-z])(?:OVA|OAD|SP|Special|Anime|Movie|Live[ ._-]*Action|'
                    r'Director[ ._-]*Cut|Theatrical|Extended|Uncut|Unrated)(?![A-Za-z])', file_title):
                reject(item, 'edition')
                continue
            if any(re.search(re.escape(name)+r'\s*[2-9](?!\d)', file_title, re.I)
                   for name in _context.names if name and not name[-1].isdigit()):
                reject(item, 'edition')
                continue
        dates = air_date_markers(file_title)
        issue = variety_episode_label(file_title)
        verified_extra = ""
        if has_variety_label(file_title) and not issue:
            reject(item, 'ambiguous_episode')
            continue
        if issue:
            if not episode or not target_issue:
                reject(item, 'issue_unknown')
                continue
            from quark_vod.engine.matching.variety import named_extra, segment
            kind = segment(file_title, season)['kind']
            if kind != segment(episode_title, season)['kind']:
                reject(item, 'extras')
                continue
            if issue != target_issue:
                reject(item, 'issue')
                continue
            if dates and (not aired_date or len(dates) != 1 or dates[0][1] != aired_date):
                reject(item, 'date')
                continue
            episode_name = replace_variety_label(file_title, f' S{season:02d}E{episode:02d} ')
            if kind != 'main' and season:
                verified_extra = named_extra(file_title, episode_title, season, aired_date)
                if not verified_extra:
                    reject(item, 'extras')
                    continue
                episode_name = file_title.replace(verified_extra, f' S{season:02d}E{episode:02d} ')
            for match, _ in reversed(air_date_markers(episode_name)):
                episode_name = episode_name[:match.start()] + episode_name[match.end():]
            file_title = episode_name
            confirmed_episode = episode
        elif dates:
            stem_no_ext = os.path.splitext(file_title)[0]
            explicit_upload_ep = bool(
                episode and not aired_date and not target_issue and not has_variety_label(file_title)
                and (
                    re.match(r'^0*\d{1,4}~(?:\[|\s*第\s*\d+\s*[集话話回])', stem_no_ext)
                    or re.match(r'^(?:\d{1,4}[-~])?第\s*\d+\s*[集话話回]', stem_no_ext)
                )
            )
            trailing_upload_dates = all(
                bool(valid) and (
                    re.fullmatch(r'\[\d{4}[._-]\d{2}[._-]\d{2}\]', stem_no_ext[max(0, m.start() - 1):m.end() + 1])
                    or (m.start() > 0 and stem_no_ext[m.start() - 1] == '-' and m.end() == len(stem_no_ext))
                )
                for m, valid in dates
            )
            if explicit_upload_ep and trailing_upload_dates:
                cleaned = file_title
                for m, _ in reversed(dates):
                    s_idx, e_idx = m.start(), m.end()
                    if s_idx > 0 and e_idx < len(cleaned) and cleaned[s_idx - 1] == '[' and cleaned[e_idx] == ']':
                        cleaned = cleaned[:s_idx - 1] + cleaned[e_idx + 1:]
                    elif s_idx > 0 and cleaned[s_idx - 1] == '-':
                        cleaned = cleaned[:s_idx - 1] + cleaned[e_idx:]
                    else:
                        cleaned = cleaned[:s_idx] + cleaned[e_idx:]
                file_title = cleaned
                episode_name = cleaned
            elif not episode or not aired_date or len(dates) != 1 or dates[0][1] != aired_date:
                reject(item, 'date')
                continue
            date_match = dates[0][0]
            remainder = file_title[:date_match.start()] + file_title[date_match.end():]
            explicit = re.search(r'(?i)S(\d+)[ ._-]*EP?(\d+)', remainder)
            if explicit and tuple(map(int, explicit.groups())) != (season, episode):
                reject(item, 'episode')
                continue
            if target_issue:
                label = os.path.splitext(remainder)[0]
                if explicit:
                    label = label[:explicit.start()] + label[explicit.end():]
                label = label.strip(' ._-')
                core = split_title(title)[0]
                if label.startswith(core):
                    label = label[len(core):]
                if not _is_structural_subdir(label, season):
                    reject(item, 'identity')
                    continue
            episode_name = (remainder[:explicit.start()]+f' S{season:02d}E{episode:02d} '+remainder[explicit.end():] if explicit else
                file_title[:date_match.start()]+f' S{season:02d}E{episode:02d} '+file_title[date_match.end():])
            file_title=episode_name
            confirmed_episode=episode
        # Absolute anime numbering is only safe in an explicitly matching
        # season/full-package directory, with no local-numbered target.
        absolute = (episode_numbers.get(file_key(item)) if file_title == item['file_name']
                    else self.extract_episode_num(file_title, season))
        parent_labels=(item.get('relative_path') or '').split('/')[:-1]
        if episode and any((covered := _extract_season_coverage(parent)) is not None
                           and season not in covered for parent in parent_labels):
            reject(item, 'season')
            continue
        numbered = _NUMBERED_EPISODE.fullmatch(os.path.splitext(file_title)[0]) if episode else None
        technical = _numbered_metadata(numbered['tail'], episode_title) if numbered else None
        # Only the exact episode name may contain words such as 幕后真凶.
        # Directory labels and any unconsumed suffix retain the extras gate.
        extras_path = path
        if verified_extra and path.split('/')[-1] == item['file_name']:
            extras_path = '/'.join((*parent_labels, file_title))
        if (numbered and technical is not None and episode_title and len(episode_title) >= 3
                and episode_title.startswith('幕后') and not _EXTRAS_RE.search(episode_title[2:])
                and not re.search(r'制作|访谈|揭秘|拍摄|纪录|花絮', episode_title)
                and numbered['prefix'] and path.split('/')[-1] == item['file_name']):
            extras_path = '/'.join((*parent_labels, technical))
        if ((season != 0 and _EXTRAS_RE.search(extras_path))
                or (season == 0 and _is_movie_trailer(extras_path, _context))):
            reject(item, 'extras')
            continue
        trusted_indexes = [i for i, parent in enumerate(parent_labels) if trusted_parent(parent)]
        share_inherited = bool(episode and share_trusted and all(
            not parent.strip() or trusted_parent(parent) or _is_structural_subdir(parent, season)
            for parent in parent_labels
        ))
        if binding and parent_labels and not trusted_indexes:
            # A confirmed exact directory is a scoped identity, never an alias
            # for neighbouring or newly introduced directories.
            trusted_indexes = [len(parent_labels)-1]
        identity_parents = parent_labels[trusted_indexes[-1] + 1:] if trusted_indexes else parent_labels
        if episode and any(re.match(r'(?i)^(?:S\d{1,2}|Season\s*\d{1,2})\s*[（(]', p)
                           and not _is_structural_subdir(p, season) for p in parent_labels):
            reject(item, 'edition')
            continue
        if episode and trusted_indexes and any(not _is_structural_subdir(p, season)
                           and not trusted_parent(p) for p in identity_parents):
            reject(item, 'directory')
            continue
        if (season > 1 and re.fullmatch(r'0*\d{1,4}(?:中字)?', os.path.splitext(file_title)[0])
                and not any(_extract_season_from_name(p) == season for p in (*parent_labels, file_title))
                and any(value != season for value in structure)):
            reject(item, 'season_unknown')
            continue
        group = re.match(r'^[【\[]([^】\]]+)[】\]](?=(?i:S\d+E\d+|EP?\d+)|第\d+集)', file_title)
        if group:
            if not (trusted_indexes or share_inherited) or not any(
                _extract_season_from_name(p) == season for p in parent_labels
            ):
                reject(item, 'directory')
                continue
            tag = group.group(1)
            safe_group = (re.fullmatch(r'[A-Za-z0-9._-]{2,24}', tag)
                          or re.search(r'压制组|字幕组|译制组|综合吧|剧吧|影院|影视|资源|(?i:TV|Sub|Fansub)', tag))
            if (not safe_group or re.search(r'花絮|番外|预告|特辑|真人版|电影|剧场版|其他', tag)):
                reject(item, 'identity')
                continue
            file_title = file_title[group.end():]
            file_title = re.sub(r'^第(\d+)集', r'E\1', file_title)
            episode_name = file_title
            parsed_number = (episode_numbers.get(file_key(item)) if file_title == item['file_name']
                             else self.extract_episode_num(file_title, season))
            if parsed_number == episode:
                confirmed_episode = episode
        if (episode and season>1 and episode_offset>0 and not has_local_number
                and absolute==episode_offset+episode
                and not re.search(r'(?i)S\d+[ ._-]*E',file_title)
                and any(trusted_parent(parent) for parent in parent_labels)
                and any(_extract_season_from_name(parent)==season or '全集' in parent for parent in parent_labels)):
            episode_name=re.sub(r'(?i)(?:EP?|第)?0*'+str(absolute)+r'(?:集|话)?',f'S{season:02d}E{episode:02d}',file_title,count=1)
            file_title=episode_name
            confirmed_episode=episode
        parents=path.split('/')[:-1]
        indicated=[_extract_season_from_name(parent) for parent in parents]
        explicit_season = _extract_season_from_name(item['file_name'])
        if _year_conflict(
            item['file_name'], _context,
            season_evidence=season > 0 and (explicit_season == season or season in indicated),
        ):
            reject(item, 'year')
            continue
        if episode and any((covered := _extract_season_coverage(parent)) is not None and season not in covered for parent in parents):
            reject(item, 'season')
            continue
        if episode and explicit_season is not None and explicit_season != season:
            reject(item, 'season')
            continue
        if episode:
            # Variant subdirectories belong to the same file's identity;
            # an exact ancestor must not hide a conflicting descendant.
            variant_parent = False
            for parent in parents:
                if season != 0 and _edition_conflict(parent, _context):
                    variant_parent = True
                if re.search(r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|Special|Live[ ._-]*Action)(?![A-Za-z])', parent):
                    variant_parent = True
                sequel_parent = re.sub(r'(?i)(?<!\d)(?:19|20)\d{2}(?!\d)|\b(?:Season\s*\d+|S\d+|2160p?|1080p?|720p?|4k)\b', '', parent)
                if re.search(r'(?i)[A-Za-z][ ._-]+[1-9]\d?\s*$', sequel_parent):
                    variant_parent = True
            if variant_parent and season != 0:
                reject(item, 'edition')
                continue
            wanted_part = re.search(r'(?i)\bPart[ ._-]*(\d+)\b', title)
            parts_found = re.findall(r'(?i)\bPart[ ._-]*(\d+)\b', path)
            if wanted_part and any(int(value)!=int(wanted_part.group(1)) for value in parts_found):
                reject(item, 'edition')
                continue
            file_title = os.path.splitext(file_title)[0]
            if numbered:
                number = int(numbered['number'])
                prefix, tail = numbered['prefix'], numbered['tail']
                if ((prefix and int(prefix) != number)
                        or re.search(r'第\s*\d+\s*[集话話回]|(?i:EP?)\s*\d+', tail)
                        or re.match(r'\s*[-~～+至到]\s*\d+(?!\d|[pPiIkK])', tail)):
                    reject(item, 'ambiguous_episode')
                    continue
                if number != episode:
                    reject(item, 'episode')
                    continue
                if season > 1 and not season_evidence:
                    reject(item, 'season_unknown')
                    continue
                if not binding and (not (trusted_indexes or share_inherited) or target_issue or technical is None):
                    reject(item, 'identity')
                    continue
                # Continue through the same episode, edition, extras, parent
                # and file-size gates as a conventional E01 release.
                suffix = technical if technical is not None else tail
                file_title = f'E{number:02d} {suffix}'
                confirmed_episode = number
            # Reject combined episodes before trimming any identity text.
            episode_tokens = re.findall(r'(?i)(?<![A-Za-z])EP?0*\d{1,4}\b|(?<=\d)EP?0*\d{1,4}\b', file_title)
            if len(episode_tokens) > 1:
                reject(item, 'ambiguous_episode')
                continue
            release_suffix = ''
            token = re.search(r'(?i)S0*(\d{1,2})[ ._-]*EP?0*(\d{1,4})\b', file_title)
            if token:
                if (int(token.group(1)), int(token.group(2))) != (season, episode):
                    reject(item, 'episode')
                    continue
                if re.match(r'(?i)[ ._-]*EP?0*\d{1,4}\b', file_title[token.end():]):
                    reject(item, 'ambiguous_episode')
                    continue
                release_suffix = file_title[token.end():]
                file_title = file_title[:token.start()]
            else:
                episode_match = re.search(r'(?i)\bEP?0*(\d{1,4})\b', file_title)
                if episode_match and int(episode_match.group(1)) != episode:
                    reject(item, 'episode')
                    continue
                if episode_match:
                    release_suffix = file_title[episode_match.end():]
                    file_title = file_title[:episode_match.start()]
                elif not target_issue:
                    from quark_vod.engine.matching.episode_rules import _parse_cn_number
                    cn_match = re.search(r'第\s*([0-9零〇一二两三四五六七八九十百]{1,6})\s*[集话話回]', file_title)
                    cn_ep = _parse_cn_number(cn_match.group(1)) if cn_match else None
                    if cn_match and cn_ep:
                        if cn_ep != episode:
                            reject(item, 'episode')
                            continue
                        release_suffix = file_title[cn_match.end():]
                        file_title = file_title[:cn_match.start()]
                        confirmed_episode = cn_ep
            if re.match(r'\s*[-~～+]\s*\d{1,4}\b', release_suffix):
                reject(item, 'edition')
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
                reject(item, 'edition')
                continue
            if re.search(r'花絮|预告|特辑|采访|幕后|番外|彩蛋|纯享|看点|解说|速看|试看|(?i:\b(?:MV|OP|ED|NCOP|NCED|PV|CM)\b)', release_suffix):
                reject(item, 'extras')
                continue
            if target_issue and re.search(r'加更|加码|日记|岛民可见|会员', release_suffix):
                reject(item, 'extras')
                continue
            if season != 0 and re.search(r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|SP|Special|Live[ ._-]*Action)(?![A-Za-z])', release_suffix):
                reject(item, 'edition')
                continue
            if release_suffix and not binding and not _release_suffix_known(release_suffix, _context):
                reject(item, 'identity')
                continue
            season_match = re.search(r'(?i)(?:第\s*\d+\s*季|Season\s*\d{1,2}|\bS0*\d{1,2}\b)', file_title)
            if season_match:
                file_title = file_title[:season_match.start()] + file_title[season_match.end():]
            file_title = _without_release_years(file_title, _context.names)
            file_title = re.sub(r'(?i)(?:\b4k\b|\b2160p?\b|\b1080p?\b|\b720p?\b|\bhdr\d*\b|\bweb[- ]?dl\b|\bbluray\b|\bremux\b)', '', file_title)
            file_title = file_title.strip(' ._-()[]')
            parent_identity = any(trusted_parent(p) for p in parents) or share_inherited
            conflicting_parent = any(
                re.search(r'[一-龥]', p) and not trusted_parent(p)
                and not _is_structural_subdir(p, season)
                for p in identity_parents
            )
            raw_file_name = item.get('file_name', '')
            bare_num_match = (
                re.match(r'^0*(\d{1,4})(?:~|(?:\s*[._\- ]*\s*))(.+)$', file_title)
                if not token and not episode_match and not target_issue
                and not label_identity(file_title, _context, evidence_text=raw_file_name).matched
                and parent_identity and not conflicting_parent else None
            )
            if bare_num_match:
                cand_ep = int(bare_num_match.group(1))
                cand_tail = bare_num_match.group(2).strip()
                if (1 <= cand_ep <= 2500 and not _compact(cand_tail)) or (
                    1 <= cand_ep <= 2500 and _release_suffix_known(cand_tail, _context)
                ):
                    if cand_ep != episode:
                        reject(item, 'episode')
                        continue
                    file_title = f'{cand_ep}'
                    release_suffix = cand_tail
            if file_title and not label_identity(file_title, _context, evidence_text=raw_file_name).matched and not re.fullmatch(r'0*\d{1,4}', file_title):
                if _compact(file_title) and _release_suffix_known(file_title, _context) and parent_identity and not conflicting_parent:
                    file_title = ''
            if not file_title and not binding and not parent_identity:
                reject(item, 'identity')
                continue
            if file_title:
                if not label_identity(file_title, _context, evidence_text=raw_file_name).matched and not binding:
                    # Unknown Latin translation or numeric episode labels
                    # may inherit an exact directory's identity. Known
                    # conflicting Chinese names/versions never do.
                    unknown_name = not re.search(r'[一-龥\uac00-\ud7af\u3040-\u30ff]', file_title)
                    from quark_vod.engine.search.search import trusted_initial_alias
                    alias_identity=trusted_initial_alias(title, path, year=wanted_year,season=season,episode=episode)
                    explicit_variant = re.search(r'(?i)\b(?:OVA|OAD|SP|Special|Movie|Anime|Live[ ._-]*Action)\b|\d', file_title)
                    numeric_episode = re.fullmatch(r'0*\d{1,4}', file_title)
                    if numeric_episode:
                        unknown_name = int(file_title) == episode
                        explicit_variant = False
                    # A translated basename loses its title at the episode
                    # token, but its tail must still be technical metadata.
                    # Do not silently discard another work/adaptation/part.
                    safe_suffix = re.sub(
                        r'(?i)-(?!(?:Part\d*|Movie|OVA|OAD|SP|Special|Anime|Extended|Uncut|Remastered)$)[A-Za-z0-9]{2,14}$',
                        '', release_suffix)
                    safe_suffix = re.sub(r'(?i)(?<![A-Za-z0-9])(?:WEB[- ]?DL|WEBRIP|BLURAY|REMUX|2160p?|1080p?|720p?|4k|HDR\d*|HEVC|AVC|AAC|H\.?26[45]|X26[45]|DDP?\d?(?:\.\d)?)(?![A-Za-z0-9])', '', safe_suffix)
                    suffix_is_metadata = not safe_suffix.strip(' ._-()[]') or parent_identity
                    if not (alias_identity or unknown_name and not explicit_variant and parent_identity and not conflicting_parent and suffix_is_metadata):
                        reject(item, 'identity')
                        continue
                    if numeric_episode:
                        # The exact parent and numeric leaf already prove
                        # this episode. Do not let the weak-name AI stage
                        # overwrite that deterministic context later.
                        confirmed_episode = episode
        video={'path':path,'name':item['file_name'],'size':item.get('size') or 0,'share':item,'media_type':'tv' if episode else 'movie'}
        if binding:
            confirmed_episode = binding['episode']
        if episode and confirmed_episode is None:
            parsed = parse_release(episode_name, season)
            if parsed.episode is None:
                reject(item, 'episode_unknown')
                continue
            confirmed_episode = parsed.episode
        if confirmed_episode is not None:
            video['_confirmed_episode'] = confirmed_episode
        reject(item, 'episode')
        videos.append(video)
    if not episode:
        features = [v for v in videos if v['size'] >= 350 * 1024**2]
        for video in videos:
            if video['size'] < 350 * 1024**2:
                reject(video['share'], 'short')
        # Count potential features before filtering by requested variant or ID.
        sole = complete and sum(
            1 for item in files
            if not item.get("dir") and (item.get("size") or 0) >= 350 * 1024**2
            and is_candidate_video(item.get("file_name", ""), item.get("size") or 0)
        ) == 1
        videos = []
        for video in features:
            stem = os.path.splitext(video['name'])[0]
            if (label_identity(stem, _context).matched
                    or file_key(video['share']) in _bindings
                    or _movie_parent_tech_match(video, _context, share_title if sole else '')):
                videos.append(video)
            else:
                reason = release_tokens.unresolved_reason(stem)
                if reason == 'identity' and len(features) > 1:
                    reason = 'multiple_unproven_features'
                reject(video['share'], reason)
    matches = self.match_episode_videos(videos,season,episode)
    if (preferred_dir or preferred_tier) and matches:
        from quark_vod.engine.quality.quality import video_quality_hint, video_rank
        from quark_vod.application.automation.season_preferences import dir_affinity, tier_preference_key
        matches = sorted(matches, key=lambda video: (
            dir_affinity(video.get('path') or video.get('relative_path') or video.get('file_name', ''), preferred_dir),
            tier_preference_key(video_quality_hint(video.get('share') or video,
                relative_path=video.get('path') or video.get('relative_path', ''),
                share_title=share_title).get('tier', 'unknown'), preferred_tier),
            video_rank(video)), reverse=True)
    return matches
