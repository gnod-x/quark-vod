"""Jellyfin notifications and locally locked season publication."""

import json
import sqlite3
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.search import search
from quark_vod.application.automation import season_preferences
from quark_vod.engine.quality import share_profile
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.drives.drive_plugins import operation
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.engine.quality.quality import TIERS, video_quality_hint

from .catalog import CINEMA2, _aliases, _options, _tmdb, has_work_nfo
from .sources import _inspection_slot, _selected, _share_service, _source_context
from .state import _details, _recall, _remember


def _register_pending(path, cat, folder, season, episode, work):
    if work.get("variant"):
        created = strm_manager.ensure_variant(cat, folder, season, episode, work["variant"])
        return Path(created) == path and strm_manager.is_pending(path.read_text())
    result = tmdb_populate.add_pending_strm(str(path), cat, folder, season, episode)
    # Portal registration asks whether this pending entry is usable; batch
    # publication asks whether a new file was created. An idempotent add succeeds.
    return result is not tmdb_populate.PendingWrite.REJECTED


def _ensure_metadata(root, path, work):
    detail = work["detail"]
    season = work["season"]
    episode = work["episode"]

    def missing(destination):
        return not destination.exists() and not destination.is_symlink()

    if episode:
        if missing(root / "tvshow.nfo"):
            tmdb_populate.gen_tv_nfo(str(root), detail, detail)
        season_dir = path.parent
        if missing(season_dir / "season.nfo"):
            data = next(
                (s for s in detail.get("seasons", []) if s.get("season_number") == season), None
            )
            if data is None:
                raise ValueError("TMDB 季资料缺失，未创建片库元数据")
            tmdb_populate.gen_season_nfo(str(season_dir), detail, detail, data)
        if missing(path.with_suffix(".nfo")):
            tmdb_populate.gen_episode_nfo(
                str(path.with_suffix(".nfo")),
                (work.get("episode_data") or {}).get("name"),
                season,
                episode,
                work.get("episode_data") or {},
            )
    elif missing(root / "movie.nfo"):
        tmdb_populate.gen_movie_nfo(str(root), detail, detail)


def _work_strm_path(root, work):
    item = work["item"]
    season = work["season"]
    episode = work["episode"]
    if work.get("variant"):
        return Path(
            strm_manager.strm_path_for(item["cat"], work["folder"], season, episode, **_options(work))
        )
    if episode:
        return Path(
            tmdb_populate.episode_strm_path(
                str(root / f"Season {season:02d}"), item["title"], season, episode
            )
        )
    if root.is_dir():
        existing = sorted(
            path for path in root.glob("*.strm") if not strm_manager.variant_from_path(str(path))
        )
        if len(existing) > 1:
            raise ValueError("片库电影目录存在多个 STRM，无法安全选定原播放入口")
        if existing:
            return existing[0]
    return root / (work["folder"] + ".strm")


@contextmanager
def _pending_entry_lock(cat, folder, season, *, variant=""):
    # Pending STRM/NFO writes are non-destructive. Share the library lease so
    # playback can continue, while serializing this work against the resolver
    # and other adds for the same season.
    from quark_vod.infrastructure.database.coordination import work_lock_name
    from quark_vod.engine.matching.identity import normalize

    # Match the transfer's Work identity without changing the filesystem path.
    lock_name = work_lock_name(normalize(cat), normalize(folder), season, variant)
    with (
        coordination.playback_lease(),
        coordination.file_lock(lock_name, timeout=config.TRANSFER_TIMEOUT),
    ):
        yield


