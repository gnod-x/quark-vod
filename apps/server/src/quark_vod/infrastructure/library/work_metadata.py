"""Read trusted work metadata without turning a comparison key into a path."""
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from quark_vod.domain.identity import normalize, split_title
from quark_vod.domain.season_coverage import air_date_markers
from quark_vod.domain.source_identity_rules import WorkContext
from quark_vod.infrastructure.config import config


@dataclass(frozen=True)
class Metadata:
    title: str
    aliases: tuple = ()
    tmdb_id: int = 0
    location: tuple = ()
    issue: str = ""
    runtime: int = 0


def storage_name(value):
    """Apply the library's filename convention *before* comparison normalization."""
    return re.sub(r'[\\/:*?"<>|\r\n\t]', " ", value).strip().rstrip(".")


def _valid_part(part):
    return bool(part and part not in (".", "..") and "/" not in part
                and "\\" not in part and "\x00" not in part)


@lru_cache(maxsize=32)
def _folders(category, version):
    # One bounded, non-recursive index per physical category. Collisions are
    # ambiguous even when one directory happens to use the normalized spelling.
    names = {}
    with os.scandir(category) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                key = normalize(entry.name).casefold()
                names[key] = None if key in names else entry.name
                if len(names) > 25000:
                    raise ValueError("too many folders")
    return names


def library_directory(cat, title):
    """Return a unique real library directory. Never create a DB or follow symlinks."""
    if not _valid_part(cat) or not title or "\x00" in title:
        return None
    category = Path(config.CINEMA2_DIR).absolute() / cat
    try:
        if category.resolve() != category or (_valid_part(title) and (category / title).is_symlink()):
            return None
        info = category.stat()
        version = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        names = _folders(category, version)
        # NFKC may turn a full-width slash into '/'. An unsafe comparison
        # key must never become a path, even when the category is absent.
        name = names.get(normalize(title).casefold(), title)
        if not _valid_part(name):
            return None
        path = category / name
        return path if path.resolve() == path else None
    except FileNotFoundError:
        return category / title if _valid_part(title) else None
    except (OSError, ValueError, RuntimeError):
        return None


