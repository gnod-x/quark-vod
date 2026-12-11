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

PARSER_VERSION = 2
_INDEX_LOCK = threading.RLock()
_INDEXES = OrderedDict()
_MAX_INDEXES = 8
_GLYPHS = str.maketrans('愛戀傳宮後', '爱恋传宫后')
_SEPARATORS = re.compile(r'[\W_]+', re.UNICODE)
_TECH = re.compile(
    r'(?i)2160[pi]?|1440[pi]?|1080[pi]?|720[pi]?|576[pi]?|480[pi]?|'
    r'4k|2k|uhd|fhd|hdr10p?|hdr|sdr|sd|dovi|dv|remux|bluray|webrip|webdl|'
    r'hevc|avc|h26[45]|x26[45]|aac|eac3|ac3|ddp?[257]1|dts(?:hd)?|atmos|'
    r'10bit|8bit|12bit|(?:24|25|30|50|60|120)fps|'
    r'高码率|高码|臻彩|高清|超清|蓝光|原盘|杜比视界|官方中字|官中|繁转简|简繁|'
    r'中字|国语|粤语|双语|内封|生肉|熟肉|正片|全集|合集|完结|'
    r'全\d+集|单集\d+(?:g|gb|m|mb)|更新至\d+集|'
    r'韩综|综艺|真人秀|国产剧|德剧|美剧|英剧|韩剧|日剧|泰剧|港剧|台剧')


def _compact(value):
    value = unicodedata.normalize('NFKC', value or '').casefold()
    value = value.replace('亻扁', '偏').translate(_GLYPHS)
    return _SEPARATORS.sub('', value)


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

    @property
    def names(self):
        from .identity import split_title
        return tuple(dict.fromkeys([split_title(self.title)[0], *self.aliases]))

    @property
    def revision(self):
        # Episode-independent identity, usable for directory and season indexes.
        return fingerprint([self.tmdb_id, self.media_type, self.title, self.names,
                            self.season, self.variant, self.episode_table, PARSER_VERSION])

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


def label_identity(value, context, *, parent=False):
    return _label_identity(value, context.title, context.season, context.names, parent)


def _known_name_spans(text, names):
    spans = []
    for name in names:
        compact_name = _compact(name)
        if not compact_name:
            continue
        pattern = r"(?<![A-Za-z0-9])[\W_]*" + r"[\W_]*".join(
            re.escape(char) for char in compact_name
        ) + r"[\W_]*(?![A-Za-z0-9])"
        spans.extend(match.span() for match in re.finditer(pattern, text, re.IGNORECASE))
    return spans


def _release_years(value, names):
    text = unicodedata.normalize('NFKC', value or '').translate(_GLYPHS)
    title_spans = _known_name_spans(text, names)
    return [match.group(0) for match in re.finditer(r'(?<!\d)(?:19|20)\d{2}(?!\d)', text)
            if not any(start <= match.start() and match.end() <= end for start, end in title_spans)]


def _without_release_years(value, names):
    text = unicodedata.normalize('NFKC', value or '').translate(_GLYPHS)
    title_spans = _known_name_spans(text, names)
    return re.sub(
        r'(?<!\d)(?:19|20)\d{2}(?!\d)',
        lambda match: match.group(0) if any(
            start <= match.start() and match.end() <= end for start, end in title_spans
        ) else ' ',
        text,
    )


def _same_work_parent_year_conflict(value, context, *, season_evidence=False):
    from .episode_rules import air_date_markers
    from .identity import split_title
    text = unicodedata.normalize('NFKC', value or '')
    for match, valid in reversed(air_date_markers(text)):
        if valid:
            text = text[:match.start()] + text[match.end():]
    wanted_year = split_title(context.title)[1]
    years = _release_years(text, context.names)
    if not wanted_year or not any(year != wanted_year for year in years):
        return False
    if context.season > 1:
        from .search import _extract_season_from_name
        if season_evidence or _extract_season_from_name(text) == context.season:
            return False
    title_only = _without_release_years(text, context.names)
    evidence = _label_identity(
        title_only, context.title, context.season, context.names, True
    )
    return evidence.matched