def _sync_season_entries(
    root,
    work,
    candidate,
    *,
    selected_video=None,
    profile=None,
    update_preference=True,
    refresh_jellyfin=False,
):
    """Register only TMDB-aired episodes with strict matches in one share."""
    item = work.get("item") or {}
    season = int(work.get("season") or 0)
    if item.get("media_type") != "tv" or season <= 0 or candidate is None:
        return {
            "populated_count": 0,
            "populated_episodes": [],
            "locked_count": 0,
            "matched_episodes": [],
            "library_count": 0,
            "preferred_tier": "unknown",
            "quality_label": "",
            "dir_prefix": "",
        }
    detail = work["detail"]
    season_key = ("tv", int(item["id"]), season)
    season_detail = _recall(_details, season_key)
    if season_detail is None:
        season_detail = _tmdb(f"tv/{item['id']}/season/{season}")
        _remember(_details, season_key, season_detail)
    aired_map = {
        int(ep["episode_number"]): ep
        for ep in season_detail.get("episodes", [])
        if int(ep.get("episode_number") or 0) > 0
        and tmdb_populate.is_episode_aired(ep, season, int(ep["episode_number"]), detail)
    }
    if not aired_map:
        return {
            "populated_count": 0,
            "populated_episodes": [],
            "locked_count": 0,
            "matched_episodes": [],
            "library_count": 0,
            "preferred_tier": "unknown",
            "quality_label": "",
            "dir_prefix": "",
        }
    if profile is None:
        try:
            profile = share_profile.get_cached_profile(candidate.share_url)
        except (ValueError, OSError, sqlite3.DatabaseError):
            profile = None
    if profile is None:
        transfer = _share_service(candidate.share_url)
        with _inspection_slot(), operation(transfer):
            if transfer.is_ready():
                profile = share_profile.inspect_share_profile(
                    transfer,
                    candidate.share_url,
                    title=work["folder"],
                    aliases=_aliases(work),
                    season=season,
                    share_title=candidate.name,
                    timeout=10,
                    allow_truncated=True,
                )
    if not isinstance(profile, dict) or not isinstance(profile.get("files"), list):
        return {
            "populated_count": 0,
            "populated_episodes": [],
            "locked_count": 0,
            "matched_episodes": [],
            "library_count": 0,
            "preferred_tier": "unknown",
            "quality_label": "",
            "dir_prefix": "",
        }
    if profile.get("status") == "error":
        return {
            "populated_count": 0,
            "populated_episodes": [],
            "locked_count": 0,
            "matched_episodes": [],
            "library_count": 0,
            "preferred_tier": "unknown",
            "quality_label": "",
            "dir_prefix": "",
        }

    transfer = _share_service(candidate.share_url)
    aliases = _aliases(work)
    variant = work.get("variant", "")
    files = profile["files"]
    all_matches = {}
    for ep_num in sorted(aired_map):
        found = transfer.match_share_videos(
            files,
            work["folder"],
            season,
            ep_num,
            aliases=aliases,
            variant=variant,
            share_title=candidate.name,
            work_context=_source_context(work).with_episode(ep_num),
            share_url=candidate.share_url,
            aired=aired_map[ep_num].get("air_date") or "",
            episode_title=aired_map[ep_num].get("name") or "",
        )
        if found:
            all_matches[ep_num] = found
    if not all_matches:
        return {
            "populated_count": 0,
            "populated_episodes": [],
            "locked_count": 0,
            "matched_episodes": [],
            "library_count": 0,
            "preferred_tier": "unknown",
            "quality_label": "",
            "dir_prefix": "",
        }

    chosen = None
    if selected_video:
        fid = str((selected_video.get("share") or {}).get("fid") or selected_video.get("fid") or "")
        if fid:
            chosen = next(
                (
                    video
                    for found in all_matches.values()
                    for video in found
                    if str((video.get("share") or {}).get("fid") or video.get("fid") or "") == fid
                ),
                None,
            )
    if chosen is None:
        found = all_matches.get(int(work.get("episode") or 0)) or []
        chosen = found[0] if found else None
    if chosen is not None:
        hint = video_quality_hint(
            chosen.get("share") or chosen,
            relative_path=chosen.get("path") or chosen.get("relative_path", ""),
            share_title=candidate.name,
        )
        preferred_tier = hint.get("tier", "unknown")
        dir_prefix = season_preferences.extract_dir_prefix(
            chosen.get("path") or chosen.get("relative_path", "")
        )
    else:
        from collections import Counter

        tiers = Counter()
        directories = Counter()
        for found in all_matches.values():
            video = found[0]
            path = video.get("path") or video.get("relative_path", "")
            hint = video_quality_hint(
                video.get("share") or video, relative_path=path, share_title=candidate.name
            )
            tiers[hint.get("tier", "unknown")] += 1
            directories[season_preferences.extract_dir_prefix(path)] += 1
        preferred_tier = max(TIERS, key=lambda tier: (tiers[tier], -TIERS.index(tier)))
        dir_prefix = max(
            directories, key=lambda directory: (directories[directory], bool(directory), directory)
        )
        hint = {
            "tier": preferred_tier,
            "label": f"{preferred_tier.upper()}·文件标注"
            if preferred_tier != "unknown"
            else "分辨率未标注",
        }
    quality_label = str(hint.get("label") or "")[:120]

    # Apply the season preference only after strict positive identities have
    # been established; path and tier affect ranking alone.
    matches = {}
    for ep_num in all_matches:
        ranked = transfer.match_share_videos(
            files,
            work["folder"],
            season,
            ep_num,
            aliases=aliases,
            variant=variant,
            preferred_dir=dir_prefix,
            preferred_tier=preferred_tier,
            share_title=candidate.name,
            work_context=_source_context(work).with_episode(ep_num),
            share_url=candidate.share_url,
        )
        if ranked:
            matches[ep_num] = ranked[0]

    cinema_root = Path(CINEMA2)
    if cinema_root.is_symlink():
        raise ValueError("片库根目录不能是符号链接")
    root = Path(root)
    library_path = Path(CINEMA2).absolute()
    relative_root = root.absolute().relative_to(library_path)
    cursor = library_path
    for part in relative_root.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("片库目标目录不能是符号链接")
    has_work_nfo(root, "tv", int(item["id"]))
    root.mkdir(parents=True, exist_ok=True)
    allowed_root = cinema_root.resolve(strict=True)
    resolved_root = root.resolve(strict=True)
    if resolved_root != allowed_root and not resolved_root.is_relative_to(allowed_root):
        raise ValueError("片库路径越界")
    populated = []
    audit_entries = []
    library_count = 0
    with _pending_entry_lock(item["cat"], work["folder"], season, variant=variant):
        has_work_nfo(resolved_root, "tv", int(item["id"]))
        for ep_num, video in sorted(matches.items()):
            ep_work = dict(work, episode=ep_num, episode_data=aired_map[ep_num])
            path = _work_strm_path(root, ep_work)
            path.parent.mkdir(parents=True, exist_ok=True)
            resolved_parent = path.parent.resolve(strict=True)
            if (
                path.is_symlink()
                or resolved_parent != resolved_root
                and not resolved_parent.is_relative_to(resolved_root)
            ):
                continue
            _ensure_metadata(root, path, ep_work)
            if path.exists():
                if not path.is_file() or path.is_symlink():
                    continue
                # Existing live and pending entries are byte-for-byte immutable.
            else:
                if not _register_pending(path, item["cat"], work["folder"], season, ep_num, ep_work):
                    continue
                populated.append(ep_num)
            mapped = db.get_strm_path(item["cat"], work["folder"], season, ep_num, **_options(work))
            if not mapped:
                db.save_strm_map(
                    item["cat"], work["folder"], season, ep_num, str(path), **_options(work)
                )
            if path.is_file():
                library_count += 1
            hint = video_quality_hint(
                video.get("share") or video,
                relative_path=video.get("path") or video.get("relative_path", ""),
                share_title=candidate.name,
            )
            audit_entries.append(
                {
                    "episode": ep_num,
                    "has_quark_source": 1,
                    "is_4k": int(hint.get("level") == "4k"),
                    "best_share_url": candidate.share_url,
                    "best_share_title": candidate.name,
                    "check_status": "selected_file",
                }
            )
        filtered = []
        from quark_vod.engine.search.panshare_matrix import canonical_share

        for entry in audit_entries:
            existing = db.get_transfer(
                item["cat"], work["folder"], season, entry["episode"], **_options(work)
            )
            if (
                existing
                and existing["status"] == "done"
                and existing["share_url"]
                and canonical_share(existing["share_url"]) != canonical_share(candidate.share_url)
            ):
                continue
            filtered.append(entry)
        locked_count = db.save_source_audit_batch(
            item["cat"], work["folder"], season, filtered, variant=variant, preserve_manual=False
        )
        if update_preference:
            season_preferences.save_season_preference(
                cat=item["cat"],
                title=work["folder"],
                season=season,
                variant=variant,
                share_url=candidate.share_url,
                share_title=candidate.name,
                dir_prefix=dir_prefix,
                preferred_tier=preferred_tier,
                quality_label=quality_label,
                source="manual",
                locked_episodes=sorted(matches),
            )
        db.pin_item(item["cat"], work["folder"], reason="manual_add")
    if refresh_jellyfin:
        _refresh_work(work)
    return {
        "populated_count": len(populated),
        "populated_episodes": populated,
        "locked_count": locked_count,
        "matched_episodes": sorted(matches),
        "library_count": library_count,
        "preferred_tier": preferred_tier,
        "quality_label": quality_label,
        "dir_prefix": dir_prefix,
    }


