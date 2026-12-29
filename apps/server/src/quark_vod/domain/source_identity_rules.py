"""Pure release evidence and inventory decisions shared by identity callers."""

from dataclasses import dataclass, replace
from functools import lru_cache
import hashlib
import json
import re
from posixpath import splitext

from quark_vod.domain.identity import split_title
from quark_vod.domain.media_quality import _positive
from quark_vod.domain.transfer_state import VIDEO_EXTS
from quark_vod.domain.season_coverage import (
    air_date_markers, classify_by_rules, season_number, variety_episode_label,
)

PARSER_VERSION = 4


# 规避审查的伪装后缀（"" 表示无后缀），与 sniff_and_fix_file 的兜底扶正口径保持一致
DISGUISE_EXTS = {".mkv1", ".mp41", ".mov1", ".bin", ".dat", ""}
REJECTED_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".iso", ".pdf", ".epub",
                 ".txt", ".apk", ".exe", ".dmg", ".flac", ".mp3", ".wav"}
SUBTITLE_EXTS = {".ass", ".ssa", ".srt"}
DISGUISE_MIN_SIZE = 200 * 1024 * 1024


def is_candidate_video(name, size=0):
    """Allow known containers and large disguised candidates, excluding archives and audio."""
    if not isinstance(name, str) or not name:
        return False
    ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
    if ext in REJECTED_EXTS:
        return False
    if ext in VIDEO_EXTS:
        return True
    if ext not in DISGUISE_EXTS:
        return False
    try:
        return int(size or 0) > DISGUISE_MIN_SIZE
    except (TypeError, ValueError, OverflowError):
        return False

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
        return tuple(dict.fromkeys([split_title(self.title)[0], *self.aliases]))

    @property
    def revision(self):
        # Episode-independent identity, usable for directory and season indexes.
        return fingerprint([self.tmdb_id, self.media_type, self.title, self.names,
                            self.season, self.variant, self.episode_table, self.metadata_issue,
                            self.runtime_minutes, PARSER_VERSION])

    def with_episode(self, episode):
        row = next((row for row in self.episode_table if row[0] == episode), None)
        return replace(self, episode=episode,
                       episode_title=row[1] if row else self.episode_title,
                       aired=row[2] if row else self.aired)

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
    name = name if isinstance(name, str) else ''
    episode, strength = classify_by_rules(name, season)
    return ParsedRelease(name, episode, strength, season_number(name),
        tuple(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', name)),
        tuple(value for _, value in air_date_markers(name)), variety_episode_label(name))

@dataclass(frozen=True)
class MatchDecision:
    state: str
    code: str
    message: str

def resolution_state(has_matches, decisions, complete):
    if has_matches:
        return 'matched'
    if not complete:
        return 'incomplete'
    if any(decision.state == 'needs_resolution' for decision in decisions.values()):
        return 'needs_resolution'
    if any(decision.code in {'year', 'edition', 'blocked', 'variant', 'season', 'directory',
                            'ambiguous_episode', 'date', 'issue', 'selection_stale'} for decision in decisions.values()):
        return 'conflict'
    return 'missing'


def media_rejection(item, season, *, candidate_video=is_candidate_video):
    """Return the first applicable media gate, ahead of identity evidence."""
    if item.get('dir') or item.get('ban') is True or item.get('bad_content') is True:
        return 'blocked'
    name = release_name(item)
    size = release_size(item)
    if not name or not candidate_video(name, size):
        return 'not_video'
    duration = _positive(item.get('duration') or item.get('video_duration'))
    if season > 0 and 0 < duration < 300 and size < 200 * 1024**2:
        return 'short'
    if splitext(name)[1].lower() in SUBTITLE_EXTS:
        return 'not_video'
    return None


def release_name(item):
    name = item.get('file_name')
    return name if isinstance(name, str) else ''


def release_path(item):
    path = item.get('relative_path')
    return path if isinstance(path, str) and path else release_name(item)


def release_size(item):
    try:
        return max(0, int(item.get('size') or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def file_key(item):
    return str(item.get('fid', '')), release_path(item)


def season_structure(item):
    values = item.get('season_structure')
    if not isinstance(values, (list, tuple, set, frozenset)):
        return ()
    return tuple(value for value in values if type(value) is int and value >= 0)


def release_year_conflicts(wanted, found, *, season, tv_evidence, season_evidence, edition):
    """Use exact movie years, with bounded drift only for a proven TV season."""
    if not wanted or not found or all(year == wanted for year in found):
        return False
    if season <= 0 or edition or not tv_evidence:
        return True
    offsets = [abs(int(year) - int(wanted)) for year in found]
    if season > 1 and season_evidence and all(int(year) >= 2010 for year in found):
        return any(offset > 10 for offset in offsets)
    return any(offset > 1 for offset in offsets)


def combined_episode(stem):
    return len(re.findall(r'(?i)(?<![A-Za-z])EP?0*\d{1,4}\b|(?<=\d)EP?0*\d{1,4}\b', stem)) > 1


def explicit_episode_tokens(stem):
    """Return the first explicit season/episode and the standalone episode."""
    pair = re.search(r'(?i)S0*(\d{1,2})[ ._-]*EP?0*(\d{1,4})\b', stem)
    standalone = None if pair else re.search(r'(?i)\bEP?0*(\d{1,4})\b', stem)
    return pair, standalone


def numbered_episode_conflicts(prefix, number, tail):
    return bool(
        (prefix and int(prefix) != number)
        or re.search(r'第\s*\d+\s*[集话話回]|(?i:EP?)\s*\d+', tail)
        or re.match(r'\s*[-~～+至到]\s*\d+(?!\d|[pPiIkK])', tail)
    )


def programme_rejection(*, ambiguous, issue, target_issue, kind, target_kind, dates, aired, episode):
    """Programme identity is evaluated in this order before name inheritance."""
    if ambiguous:
        return 'ambiguous_episode'
    if issue:
        if not episode or not target_issue:
            return 'issue_unknown'
        if kind != target_kind:
            return 'extras'
        if issue != target_issue:
            return 'issue'
    if dates and (not episode or not aired or dates != (aired,)):
        return 'date'
    return None


@dataclass(frozen=True)
class Token:
    start: int
    end: int
    role: str


# Technical fields must have syntactic neighbours. Bare digits, edition numbers
# and arbitrary distribution groups remain part of the identity evidence.
_CHANNELS = re.compile(
    r"(?i)(?<![a-z0-9])(?:e?ac-?3|ddp?|aac|dts(?:[ ._-]*hd)?(?:[ ._-]*ma)?|truehd|flac)"
    r"[ ._-]*(?P<channels>(?:1\.0|2\.0|5\.1|7\.1)(?:[ ._-]*ch)?)(?![a-z0-9]|版本)"
)
_PLATFORM = re.compile(
    r"(?i)(?<![a-z0-9])(?P<word>[a-z][a-z0-9]{1,23})"
    r"(?=[ ._-]+web[ ._-]*(?:dl|rip)(?![a-z0-9]))"
)
_PROVIDERS = frozenset(("itunes", "amzn", "atvp", "hulu", "dsnp", "nf", "max", "hbo",
                        "friday", "baha", "mgtv", "yk", "iq"))
_GROUP = re.compile(r"(?i)(?<=[a-z0-9])-(?:AIU|PanWEB|NTb|FLUX|CMRG|FraMeSToR|PTHome|CHD)$")
_FORMAT = re.compile(r"(?i)(?<![a-z0-9])(?:2160p|1080p|720p|4k|web[ ._-]*dl|hevc|avc|h[.]?26[45]|aac|ddp?)")
_VERSION = re.compile(r"(?i)(?:\d+\.\d+\s*版本|\bversion[ ._-]*\d+)")


@lru_cache(maxsize=2048)
def tokens(stem):
    spans = [Token(*m.span("channels"), "channels") for m in _CHANNELS.finditer(stem)]
    for match in _PLATFORM.finditer(stem):
        if match.group("word").casefold() in _PROVIDERS:
            spans.append(Token(*match.span("word"), "platform"))
        elif _FORMAT.search(stem[:match.start()]) and not _FORMAT.fullmatch(match.group("word")):
            spans.append(Token(*match.span("word"), "unknown_platform"))
    group = _GROUP.search(stem)
    if group and _FORMAT.search(stem[:group.start()]):
        spans.append(Token(*group.span(), "group"))
    return tuple(sorted(spans, key=lambda token: token.start))


def strip_specs(stem, protected=()):
    for token in reversed(tokens(stem)):
        if token.role == "unknown_platform" or any(
                left < token.end and token.start < right for left, right in protected):
            continue
        stem = stem[:token.start] + " " + stem[token.end:]
    return stem


def unresolved_reason(stem):
    if _VERSION.search(stem):
        return "ambiguous_edition"
    if any(token.role == "unknown_platform" for token in tokens(stem)):
        return "unknown_platform"
    return "identity"
