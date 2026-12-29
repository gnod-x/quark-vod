"""Programme issue labels and read-only discoveries. Never generate an episode ID."""

import datetime as dt
import re
import sqlite3
import time
import unicodedata

from quark_vod.engine.matching import programme_labels
from quark_vod.domain.season_coverage import air_date_markers, variety_episode_label, replace_variety_label


SCOPES = {"main": "仅正片", "bonus": "正片和加更", "all": "全部内容"}
_HINT = re.compile(
    r"^(.+?)(?:\s*第\s*([0-9一二两三四五六七八九十]{1,3})\s*季"
    r"|\s*[sS]([0-9]{1,2})|(?<![0-9])\s*([1-9][0-9]?))$"
)


def split_season_query(query):
    """Only a search hint. The title, TV identity and season must still be verified."""
    match = _HINT.fullmatch(unicodedata.normalize("NFKC", query).strip())
    if not match:
        return None
    base, ordinal, marker, compact = match.groups()
    base = base.strip()
    if not base or (compact and (len(base) < 2 or base[-1].isdigit())):
        return None
    raw = ordinal or marker or compact
    issue = variety_episode_label("第" + raw + "期")
    if not issue or not 1 <= issue[0] <= 99:
        return None
    return base, issue[0], bool(compact)


def is_variety(detail, cat):
    genres = {row.get("id") for row in detail.get("genres") or []}
    genres.update(detail.get("genre_ids") or [])
    return cat == "综艺" or (16 not in genres and bool({10764, 10767} & genres))


def follows(kind, scope):
    return kind == "main" or scope == "all" or (scope == "bonus" and kind == "bonus")


def programme_key(entry):
    return (entry["kind"], entry["issue"], entry["part"], entry["air_date"], entry.get("label", ""))


def _extra_title(text):
    # Keep the programme caption, never share paths, codes or technical tags.
    caption = re.sub(r"[^一-龥]", "", replace_variety_label(text, ""))[:36]
    if re.search(r"密码|提取码|口令|链接|关注|扫码", caption):
        return ""
    return caption


def watched_season(connection, ident, cat, title, seasons):
    """Prefer watched seasons with actual library entries over empty subscriptions."""
    valid = {s["number"] for s in seasons if s["number"] > 0}
    started = {s["number"] for s in seasons if s["number"] > 0 and s.get("episodes")
               and (s.get("air_date") or "") <= dt.date.today().isoformat()}
    watching = {
        r[0] for r in connection.execute(
            """SELECT season FROM airing_calendar WHERE tmdb_id=? AND cat=? AND title=?
               AND is_user_watching=1 AND next_air_date<>'9999-12-31'""", (ident, cat, title)
        )
    } & valid
    mapped = {r[0] for r in connection.execute(
        "SELECT DISTINCT season FROM strm_map WHERE cat=? AND title=? AND episode>0",
        (cat, title)
    )} & valid
    return max((watching & mapped) or mapped or (watching & started) or started or valid or {0})


def _sighting(file, today):
    from quark_vod.engine.transfer.transfer_runtime import is_candidate_video

    name = file["file_name"]
    if file.get("ban") or file.get("bad_content") or not is_candidate_video(name, file["size"]):
        return None
    dates = air_date_markers(name)
    if len(dates) != 1 or not dates[0][1]:
        return None
    match, stamp = dates[0]
    day = dt.date.fromisoformat(stamp)
    if day > today:
        return None
    raw = (name[:match.start()] + name[match.end():]).rsplit(".", 1)[0]
    info = programme_labels.segment(raw, 1)
    if info["kind"] == "main":
        # Permit a technical suffix only. Never infer an episode from a date.
        tail = replace_variety_label(raw, "")
        if (not info["issue"] or file["size"] < 80 * 1024**2
                or not re.fullmatch(programme_labels.MEDIA_TAGS, tail)):
            return None
    elif re.search(r"(?i)(?:S\d+E?\d*|第.{1,3}季)", raw):
        return None
    else:
        info["label"] = _extra_title(raw)
    return dict(info, air_date=day.isoformat())


def has_season_folder(folder, season):
    """Forecasts require an explicit directory component for this season alone."""
    from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage

    return any(_extract_season_coverage(part) == {season} for part in folder.split("/"))


def programme_matcher(profile, context, pref, folder):
    """Match past and predicted episodes against one inventory and the same manual hint."""
    from quark_vod.engine.transfer.share_inspection import ShareInspection

    service = ShareInspection(None)

    def matches(number):
        return service.match_share_videos(
            profile["files"], context.title, context.season, number,
            work_context=context.with_episode(number), share_title=pref.get("share_title", ""),
            share_url=pref["share_url"], preferred_dir=folder,
            preferred_tier=pref.get("preferred_tier", ""),
        )

    return matches


