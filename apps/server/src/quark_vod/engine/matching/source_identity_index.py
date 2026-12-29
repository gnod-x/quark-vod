"""Bounded inventory indexes and the ordered evidence shared by both selection paths."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import os
import re
import threading

import quark_vod.domain.season_coverage as programme_labels
from quark_vod.domain.identity import split_title
from quark_vod.domain.media_quality import matches_variant, parse_media_tags
from quark_vod.domain.source_identity_rules import (
    WorkContext, combined_episode, explicit_episode_tokens, file_key, fingerprint,
    is_candidate_video, media_rejection, numbered_episode_conflicts, parse_release,
    programme_rejection, release_name, release_path, release_size, season_structure,
)
from quark_vod.domain.season_coverage import (
    _parse_cn_number, air_date_markers, has_variety_label, replace_variety_label,
    season_coverage, season_number, variety_episode_label,
)
from quark_vod.engine.matching.source_identity_labels import (
    _NUMBERED_EPISODE, _edition_conflict, _is_movie_trailer, _movie_episode_conflict,
    _movie_sequel, _numbered_metadata, _part_conflict, _same_work_parent_year_conflict,
    _year_conflict, label_identity, normalize_identity_text,
)
from quark_vod.engine.transfer.transfer_runtime import _EXTRAS_RE, _is_structural_subdir

_INDEX_LOCK = threading.RLock()
_INDEXES = OrderedDict()
_MAX_INDEXES = 8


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


def _duration(item):
    try:
        return float(item.get('duration') or item.get('video_duration') or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def inventory_fingerprint(files):
    # Tokens/cookies are deliberately absent even from the in-memory index.
    keys = ('fid', 'parent_fid', 'file_name', 'relative_path', 'video_width', 'video_height',
            'video_max_resolution', 'dir')
    rows = []
    for item in files:
        row = {key: item.get(key) for key in keys}
        row.update(size=release_size(item),
                   duration=_duration(item),
                   ban=item.get('ban') is True, bad_content=item.get('bad_content') is True,
                   season_structure=sorted(season_structure(item)))
        rows.append(row)
    return fingerprint(sorted(rows, key=lambda row: (
        str(row['fid']), row['relative_path'] if isinstance(row['relative_path'], str) else '',
    )))


def directory_index(files, context, *, transfer=None, revision=None, parse_release=parse_release):
    revision = revision or inventory_fingerprint(files)
    parser_key = _transfer_parser_key(transfer)
    key = (revision, context.season, parser_key)
    with _INDEX_LOCK:
        cached = _INDEXES.get(key)
        if cached is not None:
            _INDEXES.move_to_end(key)
            return cached
    parsed = {release_name(item): parse_release(release_name(item), context.season)
              for item in files}
    episodes = {}
    for name, release in parsed.items():
        if release.episode is not None:
            episodes.setdefault(release.episode, []).append(name)
    episode_numbers, structure = inventory_evidence(files, context.season, transfer)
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


@dataclass(frozen=True)
class _StaticFileFact:
    static_reject: str | None = None
    exact_episode: int | None = None


@dataclass(frozen=True)
class _SeasonProfile:
    parent_trusted: dict
    facts: dict


def inventory_evidence(files, season, transfer):
    episode_numbers, structure = {}, set()
    for item in files:
        if transfer is not None:
            episode_numbers[file_key(item)] = transfer.extract_episode_num(release_name(item), season)
        structure.update(season_structure(item))
        for part in release_path(item).split('/'):
            structure.update(season_coverage(part) or ())
    return episode_numbers, structure


@dataclass(frozen=True)
class IdentityOps:
    label_identity: Callable = label_identity
    is_candidate_video: Callable = is_candidate_video
    parse_release: Callable = parse_release


def _without_upload_notes(name, episode, aired_date, target_issue):
    # A dated suffix can decorate a known numbered episode. Removing it must
    # preserve the original episode evidence, including a conflicting number.
    if not episode or aired_date or target_issue or has_variety_label(name):
        return name
    stem, extension = os.path.splitext(name)
    if not re.match(r'^0*\d{1,4}~(?:\[|\s*第\s*\d+\s*[集话話回])'
                    r'|^(?:\d{1,4}[-~])?第\s*\d+\s*[集话話回]', stem):
        return name
    for match, valid in reversed(air_date_markers(stem)):
        start, end = match.span()
        if not valid or start == 0:
            return name
        if stem[start - 1:end + 1].startswith('[') and stem[end:end + 1] == ']':
            stem = stem[:start - 1] + stem[end + 1:]
        elif stem[start - 1] == '-' and end == len(stem):
            stem = stem[:start - 1]
        else:
            return name
    return stem + extension


@dataclass(frozen=True)
class _ProgrammeEvidence:
    name: str
    episode: int | None = None
    extra: str = ""
    reason: str | None = None


def _programme_evidence(name, context, target_issue, aired_date):
    season, episode = context.season, context.episode
    issue = variety_episode_label(name)
    dates = air_date_markers(name)
    kind = programme_labels.segment(name, season)['kind'] if issue else None
    target_kind = programme_labels.segment(context.episode_title, season)['kind'] if target_issue and issue else None
    reason = programme_rejection(
        ambiguous=has_variety_label(name) and not issue, issue=issue, target_issue=target_issue,
        kind=kind, target_kind=target_kind, dates=tuple(date for _, date in dates),
        aired=aired_date, episode=episode,
    )
    if reason:
        return _ProgrammeEvidence(name, reason=reason)
    marker = f' S{season:02d}E{episode:02d} '
    if issue:
        if kind != 'main' and season:
            extra = programme_labels.named_extra(name, context.episode_title, season, aired_date)
            if not extra:
                return _ProgrammeEvidence(name, reason='extras')
            rewritten = name.replace(extra, marker)
        else:
            extra = ''
            rewritten = replace_variety_label(name, marker)
        for match, _ in reversed(air_date_markers(rewritten)):
            rewritten = rewritten[:match.start()] + rewritten[match.end():]
        return _ProgrammeEvidence(rewritten, episode, extra)
    if dates:
        start, end = dates[0][0].span()
        remainder = name[:start] + name[end:]
        explicit = re.search(r'(?i)S(\d+)[ ._-]*EP?(\d+)', remainder)
        if explicit and tuple(map(int, explicit.groups())) != (season, episode):
            return _ProgrammeEvidence(name, reason='episode')
        if target_issue:
            label = os.path.splitext(remainder)[0]
            if explicit:
                label = label[:explicit.start()] + label[explicit.end():]
            label = label.strip(' ._-').removeprefix(split_title(context.title)[0])
            if not _is_structural_subdir(label, season):
                return _ProgrammeEvidence(name, reason='identity')
        rewritten = (remainder[:explicit.start()] + marker + remainder[explicit.end():]
                     if explicit else name[:start] + marker + name[end:])
        return _ProgrammeEvidence(rewritten, episode)
    return _ProgrammeEvidence(name)


@dataclass
class InventoryGate:
    context: WorkContext
    structure: set | frozenset
    share_trusted: bool
    ops: IdentityOps = IdentityOps()
    parents: dict = field(default_factory=dict)
    episode_specific: dict = field(default_factory=dict)

    def trusted(self, parent):
        if parent not in self.parents:
            self.parents[parent] = self.ops.label_identity(parent, self.context, parent=True).matched
        return self.parents[parent]

    def episode_parent(self, parent):
        if parent not in self.episode_specific:
            self.episode_specific[parent] = bool(re.search(
                r'(?i)S\d+[ ._-]*EP?\d+|Season\s*\d+\s*Episode\s*\d+|第.+季.*第.+[集话話回]',
                normalize_identity_text(parent),
            ))
        return self.episode_specific[parent]


@dataclass(frozen=True)
class EpisodeTarget:
    transfer: object
    numbers: dict
    has_local: bool
    issue: tuple | None
    aired: str


def _variant_parent(parent, context):
    if _edition_conflict(parent, context) or re.search(
            r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|Special|Live[ ._-]*Action)(?![A-Za-z])', parent):
        return True
    label = re.sub(r'(?i)(?<!\d)(?:19|20)\d{2}(?!\d)|\b(?:Season\s*\d+|S\d+|2160p?|1080p?|720p?|4k)\b',
                   '', parent)
    return bool(re.search(r'(?i)[A-Za-z][ ._-]+[1-9]\d?\s*$', label))


_GROUP = re.compile(r'^[【\[]([^】\]]+)[】\]](?=(?i:S\d+E\d+|EP?\d+)|第\d+集)')
_PART = re.compile(r'(?i)\bPart[ ._-]*(\d+)\b')


class FileEvidence:
    """Ephemeral file state. Only a rejection or exact number may enter the season cache."""

    def __init__(self, gate, item, binding=None):
        self.gate, self.context, self.binding = gate, gate.context, binding
        self.name, self.path = release_name(item), release_path(item)
        self.parents = self.path.split('/')[:-1]
        self.confirmed = self.exact = None
        self.episode_name = self.name
        self.suffix = ''
        self.explicit = False

    def evaluate(self, item, target=None):
        """Run in rejection order. With no target, stop before any episode-dependent step."""
        ctx, gate = self.context, self.gate
        season, episode = ctx.season, ctx.episode
        reason = media_rejection(item, season, candidate_video=gate.ops.is_candidate_video)
        if reason:
            return reason
        if ctx.variant and not matches_variant(parse_media_tags(
                self.name, release_size(item), 'tv' if episode else 'movie', meta=item,
                relative_path=self.path), ctx.variant):
            return 'variant'
        if target is None and any(gate.episode_parent(p) for p in self.parents):
            return None
        self.season_marker = season_number(self.name)
        self.parent_season = any(season_number(p) == season for p in self.parents)
        self.season_evidence = season > 0 and (self.season_marker == season or self.parent_season)
        if reason := self._work_conflict():
            return reason
        if target is None:
            if air_date_markers(self.name) or has_variety_label(self.name):
                return None
            upload, extra = self.name, ''
        else:
            upload = _without_upload_notes(self.name, episode, target.aired, target.issue)
            programme = _programme_evidence(upload, ctx, target.issue, target.aired)
            if programme.reason:
                return programme.reason
            self.episode_name, self.confirmed, extra = programme.name, programme.episode, programme.extra
            absolute = (target.numbers.get(file_key(item)) if self.episode_name == self.name
                        else target.transfer.extract_episode_num(self.episode_name, season))
        if episode and any((covered := season_coverage(p)) is not None and season not in covered
                           for p in self.parents):
            return 'season'
        stem = os.path.splitext(self.episode_name)[0]
        numbered = _NUMBERED_EPISODE.fullmatch(stem) if episode else None
        if numbered and target is None:
            return None
        technical = _numbered_metadata(numbered['tail'], ctx.episode_title) if numbered else None
        if reason := self._directory_conflict(stem, extra, numbered, technical):
            return reason
        group = _GROUP.match(self.episode_name)
        if target is None and group:
            return None
        if target is not None:
            if reason := self._resolve_prefix(group, target, absolute):
                return reason
        if _year_conflict(upload, ctx, season_evidence=self.season_evidence):
            return 'year'
        if not episode:
            return None
        if self.season_marker is not None and self.season_marker != season:
            return 'season'
        if season and any(_variant_parent(p, ctx) for p in self.parents):
            return 'edition'
        part = _PART.search(ctx.title)
        if part and any(int(value) != int(part[1]) for value in _PART.findall(self.path)):
            return 'edition'
        self.title = os.path.splitext(self.episode_name)[0]
        if numbered:
            if reason := self._numbered(numbered, technical, target.issue):
                return reason
        return self._explicit_episode(target)

    def _work_conflict(self):
        ctx, name, parents = self.context, self.name, self.parents
        if any(_same_work_parent_year_conflict(p, ctx, season_evidence=self.season_evidence) for p in parents):
            return 'year'
        if (not ctx.episode or ctx.season) and _edition_conflict(name, ctx):
            return 'edition'
        if not ctx.episode:
            stem = os.path.splitext(name)[0]
            if (_movie_sequel(stem, ctx) or _part_conflict(stem, ctx)
                    or any(_edition_conflict(p, ctx) or _part_conflict(p, ctx) or _movie_sequel(p, ctx)
                           for p in parents)):
                return 'edition'
            if not ctx.season and any(_movie_episode_conflict(p, ctx) for p in (stem, *parents)):
                return 'ambiguous_episode'
        if self.binding:
            if self.binding['episode'] != ctx.episode:
                return 'episode'
            # Manual evidence fills gaps only. Adaptations, cuts and sequels still conflict.
            if ctx.season and re.search(
                    r'(?i)(?<![A-Za-z])(?:OVA|OAD|SP|Special|Anime|Movie|Live[ ._-]*Action|'
                    r'Director[ ._-]*Cut|Theatrical|Extended|Uncut|Unrated)(?![A-Za-z])', name):
                return 'edition'
            if any(re.search(re.escape(n) + r'\s*[2-9](?!\d)', name, re.I)
                   for n in ctx.names if n and not n[-1].isdigit()):
                return 'edition'

    def _directory_conflict(self, stem, extra, numbered, technical):
        ctx, parents, trusted = self.context, self.parents, self.gate.trusted
        season, title = ctx.season, ctx.episode_title
        path = self.path
        if path.split('/')[-1] == self.name:
            if extra:
                path = '/'.join((*parents, self.episode_name))
            if (numbered and numbered['prefix'] and technical is not None and title and len(title) >= 3
                    and title.startswith('幕后') and not _EXTRAS_RE.search(title[2:])
                    and not re.search(r'制作|访谈|揭秘|拍摄|纪录|花絮', title)):
                path = '/'.join((*parents, technical))
        if (season and _EXTRAS_RE.search(path)) or (not season and _is_movie_trailer(path, ctx)):
            return 'extras'
        indexes = [i for i, p in enumerate(parents) if trusted(p)]
        self.trusted_parent = bool(indexes)
        self.inherited = self.trusted_parent or bool(ctx.episode and self.gate.share_trusted and all(
            not p.strip() or trusted(p) or _is_structural_subdir(p, season) for p in parents))
        if self.binding and parents and not indexes:
            indexes = [len(parents) - 1]
        self.scoped = self.inherited or bool(indexes)
        self.inner = parents[indexes[-1] + 1:] if indexes else parents
        if ctx.episode and any(re.match(r'(?i)^(?:S\d{1,2}|Season\s*\d{1,2})\s*[（(]', p)
                               and not _is_structural_subdir(p, season) for p in parents):
            return 'edition'
        if ctx.episode and indexes and any(not _is_structural_subdir(p, season) and not trusted(p)
                                           for p in self.inner):
            return 'directory'
        if (season > 1 and re.fullmatch(r'0*\d{1,4}(?:中字)?', stem)
                and not self.parent_season and season_number(self.episode_name) != season
                and any(value != season for value in self.gate.structure)):
            return 'season_unknown'

    def _resolve_prefix(self, group, target, absolute):
        season, episode = self.context.season, self.context.episode
        if group:
            if not self.scoped or not self.parent_season:
                return 'directory'
            tag = group[1]
            safe = (re.fullmatch(r'[A-Za-z0-9._-]{2,24}', tag)
                    or re.search(r'压制组|字幕组|译制组|综合吧|剧吧|影院|影视|资源|(?i:TV|Sub|Fansub)', tag))
            if not safe or re.search(r'花絮|番外|预告|特辑|真人版|电影|剧场版|其他', tag):
                return 'identity'
            self.episode_name = re.sub(r'^第(\d+)集', r'E\1', self.episode_name[group.end():])
            if target.transfer.extract_episode_num(self.episode_name, season) == episode:
                self.confirmed = episode
        offset = self.context.episode_offset
        if (episode and season > 1 and offset > 0 and not target.has_local and absolute == offset + episode
                and not re.search(r'(?i)S\d+[ ._-]*E', self.episode_name) and self.trusted_parent
                and (self.parent_season or any('全集' in p for p in self.parents))):
            self.episode_name = re.sub(r'(?i)(?:EP?|第)?0*' + str(absolute) + r'(?:集|话)?',
                                       f'S{season:02d}E{episode:02d}', self.episode_name, count=1)
            self.confirmed = episode

    def _numbered(self, match, technical, issue):
        number, tail = int(match['number']), match['tail']
        if numbered_episode_conflicts(match['prefix'], number, tail):
            return 'ambiguous_episode'
        if number != self.context.episode:
            return 'episode'
        if self.context.season > 1 and not self.season_evidence:
            return 'season_unknown'
        if not self.binding and (not self.scoped or issue or technical is None):
            return 'identity'
        self.title = f'E{number:02d} {technical if technical is not None else tail}'
        self.confirmed = number

    def _explicit_episode(self, target):
        if combined_episode(self.title):
            return 'ambiguous_episode'
        pair, standalone = explicit_episode_tokens(self.title)
        match = pair or standalone
        self.explicit = bool(match)
        if pair and int(pair[1]) != self.context.season:
            return 'episode'
        if match:
            self.exact = int(pair[2] if pair else standalone[1])
        elif not target or not target.issue:
            match = re.search(r'第\s*([0-9零〇一二两三四五六七八九十百]{1,6})\s*[集话話回]', self.title)
            if match:
                self.exact = _parse_cn_number(match[1]) or None
                self.confirmed = self.exact or self.confirmed
        if self.exact is None:
            return None
        if target and self.exact != self.context.episode:
            return 'episode'
        self.suffix = self.title[match.end():]
        self.title = self.title[:match.start()]
        if pair and re.match(r'(?i)[ ._-]*EP?0*\d{1,4}\b', self.suffix):
            return 'ambiguous_episode'


def season_profile(files, context, index=None, variant=None, structure=None, share_trusted=False, *,
                   ops=IdentityOps()):
    """Cache only episode-independent facts and trusted ancestors."""
    if index is None:
        index = directory_index(files, context, parse_release=ops.parse_release)
    if variant is None:
        variant = context.variant
    if variant != context.variant:
        context = replace(context, variant=variant)
    profile_key = (context.revision, variant, bool(share_trusted))
    with _INDEX_LOCK:
        cached = index.season_profiles.get(profile_key)
        if cached is not None:
            index.season_profiles.move_to_end(profile_key)
            return cached
    gate = InventoryGate(context, index.structure if structure is None else structure, share_trusted, ops)
    facts = {}
    for item in files:
        evidence = FileEvidence(gate, item)
        reason = evidence.evaluate(item)
        if reason or evidence.exact is not None:
            facts[file_key(item)] = _StaticFileFact(reason, None if reason else evidence.exact)
    profile = _SeasonProfile(gate.parents, facts)
    with _INDEX_LOCK:
        index.season_profiles[profile_key] = profile
        while len(index.season_profiles) > 8:
            index.season_profiles.popitem(last=False)
    return profile
