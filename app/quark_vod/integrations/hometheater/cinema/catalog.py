"""Trusted title discovery, episode metadata, catalogue and subscriptions."""

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from quark_vod import (
    db,
    search,
    search_ai,
    strm_manager,
    variety,
)
from quark_vod.integrations.hometheater import paths, tmdb_populate

from .state import _details, _recall, _remember

CINEMA2 = paths.CINEMA2_DIR
IMG_BASE = "https://image.tmdb.org/t/p"
_TRENDING_CACHE = None
_TRENDING_CACHE_LOCK = threading.RLock()
_TRENDING_INFLIGHT = None
TRENDING_TTL = 900.0
TRENDING_STALE_TTL = 21600.0


def _clear_trending_cache():
    global _TRENDING_CACHE
    with _TRENDING_CACHE_LOCK:
        _TRENDING_CACHE = None


_metadata_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="portal-metadata")

_metadata_slots = threading.BoundedSemaphore(2)


def _tmdb(path, **query):
    try:
        key = tmdb_populate.read_tmdb_key()
    except (Exception, SystemExit):
        raise ValueError("TMDB 尚未配置，无法确认作品资料") from None
    if not key:
        raise ValueError("TMDB 尚未配置，无法确认作品资料")
    params = urllib.parse.urlencode({"api_key": key, "language": "zh-CN", **query})
    try:
        req = urllib.request.Request(
            "https://api.themoviedb.org/3/" + path + "?" + params, headers=tmdb_populate.UA
        )
        with urllib.request.urlopen(req, timeout=12) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError("metadata too large")
            data = json.loads(raw)
        if not isinstance(data, dict) or data.get("success") is False:
            raise ValueError()
        return data
    except Exception:
        raise ValueError("片目信息服务暂时不可用，请稍后重试") from None


def guess_category(item):
    countries = item.get("origin_country") or [
        x.get("iso_3166_1") for x in item.get("production_countries", [])
    ]
    genres = item.get("genre_ids") or [g.get("id") for g in item.get("genres", [])]
    tv = item.get("media_type") == "tv"
    if 16 in genres:
        return "国产动漫" if "CN" in countries else "日本动漫"
    if tv and {10764, 10767}.intersection(genres):
        return "综艺"
    if "CN" in countries:
        return "国产剧集" if tv else "国产电影"
    if any(c in countries for c in ["HK", "TW"]) and not tv:
        return "港台经典"
    if "KR" in countries:
        return "热门韩剧" if tv else "韩国电影"
    if "JP" in countries:
        return "日本剧集" if tv else "日本电影"
    if "TH" in countries:
        return "泰国剧集" if tv else "泰国电影"
    return "欧美剧集" if tv else "欧美大片"


def _has_library_media(path):
    return path.is_dir() and (any(path.glob("*.strm")) or any(path.glob("Season */*.strm")))


def _nfo_tmdb_ids(path):
    found = set()
    for name in ("tvshow.nfo", "movie.nfo"):
        try:
            root = ET.parse(path / name).getroot()
        except (OSError, ET.ParseError):
            continue
        value = (root.findtext("tmdbid") or "").strip()
        if value:
            found.add(value)
        for unique in root.findall("uniqueid"):
            value = (unique.text or "").strip()
            if value and (unique.get("type") or "").casefold() == "tmdb":
                found.add(value)
    return found


def _library_folder(cat, title, year, tmdb_id=None):
    """Return the one existing folder whose NFO proves this TMDB identity."""
    root = Path(CINEMA2) / cat
    expected = root / (f"{title} ({year})" if year else title)
    if not tmdb_id:
        return expected if _has_library_media(expected) else None
    wanted = str(tmdb_id)
    matches = []
    if expected.is_dir():
        ids = _nfo_tmdb_ids(expected)
        if ids and ids != {wanted}:
            raise ValueError("同名年份目录的 NFO 身份不符，已停止覆盖片库内容")
        if wanted in ids or (not ids and _has_library_media(expected)):
            matches.append(expected)
    if root.is_dir():
        for path in root.iterdir():
            if path == expected or not _has_library_media(path):
                continue
            if not path.is_symlink() and _nfo_tmdb_ids(path) == {wanted}:
                matches.append(path)
    if cat == "综艺":
        for legacy_cat in (
            "国产剧集",
            "欧美剧集",
            "热门韩剧",
            "日本剧集",
            "泰国剧集",
            "国产综艺",
            "韩国综艺",
            "日本综艺",
            "欧美综艺",
        ):
            legacy_root = Path(CINEMA2) / legacy_cat
            if not legacy_root.is_dir() or legacy_root.is_symlink():
                continue
            for path in legacy_root.iterdir():
                if (
                    path.is_dir()
                    and not path.is_symlink()
                    and _has_library_media(path)
                    and _nfo_tmdb_ids(path) == {wanted}
                ):
                    matches.append(path)
    if len(matches) > 1:
        raise ValueError("片库中有多个目录记录了相同 TMDB ID，已停止重复入库")
    return matches[0] if matches else None