def populate_season(payload):
    selected = _selected(payload)
    work = selected["work"]
    candidate = selected.get("candidate")
    if (
        candidate is None
        or work.get("item", {}).get("media_type") != "tv"
        or work.get("season", 0) <= 0
    ):
        raise ValueError("请选择有效的剧集分享")
    try:
        result = _sync_season_entries(
            Path(CINEMA2) / work["item"]["cat"] / work["folder"],
            work,
            candidate,
            selected_video=selected.get("inspection"),
            update_preference=True,
        )
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError("分享检查或本季占位同步暂时失败") from None
    if not result["matched_episodes"]:
        raise ValueError("该分享中未找到本季已播出的匹配剧集，未写入占位")
    db.pin_item(work["item"]["cat"], work["folder"], reason="manual_add")
    refresh_ok = _refresh_work(work)
    return {
        "code": 0,
        "msg": f"已同步本季 {len(result['matched_episodes'])} 集有效播放入口",
        "refresh_ok": bool(refresh_ok),
        **result,
    }


def _jf_request(path, method="GET", payload=None):
    key = config.get_jellyfin2_key()
    if not key:
        return None
    data = json.dumps(payload).encode() if payload is not None else b"" if method == "POST" else None
    headers = {"Authorization": 'MediaBrowser Token="' + key + '"'}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(config.JELLYFIN2_API + path, method=method, data=data, headers=headers)
    with api_http.urlopen(req, timeout=6) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("Jellyfin response too large")
        return json.loads(raw) if raw else {}


