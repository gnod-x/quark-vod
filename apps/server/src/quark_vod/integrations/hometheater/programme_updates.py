"""Evidence-based reconciliation for scheduled variety programmes."""

import datetime as dt
import math
import os
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from quark_vod.domain.identity import aliases_from_detail
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import programme_labels
from quark_vod.engine.matching import source_selection, variety
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.database.coordination import (
    file_lock, playback_lease, strm_write_lock, work_lock_name,
)
from quark_vod.engine.matching.episode_rules import variety_episode_label
from quark_vod.infrastructure.drives.catalogue import canonical_share
from quark_vod.engine.search.search import _extract_season_coverage
from quark_vod.engine.transfer.transfer import TransferService
from . import tmdb_populate as tm


@dataclass(frozen=True)
class Segment:
    number: int
    issue: int
    part: str
    date: dt.date

    @property
    def title(self):
        return f"第{self.issue}期{self.part}"

    @property
    def entry(self):
        return self.number, self.title, self.date.isoformat()

    @property
    def key(self):
        return "main", self.issue, self.part, self.date.isoformat(), ""


def _segment(number, name, value):
    try:
        label = variety_episode_label(name)
        kind = programme_labels.segment(name, 1)["kind"]
    except (TypeError, ValueError, AttributeError, IndexError):
        return None
    if not label or kind != "main":
        return None
    try:
        day = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return Segment(number, label[0], label[1], day) if day.isoformat() == value else None


def expected(table, today):
    if not isinstance(table, (tuple, list)) or not table:
        return ()
    if not isinstance(today, dt.date):
        return ()
    groups = []
    try:
        start = table[0][0]
        if type(start) is not int or not 0 < start <= 10000:
            return ()
        iterator = enumerate(table, start)
    except (TypeError, IndexError):
        return ()
    for index, entry in iterator:
        if not isinstance(entry, (tuple, list)) or len(entry) != 3:
            return ()
        episode = _segment(*entry)
        if not episode or episode.number != index or episode.date > today:
            return ()
        if not groups or groups[-1][0].issue != episode.issue:
            if groups and episode.issue != groups[-1][0].issue + 1:
                return ()
            groups.append([])
        if groups[-1] and episode.date < groups[-1][-1].date:
            return ()
        groups[-1].append(episode)
    if len(groups) < 3:
        return ()
    partial = groups.pop() if groups[-1][-1].part in ("上", "中") else []
    if len(groups) < 3:
        return ()
    first, middle, last = groups[-3:]
    parts = tuple(ep.part for ep in last)
    if parts not in (("",), ("上", "下"), ("上", "中", "下")):
        return ()
    cadence = last[0].date - middle[0].date
    if not 1 <= cadence.days <= 14 or last[-1].date >= last[0].date + cadence:
        return ()
    for group, steps in ((first, 2), (middle, 1)):
        if len(group) != len(last) or any(
            a.part != b.part or a.date + steps * cadence != b.date
            for a, b in zip(group, last)
        ):
            return ()
    forecast = tuple(Segment(ep.number + len(last), ep.issue + 1, ep.part, ep.date + cadence)
                     for ep in last)
    if tuple(partial) != forecast[:len(partial)] or forecast[-1].number > 10000:
        return ()
    due = tuple(ep for ep in forecast[len(partial):] if ep.date <= today)
    return due if not due or len({ep.issue for ep in due}) == 1 and len(due) <= 3 else ()


def _read(path):
    if (path.resolve() != path or not path.is_file() or path.stat().st_size > 128 * 1024
            or path.stat().st_nlink != 1):
        raise ValueError("unsafe programme metadata")
    try:
        return ET.fromstring(path.read_bytes())
    except ET.ParseError:
        raise ValueError("invalid programme metadata") from None


def local_segment(path, season, number):
    root = _read(path)
    if (root.tag != "episodedetails" or root.findtext("season") != str(season)
            or root.findtext("episode") != str(number)
            or any(len(root.findall(tag)) != 1 for tag in ("season", "episode", "title", "aired"))):
        raise ValueError("ambiguous local episode")
    return root, _segment(number, root.findtext("title"), root.findtext("aired"))


def marked(root, ident):
    return len(root.findall("qvprovisional")) == 1 and root.findtext("qvprovisional") == str(ident)