def check_in_library(cat, title, year, tmdb_id=None):
    # Prefix matches conflate sequels and remakes. Prefer the stable TMDB identity
    # recorded in NFO when legacy folders do not include their release year.
    try:
        return _library_folder(cat, title, year, tmdb_id) is not None
    except ValueError:
        return True


def _summary(item):
    title = tmdb_populate.sanitize(tmdb_populate.fmt_title(item))
    year = (tmdb_populate.fmt_date(item) or "")[:4]
    cat = guess_category(item)
    if cat == "综艺":
        existing = _library_folder(cat, title, year, item.get("id"))
        if existing:
            cat = existing.parent.name
    return {
        "id": item["id"],
        "media_type": item["media_type"],
        "title": title,
        "year": year,
        "cat": cat,
        "variety": item["media_type"] == "tv" and variety.is_variety(item, cat),
        "original_title": item.get("original_title") or item.get("original_name") or "",
        "poster": IMG_BASE + "/w500" + item["poster_path"] if item.get("poster_path") else "",
        "rating": round(item.get("vote_average") or 0, 1),
        "overview": (item.get("overview") or "").strip(),
        "in_library": check_in_library(cat, title, year, item.get("id")),
        "source_status": "unchecked",
        "has_4k_quark": None,
    }


def _search_summary(item):
    # TMDB search/movie omits country data. Resolve the same stable identity
    # before choosing a library category or claiming it is absent from it.
    if item["media_type"] == "movie" and not (
        item.get("origin_country") or item.get("production_countries")
    ):
        key = ("movie", item["id"])
        detail = _recall(_details, key)
        if detail is None:
            detail = _tmdb(
                f"movie/{item['id']}", append_to_response="keywords,alternative_titles,translations"
            )
            if detail.get("id") != item["id"]:
                raise ValueError("作品信息不一致")
            detail = {**detail, "media_type": "movie"}
            _remember(_details, key, detail)
        item = {**item, **detail, "media_type": "movie"}
    if tmdb_populate.is_ai_content(item, cat=guess_category(item)):
        return None
    return _summary(item)


def _season_matches(query, exact_results):
    hint = variety.split_season_query(query)
    if not hint:
        return []
    base, number, compact = hint
    if compact and any(item.get("title") == query for item in exact_results):
        return []
    body = _tmdb("search/multi", query=base, include_adult="false")
    matches = []
    for row in body.get("results", [])[:10]:
        if row.get("media_type") != "tv" or base not in (row.get("name"), row.get("original_name")):
            continue
        if compact and not variety.is_variety(row, guess_category(row)):
            continue
        detail = _tmdb(f"tv/{row['id']}")
        if detail.get("id") != row["id"] or not any(
            s.get("season_number") == number for s in detail.get("seasons", [])
        ):
            continue
        result = _search_summary({**row, **detail, "media_type": "tv"})
        if result and (not compact or result["variety"]):
            matches.append(dict(result, season=number))
        if len(matches) == 3:
            break
    return matches


def search_all(keyword):
    query = str(keyword).strip()
    if not query or len(query) > 100:
        raise ValueError("片名长度需为 1 到 100 字符")
    if not _metadata_slots.acquire(timeout=1):
        raise ValueError("片目信息查询繁忙，请稍后重试")
    try:
        data = _tmdb("search/multi", query=query, include_adult="false")
        items = [
            item
            for item in data.get("results", [])
            if item.get("media_type") in ("movie", "tv") and tmdb_populate.fmt_title(item)
        ][:20]
        results = [x for x in _metadata_pool.map(_search_summary, items) if x is not None]
        try:
            matches = _season_matches(query, results)
        except ValueError:
            matches = []
        return _dedup_cinema_items(matches + results)[:20] if matches else results
    finally:
        _metadata_slots.release()