@lru_cache(maxsize=4096)
def _label_identity(value, title, season, names, parent):
    """Consume whole known title/alias spans, in any language or order.

    Unknown prefix/suffix text is retained. No substring/fuzzy acceptance occurs.
    """
    from .episode_rules import air_date_markers
    from .identity import split_title
    from .search import _extract_season_coverage
    text = unicodedata.normalize('NFKC', value or '')
    numbered = re.match(r'^\d+[-_ ]+', text)
    if numbered:
        token_end = numbered.start() + len(numbered.group(0).rstrip(' -_'))
        title_prefix = any(
            start == 0 and end >= token_end
            for start, end in _known_name_spans(text, names)
        )
        if not title_prefix:
            text = text[numbered.end():]
    text = re.sub(r'^(?:\[\d+\]\s*|[A-Za-z]\s+|[A-Za-z](?=[【\[]))+', '', text)
    text = re.sub(r'^(?:[【\[](?:韩综|综艺|剧集|真人秀|韩剧|日剧|美剧|英剧|电影|动漫)[】\]]\s*)+', '', text)
    if parent:
        # A full date decorating an ancestor is an upload note, not premiere year.
        for match, valid in reversed(air_date_markers(text)):
            if valid:
                text = text[:match.start()] + text[match.end():]
    year = split_title(title)[1]
    years = _release_years(text, names)
    coverage = _extract_season_coverage(text)
    if year and years and any(found != year for found in years):
        if not (season > 1 and coverage and season in coverage):
            return TitleEvidence(False, remainder=text)
    text = _without_release_years(text, names)
    text = re.sub(r'(?i)(?<![A-Za-z])S\d{1,2}(?:[ ._-]*EP?\d{1,4})?|Season\s*\d{1,2}|'
                  r'第\s*[0-9一二两三四五六七八九十]+\s*季|全\s*[0-9一二两三四五六七八九十]+\s*季', '', text)
    rest = _compact(text)
    names = sorted(((_compact(name), name) for name in names if name), reverse=True,
                   key=lambda pair: len(pair[0]))
    consumed = []
    while rest:
        known = next(((key, name) for key, name in names if key and rest.startswith(key)), None)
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
    return TitleEvidence(bool(consumed) and not rest, tuple(consumed), rest)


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
    from .episode_rules import classify_by_rules, air_date_markers, variety_episode_label
    from .search import _extract_season_from_name
    episode, strength = classify_by_rules(name, season)
    return ParsedRelease(name, episode, strength, _extract_season_from_name(name),
        tuple(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', name)),
        tuple(value for _, value in air_date_markers(name)), variety_episode_label(name))


@dataclass
class DirectoryIndex:
    revision: str
    parsed: dict
    episodes: dict = field(default_factory=dict)
    decisions: OrderedDict = field(default_factory=OrderedDict)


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


def directory_index(files, context):
    revision = inventory_fingerprint(files)
    key = (revision, context.revision)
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
    index = DirectoryIndex(revision, parsed, episodes)
    with _INDEX_LOCK:
        _INDEXES[key] = index
        while len(_INDEXES) > _MAX_INDEXES or sum(len(index.parsed) for index in _INDEXES.values()) > 12000:
            _INDEXES.popitem(last=False)
    return index


REASONS = {
    'blocked': ('conflict', '文件已封禁'),
    'not_video': ('conflict', '不是视频文件'),
    'short': ('conflict', '时长或体积不足'),
    'not_selected': ('conflict', '不是所选精确文件'),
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


def file_key(item):
    return (str(item.get('fid', '')), item.get('relative_path') or item.get('file_name', ''))


def _edition_conflict(value, context):
    # Known work names can legitimately contain an adaptation label. Additional
    # labels elsewhere in the release remain conflicting identity evidence.
    text = value
    for name in sorted(context.names, key=len, reverse=True):
        text = re.sub(re.escape(name), '', text, flags=re.I)
    return bool(re.search(
        r"(?i)(?<![A-Za-z0-9])(?:Director(?:[ ._-]*['’]?s)?[ ._-]*Cut"
        r"|Theatrical(?:[ ._-]*(?:Cut|Edition|Version))?"
        r"|Extended(?:[ ._-]*(?:Cut|Edition|Version))?"
        r"|Uncut|Unrated|Version[ ._-]*\d+"
        r"|Anime|Movie|OVA|OAD|SP|Special|Live[ ._-]*Action)(?![A-Za-z0-9])"
        r"|真人版|电影版|電影版|剧场版|劇場版|动画版|動畫版"
        r"|美版|翻拍版|重拍版"
        r"|导演剪辑版|導演剪輯版|剪辑版|剪輯版|加长版|加長版|未分级版|未分級版",
        text,
    ))


def _release_suffix_known(value, context):
    text = value
    # Release groups must occupy the last delimited segment. They do not
    # authorize any unknown title or edition elsewhere in the suffix.
    text = re.sub(r'(?i)(?<!WEB)-[A-Za-z0-9]{2,24}$', '', text)
    text = re.sub(r'[-【\[][^/【】\[\]]{1,32}(?:字幕组|字幕組|压制组|壓制組)[】\]]?$', '', text)
    if context.episode_title:
        text = text.replace(context.episode_title, '')
    for name in sorted(context.names, key=len, reverse=True):
        text = re.sub(re.escape(name).replace(r'\ ', r'[ ._-]+'), '', text, flags=re.I)
    rest = _compact(text)
    if context.season == 0:
        rest = re.sub(r'(?i)special|ova|oad|sp', '', rest)
    extra_metadata = re.compile(
        r'(?i)remastered|remaster|part\d{1,2}|truehd(?:[257]1)?|'
        r'dtshdma(?:[257]1)?|aac[257][01]|ddp?[257][01]|'
        r'flac|opus|chs|cht|eng|multi|国粤双语|國粵雙語|多音轨|多音軌|'
        r'双音轨|雙音軌|简中|簡中|繁中|简繁|簡繁|特效字幕|内封简繁|內封簡繁'
    )
    while rest:
        match = extra_metadata.match(rest) or _TECH.match(rest)
        if not match:
            return False
        rest = rest[match.end():]
    return True


def resolve_inventory(transfer, files, context, *, selected_fid='', share_title='',
                      preferred_dir='', preferred_tier='', complete=True, bindings=None):
    index = directory_index(files, context)
    decision_key = fingerprint([context.episode, context.aired, context.episode_title, context.episode_offset,
                       selected_fid, share_title, preferred_dir, preferred_tier,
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
        aliases=context.aliases, variant=context.variant, selected_fid=selected_fid,
        episode_offset=context.episode_offset, aired=context.aired, share_title=share_title,
        preferred_dir=preferred_dir, preferred_tier=preferred_tier,
        episode_title=context.episode_title, _rejected=rejected, _context=context,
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
                            'ambiguous_episode', 'date', 'issue'} for decision in decisions.values()):
        return 'conflict'
    return 'missing'


# Structural gates retained from the existing selector; every rejection now
# emits its real decision through the shared resolution result.
from .transfer import TransferFailed, SUBTITLE_EXTS, _EXTRAS_RE, _is_structural_subdir, is_candidate_video

def _select_candidates(self, files, title, season, episode, *, aliases=(), variant="",
                       selected_fid="", episode_offset=0, aired="", share_title="",
                       preferred_dir="", preferred_tier="", episode_title="", _rejected=None, _context=None, _bindings=None):
    from .search import _extract_season_from_name, _extract_season_coverage
    from .identity import split_title
    from .episode_rules import (air_date_markers, variety_episode_label, has_variety_label,
                                replace_variety_label)

    target_issue = variety_episode_label(episode_title)
    aired_dates = air_date_markers(aired)
    aired_date = aired_dates[0][1] if len(aired_dates) == 1 else ''

    def trusted_parent(parent):
        return label_identity(parent, _context, parent=True).matched

    def reject(item, code):
        _rejected[file_key(item)] = code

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
            reject(item, 'blocked')
            continue
        if not is_candidate_video(item.get('file_name', ''), item.get('size') or 0):
            reject(item, 'not_video')
            continue
        from .quality import _positive
        duration = _positive(item.get('duration') or item.get('video_duration'))
        if season > 0 and 0 < duration < 300 and (item.get('size') or 0) < 200*1024**2:
            reject(item, 'short')
            continue
        if os.path.splitext(item.get('file_name',''))[1].lower() in SUBTITLE_EXTS:
            reject(item, 'not_video')
            continue
        if selected_fid and str(item.get('fid','')) != str(selected_fid):
            reject(item, 'not_selected')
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
        season_evidence = season > 1 and (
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
        if not episode and any(_edition_conflict(parent, _context) for parent in path.split('/')[:-1]):
            reject(item, 'edition')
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
        if has_variety_label(file_title) and not issue:
            reject(item, 'ambiguous_episode')
            continue
        if issue:
            if not episode or not target_issue:
                reject(item, 'issue_unknown')
                continue
            if issue != target_issue:
                reject(item, 'issue')
                continue
            if dates and (not aired_date or len(dates) != 1 or dates[0][1] != aired_date):
                reject(item, 'date')
                continue
            episode_name = replace_variety_label(file_title, f' S{season:02d}E{episode:02d} ')
            for match, _ in reversed(air_date_markers(episode_name)):
                episode_name = episode_name[:match.start()] + episode_name[match.end():]
            file_title = episode_name
            confirmed_episode = episode
        elif dates:
            if not episode or not aired_date or len(dates) != 1 or dates[0][1] != aired_date:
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
        absolute=self.extract_episode_num(file_title,season)
        parent_labels=(item.get('relative_path') or '').split('/')[:-1]
        if episode and any((covered := _extract_season_coverage(parent)) is not None
                           and season not in covered for parent in parent_labels):
            reject(item, 'season')
            continue
        if season != 0 and _EXTRAS_RE.search(path):
            reject(item, 'extras')
            continue
        trusted_indexes = [i for i, parent in enumerate(parent_labels) if trusted_parent(parent)]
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
            if not trusted_indexes or not any(_extract_season_from_name(p) == season for p in parent_labels):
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
        named_years=_release_years(item['file_name'], _context.names)
        # Later seasons may carry their own release year, distinct from series premiere.
        parents=path.split('/')[:-1]
        indicated=[_extract_season_from_name(parent) for parent in parents]
        explicit_season = _extract_season_from_name(item['file_name'])
        season_year_allowed = season > 1 and (explicit_season == season or season in indicated)
        if wanted_year and named_years and any(value != wanted_year for value in named_years) and not season_year_allowed:
            reject(item, 'year')
            continue
        if wanted_year and named_years and wanted_year not in named_years and season_year_allowed:
            file_years = {int(value) for value in named_years}
            if max(file_years) < 2010 or abs(max(file_years) - int(wanted_year)) > 10:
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
            if not file_title and not binding and not any(trusted_parent(p) for p in parents):
                reject(item, 'identity')
                continue
            if file_title:
                if not label_identity(file_title, _context).matched and not binding:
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
        features=[v for v in videos if v['size']>=350*1024**2]
        matched=[]
        for video in features:
            stem = os.path.splitext(video['name'])[0]
            stem = re.sub(r'(?i)(?<!WEB)-[A-Za-z0-9]{2,24}$', '', stem)
            if label_identity(stem, _context).matched or file_key(video['share']) in _bindings:
                matched.append(video)
            else:
                reject(video['share'], 'identity')
        if matched:
            videos=matched
        elif len(features)>1:
            raise TransferFailed('电影分享含多个无法确认身份的正片，拒绝按体积猜选')
        else:
            videos=[]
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
