"""Work identity shared by playback, state lookup and STRM activation."""
from dataclasses import dataclass
from functools import lru_cache
import re
import unicodedata


# 匹配所有 Unicode 格式控制符、零宽空格、方向标记、非标准空格（如 ​ 等）
INVISIBLE_CHARS_PATTERN = re.compile(r"[​-‏‪-‮﻿ 　\t\r\n]+")


def strip_invisible(text):
    """仅清除 Unicode 格式控制符/零宽空格/方向符/非标准空白，保留年份与片名原貌。

    与 sanitize_title 的区别：sanitize_title 用于「检索关键词」（需要去年份，
    否则网盘站按纯片名建索引会搜不到）；本函数用于「需要保留年份的场合」，
    如 strm 的 pending 占位参数、作品身份判定。
    """
    if not text:
        return ""
    s = INVISIBLE_CHARS_PATTERN.sub(" ", str(text))
    return re.sub(r"\s+", " ", s).strip()


def normalize(text):
    text = unicodedata.normalize('NFKC', text or '')
    return ' '.join(''.join(c for c in text if unicodedata.category(c) != 'Cf').split())


def split_title(title):
    title = normalize(title)
    match = re.search(r'\s*\(((?:19|20)\d{2})\)$', title)
    return (title[:match.start()].strip(), match.group(1)) if match else (title, '')


def same_title(a, b):
    """Unknown years are not proof of identity with a dated remake."""
    an, ay = split_title(a)
    bn, by = split_title(b)
    return bool(an) and an.casefold() == bn.casefold() and ay == by


@lru_cache(maxsize=4096)
def protection_key(title):
    core, year = split_title(title)
    return core.casefold(), year


def matches_protection(title, years_by_core):
    """Undated pins and undated requests match any year of the same title."""
    core, year = protection_key(title)
    years = years_by_core.get(core)
    if years and (not year or "" in years or year in years):
        return True
    # Older pins stripped the last parenthesized suffix, even for e.g. (OVA).
    legacy, separator, _ = core.rpartition(" (")
    return bool(separator and core.endswith(")") and "" in years_by_core.get(legacy, ()))


def aliases_from_detail(detail):
    names = [detail.get('original_title'), detail.get('original_name')]
    alt = detail.get('alternative_titles') or {}
    names.extend(x.get('title') for x in alt.get('titles', alt.get('results', [])) if isinstance(x, dict))
    for row in (detail.get('translations') or {}).get('translations', []):
        if row.get('iso_639_1') in {'en', 'zh', 'ja', 'ko'}:
            data = row.get('data') or {}
            names.extend([data.get('title'), data.get('name')])
    names.extend(s.get('name') for s in detail.get('seasons', [])
                 if s.get('name') and not re.fullmatch(r'(?i)season\s*\d+|第.+季', s['name']))
    return list(dict.fromkeys(str(n).strip() for n in names if str(n or '').strip()))[:24]


def confirmation_aliases(detail, title, original, season):
    """Match the alias selection used by existing cinema confirmation snapshots."""
    values = [original]
    alternative = detail.get('alternative_titles') or {}
    for row in alternative.get('titles', alternative.get('results', [])):
        if row.get('iso_3166_1') in ('CN', 'HK', 'TW', 'US', 'GB', 'JP', 'KR'):
            values.append(row.get('title', ''))
    for row in (detail.get('translations') or {}).get('translations', []):
        if row.get('iso_639_1') in ('en', 'zh', 'ja', 'ko'):
            data = row.get('data') or {}
            values.append(data.get('name') or data.get('title') or '')
    for row in detail.get('seasons', []):
        name = row.get('name') or ''
        if row.get('season_number') == season and name and not re.fullmatch(
                r'Season\s*\d+|第\s*[零〇一二三四五六七八九十百\d]+\s*季|Specials|特别篇', name, re.I):
            values.append(name)
    return tuple(dict.fromkeys(value.strip() for value in values
                               if value and value.strip().casefold() != title.casefold()))[:20]


def media_kind(cat, season=0):
    if '动漫' in cat or '动画' in cat:
        return 'anime'
    if season > 0 or ('剧' in cat and '电影' not in cat) or '综艺' in cat:
        return 'tv'
    return 'movie'


@dataclass(frozen=True)
class Work:
    cat: str
    title: str
    season: int = 0
    episode: int = 0
    variant: str = ""
    media_type: str = ""

    def __post_init__(self):
        object.__setattr__(self, 'cat', normalize(self.cat))
        object.__setattr__(self, 'title', normalize(self.title))
        if (not self.title or type(self.season) is not int or type(self.episode) is not int
                or self.season < 0 or self.episode < 0):
            raise ValueError('标题或季集参数无效')
        if self.variant not in ('', 'hdr', 'sdr', 'dubbed', 'remux'):
            raise ValueError('未知播放版本')
        if (self.season > 0 and self.episode == 0
                or self.season == 0 and self.episode > 0
                and self.media_type not in ('tv','anime')
                and media_kind(self.cat) == 'movie'):
            raise ValueError('电影使用 0/0；特别篇使用 Season 00 与明确剧集分类')

    @property
    def key(self):
        return (self.cat, self.title.casefold(), self.season, self.episode, self.variant)

    @property
    def args(self):
        return self.cat, self.title, self.season, self.episode

    @property
    def options(self):
        return {'variant': self.variant} if self.variant else {}
