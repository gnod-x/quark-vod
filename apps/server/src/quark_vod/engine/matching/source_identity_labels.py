"""Work and release-label evidence using the engine's text normalization."""

from dataclasses import dataclass
from functools import lru_cache
import os
import re

from quark_vod.domain.identity import split_title
from quark_vod.domain.season_coverage import season_coverage
from quark_vod.domain.source_identity_rules import WorkContext, release_year_conflicts, strip_specs
from quark_vod.engine.matching.text_normalization import (
    is_low_information_alias,
    normalize_title_text,
    strip_neutral_decorations,
)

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
    from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage

    wanted_year = split_title(context.title)[1]
    years = _release_years(value, context.names)
    if not wanted_year or not years or all(year == wanted_year for year in years):
        return False
    coverage = _extract_season_coverage(normalize_identity_text(value)) if context.season > 0 else None
    exact_season = bool(season_evidence or coverage is not None and context.season in coverage)
    return release_year_conflicts(
        wanted_year, years, season=context.season,
        tv_evidence=bool(context.episode or exact_season), season_evidence=exact_season,
        edition=context.season > 0 and _edition_conflict(value, context),
    )


def _same_work_parent_year_conflict(value, context, *, season_evidence=False):
    from quark_vod.domain.season_coverage import air_date_markers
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
    from quark_vod.domain.season_coverage import air_date_markers
    from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage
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
    text = strip_specs(text, _known_name_spans(text, names))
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
        from quark_vod.domain.season_coverage import parse_season_number as _parse_cn_or_int
        return (_parse_cn_or_int(season_episode.group(1)) == season
                and (not episode or _parse_cn_or_int(season_episode.group(2)) == episode))
    return False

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
    from quark_vod.domain.season_coverage import classify_stem
    from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage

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
        from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage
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
    text = strip_specs(text, _known_name_spans(text, context.names))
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


def _numbered_sequel(value, context):
    text = normalize_identity_text(value)
    return any(re.search(re.escape(normalize_identity_text(name))
                         + r'[ ._-]*([2-9]|[1-9]\d)(?![\dA-Za-z])', text, re.I)
               for name in context.names if name and not name[-1].isdigit())


def _hard_conflict(value, context, *, share=False, season_evidence=False):
    text = normalize_identity_text(value)
    if (_edition_conflict(text, context) or _part_conflict(text, context)
            or _numbered_sequel(text, context)):
        return True
    if (not share or context.season == 0) and _year_conflict(
            text, context, season_evidence=season_evidence):
        return True
    if any(word in text and word not in context.title for word in ('短剧', '微短剧')):
        return True
    # Check every ancestor: a later S02 must not hide an outer S01 directory.
    return context.season > 0 and any(
        (coverage := season_coverage(part)) is not None
        and context.season not in coverage for part in text.split('/')
    )