def _pending_matches(content, cat, title, season, episode):
    if not isinstance(content, str):
        return False
    base = urllib.parse.urlsplit(str(config.PENDING_BASE_URL).rstrip("/"))
    parsed = urllib.parse.urlsplit(content)
    if (parsed.scheme, parsed.netloc, parsed.path) != (
            base.scheme, base.netloc, (base.path.rstrip("/") or "") + "/pending"):
        return False
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if set(query) - {"cat", "t", "s", "e", "variant"}:
        return False
    if any(len(values) != 1 for values in query.values()):
        return False
    return strm_manager.parse_pending_params(content) == {
        "cat": cat, "title": title, "season": season,
        "episode": episode, "variant": "",
    }


def _minimal(root, episode):
    if episode is None or any(len(root.findall(tag)) != 1 for tag in
                              ("title", "plot", "season", "episode", "aired",
                               "rating", "lockdata")):
        return False
    if len(root.findall("qvprovisional")) > 1:
        return False
    return (root.findtext("title") == episode.title
            and root.findtext("lockdata", "").lower() == "false"
            and not root.findtext("plot")
            and root.findtext("rating", "0") in ("", "0", "0.0")
            and all(child.tag in {"title", "plot", "season", "episode", "aired",
                                  "rating", "lockdata", "qvprovisional"}
                    for child in root))


def _needs_official_update(root, info, episode):
    expected = {
        "title": info.get("name") or episode.title,
        "plot": (info.get("overview") or "").strip(),
        "aired": info.get("air_date") or episode.date.isoformat(),
        "rating": str(info.get("vote_average") or 0),
    }
    return any(root.findtext(tag, "") != value for tag, value in expected.items())


def _claim(row, season):
    result = db._conn().execute(
        """SELECT 1 FROM airing_calendar WHERE tmdb_id=? AND season=? AND cat=? AND title=?
           AND revision=? AND last_attempt_at=? AND is_user_watching=1
           AND next_air_date<>'9999-12-31'""",
        (row["tmdb_id"], season, row["cat"], row["title"],
         row["revision"], row["attempted_at"]),
    )
    if not result.fetchone():
        raise db.AiringAttemptChanged("superseded subscription")


def _refresh(row, season):
    """Reserve delivery under the current subscription before replacing NFOs."""
    db.update_airing_delivery(
        row["tmdb_id"], season, attempted_at=row["attempted_at"],
        revision=row["revision"], refresh_pending=True,
    )


def _folder_matches(folder, season, ident):
    from quark_vod.application.cinema.catalog import _nfo_tmdb_ids
    if folder.resolve() != folder or (folder / "movie.nfo").exists():
        return False
    show = _read(folder / "tvshow.nfo")
    snfo = _read(folder / f"Season {season:02d}" / "season.nfo")
    return (show.tag == "tvshow" and _nfo_tmdb_ids(folder) == {str(ident)}
            and snfo.tag == "season" and snfo.findtext("seasonnumber") == str(season))