def _work_directory(cat, title):
    if any(
        not isinstance(part, str)
        or not part.strip()
        or part in (".", "..")
        or "/" in part
        or "\\" in part
        or "\x00" in part
        for part in (cat, title)
    ):
        raise ValueError("invalid library location")
    base = Path(CINEMA2).resolve()
    root = base / cat / title
    if root.resolve() != root:
        raise ValueError("linked library directory")
    return root, Path(config.JELLYFIN_LIBRARY_ROOT) / cat / title


def _jellyfin_id(cat, title, tmdb_id=None, *, series_only=False):
    """Search by title but admit only an exact mapped path and provider identity.

    Some servers ignore AnyProviderIdEquals. Never assume that a bounded page
    represents the whole library, or that the first item is the requested one.
    """
    root, mounted = _work_directory(cat, title)
    term = search.sanitize_title(title)
    if not term:
        raise ValueError("empty library search")
    limit = 100
    query = urllib.parse.urlencode(
        {
            "Recursive": "true",
            "IncludeItemTypes": "Series" if series_only else "Series,Movie",
            "SearchTerm": term,
            "Fields": "Path,ProviderIds",
            "Limit": limit,
            "EnableTotalRecordCount": "true",
        }
    )
    data = _jf_request("/Items?" + query)
    items = data.get("Items") if isinstance(data, dict) else None
    if (
        not isinstance(items, list)
        or len(items) > limit
        or type(data.get("TotalRecordCount")) is not int
        or data["TotalRecordCount"] != len(items)
    ):
        raise coordination.Busy("Jellyfin search incomplete")
    matches = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("Path"), str):
            raise ValueError("invalid Jellyfin item")
        path = Path(item["Path"])
        if item.get("Type") == "Series":
            accepted = path in (root, mounted)
        elif not series_only and item.get("Type") == "Movie":
            accepted = path.parent in (root, mounted) or path in (root, mounted)
        else:
            continue
        if not accepted:
            continue
        if tmdb_id and str((item.get("ProviderIds") or {}).get("Tmdb", "")) != str(tmdb_id):
            raise ValueError("Jellyfin TMDB identity conflict")
        ident = item.get("Id")
        if not isinstance(ident, str) or not ident or not ident.isalnum():
            raise ValueError("invalid Jellyfin item ID")
        matches.append(ident)
    if len(matches) > 1:
        raise ValueError("ambiguous Jellyfin identity")
    return matches[0] if matches else None


