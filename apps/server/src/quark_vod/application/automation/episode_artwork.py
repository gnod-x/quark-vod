"""Recover missing episode stills without touching playback entries or cloud storage."""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import job_store
from quark_vod.infrastructure.database import db
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.database.coordination import Busy, ensure_idle, file_lock, playback_lease, work_lock_name
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.application.cinema import catalog, library

STATE = "episode-artwork.json"
MAX_IMAGE = 2 * 1024 * 1024
NO_STILL_DAYS = (1, 3, 7, 14, 30)
FAILURE_MINUTES = (15, 60, 360, 1440)


@dataclass(frozen=True)
class Episode:
    item: str
    path: str
    series: str
    season_path: str
    season: int
    number: int
    show_id: str
    episode_id: str | None

    @property
    def key(self):
        return f"{self.show_id}:{self.season}"

    @property
    def uid(self):
        return self.item.replace("-", "").lower()


_MISSING = """
    SELECT b.Id, b.Path, s.Path, sn.Path, b.ParentIndexNumber, b.IndexNumber,
           show.ProviderValue, ep.ProviderValue
      FROM BaseItems b
      JOIN BaseItems s ON s.Id=b.SeriesId AND s.Type='MediaBrowser.Controller.Entities.TV.Series'
      JOIN BaseItems sn ON sn.Id=b.SeasonId AND sn.IndexNumber=b.ParentIndexNumber
      JOIN BaseItemProviders show ON show.ItemId=s.Id AND show.ProviderId='Tmdb'
 LEFT JOIN BaseItemProviders ep ON ep.ItemId=b.Id AND ep.ProviderId='Tmdb'
     WHERE b.Type='MediaBrowser.Controller.Entities.TV.Episode'
       AND b.IsVirtualItem=0 AND b.IsLocked=0 AND s.IsLocked=0 AND sn.IsLocked=0
       AND b.ParentIndexNumber>0 AND b.IndexNumber>0 AND b.Path LIKE '%.strm'
       AND NOT EXISTS (SELECT 1 FROM BaseItemImageInfos i WHERE i.ItemId=b.Id AND i.ImageType=0)
"""


def _jellyfin():
    uri = Path(config.JELLYFIN2_DB).absolute().as_uri() + "?mode=ro"
    return closing(sqlite3.connect(uri, uri=True, timeout=2))


def _missing():
    seasons = defaultdict(list)
    with _jellyfin() as con:
        for row in con.execute(_MISSING):
            ep = Episode(*row)
            if (ep.series and ep.season_path and Path(ep.series).is_relative_to(config.JELLYFIN_LIBRARY_ROOT)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", ep.show_id or "")
                    and re.fullmatch(r"[a-f0-9]{32}", ep.uid)):
                seasons[ep.key].append(ep)
    return seasons


def _unchanged(ep):
    with _jellyfin() as con:
        rows = con.execute(_MISSING + " AND b.Id=?", (ep.item,)).fetchall()
    return len(rows) == 1 and Episode(*rows[0]) == ep


def _regular(path, limit):
    if path.resolve() != path or not path.is_file():
        return False
    info = path.stat()
    return info.st_nlink == 1 and 0 < info.st_size <= limit


def _location(ep):
    mounted = Path(config.JELLYFIN_LIBRARY_ROOT)
    cat, name = Path(ep.series).relative_to(mounted).parts
    season_path = Path(ep.series) / f"Season {ep.season:02d}"
    if (".." in (cat, name) or str(season_path) != ep.season_path
            or str(season_path / Path(ep.path).name) != ep.path):
        raise ValueError("inconsistent library mapping")
    return cat, name, Path(config.CINEMA2_DIR) / cat / name / season_path.name / Path(ep.path).name


def _thumbnail(path):
    return path.with_name(path.stem + "-thumb.jpg")


def _validate(ep, info):
    cat, name, path = _location(ep)
    folder = path.parent.parent
    season = path.parent / "season.nfo"
    nfo = path.with_suffix(".nfo")
    variant = strm_manager.variant_from_path(str(path))
    entries = db.library_entries(cat, name, ep.season, ep.number, variant=variant)
    if ((name, str(path)) not in entries
            or not _regular(path, 16384) or not _regular(nfo, 128 * 1024)
            or not _regular(season, 512 * 1024) or not _regular(folder / "tvshow.nfo", 2 * 1024 * 1024)
            or os.path.lexists(folder / "movie.nfo") or catalog._nfo_tmdb_ids(folder) != {ep.show_id}):
        raise ValueError("unverified episode files")
    meta = ET.parse(nfo).getroot()
    parent = ET.parse(season).getroot()
    if (parent.tag != "season" or parent.findtext("seasonnumber") != str(ep.season)
            or meta.tag != "episodedetails" or meta.findtext("season") != str(ep.season)
            or meta.findtext("episode") != str(ep.number) or meta.find("qvprovisional") is not None
            or meta.findtext("lockdata", "").lower() == "true"):
        raise ValueError("unverified season or episode")
    if info is not None:
        if (info.get("season_number") != ep.season or info.get("episode_number") != ep.number
                or str(info.get("show_id", ep.show_id)) != ep.show_id
                or (ep.episode_id and str(info.get("id")) != ep.episode_id)
                or (not ep.episode_id and not (meta.findtext("aired")
                    and meta.findtext("aired") == info.get("air_date")))):
            raise ValueError("TMDB episode mismatch")
    return _thumbnail(path)