def _dedup_cinema_items(items):
    seen = set()
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = (item.get("media_type"), item.get("id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def search_fallback(keyword, *, force_ai=False):
    """Recover TMDB results for typo/alias queries via AI rewrite or local pinyin fallback."""
    query = str(keyword or "").strip()
    meta = {
        "original_query": query,
        "corrected_query": None,
        "correction_source": None,
        "reason": "",
        "ai_enabled": search_ai.is_available(),
    }
    if not query:
        return {"items": [], **meta}

    if search_ai.is_available():
        rewritten = search_ai.rewrite_query(query)
        if rewritten:
            collected = []
            seen_queries = {query.casefold()}
            for candidate_q in rewritten.get("queries", []):
                cq = candidate_q.strip()
                if not cq or cq.casefold() in seen_queries:
                    continue
                seen_queries.add(cq.casefold())
                try:
                    collected.extend(search_all(cq))
                except ValueError:
                    pass
                if len(collected) >= 8 or len(seen_queries) >= 3:
                    break
            deduped = _dedup_cinema_items(collected)
            if deduped:
                meta["corrected_query"] = rewritten.get("canonical") or deduped[0].get("title")
                meta["correction_source"] = "ai"
                meta["reason"] = rewritten.get("reason") or f"AI 纠错为「{meta['corrected_query']}」"
                return {"items": deduped[:20], **meta}

    # Zero-AI fallback: deterministic split-token TMDB recall + pypinyin similarity ranking.
    split_queries = search_ai.pinyin_split_queries(query)
    if split_queries:
        collected = []
        for sq in split_queries:
            try:
                collected.extend(search_all(sq))
            except ValueError:
                pass
        deduped = _dedup_cinema_items(collected)
        ranked = search_ai.rank_tmdb_by_pinyin(query, deduped)
        if ranked:
            meta["corrected_query"] = ranked[0].get("title")
            meta["correction_source"] = "pinyin"
            meta["reason"] = f"按相近读音匹配「{meta['corrected_query']}」"
            return {"items": ranked[:20], **meta}

    return {"items": [], **meta}


def _programme_episodes(data, item, season, folder, variant):
    """Keep already playable local issues visible while the provider catches up."""
    if not item.get("variety") or not season:
        return data
    from quark_vod.source_selection import episode_table

    episodes = list(data.get("episodes", []))
    table = episode_table(episodes, season)
    numbers = {n for n, _, _ in table}
    labels = [variety.segment(name, season) for _, name, _ in table]
    cat = item["cat"]
    mapped = db.list_season_strm_episodes(cat, folder, season, variant=variant)
    directory = Path(CINEMA2) / cat / folder / f"Season {season:02d}"
    for n in sorted(set(mapped) - numbers, reverse=True)[:20]:
        path = Path(mapped[n])
        try:
            if (path.parent != directory or path.resolve() != path or not path.is_file()
                    or path.stat().st_size > 16384 or not 1 <= n <= 10000):
                continue
            remote = strm_manager.parse_live_remote_path(path.read_text().strip())
        except (OSError, UnicodeError, RuntimeError):
            continue
        saved = db.find_done_transfer(cat, folder, season, n, variant=variant)
        if not saved or not remote or saved["remote_path"] != remote:
            continue
        local = strm_manager.library_work_context(cat, folder, season, n, variant=variant)
        if (local.tmdb_id != item["id"] or local.library_location != (cat, folder)
                or not local.aired or local.aired > time.strftime("%Y%m%d")):
            continue
        part = variety.segment(local.episode_title, season)
        if not part["issue"] or part in labels:
            continue
        labels.append(part)
        episodes.append({"episode_number": n, "season_number": season,
                         "name": local.episode_title, "local": True,
                         "air_date": f"{local.aired[:4]}-{local.aired[4:6]}-{local.aired[6:]}"})
    return dict(data, episodes=sorted(episodes, key=lambda e: e["episode_number"]))


def _work(payload):
    kind = payload.get("media_type")
    ident = int(payload.get("id") or 0)
    if kind not in ("movie", "tv") or ident <= 0:
        raise ValueError("请选择有效的电影或剧集")
    cache_key = (kind, ident)
    detail = _recall(_details, cache_key)
    if detail is None:
        detail = _tmdb(f"{kind}/{ident}", append_to_response="keywords,alternative_titles,translations")
        if detail.get("id") != ident:
            raise ValueError("作品信息不一致")
        detail["media_type"] = kind
        _remember(_details, cache_key, detail)
    if tmdb_populate.is_ai_content(detail, detail, cat=guess_category(detail)):
        raise ValueError("该条目属于已过滤的微短剧或 AIGC 内容")
    item = _summary(detail)
    requested_folder = f"{item['title']} ({item['year']})" if item["year"] else item["title"]
    existing_folder = _library_folder(item["cat"], item["title"], item["year"], ident)
    folder = existing_folder.name if existing_folder else requested_folder
    if not folder or folder in (".", "..") or "/" in folder or "\\" in folder:
        raise ValueError("片名无效")
    season = int(payload.get("season", 1 if kind == "tv" else 0))
    episode = int(payload.get("episode") or (1 if kind == "tv" else 0))
    seasons = [
        {"number": s["season_number"], "episodes": s.get("episode_count", 0)}
        for s in detail.get("seasons", [])
        if s.get("season_number", -1) >= 0
    ]
    ep_data = None
    if kind == "tv":
        if not any(s["number"] == season for s in seasons):
            raise ValueError("所选季不存在，不能猜测集数")
        season_key = (kind, ident, season)
        season_detail = _recall(_details, season_key)
        if season_detail is None:
            season_detail = _tmdb(f"tv/{ident}/season/{season}")
            _remember(_details, season_key, season_detail)
        if season_detail.get("season_number", season) != season:
            raise ValueError("分季资料不一致")
        season_detail = _programme_episodes(
            season_detail, item, season, folder, db.validate_variant(payload.get("variant", ""))
        )
        aired = [
            e
            for e in season_detail.get("episodes", [])
            if e.get("episode_number", 0) > 0
            and tmdb_populate.is_episode_aired(e, season, e["episode_number"], detail)
        ]
        ep_data = next((e for e in aired if e["episode_number"] == episode), None)
        if ep_data is None:
            raise ValueError("所选集尚未确认播出，请核对季集")
        item["episodes"] = [e["episode_number"] for e in aired]
    elif season or episode:
        raise ValueError("电影不接受季集参数")
    return {
        "item": item,
        "detail": detail,
        "folder": folder,
        "season": season,
        "episode": episode,
        "seasons": seasons,
        "episode_data": ep_data,
        "episode_table": tuple(
            (int(row["episode_number"]), row.get("name") or "", row.get("air_date") or "")
            for row in (season_detail.get("episodes", []) if kind == "tv" else [])
            if int(row.get("episode_number") or 0) > 0
        ),
        "variant": db.validate_variant(payload.get("variant", "")),
    }


def _aliases(work):
    from quark_vod.identity import confirmation_aliases

    item = work["item"]
    return confirmation_aliases(
        work["detail"], item["title"], item.get("original_title", ""), work["season"]
    )


def _options(work):
    return {"variant": work["variant"]} if work.get("variant") else {}


def catalogue(payload):
    from quark_vod import season_preferences

    variant = db.validate_variant(payload.get("variant", ""))
    kind = payload.get("media_type")
    ident = int(payload.get("id") or 0)
    if kind not in ("movie", "tv") or ident <= 0:
        raise ValueError("作品无效")
    detail = _tmdb(f"{kind}/{ident}", append_to_response="alternative_titles,translations")
    if detail.get("id") != ident:
        raise ValueError("作品信息不一致")
    detail["media_type"] = kind
    _remember(_details, (kind, ident), detail)
    item = _summary(detail)
    seasons = [
        {
            "number": row["season_number"],
            "name": row.get("name", ""),
            "episodes": row.get("episode_count", 0),
            "air_date": row.get("air_date", ""),
        }
        for row in detail.get("seasons", [])
        if row.get("season_number", -1) >= 0
    ]
    existing = (
        _library_folder(item["cat"], item["title"], item["year"], ident) if kind == "tv" else None
    )
    folder = (
        existing.name
        if existing
        else (f"{item['title']} ({item['year']})" if item.get("year") else item["title"])
    )
    from quark_vod.panshare_matrix import canonical_share

    if "season" in payload:
        season = int(payload["season"])
    elif item.get("variety"):
        season = variety.watched_season(db._conn(), ident, item["cat"], folder, seasons)
    else:
        season = next((x["number"] for x in seasons if x["number"] > 0), 0)
    if kind == "tv" and not any(s["number"] == season for s in seasons):
        raise ValueError("所选季不存在")
    pref = (
        season_preferences.get_season_preference(item["cat"], folder, season, variant=variant)
        if kind == "tv" and season > 0
        else None
    )
    if pref and db.is_dead_source(pref.get("share_url", "")):
        pref = None
    episodes = []
    library_count = saved_count = aired_count = 0
    if kind == "tv" and any(row["number"] == season for row in seasons):
        data = _tmdb(f"tv/{ident}/season/{season}")
        if data.get("season_number", season) != season or any(
            e.get("season_number", season) != season for e in data.get("episodes", [])
        ):
            raise ValueError("分季资料不一致")
        _remember(_details, (kind, ident, season), data)
        if item.get("variety"):
            data = _programme_episodes(data, item, season, folder, variant)
        list_mapped = getattr(db, "list_season_strm_episodes", None)
        mapped = (
            list_mapped(item["cat"], folder, season, variant=variant) if callable(list_mapped) else {}
        )
        for ep in data.get("episodes", []):
            number = ep.get("episode_number", 0)
            if number <= 0:
                continue
            row = db.get_transfer(item["cat"], folder, season, number, variant=variant)
            saved = bool(row and row["status"] == "done")
            local_path = Path(mapped[number]) if number in mapped else None
            exists = False
            state = "none"
            if local_path and not local_path.is_symlink() and local_path.is_file():
                try:
                    resolved = local_path.resolve(strict=True)
                    if resolved.is_relative_to(Path(CINEMA2).resolve()):
                        exists = True
                        content = local_path.read_text(encoding="utf-8")
                        if strm_manager.is_live(content):
                            state = "live"
                        elif strm_manager.is_pending(content):
                            state = "pending"
                except (OSError, ValueError, UnicodeError):
                    pass
            get_audit = getattr(db, "get_source_audit", None)
            audit = (
                get_audit(item["cat"], folder, season, number, variant=variant)
                if callable(get_audit)
                else None
            )
            locked_tier = (
                "4k"
                if audit and audit["has_quark_source"] and audit["is_4k"]
                else "hd"
                if audit and audit["has_quark_source"]
                else ""
            )
            if (
                pref
                and audit
                and audit["has_quark_source"]
                and canonical_share(audit["best_share_url"]) == canonical_share(pref["share_url"])
                and pref.get("preferred_tier") not in ("", "unknown", None)
            ):
                locked_tier = pref["preferred_tier"]
            aired = tmdb_populate.is_episode_aired(ep, season, number, detail)
            in_library = bool(exists or saved)
            library_count += int(in_library)
            saved_count += int(saved)
            aired_count += int(aired)
            episodes.append(
                {
                    "number": number,
                    "name": ep.get("name", ""),
                    "air_date": ep.get("air_date", ""),
                    "aired": aired,
                    "saved": saved,
                    "in_library": in_library,
                    "strm_state": state,
                    "locked_tier": locked_tier,
                    **({"local": True} if ep.get("local") else {}),
                    **(variety.segment(ep.get("name"), season) if item.get("variety") else {}),
                }
            )
    season_lock = None
    if kind == "tv":
        from quark_vod import season_preferences as _season_preferences

        if pref:
            season_lock = {
                **_season_preferences.public_season_preference(pref),
                "has_lock": True,
                "locked_episodes": len(pref.get("locked_episodes") or []),
                "library_episodes": library_count,
                "saved_episodes": saved_count,
                "aired_episodes": aired_count,
            }
        else:
            season_lock = {
                "has_lock": False,
                "share_title": "",
                "share_url": "",
                "preferred_tier": "",
                "quality_label": "",
                "dir_prefix": "",
                "source": "",
                "locked_episodes": 0,
                "library_episodes": library_count,
                "saved_episodes": saved_count,
                "aired_episodes": aired_count,
                "updated_at": 0,
            }
            get_sticky = getattr(db, "get_season_sticky_shares", None)
            sticky = (
                get_sticky(item["cat"], folder, season, variant=variant, limit=1)
                if callable(get_sticky)
                else []
            )
            if sticky:
                source = sticky[0]
                season_lock.update(
                    has_lock=True,
                    source=source["origin"],
                    share_title=source["share_title"],
                    share_url=source["share_url"],
                    preferred_tier="4k" if source["is_4k"] else "unknown",
                    locked_episodes=len(source["episodes"]),
                    updated_at=source["updated_at"],
                )
    result = {
        "code": 0,
        "item": item,
        "seasons": seasons,
        "season": season,
        "episodes": episodes,
        "variant": variant,
    }
    if kind == "tv":
        result["season_lock"] = season_lock
    if item.get("variety"):
        from quark_vod.identity import aliases_from_detail

        subscription = db._conn().execute(
            """SELECT metadata_json FROM airing_calendar
               WHERE tmdb_id=? AND season=? AND cat=? AND title=?
                AND is_user_watching=1 AND next_air_date<>'9999-12-31'""",
            (ident, season, item["cat"], folder),
        ).fetchone()
        meta = db._metadata_row(subscription)["metadata"] if subscription else {}
        if not isinstance(meta, dict):
            meta = {}
        scope = meta.get("variety_follow", "main")
        scan = variety.scan(
            item["cat"], folder, season, variant, ident,
            [(e["number"], e["name"], e["air_date"]) for e in episodes],
            aliases_from_detail(detail), refresh=payload.get("refresh_variety", False),
        )
        if not variant:
            variety.merge_tracked(scan, meta, episodes)
        result["programme"] = dict(scan, follow=scope if isinstance(scope, str) and scope in variety.SCOPES else "main",
                                   subscribed=bool(subscription))
    return result


def subscribe_season(payload):
    work = _work(payload)
    item = work["item"]
    detail = work["detail"]
    if item["media_type"] != "tv":
        raise ValueError("仅剧集支持整季追更")
    next_ep = detail.get("next_episode_to_air") or {}
    metadata = {"item": detail, "folder": work["folder"]}
    today = time.strftime("%Y-%m-%d")
    date = next_ep.get("air_date") if next_ep.get("season_number", work["season"]) == work["season"] else None
    if item.get("variety"):
        if not work["season"]:
            raise ValueError("请在正季选择追更范围")
        scope = payload.get("follow", "main")
        if scope not in variety.SCOPES:
            raise ValueError("追更范围无效")
        metadata["variety_follow"] = scope
        date = today
    elif "follow" in payload:
        raise ValueError("仅综艺支持选择追更范围")
    db.upsert_airing_calendar(
        item["id"],
        item["cat"],
        work["folder"],
        work["season"],
        date or today,
        is_user_watching=True,
        metadata=metadata,
    )
    db.pin_item(item["cat"], work["folder"], reason="subscribed")
    if item.get("variety"):
        return {"code": 0, "msg": f"已订阅第 {work['season']} 季 · {variety.SCOPES[scope]}"}
    return {"code": 0, "msg": "已订阅本季自动追更"}


def _local_tmdb_poster(value):
    """Normalize an existing TMDB image URL; never fetch or proxy local art."""
    if not isinstance(value, str) or len(value) > 1024:
        return ""
    match = re.fullmatch(
        r"https://image\.tmdb\.org/t/p/(?:w[0-9]{2,4}|original)/"
        r"([A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp))",
        value.strip(),
    )
    return IMG_BASE + "/w500/" + match[1] if match else ""


def _nfo_poster(nfo):
    # These are the same NFO nodes discovery already reads for work identity.
    for thumb in nfo.findall("thumb"):
        if thumb.get("aspect", "poster") != "poster":
            continue
        poster = _local_tmdb_poster(thumb.text)
        if poster:
            return poster
    return ""


def _calendar_poster(row):
    # Calendar metadata is already decoded by list_airing_calendar. Keep it
    # scoped to the exact TV identity; TMDB movie and TV IDs can overlap.
    metadata = row.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    for key in ("item", "detail"):
        item = metadata.get(key)
        if (
            not isinstance(item, dict)
            or str(item.get("id")) != str(row["tmdb_id"])
            or item.get("media_type", "tv") != "tv"
        ):
            continue
        poster_path = item.get("poster_path")
        if isinstance(poster_path, str) and len(poster_path) <= 255:
            poster = _local_tmdb_poster(IMG_BASE + "/w500" + poster_path)
            if poster:
                return poster
    return ""


def discovery():
    groups = {"saved": [], "watching": [], "trending": []}
    local_posters = {}
    rows = db._conn().execute(
        "SELECT DISTINCT cat,title FROM transfers WHERE status='done' ORDER BY updated_at DESC LIMIT 30"
    )
    for row in rows:
        path = Path(CINEMA2) / row["cat"] / row["title"]
        for kind, name in (("movie", "movie.nfo"), ("tv", "tvshow.nfo")):
            try:
                nfo = ET.parse(path / name).getroot()
                ident = nfo.findtext("tmdbid") or next(
                    (v.text for v in nfo.findall("uniqueid") if v.get("type") == "tmdb"), None
                )
                if not ident:
                    continue
                poster = _nfo_poster(nfo)
                if poster:
                    local_posters[(kind, int(ident))] = poster
                groups["saved"].append(
                    {
                        "id": int(ident),
                        "media_type": kind,
                        "title": search.sanitize_title(row["title"]),
                        "cat": row["cat"],
                        "poster": poster,
                        "year": nfo.findtext("year") or "",
                        "source_status": "saved",
                    }
                )
                break
            except (OSError, ET.ParseError, ValueError):
                pass
    for row in db.list_airing_calendar(limit=30):
        groups["watching"].append(
            {
                "id": row["tmdb_id"],
                **({"season": row["season"]} if type(row.get("season")) is int else {}),
                "media_type": "tv",
                "title": search.sanitize_title(row["title"]),
                "cat": row["cat"],
                "year": "",
                "poster": _calendar_poster(row) or local_posters.get(("tv", row["tmdb_id"]), ""),
                "next_air_date": row["next_air_date"],
            }
        )
    global _TRENDING_CACHE, _TRENDING_INFLIGHT
    snapshot = None
    stale = False
    error = False
    owner = False
    with _TRENDING_CACHE_LOCK:
        if _TRENDING_CACHE and time.monotonic() - _TRENDING_CACHE[0] < TRENDING_TTL:
            snapshot = list(_TRENDING_CACHE[1])
        elif _TRENDING_INFLIGHT is None:
            holder = {"event": threading.Event(), "snapshot": None, "stale": False, "error": False}
            _TRENDING_INFLIGHT = holder
            owner = True
        else:
            holder = _TRENDING_INFLIGHT
    if owner:
        error = True
        try:
            data = _tmdb("trending/all/day")
            results = data.get("results", []) if isinstance(data, dict) else []
            snapshot = [
                item
                for item in results
                if isinstance(item, dict) and item.get("media_type") in ("tv", "movie")
            ]
            if snapshot:
                with _TRENDING_CACHE_LOCK:
                    _TRENDING_CACHE = (time.monotonic(), list(snapshot))
            error = False
        except ValueError:
            with _TRENDING_CACHE_LOCK:
                if _TRENDING_CACHE and time.monotonic() - _TRENDING_CACHE[0] < TRENDING_STALE_TTL:
                    snapshot = list(_TRENDING_CACHE[1])
                    stale = True
        finally:
            with _TRENDING_CACHE_LOCK:
                holder["snapshot"] = snapshot
                holder["stale"] = stale
                holder["error"] = error
                _TRENDING_INFLIGHT = None
                holder["event"].set()
    elif snapshot is None:
        if holder["event"].wait(timeout=30):
            snapshot = holder["snapshot"]
            stale = holder["stale"]
            error = holder["error"]
        else:
            error = True
            with _TRENDING_CACHE_LOCK:
                if _TRENDING_CACHE and time.monotonic() - _TRENDING_CACHE[0] < TRENDING_STALE_TTL:
                    snapshot = list(_TRENDING_CACHE[1])
                    stale = True
    if snapshot is None:
        groups["trending_error"] = "片目信息服务尚未连接，可直接搜索或配置 TMDB。"
    else:
        for item in snapshot:
            groups["trending"].append(_summary(item))
        if stale and error:
            groups["trending_stale"] = True
            groups["trending_error"] = "片目信息服务暂不可用，当前展示近期缓存热门。"
    return {"code": 0, **groups}