def _proof(evidence, predictions, mapped, present, cat, today):
    context, pref, profile = evidence
    key = cat, context.title, context.season
    share_url = pref.get("share_url") if isinstance(pref, dict) else ""
    try:
        checked_at = profile.get("checked_at")
        age = time.time() - float(checked_at)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return []
    if (not pref or source_selection.preference(*key, "") != pref
            or pref.get("source") != "manual" or not pref.get("dir_prefix")
            or not math.isfinite(age) or age < 0 or age > 600
            or profile.get("status") != "ok" or profile.get("truncated")
            or profile.get("scan_season") is not None
            or not isinstance(profile.get("files"), list)
            or not share_url or db.is_dead_source(share_url)):
        return []
    folder = pref["dir_prefix"].strip("/")
    if not any(_extract_season_coverage(part) == {context.season} for part in folder.split("/")):
        return []
    first_issue = predictions[0].issue
    history = [ep for entry in context.episode_table if (ep := _segment(*entry))
               and first_issue - 3 <= ep.issue < first_issue]
    if len(history) < 3 or len({ep.issue for ep in history}) != 3:
        return []
    service = TransferService(None)
    extended = replace(context, episode_table=context.episode_table
                       + tuple(ep.entry for ep in predictions))
    checked, approved = set(), []

    def verify(ep, matches, *, require_local):
        if len(matches) != 1:
            return None
        try:
            item = matches[0]["share"]
            fid = str(item.get("fid") or "")
            parent = str(item.get("relative_path") or "").rpartition("/")[0]
            sighting = variety._sighting(item, today)
            if (not fid or fid in checked or parent != folder or not sighting
                    or variety.programme_key(sighting) != ep.key):
                return None
            if require_local:
                path = mapped.get(ep.number)
                audit = db.get_source_audit(*key, ep.number)
                if (not path or not present(path, cat, context.title, context.season, ep.number)
                        or local_segment(path.with_suffix(".nfo"), context.season, ep.number)[1] != ep
                        or not audit or not audit["has_quark_source"] or not audit["best_share_url"]
                        or canonical_share(audit["best_share_url"]) != canonical_share(pref["share_url"])):
                    return None
        except Exception:
            return None
        checked.add(fid)
        return item

    # Every historical episode is mandatory evidence. Validate it before
    # accepting any newly predicted episode so a partial history cannot grant
    # an otherwise plausible forecast.
    for ep in history:
        try:
            matches = service.match_share_videos(
                profile["files"], extended.title, extended.season, ep.number,
                work_context=extended.with_episode(ep.number), share_title=pref.get("share_title", ""),
                share_url=share_url, preferred_dir=folder,
                preferred_tier=pref.get("preferred_tier", ""),
            )
        except Exception:
            return []
        if verify(ep, matches, require_local=True) is None:
            return []

    # Predictions must form a strict prefix. A missing next file means the
    # later same-day segment is simply not ready yet; ambiguity still rejects
    # the whole batch.
    for ep in predictions:
        try:
            matches = service.match_share_videos(
                profile["files"], extended.title, extended.season, ep.number,
                work_context=extended.with_episode(ep.number), share_title=pref.get("share_title", ""),
                share_url=share_url, preferred_dir=folder,
                preferred_tier=pref.get("preferred_tier", ""),
            )
        except Exception:
            return []
        if len(matches) == 0:
            break
        item = verify(ep, matches, require_local=False)
        if item is None:
            return []
        approved.append((ep, item))
    return approved


def _calibrate(row, season, mapped, official, present):
    changes = []
    work = row["cat"], row["title"], season
    for number, path in mapped.items():
        nfo = path.with_suffix(".nfo")
        if not os.path.lexists(nfo):
            continue
        original_bytes = nfo.read_bytes()
        local_root, local = local_segment(nfo, season, number)
        provisional = marked(local_root, row["tmdb_id"])
        audit = db.get_source_audit(*work, number)
        saved = db.find_done_transfer(*work, number)
        if provisional:
            pref = source_selection.preference(*work, "")
            if (not _minimal(local_root, local) or not pref or not audit
                    or audit["check_status"] != "verified_programme"
                    or not audit["best_share_url"]
                    or canonical_share(audit["best_share_url"]) != canonical_share(pref["share_url"])):
                continue
        else:
            if not (_minimal(local_root, local) and audit
                    and audit["check_status"] == "selected_file" and saved
                    and saved["share_url"] and audit["best_share_url"]
                    and canonical_share(saved["share_url"]) == canonical_share(audit["best_share_url"])
                    and saved["remote_path"]
                    and strm_manager.parse_live_remote_path(strm_manager.read_strm(path))
                    == saved["remote_path"]):
                continue
        if not local or not present(path, *work, number):
            raise ValueError("inconsistent local programme")
        info = official.get(number)
        if (not isinstance(info, dict)
                or info.get("episode_number") != number
                or info.get("season_number", season) != season
                or _segment(number, info.get("name"), info.get("air_date")) != local):
            continue
        if _minimal(local_root, local) and (
                provisional or _needs_official_update(local_root, info, local)):
            changes.append((nfo, original_bytes, number, info))
    if not changes:
        return 0
    with ExitStack() as locks:
        for path, _, _, _ in sorted(changes, key=lambda item: str(item[0])):
            locks.enter_context(file_lock("host-metadata:" + str(path), timeout=2))
        _claim(row, season)
        for path, original_bytes, _, _ in changes:
            if path.read_bytes() != original_bytes:
                raise ValueError("episode metadata changed")
        _refresh(row, season)
        written = []
        try:
            for path, _, number, info in changes:
                tm.gen_episode_nfo(str(path), info["name"], season, number, info)
                written.append(path)
        except Exception:
            # Locks are held, so restoring the already-written files cannot
            # clobber a concurrent editor. The host atomic writer preserves
            # mode/ACL/xattrs during this rollback too.
            for path, original_bytes, _, _ in changes:
                if path in written:
                    from quark_vod.integrations.hometheater.host_atomic import atomic_write_text
                    atomic_write_text(str(path), original_bytes.decode("utf-8"))
            raise
    return len(changes)