def _request(url, limit, deadline, mime):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    with api_http.urlopen(urllib.request.Request(url, headers=tm.UA), timeout=min(8, remaining)) as res:
        if res.status != 200 or res.headers.get_content_type() != mime:
            raise ValueError("invalid response")
        data = res.read(limit + 1)
        if len(data) > limit:
            raise ValueError("response too large")
        return data


def _season(ep, deadline):
    query = urllib.parse.urlencode({"api_key": tm.read_tmdb_key(), "language": "zh-CN"})
    url = f"https://api.themoviedb.org/3/tv/{ep.show_id}/season/{ep.season}?{query}"
    data = json.loads(_request(url, 4 * 1024 * 1024, deadline, "application/json"))
    if (data.get("season_number") != ep.season or not isinstance(data.get("episodes"), list)
            or not data["episodes"]):
        raise ValueError("invalid season")
    result = {}
    for item in data["episodes"]:
        n = item.get("episode_number")
        if (type(n) is not int or n <= 0 or n in result or item.get("season_number") != ep.season
                or str(item.get("show_id", ep.show_id)) != ep.show_id):
            raise ValueError("ambiguous episode")
        result[n] = item
    return result


def _jpeg(data):
    return (1000 <= len(data) <= MAX_IMAGE and data.startswith(b"\xff\xd8\xff")
            and data.endswith(b"\xff\xd9") and b"\xff\xda" in data
            and (b"\xff\xc0" in data or b"\xff\xc2" in data))


def _download(still, deadline):
    if not re.fullmatch(r"/[A-Za-z0-9_-]{1,128}\.jpg", still):
        raise ValueError("invalid TMDB still path")
    data = _request(f"{tm.IMG_BASE}/w500{still}", MAX_IMAGE, deadline, "image/jpeg")
    if not _jpeg(data):
        raise ValueError("invalid JPEG")
    return data


def _publish(target, data):
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".episode-art-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
        # Never replace a local image that appeared during the download.
        os.link(temp, target)
    finally:
        os.unlink(temp)


def _alternate(path):
    return any(os.path.lexists(path.with_name(path.stem + suffix))
               for suffix in (".jpg", ".jpeg", ".png", ".webp", "-thumb.png", "-thumb.webp", "-thumb.jpeg"))


def _repair(ep, info, deadline, download):
    cat, name, path = _location(ep)
    target = _validate(ep, info)
    if os.path.lexists(target):
        if not _regular(target, MAX_IMAGE) or not _jpeg(target.read_bytes()):
            raise ValueError("preserve unknown local image")
        data = None
    else:
        # Respect alternate artwork even if it has not been indexed yet.
        if _alternate(path):
            return "preserved"
        if not info or not info.get("still_path"):
            return "absent"
        data = download(info["still_path"], deadline)

    with playback_lease(), file_lock(work_lock_name(cat, name, ep.season)):
        if _validate(ep, info) != target or not _unchanged(ep) or _alternate(path):
            return "preserved"
        if data is not None:
            _publish(target, data)
        elif not _regular(target, MAX_IMAGE):
            return "preserved"
    # Do not hold the work lock while Jellyfin refreshes an already indexed item.
    result = library._jf_request(
        f"/Items/{ep.uid}/Refresh?Recursive=false&MetadataRefreshMode=None"
        "&ImageRefreshMode=ValidationOnly&ReplaceAllImages=false&ReplaceAllMetadata=false",
        method="POST",
    )
    if result is None:
        raise Busy("Jellyfin unavailable")
    return "written" if data is not None else "refresh"


def _confirmed(requested, deadline):
    pending = dict(requested)
    until = min(time.monotonic() + 5, deadline)
    while pending:
        with _jellyfin() as con:
            for ident, path in list(pending.items()):
                if con.execute("""SELECT 1 FROM BaseItems b JOIN BaseItemImageInfos i ON i.ItemId=b.Id
                    WHERE b.Id=? AND b.Path=? AND b.IsVirtualItem=0 AND i.ImageType=0
                      AND length(i.Path)>0""", (ident, path)).fetchone():
                    del pending[ident]
        if time.monotonic() >= until:
            break
        if pending:
            time.sleep(0.25)
    return len(requested) - len(pending)


def _record(previous, reason, now):
    if reason == "continue":
        return [now, now, reason, 0]
    delays = NO_STILL_DAYS if reason == "absent" else FAILURE_MINUTES
    index = previous[3] if previous and previous[2] == reason else 0
    delay = delays[min(index, len(delays) - 1)] * (86400 if reason == "absent" else 60)
    return [now, now + delay, reason, min(index + 1, len(delays))]