def discoveries(profile, context, label, today=None):
    """A directory must first match an existing official episode of this season."""
    from quark_vod.engine.quality.share_profile import summarize_profile

    if profile.get("status") != "ok" or profile.get("truncated") or not context.season:
        return []
    today = today or dt.date.today()
    known = set()
    anchors = []
    for number, name, date in context.episode_table:
        info = programme_labels.segment(name, context.season)
        if info["kind"] != "main":
            info["label"] = _extra_title(re.split(r"[:：]", name, 1)[0])
        known.add(programme_key(dict(info, air_date=date)))
        if (info["kind"] == "main" and info["issue"] and date
                and date <= today.isoformat()):
            anchors.append(number)
    folders = set()
    for number in sorted(anchors, reverse=True)[:3]:
        work = context.with_episode(number)
        summary = summarize_profile(
            profile, title=work.title, season=work.season, episode=number,
            aliases=work.aliases, variant=work.variant, aired=work.aired,
            episode_title=work.episode_title, work_context=work, share_title=label,
        )
        folders.update(row["path"].rpartition("/")[0] for row in summary["matched_files"]
                       if "/" in row["path"])
        if folders:
            break
    if not folders:
        return []
    results = []
    for file in profile["files"]:
        if (file.get("relative_path") or "").rpartition("/")[0] not in folders:
            continue
        row = _sighting(file, today)
        if row and programme_key(row) not in known:
            results.append(row)
    return results


def merge_tracked(scan, metadata, episodes):
    """Show recent worker observations even after the share cache expires."""
    stamp = metadata.get("programme_checked_at")
    tracked = metadata.get("programme_tracked")
    if (not isinstance(tracked, list) or type(stamp) is not int
            or not 0 <= time.time() - stamp <= 86400):
        return
    keys = {programme_key(e) for e in episodes}
    watched = {}
    for item in tracked[:100]:
        if not isinstance(item, dict) or not {"kind", "issue", "part", "air_date"} <= item.keys():
            continue
        if (item["kind"] not in ("main", "bonus", "behind", "preview", "special")
                or not (item["issue"] is None or type(item["issue"]) is int)
                or item["part"] not in ("", "上", "中", "下")
                or not isinstance(item["air_date"], str)
                or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", item["air_date"])
                or not isinstance(item.get("label", ""), str)
                or not re.fullmatch(r"[一-龥]{0,36}", item.get("label", ""))):
            continue
        key = programme_key(item)
        if key in keys or (*key[:-1], "") in keys:
            continue
        watched[key] = {k: item[k] for k in ("kind", "issue", "part", "air_date", "label") if k in item}
    if scan["status"] in {"uncached", "unavailable", "partial"}:
        fresh = {programme_key(e): e for e in scan["pending"]}
        scan["pending"] = list({**fresh, **watched}.values())[:100]
    for row in scan["pending"]:
        if programme_key(row) in watched:
            row["tracked"] = True


def scan(cat, title, season, variant, tmdb_id, table, aliases, *, refresh=False):
    """Inspect at most two same-season sources within one deadline, without saving."""
    from quark_vod.engine.matching import source_selection
    from quark_vod.engine.quality import share_profile
    from quark_vod.engine.transfer.share_inspection import ShareInspection
    from quark_vod.engine.matching.source_identity import WorkContext

    if not season:
        return {"status": "specials", "pending": []}
    context = WorkContext(title, season, aliases=tuple(aliases), variant=variant,
                          tmdb_id=tmdb_id, media_type="tv", episode_table=tuple(table))
    pref = source_selection.preference(cat, title, season, variant)
    hints = source_selection.season_candidates(cat, title, season, variant, pref)[:2]
    deadline = time.monotonic() + 9
    hits = {}
    inspected = 0
    for hint in hints:
        try:
            if refresh:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                profile = share_profile.inspect_share_profile(
                    ShareInspection.for_share(hint.share_url), hint.share_url,
                    title=title, aliases=aliases, season=season, share_title=hint.name,
                    timeout=remaining, force=True,
                )
            else:
                profile = share_profile.get_cached_profile(hint.share_url)
            if not profile or profile.get("status") != "ok" or profile.get("truncated"):
                continue
            found = discoveries(profile, context, hint.name)
            inspected += 1
            for row in found:
                hits[programme_key(row)] = row
        except (RuntimeError, ValueError, OSError, KeyError, TypeError, sqlite3.Error):
            continue
    status = ("unbound" if not hints else "ok" if inspected == len(hints)
              else "partial" if inspected else "unavailable" if refresh else "uncached")
    pending = sorted(hits.values(), key=lambda x: (x["kind"] == "main", x["air_date"]), reverse=True)
    return {"status": status, "pending": pending[:100]}