def _publish(row, season, path, episode, pref, item):
    key = row["cat"], row["title"], season, episode.number
    nfo = path.with_suffix(".nfo")
    with playback_lease(), file_lock(work_lock_name(*key[:3]), timeout=2), \
            strm_write_lock(path), file_lock("host-metadata:" + str(nfo), timeout=2):
        _claim(row, season)
        if db.get_transfer(*key):
            raise ValueError("transfer already occupies provisional slot")
        if path.is_symlink() or (path.exists()
                and (path.parent.resolve() != path.parent or path.stat().st_size > 16384)):
            raise ValueError("unsafe programme entry")
        existing_map = db.get_strm_path(*key)
        if existing_map and Path(existing_map) != path:
            raise ValueError("programme map conflicts")
        audit = db.get_source_audit(*key)
        if audit and audit["check_status"] != "verified_programme":
            raise ValueError("programme audit conflicts")
        root = None
        if path.exists():
            current = strm_manager.read_strm(path)
            if not _pending_matches(current, *key):
                raise ValueError("programme entry is no longer pending")
        if os.path.lexists(nfo):
            root, local = local_segment(nfo, season, episode.number)
            if not marked(root, row["tmdb_id"]) or local != episode:
                raise ValueError("programme metadata conflicts")
        if not path.exists() and tm.add_pending_strm(str(path), *key) is not tm.PendingWrite.CREATED:
            raise ValueError("programme entry already present")
        if root is None:
            tm.write_xml(str(nfo), "episodedetails", [
                ("title", episode.title), ("season", season), ("episode", episode.number),
                ("plot", ""), ("aired", episode.date.isoformat()), ("rating", 0),
                ("lockdata", "false"), ("qvprovisional", row["tmdb_id"]),
            ])
        if not audit:
            db.save_source_audit(
                *key, has_quark_source=1,
                is_4k=int(item.get("quality", {}).get("level") == "4k"),
                best_share_url=pref["share_url"], best_share_title=pref.get("share_title", ""),
                check_status="verified_programme", preserve_manual=True,
            )
        if not existing_map:
            db.save_strm_map(*key, str(path))
        db.mark_airing_refresh_pending(row["tmdb_id"], season)


def process(row, season, official, declared, evidence, episode_path, present):
    category, title, ident = row["cat"], row["title"], row["tmdb_id"]
    folder = Path(config.CINEMA2_DIR) / category / title
    if not folder.is_dir() or not official:
        return 0, 0, False
    today, detail = dt.date.today(), row["metadata"]["detail"]
    with playback_lease(), file_lock(work_lock_name(category, title, season), timeout=2):
        _claim(row, season)
        season_dir = folder / f"Season {season:02d}"
        if not season_dir.is_dir() or not _folder_matches(folder, season, ident):
            return 0, 0, False
        records = db._conn().execute(
            """SELECT episode,strm_path FROM strm_map
               WHERE cat=? AND title=? AND season=? AND variant='' ORDER BY episode LIMIT 501""",
            (category, title, season),
        ).fetchall()
        if not records or len(records) > 500:
            return 0, 0, False
        mapped = {row["episode"]: Path(row["strm_path"]) for row in records}
        if any(path.parent != season_dir or path.resolve() != path for path in mapped.values()):
            raise ValueError("programme directory changed")
        corrected = _calibrate(row, season, mapped, official, present)
        if (not evidence or declared != len(official) or not row.get("watch_programme")
                or detail.get("status") not in ("Returning Series", "In Production")
                or detail.get("id") != ident or not set(official).issubset(mapped)):
            return 0, corrected, bool(corrected)
        context, pref, _ = evidence
        if (context.title != title or context.season != season or context.variant
                or context.tmdb_id != ident or pref.get("source") != "manual"
                or pref.get("season") != season or pref.get("title") != title
                or pref.get("cat") != category
                or context.episode_table != source_selection.episode_table(official.values(), season)):
            return 0, corrected, bool(corrected)
        predictions = expected(context.episode_table, today)
        if not predictions:
            return 0, corrected, bool(corrected)
        next_episode = detail.get("next_episode_to_air") or {}
        if next_episode and (
            next_episode.get("season_number") != season
            or next_episode.get("episode_number") != predictions[0].number
            or next_episode.get("air_date") != predictions[0].date.isoformat()
        ):
            return 0, corrected, bool(corrected)
        if set(mapped) - set(official) - {item.number for item in predictions}:
            return 0, corrected, bool(corrected)
        approved = _proof(evidence, predictions, mapped, present, category, today)
        added, delivery = 0, bool(corrected)
        for episode, item in approved:
            path = episode_path(season, episode.number)
            if episode.number in mapped:
                root, local = local_segment(path.with_suffix(".nfo"), season, episode.number)
                audit = db.get_source_audit(category, title, season, episode.number)
                if (mapped[episode.number] != path or not present(path, category, title, season, episode.number)
                        or local != episode or not audit):
                    raise ValueError("conflicting provisional episode")
                if marked(root, ident) and audit["check_status"] == "verified_programme":
                    delivery = True
                elif audit["check_status"] == "selected_file":
                    transfer = db.find_done_transfer(category, title, season, episode.number)
                    if (not transfer or not transfer["share_url"] or not transfer["remote_path"]
                            or canonical_share(transfer["share_url"]) != canonical_share(pref["share_url"])
                            or canonical_share(audit["best_share_url"]) != canonical_share(pref["share_url"])
                            or strm_manager.parse_live_remote_path(strm_manager.read_strm(path))
                            != transfer["remote_path"]):
                        raise ValueError("manual episode evidence conflicts")
                else:
                    raise ValueError("untrusted episode occupies forecast")
                continue
            if any(number > episode.number for number in mapped):
                break
            _publish(row, season, path, episode, pref, item)
            mapped[episode.number] = path
            added += 1
            delivery = True
        return added, corrected, delivery