class LibraryMediaMissing(ValueError):
    """Local entries must be published before this directory can be notified."""


def notify_library(cat, title, tmdb_id, *, series_only=False):
    """Notify one verified work. A directory event indexes newly added episodes."""
    root, mounted = _work_directory(cat, title)
    if series_only:
        if type(tmdb_id) is not int or tmdb_id <= 0:
            raise ValueError("series metadata unavailable or conflicting")
        if not has_work_nfo(root, "tv", tmdb_id, max_bytes=2 * 1024 * 1024):
            raise LibraryMediaMissing("series metadata unavailable")
    if not root.is_dir() or not any(
        entry.is_file() and not entry.is_symlink() and entry.resolve() == entry
        for pattern in ("*.strm", "Season */*.strm")
        for entry in root.glob(pattern)
    ):
        raise LibraryMediaMissing("library media unavailable")
    ident = _jellyfin_id(cat, title, tmdb_id, series_only=series_only)
    # An item metadata refresh alone can leave a new episode without its
    # season and episode numbers. Notify the exact directory on series adds.
    if ident and not series_only and not (root / "tvshow.nfo").is_file():
        result = _jf_request("/Items/" + ident + "/Refresh?Recursive=true", method="POST")
    else:
        result = _jf_request(
            "/Library/Media/Updated",
            method="POST",
            payload={"Updates": [{"Path": mounted.as_posix(), "UpdateType": "Created"}]},
        )
    if result is None:
        raise coordination.Busy("Jellyfin not configured")
    return ident


def _refresh_work(work):
    if not work:
        return False
    try:
        item = work.get("item") or {}
        notify_library(
            item.get("cat", ""),
            work.get("folder", ""),
            item.get("id"),
            series_only=item.get("media_type") == "tv" or bool(work.get("season")),
        )
        return True
    except Exception:
        return False


def playback_links(key, *, variant=""):
    params = urllib.parse.urlencode(
        {**dict(zip(("cat", "t", "s", "e"), key)), **({"variant": variant} if variant else {})}
    )
    result = {"play_url": "/services/vod/play?" + params + "&web=1", "jellyfin_item_id": None}
    try:
        result["jellyfin_item_id"] = _jellyfin_id(key[0], key[1])
    except Exception:
        pass
    return result
