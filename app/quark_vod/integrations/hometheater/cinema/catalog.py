"""Trusted title discovery, episode metadata, catalogue and subscriptions."""

import json
import re
import stat
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from quark_vod import (
    coordination,
    db,
    search,
    search_ai,
    strm_manager,
    variety,
    workbench_library,
)
from quark_vod.integrations.hometheater import paths, tmdb_populate
from quark_vod.identity import normalize, split_title
from quark_vod.work_metadata import storage_name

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


def _work_nfo(directory):
    """Distinguish an absent sidecar from an unsafe or conflicting one."""
    if directory.is_symlink():
        raise ValueError("片库作品目录不能是符号链接")
    selected = None
    for name in ("movie.nfo", "tvshow.nfo"):
        path = directory / name
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if selected is not None or not stat.S_ISREG(info.st_mode) or info.st_size > workbench_library.MAX_FILE:
            raise ValueError("作品 NFO 类型冲突或文件无效")
        selected = path, info
    return selected


def _read_work_identity(path):
    """All TMDB fields must agree, regardless of XML element order."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise ValueError("作品 NFO 无法解析") from exc
    if root.tag != path.stem:
        raise ValueError("作品 NFO 类型不符")
    ids = {
        (node.text or "").strip()
        for node in root
        if node.tag == "tmdbid"
        or (node.tag == "uniqueid" and node.get("type", "").strip().casefold() == "tmdb")
    }
    if len(ids) != 1:
        raise ValueError("作品 NFO 缺少唯一的 TMDB ID")
    ident = ids.pop()
    if not re.fullmatch(r"[0-9]{1,16}", ident) or not 0 < int(ident) < 2**53:
        raise ValueError("作品 NFO 的 TMDB ID 无效")
    return root, ident


def _nfo_tmdb_ids(path, *, strict=False, media_type=None, max_bytes=workbench_library.MAX_FILE):
    """Invalid neighbors cannot match. Invalid metadata at the target blocks writes."""
    try:
        selected = _work_nfo(path)
        if selected is None:
            return set()
        nfo, info = selected
        if info.st_size > max_bytes:
            raise ValueError("作品 NFO 超过读取上限")
        if media_type and nfo.stem != {"movie": "movie", "tv": "tvshow"}.get(media_type):
            raise ValueError("片目与本地作品类型不符")
        _, ident = _read_work_identity(nfo)
        return {ident}
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError("同名年份目录的 NFO 无效或冲突，已停止覆盖片库内容") from exc
        return set()


def has_work_nfo(directory, media_type, tmdb_id, *, max_bytes=workbench_library.MAX_FILE):
    """Only a genuinely absent sidecar may be created at a publication target."""
    ids = _nfo_tmdb_ids(directory, strict=True, media_type=media_type, max_bytes=max_bytes)
    if ids and tmdb_id and ids != {str(tmdb_id)}:
        raise ValueError("同名年份目录的 NFO 身份不符，已停止覆盖片库内容")
    return bool(ids)


def _library_folder(cat, title, year, tmdb_id=None, media_type=None):
    """Return the one existing folder whose NFO proves this TMDB identity."""
    root = Path(CINEMA2) / cat
    expected = root / (f"{title} ({year})" if year else title)
    matched = has_work_nfo(expected, media_type, tmdb_id)
    if not tmdb_id:
        return expected if _has_library_media(expected) else None
    wanted = str(tmdb_id)
    matches = []
    if matched or _has_library_media(expected):
        matches.append(expected)
    categories = [root]
    if cat == "综艺":
        categories.extend(Path(CINEMA2) / name for name in (
            "国产剧集",
            "欧美剧集",
            "热门韩剧",
            "日本剧集",
            "泰国剧集",
            "国产综艺",
            "韩国综艺",
            "日本综艺",
            "欧美综艺",
        ))
    for category in categories:
        if category.is_symlink() or not category.is_dir():
            continue
        for path in category.iterdir():
            if path == expected or path.is_symlink() or not _has_library_media(path):
                continue
            if _nfo_tmdb_ids(path, media_type=media_type) == {wanted}:
                matches.append(path)
    if len(matches) > 1:
        raise ValueError("片库中有多个目录记录了相同 TMDB ID，已停止重复入库")
    return matches[0] if matches else None


def check_in_library(cat, title, year, tmdb_id=None, media_type=None):
    # Prefix matches conflate sequels and remakes. Prefer the stable TMDB identity
    # recorded in NFO when legacy folders do not include their release year.
    try:
        return _library_folder(cat, title, year, tmdb_id, media_type) is not None
    except ValueError:
        return False


def _summary(item):
    title = tmdb_populate.sanitize(tmdb_populate.fmt_title(item))
    year = (tmdb_populate.fmt_date(item) or "")[:4]
    cat = guess_category(item)
    if cat == "综艺":
        try:
            existing = _library_folder(cat, title, year, item.get("id"), "tv")
        except ValueError:
            existing = None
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
        "in_library": check_in_library(cat, title, year, item.get("id"), item["media_type"]),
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


def _work(payload, *, require_episode=True):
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
    existing_folder = _library_folder(item["cat"], item["title"], item["year"], ident, kind)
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
        if not require_episode:
            return {
                "item": item, "detail": detail, "folder": folder,
                "season": season, "seasons": seasons,
                "variant": db.validate_variant(payload.get("variant", "")),
            }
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
    existing = _library_folder(item["cat"], item["title"], item["year"], ident, kind)
    folder = (
        existing.name
        if existing
        else (f"{item['title']} ({item['year']})" if item.get("year") else item["title"])
    )
    item["folder"] = folder
    if existing:
        item["in_library"] = True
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
            saved = db.find_done_transfer(item["cat"], folder, season, number, variant=variant) is not None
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
        subscription = db.season_subscription(ident, item["cat"], folder, season)
        result["subscribed"] = bool(subscription)
    if item.get("variety"):
        from quark_vod.identity import aliases_from_detail

        meta = subscription["metadata"] if subscription else {}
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
                                   subscribed=result["subscribed"])
    return result


def subscribe_season(payload):
    work = _work(payload, require_episode=False)
    item = work["item"]
    detail = work["detail"]
    if item["media_type"] != "tv":
        raise ValueError("仅剧集支持整季追更")
    if work["season"] <= 0:
        raise ValueError("请在正季选择整季追更")
    next_ep = detail.get("next_episode_to_air") or {}
    metadata = {"item": detail, "folder": work["folder"]}
    today = time.strftime("%Y-%m-%d")
    date = next_ep.get("air_date") if next_ep.get("season_number", work["season"]) == work["season"] else None
    if item.get("variety"):
        scope = payload.get("follow", "main")
        if scope not in variety.SCOPES:
            raise ValueError("追更范围无效")
        metadata["variety_follow"] = scope
        date = today
    elif "follow" in payload:
        raise ValueError("仅综艺支持选择追更范围")
    with coordination.playback_lease():
        db.upsert_airing_calendar(
            item["id"],
            item["cat"],
            work["folder"],
            work["season"],
            date or today,
            is_user_watching=True,
            metadata=metadata,
            pin_subscription=True,
        )
    if item.get("variety"):
        return {"code": 0, "msg": f"已订阅第 {work['season']} 季 · {variety.SCOPES[scope]}"}
    return {"code": 0, "msg": "已订阅本季自动追更"}


def unsubscribe_season(payload):
    if payload.get("media_type") != "tv" or type(payload.get("season")) is not int:
        raise ValueError("请选择剧集和季号")
    work = _work(payload, require_episode=False)
    item = work["item"]
    with coordination.playback_lease():
        db.unsubscribe_season(item["id"], item["cat"], work["folder"], work["season"])
    return {"code": 0, "subscribed": False, "msg": "已取消本季追更"}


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


@lru_cache(maxsize=4096)
def _library_metadata(path, mtime_ns, size, inode):
    """Cache metadata only. Transfer status and pagination always come from this request."""
    try:
        root, value = _read_work_identity(path)
    except (OSError, ValueError):
        return None
    cat = path.parent.parent.name
    kind = "movie" if path.name == "movie.nfo" else "tv"
    title, year = split_title(path.parent.name)
    titles = {(node.text or "").strip() for node in root.findall("title")}
    years = {normalize(node.text) for node in root.findall("year")}
    if len(titles) != 1 or "" in titles or len(years) > 1:
        return None
    raw_title = titles.pop()
    nfo_title, title_year = split_title(raw_title)
    stored_title, _ = split_title(storage_name(raw_title))
    if title.casefold() not in (nfo_title.casefold(), stored_title.casefold()):
        return None
    if year and title_year and year != title_year:
        return None
    year = year or title_year
    nfo_year = years.pop() if years else ""
    if re.fullmatch(r"[1-9][0-9]{3}", nfo_year):
        if year and year != nfo_year:
            return None
        year = nfo_year
    try:
        rating = float(root.findtext("rating") or 0)
    except ValueError:
        rating = 0
    genres = {normalize(node.text).casefold() for node in root.findall("genre")}
    is_show = "综艺" in cat or bool(genres & {"真人秀", "脱口秀", "reality", "talk"})
    return {
        "id": int(value), "media_type": kind, "cat": cat,
        "title": title, "year": year, "variety": kind == "tv" and is_show,
        "poster": _nfo_poster(root), "rating": round(rating, 1) if 0 <= rating <= 10 else 0,
        "in_library": True,
    }


def _local_item(directory, episodic):
    try:
        selected = _work_nfo(directory)
    except (OSError, ValueError):
        return None
    if selected is None:
        return None
    path, info = selected
    if (path.stem == "tvshow") == bool(episodic):
        return _library_metadata(path, info.st_mtime_ns, info.st_size, info.st_ino)


def _library_groups():
    # Take a single WAL-aware read snapshot and close it before opening any NFO files.
    with closing(workbench_library.readonly()) as con:
        con.execute("BEGIN")
        # SQLite takes the path and episode from the unique MAX(rowid) in each group.
        rows = con.execute("""
            SELECT cat,title,strm_path,episode,season,MAX(rowid) AS newest
            FROM strm_map GROUP BY cat,title ORDER BY newest DESC
        """).fetchall()
        transfers = con.execute("""
            SELECT DISTINCT cat,title FROM transfers
            WHERE status='done' AND remote_path IS NOT NULL AND remote_path<>''
              AND NOT EXISTS (
                  SELECT 1 FROM replacement_commits rc WHERE rc.old_transfer_id=transfers.id
              )
        """).fetchall()
    return rows, transfers


def library(q="", category="all", saved_only=False, sort="default", offset=0, limit=60):
    rows, transfers = _library_groups()
    saved = set()
    for cat, title in transfers:
        core, year = split_title(title)
        saved.add((cat, core.casefold(), year))

    # A legacy yearless transfer may match only one folder. Check this before filtering.
    root = Path(CINEMA2)
    categories = {}
    works = {}
    counts = {}
    for row in rows:
        cat, title = row["cat"], row["title"]
        if not cat or cat in (".", "..") or "/" in cat or "\x00" in cat:
            continue
        if cat not in categories:
            categories[cat] = None if (root / cat).is_symlink() else root / cat
        directory = categories[cat]
        if not directory:
            continue
        folder = title
        if not row["strm_path"].startswith(f"{directory}/{title}/"):
            folder = db._mapped_folder(cat, title, title, row["strm_path"]) or title
        if not folder or folder in (".", "..") or "/" in folder or "\x00" in folder:
            continue
        core, year = split_title(folder)
        identity = (cat, core.casefold())
        if not core or (cat, folder) in works:
            continue
        works[cat, folder] = (identity, year, bool(row["episode"] or row["season"]))
        counts[identity] = counts.get(identity, 0) + 1

    query = normalize(q).casefold()
    items = []
    for (cat, folder), (identity, year, episodic) in works.items():
        if query and query not in normalize(folder).casefold():
            continue
        legacy = counts[identity] == 1 and (*identity, "") in saved
        if saved_only and year and not legacy and (*identity, year) not in saved:
            continue
        try:
            item = _local_item(categories[cat] / folder, episodic)
        except (OSError, ValueError):
            continue
        if not item or category not in ("all", "variety" if item["variety"] else item["media_type"]):
            continue
        done = legacy or (*identity, item["year"]) in saved
        if not saved_only or done:
            items.append(dict(item, saved=done, source_status="saved" if done else "in_library"))
    if sort == "year":
        items.sort(key=lambda item: item["year"], reverse=True)
    elif sort == "title":
        items.sort(key=lambda item: item["title"].casefold())
    return {
        "code": 0, "items": items[offset:offset + limit], "total": len(items),
        "offset": offset, "limit": limit, "has_more": offset + limit < len(items),
    }


def _calendar_poster(row):
    # Calendar metadata is already decoded by watching_seasons. Keep it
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


def _saved_folder(cat, title, indexes):
    """Only use real names below this category. Never build a path from an NFKC slash."""
    if not cat or cat in (".", "..") or Path(cat).name != cat or not title:
        return None
    category = Path(CINEMA2) / cat
    core, year = split_title(title)
    if not core or category.is_symlink() or not category.is_dir():
        return None
    if Path(title).name == title and title not in (".", ".."):
        exact = category / title
        if exact.is_dir() and not exact.is_symlink():
            return exact
    if cat not in indexes:
        index = {}
        for path in category.iterdir():
            if not path.is_symlink() and path.is_dir():
                name, date = split_title(path.name)
                index.setdefault(name.casefold(), []).append((date, path))
        indexes[cat] = index
    matches = [path for date, path in indexes[cat].get(core.casefold(), ()) if not year or date == year]
    return matches[0] if len(matches) == 1 else None


def discovery():
    groups = {"saved": [], "watching": [], "trending": []}
    local_posters = {}
    indexes, seen = {}, set()
    rows = db._conn().execute(
        "SELECT cat,title,MAX(updated_at) AS latest_at FROM transfers "
        "WHERE status='done' AND remote_path IS NOT NULL AND remote_path<>'' "
        "AND NOT EXISTS (SELECT 1 FROM replacement_commits rc WHERE rc.old_transfer_id=transfers.id) "
        "GROUP BY cat,title ORDER BY latest_at DESC,cat,title"
    )
    for row in rows:
        if len(groups["saved"]) >= 30:
            break
        try:
            path = _saved_folder(row["cat"], row["title"], indexes)
        except (OSError, ValueError):
            continue
        if path is None:
            continue
        key = (row["cat"], normalize(path.name).casefold())
        if key in seen:
            continue
        try:
            selected = _work_nfo(path)
            if selected is None:
                continue
            nfo_path, info = selected
            meta = _library_metadata(
                nfo_path, info.st_mtime_ns, info.st_size, info.st_ino,
            )
            if meta is None:
                continue
        except (OSError, ValueError):
            continue
        ident = meta["id"]
        kind = meta["media_type"]
        poster = meta["poster"]
        if poster:
            local_posters[(kind, int(ident))] = poster
        groups["saved"].append(
            {
                "id": int(ident),
                "media_type": kind,
                "title": search.sanitize_title(path.name),
                "cat": row["cat"],
                "poster": poster,
                "year": meta["year"],
                "source_status": "saved",
            }
        )
        seen.add(key)
    for row in db.watching_seasons():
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