def reconcile(row, attempted_at, detail):
    season = int(row.get("season") or 0)
    if (season <= 0 or not row.get("is_user_watching")
            or not variety.is_variety(detail, row["cat"]) or detail.get("id") != row["tmdb_id"]):
        return {"added": 0, "corrected": 0}
    seasons = [item for item in detail.get("seasons") or []
               if item.get("season_number") == season]
    if len(seasons) != 1 or type(seasons[0].get("episode_count")) is not int:
        return {"added": 0, "corrected": 0}
    key = tm.read_tmdb_key()
    url = f"https://api.themoviedb.org/3/tv/{detail['id']}/season/{season}"
    url += "?" + urllib.parse.urlencode({"api_key": key, "language": "zh-CN"})
    body = tm.tmdb_object(url, "episodes")
    if body.get("season_number", season) != season:
        return {"added": 0, "corrected": 0}
    official = {
        item["episode_number"]: item for item in body.get("episodes") or []
        if isinstance(item, dict) and type(item.get("episode_number")) is int
        and 0 < item["episode_number"] <= 10000
        and item.get("season_number", season) == season
        and tm.is_episode_aired(item, season, item["episode_number"], detail)
    }
    context = source_selection.work_context(
        row["title"], season, min(official, default=0), aliases_from_detail(detail),
        tmdb_id=int(detail["id"]),
        media_type="tv", table=source_selection.episode_table(official.values(), season),
    )
    pref = source_selection.preference(row["cat"], row["title"], season, "")
    profile = share_profile.get_cached_profile(pref["share_url"]) if pref else None
    if profile:
        try:
            age = time.time() - float(profile.get("checked_at"))
        except (TypeError, ValueError, OverflowError):
            age = math.inf
        if (not math.isfinite(age) or age < 0 or age > 600
                or profile.get("status") != "ok" or profile.get("truncated")
                or not isinstance(profile.get("files"), list)):
            profile = None
    work = dict(row, attempted_at=attempted_at)
    work["watch_programme"] = max(
        (int(item.get("season_number") or 0) for item in detail.get("seasons") or []), default=0
    ) == season
    work["metadata"] = dict(row.get("metadata") or {}, item=detail, detail=detail)
    folder = Path(config.CINEMA2_DIR) / row["cat"] / row["title"]
    season_dir = folder / f"Season {season:02d}"

    def episode_path(season_number, episode_number):
        return Path(tm.episode_strm_path(
            str(season_dir), tm.sanitize(tm.fmt_title(detail)), season_number, episode_number
        ))

    from . import vod_automation

    def present(path, cat, title, number_season, number):
        return vod_automation._present_entry(path, cat, title, number_season, number)

    evidence = (context, pref, profile) if pref and profile else None
    added, corrected, delivery = process(
        work, season, official, seasons[0]["episode_count"], evidence, episode_path, present
    )
    return {"added": added, "corrected": corrected, "delivery": delivery}