def _load():
    with job_store.locked() as directory:
        saved = job_store.read_json(directory, STATE)
    if saved is None:
        return {}
    if not isinstance(saved, dict) or saved.get("version") != 1 or not isinstance(saved.get("retry"), dict):
        raise ValueError("invalid artwork state")
    for value in saved["retry"].values():
        if (not isinstance(value, list) or len(value) != 4 or value[2] not in ("continue", "failed", "absent")
                or any(type(value[i]) is not int or value[i] < 0 for i in (0, 1, 3))):
            raise ValueError("invalid artwork retry")
    return saved["retry"]


def _save(retry):
    latest = sorted(retry, key=lambda k: retry[k][0], reverse=True)[:512]
    with job_store.locked() as directory:
        job_store.write_json(directory, STATE, {"version": 1, "retry": {k: retry[k] for k in latest}})


def _failure(stats, code):
    stats["errors"] += 1
    counts = stats["error_counts"]
    counts[code] = counts.get(code, 0) + 1


def _run(cached, stats, max_seasons, max_images, deadline):
    groups = _missing()
    retry = {k: v for k, v in _load().items() if k in groups}
    watched = {f"{row[0]}:{row[1]}" for row in db._conn().execute(
        "SELECT tmdb_id,season FROM airing_calendar WHERE is_user_watching=1")}
    now = int(time.time())
    due = []
    for key, episodes in groups.items():
        if cached is not None and key not in cached:
            continue
        previous = retry.get(key)
        if previous and now < previous[1]:
            # New artwork already returned by chase needn't wait for the next daily poll.
            if not (cached is not None and previous[2] == "absent"
                    and any(cached[key].get(ep.number, {}).get("still_path") for ep in episodes)):
                stats["backoff"] += 1
                continue
        due.append(key)
    due.sort(key=lambda k: (k not in watched, retry[k][0] if k in retry else 0, k))
    stats["remaining"] = len(due)
    for key in due[:max_seasons]:
        if max_images <= 0 or time.monotonic() >= deadline:
            break
        ensure_idle()
        stats["checked"] += 1
        stats["remaining"] -= 1
        requested = {}
        failed = absent = interrupted = False
        versions = defaultdict(list)
        for ep in sorted(groups[key], key=lambda ep: ep.number):
            try:
                variant = strm_manager.variant_from_path(_location(ep)[2])
            except (TypeError, ValueError):
                _failure(stats, "invalid_artwork_or_identity")
                failed = True
                continue
            versions[ep.number, variant].append(ep)
        episodes = []
        for entries in versions.values():
            if len(entries) > 1:
                _failure(stats, "invalid_artwork_or_identity")
                failed = True
            else:
                episodes.append(entries[0])
        try:
            if cached is not None:
                table = cached[key]
            elif all(os.path.lexists(_thumbnail(_location(ep)[2])) for ep in episodes):
                # A failed Jellyfin refresh leaves the local still in place.
                table = {}
            else:
                stats["queries"] += 1
                table = _season(episodes[0], deadline)
            # Versions are adjacent. Keep at most one verified JPEG per season in memory.
            download = lru_cache(maxsize=1)(_download)
            for ep in episodes:
                if time.monotonic() >= deadline or max_images <= 0:
                    interrupted = True
                    break
                try:
                    action = _repair(ep, table.get(ep.number), deadline, download)
                except Busy:
                    raise
                except Exception as exc:
                    _failure(stats, "invalid_artwork_or_identity" if isinstance(exc, ValueError)
                             else "episode_artwork_failed")
                    max_images -= 1
                    failed = True
                    continue
                if action in ("absent", "preserved"):
                    stats["skipped"] += 1
                    absent = True
                else:
                    requested[ep.item] = ep.path
                    stats["written"] += int(action == "written")
                    max_images -= 1
        except Busy:
            raise
        except Exception:
            _failure(stats, "season_artwork_failed")
            failed = True

        if requested:
            confirmed = _confirmed(requested, deadline)
            stats["added"] += confirmed
            stats["pending"] += len(requested) - confirmed
            failed |= confirmed != len(requested)
        if failed or interrupted or absent:
            reason = "failed" if failed else "continue" if interrupted else "absent"
            retry[key] = _record(retry.get(key), reason, int(time.time()))
        else:
            retry.pop(key, None)
        _save(retry)
        if interrupted:
            stats["remaining"] += 1
            break
    if not due and cached is None:
        _save(retry)


def run(*, cached=None, max_seasons=24, max_images=100, seconds=180):
    """Use only supplied season tables on chase. Daily workers may fetch one per due season."""
    stats = dict(checked=0, queries=0, written=0, added=0, pending=0,
                 skipped=0, errors=0, error_counts={}, backoff=0, remaining=0)
    if not (config.VOD_JELLYFIN_ENABLED and config.VOD_MAINTENANCE_ENABLED):
        return dict(stats, status="disabled")
    try:
        with file_lock("episode-artwork"):
            _run(cached, stats, max_seasons, max_images, time.monotonic() + seconds)
    except Busy:
        return dict(stats, status="deferred")
    except Exception:
        _failure(stats, "artwork_check_failed")
    stats["status"] = "partial" if stats["errors"] or stats["pending"] else "complete"
    return stats