def _read(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError("invalid metadata path")
    with path.open("rb") as stream:
        raw = stream.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024:
        raise ValueError("metadata too large")
    return ET.fromstring(raw)


def metadata(cat, title, season, *, episode=None, allow_missing_title=False):
    directory = library_directory(cat, title)
    if directory is None:
        return Metadata(title, issue="metadata_conflict")
    tv = season or episode or (episode is None and (directory / "tvshow.nfo").is_file())
    kind = "tvshow" if tv else "movie"
    path = directory / (kind + ".nfo")
    if not os.path.lexists(path):
        return Metadata(title)
    try:
        doc = _read(path)
        if doc.tag != kind:
            raise ValueError("wrong media type")
        ids = {(node.text or "").strip() for node in doc.findall("tmdbid")}
        ids.update((node.text or "").strip() for node in doc.findall("uniqueid")
                   if node.get("type", "").casefold() == "tmdb")
        ids.discard("")
        if len(ids) > 1 or any(not re.fullmatch(r"[1-9][0-9]{0,15}", value) for value in ids):
            raise ValueError("inconsistent TMDB id")
        ident = int(next(iter(ids), "0"))
        name, folder_year = split_title(directory.name)
        raw_title = doc.findtext("title") or (name if allow_missing_title else "")
        nfo_name, nfo_year = split_title(raw_title)
        stored_name, stored_year = split_title(storage_name(raw_title))
        if not name or name.casefold() not in (nfo_name.casefold(), stored_name.casefold()):
            raise ValueError("different title")
        year = normalize(doc.findtext("year"))
        if year == "0":  # Local generator's sentinel for an unknown release date.
            year = ""
        years = {v for v in (folder_year, nfo_year, stored_year, year) if v}
        if len(years) > 1 or any(not re.fullmatch(r"(?:19|20)\d{2}", v) for v in years):
            raise ValueError("different year")
    except (OSError, ValueError, RuntimeError, ET.ParseError):
        return Metadata(title, issue="metadata_conflict")
    aliases = [doc.findtext("originaltitle"), *(node.text for node in doc.findall("aka"))]
    if season:
        try:
            season_doc = _read(directory / f"Season {season:02d}" / "season.nfo")
            value = normalize(season_doc.findtext("title"))
            if season_doc.tag == "season" and not re.fullmatch(r"(?i)Season\s*\d+|第\s*\d+\s*季", value):
                aliases.append(value)
        except (OSError, ValueError, RuntimeError, ET.ParseError):
            pass
    aliases = tuple(dict.fromkeys(v for v in map(normalize, aliases)
                                  if 0 < len(v) <= 120 and v.casefold() != name.casefold()))
    search_title = f"{name} ({next(iter(years))})" if years else title
    runtime = normalize(doc.findtext("runtime"))
    return Metadata(search_title, aliases[:80], ident, (cat, directory.name) if ident and year else (),
                    runtime=int(runtime) if re.fullmatch(r"[1-9]\d{0,3}", runtime) else 0)


def library_work_context(cat, title, season, episode, *, variant=''):
    """Reconstruct one coherent context, including originals and season metadata."""
    info = metadata(cat, title, season, episode=episode)
    detail = episode_metadata(cat, title, season, episode) if episode else {}
    return WorkContext(
        info.title, season, episode, info.aliases, variant,
        detail.get("aired", ""), detail.get("episode_title", ""),
        "tv" if episode else "movie", info.tmdb_id, library_location=info.location,
        metadata_issue=info.issue, runtime_minutes=info.runtime,
    )


def episode_metadata(cat, title, season, episode):
    """Read the exact episode without requiring earlier seasons or guessing between conflicts."""
    work = library_directory(cat, title)
    if work is None:
        return {}
    directory = work / f"Season {season:02d}"
    if directory.resolve() != directory or not directory.is_dir():
        return {}
    result = None
    try:
        paths = list(islice(directory.glob("*.nfo"), 1001))
        if len(paths) > 1000:
            return {}
        for path in paths:
            if path.is_symlink() or path.stat().st_size > 128 * 1024:
                continue
            with path.open("rb") as stream:
                raw = stream.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                continue
            doc = ET.fromstring(raw)
            if (doc.tag != "episodedetails" or int(doc.findtext("season", "-1")) != season
                    or int(doc.findtext("episode", "-1")) != episode):
                continue
            dates = air_date_markers(doc.findtext("aired", ""))
            value = {
                "aired": dates[0][1] if len(dates) == 1 else "",
                "episode_title": doc.findtext("title", "")[:500],
            }
            if result is not None and value != result:
                return {}
            result = value
    except (OSError, ValueError, ET.ParseError):
        return {}
    return result or {}


def episode_context(cat, title, season, episode):
    """Incomplete previous seasons disable only the absolute-numbering offset."""
    aired = episode_metadata(cat, title, season, episode).get("aired", "")
    work = library_directory(cat, title)
    if work is None or not work.is_dir():
        return 0, aired
    offset = 0
    for number in range(1, season):
        directory = work / f"Season {number:02d}"
        try:
            if directory.resolve() != directory:
                return 0, aired
            episodes = set()
            for path in islice(directory.glob("*.nfo"), 1001):
                if path.is_symlink() or path.stat().st_size > 128 * 1024:
                    continue
                doc = ET.fromstring(path.read_bytes())
                if doc.tag == "episodedetails" and int(doc.findtext("season", "-1")) == number:
                    episodes.add(int(doc.findtext("episode", "-1")))
            if not episodes or episodes != set(range(1, max(episodes) + 1)):
                return 0, aired
            offset += len(episodes)
        except (OSError, ValueError, ET.ParseError):
            return 0, aired
    return offset, aired
