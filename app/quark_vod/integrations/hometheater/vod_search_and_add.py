#!/usr/bin/env python3
"""Portal catalogue -> source discovery -> read-only inspection -> queued add.

TMDB supplies work identity. Public indexes only supply candidates. A selected
share is inspected with the actual transfer selector before creating a pending
item. No fabricated episodes, resolution certification or ready claims.
"""

from quark_vod.integrations.hometheater import paths
from quark_vod import api_http, config as host_config
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from types import SimpleNamespace

BASE = paths.BASE_DIR
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod import config, db, search, search_ai, share_profile, strm_manager
from quark_vod import season_preferences
from quark_vod.panshare_matrix import PanshareMatrix
from quark_vod import coordination
from quark_vod.openlist_client import OpenListClient
from quark_vod.transfer import QuarkTransfer, TransferService
from quark_vod.quality import TIERS, quality_hint, video_quality_hint

CINEMA2 = paths.CINEMA2_DIR
IMG_BASE = 'https://image.tmdb.org/t/p'
_TRENDING_CACHE = None
_TRENDING_CACHE_LOCK = threading.RLock()
_TRENDING_INFLIGHT = None
TRENDING_TTL = 900.0
TRENDING_STALE_TTL = 21600.0


def _clear_trending_cache():
    global _TRENDING_CACHE
    with _TRENDING_CACHE_LOCK:
        _TRENDING_CACHE = None
def _api_base():
    host = config.HOST
    if host in {"0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    value = config._value("VOD_API_BASE", f"http://{host}:{config.PORT}").rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("invalid VOD_API_BASE")
    try:
        parsed.port
    except ValueError:
        raise ValueError("invalid VOD_API_BASE") from None
    return value

VOD_API = _api_base()
_lock = threading.RLock()
_details = OrderedDict()
_candidates = OrderedDict()
_raw_candidates = OrderedDict()
_identity_options = OrderedDict()
_identity_previews = OrderedDict()
_identity_tasks = OrderedDict()
_jobs = OrderedDict()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='portal-add')
_metadata_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='portal-metadata')
_slots = threading.BoundedSemaphore(4)
_inspect_slots = threading.BoundedSemaphore(6)
_batch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='portal-inspect')
_batch_slots = threading.BoundedSemaphore(8)
_metadata_slots = threading.BoundedSemaphore(2)


def _remember(cache, key, value, ttl=900, limit=128):
    if isinstance(value, dict) and value.get("candidate") is not None:
        from quark_vod.drive_plugins import fingerprint
        from quark_vod.drives import parse_share, DriveError
        url = getattr(value["candidate"], "share_url", "")
        if url:
            try:
                ident = parse_share(url).drive_id
                value["_drive_epoch"] = (ident, fingerprint(ident))
            except DriveError:
                pass
    with _lock:
        cache[key] = (time.monotonic()+ttl, value)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _recall(cache, key):
    with _lock:
        hit = cache.get(key)
        if hit and hit[0] > time.monotonic():
            epoch = hit[1].get("_drive_epoch") if isinstance(hit[1], dict) else None
            if epoch:
                from quark_vod.drive_plugins import fingerprint, require_active
                require_active(epoch[0])
                if fingerprint(epoch[0]) != epoch[1]:
                    cache.pop(key, None)
                    return None
            return hit[1]
        cache.pop(key, None)
    return None


def _tmdb(path, **query):
    try:
        key = tmdb_populate.read_tmdb_key()
    except (Exception, SystemExit):
        raise ValueError('TMDB 尚未配置，无法确认作品资料') from None
    if not key:
        raise ValueError('TMDB 尚未配置，无法确认作品资料')
    params = urllib.parse.urlencode({'api_key':key,'language':'zh-CN',**query})
    try:
        req = urllib.request.Request('https://api.themoviedb.org/3/'+path+'?'+params, headers=tmdb_populate.UA)
        with urllib.request.urlopen(req, timeout=12) as response:
            raw=response.read(2*1024*1024+1)
            if len(raw)>2*1024*1024:raise ValueError('metadata too large')
            data=json.loads(raw)
        if not isinstance(data, dict) or data.get('success') is False:
            raise ValueError()
        return data
    except Exception:
        raise ValueError('片目信息服务暂时不可用，请稍后重试') from None


def guess_category(item):
    countries = item.get('origin_country') or [x.get('iso_3166_1') for x in item.get('production_countries',[])]
    genres = item.get('genre_ids') or [g.get('id') for g in item.get('genres',[])]
    tv = item.get('media_type') == 'tv'
    if 16 in genres:
        return '国产动漫' if 'CN' in countries else '日本动漫'
    if tv and {10764, 10767}.intersection(genres):
        return '综艺'
    if 'CN' in countries:return '国产剧集' if tv else '国产电影'
    if any(c in countries for c in ['HK','TW']) and not tv:return '港台经典'
    if 'KR' in countries:return '热门韩剧' if tv else '韩国电影'
    if 'JP' in countries:return '日本剧集' if tv else '日本电影'
    if 'TH' in countries:return '泰国剧集' if tv else '泰国电影'
    return '欧美剧集' if tv else '欧美大片'


def _has_library_media(path):
    return path.is_dir() and (any(path.glob('*.strm')) or any(path.glob('Season */*.strm')))


def _nfo_tmdb_ids(path):
    found = set()
    for name in ('tvshow.nfo', 'movie.nfo'):
        try:
            root = ET.parse(path/name).getroot()
        except (OSError, ET.ParseError):
            continue
        value = (root.findtext('tmdbid') or '').strip()
        if value:
            found.add(value)
        for unique in root.findall('uniqueid'):
            value = (unique.text or '').strip()
            if value and (unique.get('type') or '').casefold() == 'tmdb':
                found.add(value)
    return found


def _library_folder(cat, title, year, tmdb_id=None):
    """Return the one existing folder whose NFO proves this TMDB identity."""
    root = Path(CINEMA2)/cat
    expected = root/(f'{title} ({year})' if year else title)
    if not tmdb_id:
        return expected if _has_library_media(expected) else None
    wanted = str(tmdb_id)
    matches = []
    if expected.is_dir():
        ids = _nfo_tmdb_ids(expected)
        if ids and wanted not in ids:
            raise ValueError('同名年份目录的 NFO 身份不符，已停止覆盖片库内容')
        if wanted in ids or (not ids and _has_library_media(expected)):
            matches.append(expected)
    if root.is_dir():
        for path in root.iterdir():
            if path == expected or not _has_library_media(path):
                continue
            if wanted in _nfo_tmdb_ids(path):
                matches.append(path)
    if cat == '综艺':
        for legacy_cat in ('国产剧集', '欧美剧集', '热门韩剧', '日本剧集', '泰国剧集',
                           '国产综艺', '韩国综艺', '日本综艺', '欧美综艺'):
            legacy_root = Path(CINEMA2)/legacy_cat
            if not legacy_root.is_dir() or legacy_root.is_symlink():
                continue
            for path in legacy_root.iterdir():
                if (path.is_dir() and not path.is_symlink() and _has_library_media(path)
                        and wanted in _nfo_tmdb_ids(path)):
                    matches.append(path)
    if len(matches) > 1:
        raise ValueError('片库中有多个目录记录了相同 TMDB ID，已停止重复入库')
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
    year = (tmdb_populate.fmt_date(item) or '')[:4]
    cat = guess_category(item)
    if cat == '综艺':
        existing = _library_folder(cat, title, year, item.get('id'))
        if existing:
            cat = existing.parent.name
    return {'id':item['id'],'media_type':item['media_type'],'title':title,'year':year,'cat':cat,
            'original_title':item.get('original_title') or item.get('original_name') or '',
            'poster':IMG_BASE+'/w500'+item['poster_path'] if item.get('poster_path') else '',
            'rating':round(item.get('vote_average') or 0,1),'overview':(item.get('overview') or '').strip(),
            'in_library':check_in_library(cat,title,year,item.get('id')),
            'source_status':'unchecked','has_4k_quark':None}


def _search_summary(item):
    # TMDB search/movie omits country data. Resolve the same stable identity
    # before choosing a library category or claiming it is absent from it.
    if item['media_type'] == 'movie' and not (item.get('origin_country') or item.get('production_countries')):
        key = ('movie', item['id'])
        detail = _recall(_details, key)
        if detail is None:
            detail = _tmdb(f"movie/{item['id']}", append_to_response='keywords,alternative_titles,translations')
            if detail.get('id') != item['id']:
                raise ValueError('作品信息不一致')
            detail = {**detail, 'media_type': 'movie'}
            _remember(_details, key, detail)
        item = {**item, **detail, 'media_type': 'movie'}
    if tmdb_populate.is_ai_content(item, cat=guess_category(item)):
        return None
    return _summary(item)


def search_all(keyword):
    query = str(keyword).strip()
    if not query or len(query)>100:raise ValueError('片名长度需为 1 到 100 字符')
    if not _metadata_slots.acquire(timeout=1):
        raise ValueError('片目信息查询繁忙，请稍后重试')
    try:
        data = _tmdb('search/multi',query=query,include_adult='false')
        items = [item for item in data.get('results', [])
                 if item.get('media_type') in ('movie', 'tv') and tmdb_populate.fmt_title(item)][:20]
        return [result for result in _metadata_pool.map(_search_summary, items) if result is not None]
    finally:
        _metadata_slots.release()


def _dedup_cinema_items(items):
    seen = set()
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = (item.get('media_type'), item.get('id'))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def search_fallback(keyword, *, force_ai=False):
    """Recover TMDB results for typo/alias queries via AI rewrite or local pinyin fallback."""
    query = str(keyword or '').strip()
    meta = {
        'original_query': query,
        'corrected_query': None,
        'correction_source': None,
        'reason': '',
        'ai_enabled': search_ai.is_available(),
    }
    if not query:
        return {'items': [], **meta}

    if search_ai.is_available():
        rewritten = search_ai.rewrite_query(query)
        if rewritten:
            collected = []
            seen_queries = {query.casefold()}
            for candidate_q in rewritten.get('queries', []):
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
                meta['corrected_query'] = rewritten.get('canonical') or deduped[0].get('title')
                meta['correction_source'] = 'ai'
                meta['reason'] = rewritten.get('reason') or f"AI 纠错为「{meta['corrected_query']}」"
                return {'items': deduped[:20], **meta}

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
            meta['corrected_query'] = ranked[0].get('title')
            meta['correction_source'] = 'pinyin'
            meta['reason'] = f"按相近读音匹配「{meta['corrected_query']}」"
            return {'items': ranked[:20], **meta}

    return {'items': [], **meta}


def _work(payload):
    kind = payload.get('media_type')
    ident = int(payload.get('id') or 0)
    if kind not in ('movie','tv') or ident<=0:raise ValueError('请选择有效的电影或剧集')
    cache_key = (kind,ident)
    detail = _recall(_details,cache_key)
    if detail is None:
        detail = _tmdb(f'{kind}/{ident}',append_to_response='keywords,alternative_titles,translations')
        if detail.get('id') != ident:raise ValueError('作品信息不一致')
        detail['media_type']=kind
        _remember(_details,cache_key,detail)
    if tmdb_populate.is_ai_content(detail,detail,cat=guess_category(detail)):
        raise ValueError('该条目属于已过滤的微短剧或 AIGC 内容')
    item=_summary(detail)
    season=int(payload.get('season',1 if kind=='tv' else 0))
    episode=int(payload.get('episode') or (1 if kind=='tv' else 0))
    seasons=[{'number':s['season_number'],'episodes':s.get('episode_count',0)}
             for s in detail.get('seasons',[]) if s.get('season_number',-1)>=0]
    ep_data=None
    if kind=='tv':
        if not any(s['number']==season for s in seasons):raise ValueError('所选季不存在，不能猜测集数')
        season_key=(kind,ident,season)
        season_detail=_recall(_details,season_key)
        if season_detail is None:
            season_detail=_tmdb(f'tv/{ident}/season/{season}')
            _remember(_details,season_key,season_detail)
        aired=[e for e in season_detail.get('episodes',[]) if e.get('episode_number',0)>0
               and tmdb_populate.is_episode_aired(e,season,e['episode_number'],detail)]
        ep_data=next((e for e in aired if e['episode_number']==episode),None)
        if ep_data is None:raise ValueError('所选集尚未确认播出，请核对季集')
        item['episodes']=[e['episode_number'] for e in aired]
    elif season or episode:raise ValueError('电影不接受季集参数')
    requested_folder=f"{item['title']} ({item['year']})" if item['year'] else item['title']
    existing_folder=_library_folder(item['cat'],item['title'],item['year'],ident)
    folder=existing_folder.name if existing_folder else requested_folder
    if not folder or folder in ('.','..') or '/' in folder or '\\' in folder:raise ValueError('片名无效')
    return {'item':item,'detail':detail,'folder':folder,'season':season,'episode':episode,
            'seasons':seasons,'episode_data':ep_data,
            'episode_table': tuple((int(row['episode_number']), row.get('name') or '', row.get('air_date') or '')
                for row in (season_detail.get('episodes', []) if kind == 'tv' else [])
                if int(row.get('episode_number') or 0) > 0),
            'variant':db.validate_variant(payload.get('variant',''))}



def _aliases(work):
    detail=work["detail"]; title=work["item"]["title"]
    values=[work["item"].get("original_title","")]
    alternative=detail.get("alternative_titles") or {}
    for row in alternative.get("titles",alternative.get("results",[])):
        if row.get("iso_3166_1") in ("CN","HK","TW","US","GB","JP","KR"):
            values.append(row.get("title",""))
    for row in (detail.get("translations") or {}).get("translations",[]):
        if row.get("iso_639_1") in ("en","zh","ja","ko"):
            data=row.get("data") or {}; values.append(data.get("name") or data.get("title") or "")
    for row in detail.get("seasons",[]):
        if row.get("season_number")==work["season"]:
            name=row.get("name") or ""
            if name and not __import__("re").fullmatch(r"(?:Season\s*\d+|第\s*[零〇一二三四五六七八九十百\d]+\s*季|Specials|特别篇)",name,__import__("re").I):
                values.append(name)
    return tuple(dict.fromkeys(value.strip() for value in values if value and value.strip().casefold()!=title.casefold()))[:20]


def _options(work):
    return {"variant":work["variant"]} if work.get("variant") else {}


def _register_pending(path, cat, folder, season, episode, work):
    if work.get("variant"):
        created=strm_manager.ensure_variant(cat,folder,season,episode,work["variant"])
        return Path(created)==path and strm_manager.is_pending(path.read_text())
    result = tmdb_populate.add_pending_strm(str(path),cat,folder,season,episode)
    # Portal registration asks whether this pending entry is usable; batch
    # publication asks whether a new file was created. An idempotent add succeeds.
    return result is not tmdb_populate.PendingWrite.REJECTED


def _looks_plausible_ambiguous(candidate_name: str, title: str, aliases=()):
    import re as _re
    cand = (candidate_name or '').strip()
    if not cand or search._NON_VIDEO_SPAM_RE.search(cand):
        return False
    if '短剧' in cand or '微短剧' in cand:
        return False
    zh_target = ''.join(_re.findall(r'[一-龥]', title or ''))
    zh_cand = ''.join(_re.findall(r'[一-龥]', cand))
    if len(zh_target) >= 2 and zh_cand:
        shared = sum(1 for ch in set(zh_target) if ch in zh_cand)
        if shared >= 2:
            return True
    low_cand = cand.casefold()
    for term in (title, *aliases):
        for tok in _re.findall(r'[A-Za-z0-9]{3,}', term or ''):
            if tok.lower() in low_cand:
                return True
    return False


def _cached_evidence(candidate, work=None):
    try:
        profile = share_profile.get_cached_profile(candidate.share_url)
    except (ValueError, OSError, sqlite3.DatabaseError):
        return {}
    if profile is None:
        return {}
    summary = _profile_summary(profile, work, candidate.name, share_url=candidate.share_url)
    state = share_profile.inspection_state(profile, summary) if work else _raw_profile_state(profile)
    return {'summary': share_profile.public_summary(summary), 'inspection_state': state, 'match_count': summary['match_count'],
            'quality': share_profile.summary_quality(summary)}


def _source_context(work):
    from quark_vod.source_identity import WorkContext
    metadata = work.get('episode_data') or {}
    item = work.get('item') or {}
    season = _recall(_details, ('tv', item.get('id'), work['season'])) or {}
    episodes = work.get('episode_table')
    if episodes is None:
        episodes = tuple((int(row['episode_number']), row.get('name') or '', row.get('air_date') or '')
                         for row in season.get('episodes', []) if int(row.get('episode_number') or 0) > 0)
    return WorkContext(work['folder'], work['season'], work['episode'], _aliases(work),
        work.get('variant', ''), metadata.get('air_date') or '', metadata.get('name') or '',
        item.get('media_type', ''), int(item.get('id') or 0), episode_table=episodes)


def _profile_summary(profile, work, label, *, transfer=None, include_tree=False, share_url=''):
    metadata = (work or {}).get('episode_data') or {}
    return share_profile.summarize_profile(profile, transfer=transfer,
        title=work['folder'] if work else '', season=work['season'] if work else 0,
        episode=work['episode'] if work else 0, aliases=_aliases(work) if work else (),
        variant=work.get('variant', '') if work else '', share_title=label, include_tree=include_tree,
        aired=metadata.get('air_date') or '', episode_title=metadata.get('name') or '',
        work_context=_source_context(work) if work else None, share_url=share_url)


def _raw_profile_state(profile):
    if profile['status'] in ('dead', 'zip_only', 'empty_media', 'error'):
        return profile['status']
    return 'matched' if any(share_profile.is_candidate_video(f['file_name'], f['size'])
                            for f in profile['files']) else 'missing'


def source_search(payload):
    work=_work(payload);item=work['item'];season=work['season'];episode=work['episode']
    aliases=_aliases(work)
    locked_url, locked_4k, locked_title=db.get_locked_4k_share(item['cat'],work['folder'],season,episode,**_options(work))
    season_pref = None
    season_sources = {}
    if season > 0:
        try:
            season_pref = season_preferences.get_season_preference(item['cat'], work['folder'], season,
                                                                     variant=work['variant'])
            if season_pref and season_pref.get('share_url') and not db.is_dead_source(season_pref['share_url']):
                from quark_vod.panshare_matrix import canonical_share
                season_sources[canonical_share(season_pref['share_url'])] = season_pref.get('share_title') or work['folder']
            for sticky in db.get_season_sticky_shares(item['cat'], work['folder'], season,
                    variant=work['variant'], limit=2):
                season_sources.setdefault(sticky['share_url'], sticky.get('share_title') or work['folder'])
        except Exception:
            season_pref = None
    try:
        report=search.search_report(work['folder'],aliases=aliases,season=season,episode=episode,deadline_seconds=7.5)
    except Exception as exc:
        # A verified exact-work lock remains useful when public index nodes fail.
        logging.getLogger(__name__).warning('portal_source_search_failed error_type=%s', type(exc).__name__)
        report={'results':[],'queries':[],'nodes':[],'partial':True,'cached':False,
                'configured':None,'configuration_error':'source_search_failed'}
    passed=[]
    ambiguous=[]
    _ambiguous_fn=globals().get('_looks_plausible_ambiguous')
    _cov_fn=getattr(search,'_extract_season_coverage',None)
    for candidate in report['results']:
        if not search.matches_kind(candidate,item['cat']):continue
        score=search.score_search_result(candidate,work['folder'],season=season,episode=episode)
        for value in aliases:
            alias=value+(f" ({item['year']})" if item['year'] else '')
            score=max(score,search.score_search_result(candidate,alias,season=season,episode=episode))
        if score>=30:
            passed.append([score,candidate,False,'',False])
        elif _ambiguous_fn is not None and _ambiguous_fn(candidate.name,item['title'],aliases) and len(ambiguous)<20:
            # Skip obvious single-wrong-season mismatches even from ambiguous pool.
            covered=_cov_fn(candidate.name,item['title'],int(season or 0)) if _cov_fn is not None else None
            if (season or episode) and covered is not None and int(season or 0) not in covered:
                continue
            ambiguous.append([score,candidate,False,'',False])

    ai_reranked=False
    _ai=globals().get('search_ai')
    if (passed or ambiguous) and _ai is not None and _ai.is_available():
        # Prioritize borderline/ambiguous items and non-100 matches in a single AI batch.
        batch_pool=[row for row in ambiguous]
        batch_pool.extend(row for row in passed if row[0] < 100.0)
        batch_pool.extend(row for row in passed if row[0] >= 100.0)
        batch_inputs=[]
        seen_ids=set()
        for sc,cand,_lk,_,_ in batch_pool:
            if not cand.share_url or cand.share_url in seen_ids:
                continue
            seen_ids.add(cand.share_url)
            batch_inputs.append({'id':cand.share_url,'name':cand.name,'rule_score':sc})
            if len(batch_inputs)>=_ai.MAX_BATCH_CANDIDATES:
                break
        work_info={
            'title':item['title'],
            'year':str(item.get('year') or ''),
            'media_type':item['media_type'],
            'cat':item['cat'],
            'season':season,
            'episode':episode,
            'aliases':aliases,
        }
        judgments=_ai.rerank_candidates(work_info,batch_inputs)
        if judgments:
            ai_reranked=True
            surviving=[]
            for sc,cand,is_lk,ai_rsn,ai_ver in passed:
                j=judgments.get(cand.share_url)
                if j:
                    if (not j['same_work'] or not j['covers_season'] or j['is_junk']) and j['confidence']>=0.85 and sc<100.0:
                        continue
                    if j['same_work'] and j['covers_season'] and not j['is_junk'] and j['confidence']>=0.75:
                        sc=max(sc,88.0)
                        ai_rsn=j.get('reason','')
                        ai_ver=True
                surviving.append([sc,cand,is_lk,ai_rsn,ai_ver,judgments.get(cand.share_url)])
            rescued=[]
            for sc,cand,is_lk,ai_rsn,ai_ver in ambiguous:
                j=judgments.get(cand.share_url)
                if j and j['same_work'] and j['covers_season'] and not j['is_junk'] and j['confidence']>=0.75:
                    rescued.append([86.0,cand,False,j.get('reason',''),True,j])
            scored=surviving+rescued
        else:
            scored=[[sc,cand,is_lk,'',False,None] for sc,cand,is_lk,_,_ in passed]
    else:
        scored=[[sc,cand,is_lk,'',False,None] for sc,cand,is_lk,_,_ in passed]

    if locked_url:
        scored=[row for row in scored if row[1].share_url != locked_url]
        locked=search.SearchResult(engine='panshare',source='locked',name=locked_title or work['folder'],
            year='',poster='',episodes=[],share_url=locked_url,pan_type=_pan_type(locked_url),sources=['已审核锁源'])
        scored.append([100,locked,True,'',False,None])

    if season_sources:
        from quark_vod.panshare_matrix import canonical_share
        present = {canonical_share(row[1].share_url) for row in scored}
        for share_url, label in season_sources.items():
            if not share_url or share_url in present or db.is_dead_source(share_url):
                continue
            pinned = search.SearchResult(engine='panshare', source='season_lock', name=label,
                year='', poster='', episodes=[], share_url=share_url, pan_type=_pan_type(share_url),
                sources=['本季锁源'])
            scored.append([99, pinned, False, '', False, None])

    def _effective_4k(row):
        if row[2]:
            return bool(locked_4k)
        q=quality_hint(row[1].name)
        if q['level']=='4k':
            return True
        j=row[5]
        return bool(j and j.get('quality') in ('4k_dv','4k') and q['level']=='unknown')

    evidence = {row[1].share_url: _cached_evidence(row[1], work) for row in scored}

    def cached_rank(row):
        cached = evidence[row[1].share_url]
        state = cached.get('inspection_state')
        if state == 'matched':
            return (2, len(TIERS) - TIERS.index(cached['quality']['tier']))
        rejected = state in ('dead', 'zip_only', 'empty_media', 'conflict') or (
            state == 'missing' and not cached['summary']['truncated'])
        return (0 if rejected else 1, 0)

    from quark_vod.panshare_matrix import canonical_share
    if season_pref and season_pref.get('preferred_tier') not in ('', 'unknown'):
        from quark_vod.season_preferences import tier_preference_key
        tier_key = lambda row: tier_preference_key(
            (evidence.get(row[1].share_url) or {}).get('quality', {}).get('tier', 'unknown'),
            season_pref['preferred_tier'])
    else:
        tier_key = lambda row: (0, 0, 0)
    scored.sort(key=lambda row:(cached_rank(row)[0] == 0,
        -int(bool(locked_url) and canonical_share(row[1].share_url)==canonical_share(locked_url)),
        -int(canonical_share(row[1].share_url) in season_sources),
        *tuple(-value for value in cached_rank(row)), -int(row[2]), -(row[0]>=85),
        tuple(-value for value in tier_key(row)), -int(_effective_4k(row)), -row[0], row[1].share_url))
    candidates=[]
    for score,candidate,is_locked,ai_reason,ai_verified,j in scored[:80]:
        token=secrets.token_urlsafe(18)
        cached = evidence[candidate.share_url]
        _remember(_candidates,token,{'work':work,'candidate':candidate, **cached},ttl=1200,limit=320)
        quality=quality_hint(candidate.name)
        if is_locked and locked_4k and quality['level']!='4k':
            quality={'level':'4k','tier':'4k','label':'已审目标文件标注 4K·待解码',
                     'evidence':'audited_filename','verified':False}
        elif quality['level']=='unknown' and j and j.get('quality') in ('4k_dv','4k'):
            quality={'level':'4k','tier':'4k','label':'AI 识别疑似 4K·待实测',
                     'evidence':'ai_filename','verified':False}
        season_locked = canonical_share(candidate.share_url) in season_sources
        sources = list(candidate.sources or [])
        if season_locked and '本季锁源' not in sources:
            sources.append('本季锁源')
        candidates.append({'token':token,'name':candidate.name,'sources':sources,'score':score,
                           'quality':quality,'share_url':candidate.share_url,
                           'locked':is_locked,'season_locked':season_locked,'status':'unchecked',
                           **cached,
                           **({'ai_reason':ai_reason,'ai_verified':ai_verified} if ai_reason or ai_verified else {})})
    saved=db.find_done_transfer(item['cat'],work['folder'],season,episode,**_options(work))
    if saved and saved['remote_path']:
        token=secrets.token_urlsafe(18)
        _remember(_candidates,token,{'work':work,'candidate':None},ttl=1200,limit=320)
        candidates.insert(0,{'token':token,'name':'播放已保存视频（不会重复转存）',
            'sources':['当前作品已有转存'],'score':101,
            'quality':{'level':'unknown','label':'已保存文件优先复用，不覆盖'},
            'share_url':'','locked':False,'reuse_saved':True,'status':'saved'})
        candidates=candidates[:80]
    return {'code':0,'saved':bool(saved and saved['remote_path']),'item':item,'season':season,'episode':episode,'seasons':work['seasons'],
            'candidates':candidates,'queries':report['queries'],'nodes':report['nodes'],
            'partial':report['partial'],'cached':report['cached'],'truncated':len(scored)>80,
            'configured':report.get('configured'),
            'configuration_error':report.get('configuration_error'),
            'ai_reranked':ai_reranked,
            'batch_inspect_available':any(_candidate_ready(row['share_url']) for row in candidates if row.get('share_url'))}


def raw_pan_search(keyword):
    """Direct PanSou/matrix search bypassing TMDB matching."""
    query = str(keyword or '').strip()
    if not query or len(query) > 100 or any(ord(c) < 32 for c in query):
        raise ValueError('片名长度需为 1 到 100 字符')
    report = PanshareMatrix.search_report(query, deadline_seconds=7.0)
    items = list(report.get('items') or [])
    corrected_query = None
    correction_source = None
    reason = ''
    if not items and search_ai.is_available():
        rewritten = search_ai.rewrite_query(query)
        if rewritten and rewritten.get('canonical') and rewritten['canonical'] != query:
            corrected_query = rewritten['canonical']
            correction_source = 'ai'
            reason = rewritten.get('reason') or f"AI 纠错为「{corrected_query}」"
            report = PanshareMatrix.search_report(corrected_query, deadline_seconds=7.0)
            items = list(report.get('items') or [])
    out = []
    for row in items[:100]:
        candidate = SimpleNamespace(name=row.get('name', ''), share_url=row.get('share_url', ''))
        token = secrets.token_urlsafe(18)
        _remember(_raw_candidates, token, candidate, ttl=1200, limit=320)
        out.append({
            'token': token,
            'name': row.get('name', ''),
            'share_url': row.get('share_url', ''),
            'sources': list(row.get('sources') or ([row['source']] if row.get('source') else [])),
            'quality': quality_hint(row.get('name', '')),
            'published_at': row.get('published_at', ''),
            **_cached_evidence(candidate),
        })
    return {
        'code': 0,
        'query': query,
        'corrected_query': corrected_query,
        'correction_source': correction_source,
        'reason': reason,
        'partial': bool(report.get('partial')),
        'cached': bool(report.get('cached')),
        'total': len(items),
        'items': out,
    }


def _selected(payload):
    selected=_recall(_candidates,str(payload.get('token') or ''))
    if selected is None:raise ValueError('片源列表已过期，请重新查找片源')
    return selected


def _pan_type(url):
    from quark_vod.drives import parse_share
    return parse_share(url).drive_id


def _candidate_ready(url):
    try:
        return bool(_share_service(url).is_ready())
    except (ValueError, RuntimeError):
        return False


def _share_service(url):
    from quark_vod.drives import driver_for_share, parse_share
    if parse_share(url).drive_id == "quark":
        from quark_vod.drives import driver_for_share
        return driver_for_share(url, preferred=QuarkTransfer(None))
    return driver_for_share(url)


def _inspect(selected):
    candidate = selected.get("candidate")
    if candidate is not None:
        from quark_vod.drive_plugins import require_active
        from quark_vod.drives import parse_share
        require_active(parse_share(candidate.share_url).drive_id)
    checked=selected.get('inspection')
    if checked and checked.get('checked_at',0)>time.time()-600:
        return checked
    if not _inspect_slots.acquire(timeout=1):raise ValueError('正在检查其他片源，请稍后重试')
    try:
        work=selected['work'];candidate=selected['candidate']
        if candidate is None:raise ValueError('所选条目使用已保存视频，无需重新检查分享')
        tr=_share_service(candidate.share_url)
        original=work['item'].get('original_title') or ''
        aliases=_aliases(work)
        metadata = work.get('episode_data') or {}
        episode_options = {'aired': metadata.get('air_date') or '', 'episode_title': metadata.get('name') or ''}
        video=tr.inspect_share_video(candidate.share_url,work['folder'],work['season'],work['episode'],aliases=aliases,
            work_context=_source_context(work), **_options(work),**episode_options)
        if selected.get('selected_fid'):
            token,pwd_id,root_files=tr.resolve_share(candidate.share_url)
            files=tr.share_files(token,pwd_id,root_files)
            video=tr.select_share_video(files,work['folder'],work['season'],work['episode'],aliases=aliases,
                selected_fid=selected['selected_fid'],work_context=_source_context(work),
                share_url=candidate.share_url, **_options(work),**episode_options)
        if not video:raise ValueError('该分享中没有匹配所选季集的完整视频')
        result={'name':video['name'],'size':video['size'],'fid':str((video.get('share') or {}).get('fid') or video.get('fid') or ''),
                'quality':video_quality_hint(video.get('share') or video['name'],
                    relative_path=video.get('path', ''), share_title=candidate.name),
                'status':'file_found','checked_at':int(time.time())}
        selected['inspection']=result
        return result
    finally:_inspect_slots.release()


def inspect_source(payload):
    try:return {'code':0,'file':_inspect(_selected(payload))}
    except ValueError:raise
    except Exception:raise ValueError('未能确认目标文件，分享可能失效或暂时不可读；可重试或换源') from None


def _refresh():
    key=config.get_jellyfin2_key()
    if not key:return False
    req=urllib.request.Request(config.JELLYFIN2_API+'/Library/Refresh',data=b'',method='POST',
        headers={'Authorization':'MediaBrowser Token="'+key+'"'})
    try:
        with api_http.urlopen(req,timeout=10) as response:return response.status in (200,204)
    except Exception:return False


def _queue_preheat(cat, folder, season, episode, *, variant=''):
    params=urllib.parse.urlencode({'cat':cat,'t':folder,'s':season,'e':episode,**({'variant':variant} if variant else {})})
    token = config.get_admin_token()
    if not token:
        raise ValueError('点播服务管理凭证尚未配置')
    request = urllib.request.Request(VOD_API+'/preheat?'+params,
        headers={'Authorization': 'Bearer '+token})
    with api_http.urlopen(request,timeout=12) as response:
        if response.status not in (200,202):raise ValueError('点播服务暂时无法接收转存')


def _ensure_metadata(root, path, work):
    detail=work['detail'];item=work['item'];season=work['season'];episode=work['episode']
    def missing(destination):
        return not destination.exists() and not destination.is_symlink()
    if episode:
        if missing(root/'tvshow.nfo'):tmdb_populate.gen_tv_nfo(str(root),detail,detail)
        season_dir=path.parent
        if missing(season_dir/'season.nfo'):
            data=next((s for s in detail.get('seasons',[]) if s.get('season_number')==season),None)
            if data is None:raise ValueError('TMDB 季资料缺失，未创建片库元数据')
            tmdb_populate.gen_season_nfo(str(season_dir),detail,detail,data)
        if missing(path.with_suffix('.nfo')):
            tmdb_populate.gen_episode_nfo(str(path.with_suffix('.nfo')),
                (work.get('episode_data') or {}).get('name'),season,episode,work.get('episode_data') or {})
    elif missing(root/'movie.nfo'):
        tmdb_populate.gen_movie_nfo(str(root),detail,detail)


def _work_strm_path(root, work):
    item=work['item'];season=work['season'];episode=work['episode']
    if work.get('variant'):
        return Path(strm_manager.strm_path_for(item['cat'],work['folder'],season,episode,**_options(work)))
    if episode:
        return Path(tmdb_populate.episode_strm_path(str(root/f'Season {season:02d}'),item['title'],season,episode))
    if root.is_dir():
        existing=sorted(path for path in root.glob('*.strm') if not strm_manager.variant_from_path(str(path)))
        if len(existing)>1:raise ValueError('片库电影目录存在多个 STRM，无法安全选定原播放入口')
        if existing:return existing[0]
    return root/(work['folder']+'.strm')


@contextmanager
def _pending_entry_lock(cat, folder, season):
    # Pending STRM/NFO writes are non-destructive. Share the library lease so
    # playback can continue, while serializing this work against the resolver
    # and other adds for the same season.
    from quark_vod.coordination import work_lock_name
    lock_name = work_lock_name(cat, folder, season)
    with coordination.playback_lease(), coordination.file_lock(lock_name, timeout=config.TRANSFER_TIMEOUT):
        yield


def _sync_season_entries(root, work, candidate, *, selected_video=None, profile=None,
                         update_preference=True, refresh_jellyfin=False):
    """Register only TMDB-aired episodes with strict matches in one share."""
    item = work.get('item') or {}
    season = int(work.get('season') or 0)
    if item.get('media_type') != 'tv' or season <= 0 or candidate is None:
        return {'populated_count': 0, 'populated_episodes': [], 'locked_count': 0,
                'matched_episodes': [], 'library_count': 0, 'preferred_tier': 'unknown',
                'quality_label': '', 'dir_prefix': ''}
    detail = work['detail']
    season_key = ('tv', int(item['id']), season)
    season_detail = _recall(_details, season_key)
    if season_detail is None:
        season_detail = _tmdb(f"tv/{item['id']}/season/{season}")
        _remember(_details, season_key, season_detail)
    aired_map = {int(ep['episode_number']): ep for ep in season_detail.get('episodes', [])
                 if int(ep.get('episode_number') or 0) > 0
                 and tmdb_populate.is_episode_aired(ep, season, int(ep['episode_number']), detail)}
    if not aired_map:
        return {'populated_count': 0, 'populated_episodes': [], 'locked_count': 0,
                'matched_episodes': [], 'library_count': 0, 'preferred_tier': 'unknown',
                'quality_label': '', 'dir_prefix': ''}
    if profile is None:
        try:
            profile = share_profile.get_cached_profile(candidate.share_url)
        except (ValueError, OSError, sqlite3.DatabaseError):
            profile = None
    if profile is None:
        transfer = _share_service(candidate.share_url)
        if transfer.is_ready():
            profile = share_profile.inspect_share_profile(transfer, candidate.share_url,
                title=work['folder'], aliases=_aliases(work), season=season,
                share_title=candidate.name, timeout=10, allow_truncated=True)
    if not isinstance(profile, dict) or not isinstance(profile.get('files'), list):
        return {'populated_count': 0, 'populated_episodes': [], 'locked_count': 0,
                'matched_episodes': [], 'library_count': 0, 'preferred_tier': 'unknown',
                'quality_label': '', 'dir_prefix': ''}
    if profile.get('status') == 'error':
        return {'populated_count': 0, 'populated_episodes': [], 'locked_count': 0,
                'matched_episodes': [], 'library_count': 0, 'preferred_tier': 'unknown',
                'quality_label': '', 'dir_prefix': ''}

    transfer = _share_service(candidate.share_url)
    aliases = _aliases(work)
    variant = work.get('variant', '')
    files = profile['files']
    all_matches = {}
    for ep_num in sorted(aired_map):
        found = transfer.match_share_videos(files, work['folder'], season, ep_num,
            aliases=aliases, variant=variant, share_title=candidate.name,
            work_context=_source_context(work).with_episode(ep_num), share_url=candidate.share_url,
            aired=aired_map[ep_num].get('air_date') or '',
            episode_title=aired_map[ep_num].get('name') or '')
        if found:
            all_matches[ep_num] = found
    if not all_matches:
        return {'populated_count': 0, 'populated_episodes': [], 'locked_count': 0,
                'matched_episodes': [], 'library_count': 0, 'preferred_tier': 'unknown',
                'quality_label': '', 'dir_prefix': ''}

    chosen = None
    if selected_video:
        fid = str((selected_video.get('share') or {}).get('fid') or selected_video.get('fid') or '')
        if fid:
            chosen = next((video for found in all_matches.values() for video in found
                           if str((video.get('share') or {}).get('fid') or video.get('fid') or '') == fid), None)
    if chosen is None:
        found = all_matches.get(int(work.get('episode') or 0)) or []
        chosen = found[0] if found else None
    if chosen is not None:
        hint = video_quality_hint(chosen.get('share') or chosen,
                                  relative_path=chosen.get('path') or chosen.get('relative_path', ''),
                                  share_title=candidate.name)
        preferred_tier = hint.get('tier', 'unknown')
        dir_prefix = season_preferences.extract_dir_prefix(chosen.get('path') or chosen.get('relative_path', ''))
    else:
        from collections import Counter
        tiers = Counter()
        directories = Counter()
        for found in all_matches.values():
            video = found[0]
            path = video.get('path') or video.get('relative_path', '')
            hint = video_quality_hint(video.get('share') or video, relative_path=path,
                                      share_title=candidate.name)
            tiers[hint.get('tier', 'unknown')] += 1
            directories[season_preferences.extract_dir_prefix(path)] += 1
        preferred_tier = max(TIERS, key=lambda tier: (tiers[tier], -TIERS.index(tier)))
        dir_prefix = max(directories, key=lambda directory: (directories[directory], bool(directory), directory))
        hint = {'tier': preferred_tier, 'label': f"{preferred_tier.upper()}·文件标注" if preferred_tier != 'unknown' else '分辨率未标注'}
    quality_label = str(hint.get('label') or '')[:120]

    # Apply the season preference only after strict positive identities have
    # been established; path and tier affect ranking alone.
    matches = {}
    for ep_num in all_matches:
        ranked = transfer.match_share_videos(files, work['folder'], season, ep_num,
            aliases=aliases, variant=variant, preferred_dir=dir_prefix,
            preferred_tier=preferred_tier, share_title=candidate.name,
            work_context=_source_context(work).with_episode(ep_num), share_url=candidate.share_url)
        if ranked:
            matches[ep_num] = ranked[0]

    cinema_root = Path(CINEMA2)
    if cinema_root.is_symlink():
        raise ValueError('片库根目录不能是符号链接')
    root = Path(root)
    library_path = Path(CINEMA2).absolute()
    relative_root = root.absolute().relative_to(library_path)
    cursor = library_path
    for part in relative_root.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError('片库目标目录不能是符号链接')
    root.mkdir(parents=True, exist_ok=True)
    allowed_root = cinema_root.resolve(strict=True)
    resolved_root = root.resolve(strict=True)
    if resolved_root != allowed_root and not resolved_root.is_relative_to(allowed_root):
        raise ValueError('片库路径越界')
    populated = []
    audit_entries = []
    library_count = 0
    with _pending_entry_lock(item['cat'], work['folder'], season):
        for ep_num, video in sorted(matches.items()):
            ep_work = dict(work, episode=ep_num, episode_data=aired_map[ep_num])
            path = _work_strm_path(root, ep_work)
            path.parent.mkdir(parents=True, exist_ok=True)
            resolved_parent = path.parent.resolve(strict=True)
            if (path.is_symlink() or resolved_parent != resolved_root
                    and not resolved_parent.is_relative_to(resolved_root)):
                continue
            _ensure_metadata(root, path, ep_work)
            if path.exists():
                if not path.is_file() or path.is_symlink():
                    continue
                # Existing live and pending entries are byte-for-byte immutable.
            else:
                if not _register_pending(path, item['cat'], work['folder'], season, ep_num, ep_work):
                    continue
                populated.append(ep_num)
            mapped = db.get_strm_path(item['cat'], work['folder'], season, ep_num, **_options(work))
            if not mapped:
                db.save_strm_map(item['cat'], work['folder'], season, ep_num, str(path), **_options(work))
            if path.is_file():
                library_count += 1
            hint = video_quality_hint(video.get('share') or video,
                relative_path=video.get('path') or video.get('relative_path', ''), share_title=candidate.name)
            audit_entries.append({'episode': ep_num, 'has_quark_source': 1,
                'is_4k': int(hint.get('level') == '4k'), 'best_share_url': candidate.share_url,
                'best_share_title': candidate.name, 'check_status': 'selected_file'})
        filtered = []
        from quark_vod.panshare_matrix import canonical_share
        for entry in audit_entries:
            existing = db.get_transfer(item['cat'], work['folder'], season, entry['episode'], **_options(work))
            if (existing and existing['status'] == 'done'
                    and existing['share_url']
                    and canonical_share(existing['share_url']) != canonical_share(candidate.share_url)):
                continue
            filtered.append(entry)
        locked_count = db.save_source_audit_batch(item['cat'], work['folder'], season, filtered,
            variant=variant, preserve_manual=False)
        if update_preference:
            season_preferences.save_season_preference(cat=item['cat'], title=work['folder'],
                season=season, variant=variant, share_url=candidate.share_url,
                share_title=candidate.name, dir_prefix=dir_prefix, preferred_tier=preferred_tier,
                quality_label=quality_label, source='manual', locked_episodes=sorted(matches))
        db.pin_item(item['cat'], work['folder'], reason='manual_add')
    if refresh_jellyfin:
        _refresh_work(work)
    return {'populated_count': len(populated), 'populated_episodes': populated,
            'locked_count': locked_count, 'matched_episodes': sorted(matches),
            'library_count': library_count, 'preferred_tier': preferred_tier,
            'quality_label': quality_label, 'dir_prefix': dir_prefix}


def _do_add(selected,job):
    try:
        work=selected['work'];item=work['item'];detail=work['detail'];candidate=selected['candidate']
        folder=work['folder'];cat=item['cat'];season=work['season'];episode=work['episode']
        key=(cat,folder,season,episode)
        if job.get('replace'):
            job['stage']='saving'
            apply_season = bool(job.get('apply_season', False))
            if apply_season:
                result=_core_resolve(selected,replace=True,reason=job.get('reason','corrupted'),
                                     apply_season=True)
            else:
                result=_core_resolve(selected,replace=True,reason=job.get('reason','corrupted'))
            cleanup_pending=bool(result.get('cleanup_pending'))
            message='已替换片源并激活播放入口'
            if cleanup_pending: message+='；旧文件清理尚待重试，新片源可正常播放'
            if apply_season and item.get('media_type') == 'tv':
                try:
                    sync = _sync_season_entries(Path(CINEMA2)/cat/folder, work, candidate,
                        selected_video=selected.get('inspection'), update_preference=True)
                    job['season_sync'] = sync
                    if sync['populated_count']:
                        message += f"；已同步入库本季其余 {sync['populated_count']} 集占位并锁定{sync['preferred_tier']}片源"
                except Exception as exc:
                    logging.getLogger(__name__).warning('season_sync_failed error_type=%s', type(exc).__name__)
            job.update(stage='ready',message=message,cleanup_pending=cleanup_pending,
                       refresh_ok=_refresh_work(work),refresh_attempted=True)
            return
        root=Path(CINEMA2)/cat/folder
        path=_work_strm_path(root,work)
        job['strm_path']=str(path)
        if candidate is not None and path.is_file():
            with _pending_entry_lock(cat, folder, season):
                try:existing=path.read_text()
                except (OSError,UnicodeError):raise ValueError('现有播放入口不可读取，已停止修改') from None
                if strm_manager.is_live(existing):
                    # Existing live media remains the active item; an add request
                    # never replaces it with another candidate.
                    job.update(stage='preserved',message='该集已有播放入口，已保持原样；未验证当前可读性，也未执行新转存。',
                               refresh_ok=True)
                    return
        saved=db.find_done_transfer(*key,**_options(work))
        mapped=db.get_strm_path(*key,**_options(work))
        if saved and saved['remote_path']:
            root_real=root.resolve()
            mapped_candidate=Path(mapped).resolve() if mapped else None
            mapped_path=(mapped_candidate if mapped_candidate and mapped_candidate.is_relative_to(root_real) else None)
            if mapped_path is None:
                mapped_path=(Path(strm_manager.strm_path_for(cat,folder,season,episode,**_options(work)))
                             if work.get('variant') else
                             Path(tmdb_populate.episode_strm_path(str(root/f'Season {season:02d}'),item['title'],season,episode))
                             if episode else root/(folder+'.strm'))
            with _pending_entry_lock(cat, folder, season):
                try:
                    current=mapped_path.read_text()
                    reusable_entry=strm_manager.is_live(current) or strm_manager.is_pending(current)
                except (OSError,UnicodeError):
                    current=''
                    reusable_entry=not mapped_path.exists()
                if reusable_entry:
                    # Existing saved media wins by design. Do not inspect or claim a new
                    # candidate the playback resolver will not use.
                    job['strm_path']=str(mapped_path)
                    if not mapped_path.exists():
                        mapped_path.parent.mkdir(parents=True,exist_ok=True)
                        if not _register_pending(mapped_path,cat,folder,season,episode,work):
                            raise ValueError('已有保存视频的片库入口无法安全恢复')
                        current=mapped_path.read_text()
                    _ensure_metadata(root,mapped_path,work)
                    if not mapped:
                        db.save_strm_map(*key,str(mapped_path),**_options(work))
            if saved and saved['remote_path'] and reusable_entry:
                job['stage']='preparing'
                if strm_manager.is_live(current):
                    # A working live entry may be a user's explicitly selected source.
                    # Leave it byte-for-byte alone and do not start another resolution.
                    job.update(stage='preserved',message='该集已有播放入口，已保持原样；未验证当前可读性，也未执行新转存。')
                    return
                else:
                    # /preheat calls the normal resolver, which reuses this exact saved
                    # transfer and activates the pending entry without saving a copy.
                    _queue_preheat(cat,folder,season,episode,**_options(work))
                job['stage']='submitted'
                return
        if candidate is None:
            raise ValueError('当前作品没有可复用的已保存视频')
        job['stage']='checking'
        inspected=_inspect(selected)
        with _pending_entry_lock(cat, folder, season):
            if path.is_file():
                try:existing=path.read_text()
                except (OSError,UnicodeError):raise ValueError('现有播放入口不可读取，已停止修改') from None
                if not strm_manager.is_pending(existing):
                    raise ValueError('片库中已有非待点播入口；为保护现有播放地址，本次没有入库或转存')
            path.parent.mkdir(parents=True,exist_ok=True)
            _ensure_metadata(root,path,work)
            if not _register_pending(path,cat,folder,season,episode,work):
                raise ValueError('片库中已有非待点播入口；为保护现有播放地址，本次没有入库或转存')
            db.save_strm_map(*key,str(path),**_options(work))
            db.pin_item(cat,folder,reason='manual_add')
            # The actual target file was verified. This is a hint, not decoded resolution.
            db.save_source_audit(cat,folder,season,episode,has_quark_source=1,
                is_4k=int(inspected['quality']['level']=='4k'),best_share_url=candidate.share_url,
                best_share_title=candidate.name,check_status='selected_file',**_options(work))
        job['stage']='preparing'
        selected.setdefault('selected_fid',inspected.get('fid',''))
        _core_resolve(selected)
        if item.get('media_type') == 'tv':
            try:
                sync = _sync_season_entries(root, work, candidate, selected_video=inspected,
                                            update_preference=True)
                job['season_sync'] = sync
                if sync['populated_count']:
                    job['message'] = (f"文件已保存，播放入口已激活；已同步入库本季其余 "
                        f"{sync['populated_count']} 集占位并锁定{sync['preferred_tier']}片源")
            except Exception as exc:
                logging.getLogger(__name__).warning('season_sync_failed error_type=%s', type(exc).__name__)
        job.update(stage='ready',refresh_ok=_refresh_work(work),refresh_attempted=True)
    except coordination.Busy as exc:
        job.update(stage='failed', message=str(exc))
    except Exception as exc:
        job.update(stage='failed',message=str(exc) if isinstance(exc,ValueError) else '入库或转存暂时失败，请检查服务后重试')
    finally:
        db.close()
        _slots.release()


def add_to_library(payload):
    selected=_selected(payload)
    work=selected['work'];key=(work['item']['cat'],work['folder'],work['season'],work['episode'])
    with _lock:
        for ident,(expires,job) in _jobs.items():
            if expires>time.monotonic() and job['key']==key and job.get('variant','')==work.get('variant','') and job['stage']!='failed':
                return {'code':0,'job':ident,'msg':'任务已存在，继续查看状态'}
        if not _slots.acquire(blocking=False):raise ValueError('点播任务繁忙，请稍后重试')
        ident=secrets.token_urlsafe(18)
        job={'key':key,'stage':'queued','message':'已排队，尚未开始转存','refresh_ok':False,'refresh_attempted':False,'work':work,'variant':work.get('variant','')}
        _remember(_jobs,ident,job,ttl=3600)
        try:_pool.submit(_do_add,selected,job)
        except Exception:_slots.release();raise
    return {'code':0,'job':ident,'msg':'已排队，正在检查所选文件'}


def job_status(ident):
    job=_recall(_jobs,ident)
    if job is None:raise ValueError('任务记录已过期；可到 Jellyfin2 或管理台查看保存状态')
    state=job['stage'];message=job.get('message','')
    opts={'variant':job['variant']} if job.get('variant') else {}
    row=db.find_done_transfer(*job['key'],**opts) or db.get_transfer(*job['key'],**opts)
    if row and state in ('submitted','preparing'):
        if row['status']=='failed':state='failed';message='转存失败，可在管理台查看原因并重试'
        elif row['status']=='done':
            path=job.get('strm_path','')
            try:live=strm_manager.is_live(Path(path).read_text())
            except OSError:live=False
            state='ready' if live else 'preparing'
            message='文件已保存，播放入口已激活' if live else '文件已保存，正在准备播放入口'
        else:state='preparing';message='正在搜索、保存或检查可读性'
    if state=='failed':job['stage']='failed'
    if state in ('ready','preserved') and not job.get('refresh_attempted'):
        job['refresh_attempted']=True
        job['refresh_ok']=_refresh_work(job.get('work') or {})
    links=job.get('links') or {'play_url':'','jellyfin_item_id':None}
    if state in ('ready','preserved') and not job.get('links'):
        links=job['links']=playback_links(job['key'],variant=job.get('variant',''))
    season_sync = job.get('season_sync')
    return {'code':0,'state':state,'message':message,'refresh_ok':job['refresh_ok'],'cleanup_pending':bool(job.get('cleanup_pending')),
            **({'season_sync': {'populated_count': season_sync.get('populated_count', 0),
                                'locked_count': season_sync.get('locked_count', 0),
                                'preferred_tier': season_sync.get('preferred_tier', 'unknown')}} if season_sync else {}),**links,
            'cat':job['key'][0],'title':job['key'][1],'season':job['key'][2],'episode':job['key'][3],'variant':job.get('variant',''),'item':(job.get('work') or {}).get('item')}


def _core_resolve(selected,replace=False,reason="corrupted",apply_season=False):
    work=selected["work"]; candidate=selected["candidate"]
    if not candidate: raise ValueError("请选择新片源")
    payload={"cat":work["item"]["cat"],"title":work["folder"],"season":work["season"],"episode":work["episode"],
             "share_url":candidate.share_url,"reason":reason,"selected_fid":selected.get("selected_fid",""),**_options(work)}
    if replace:
        payload['apply_season'] = bool(apply_season)
    token=config.get_admin_token()
    if not token: raise ValueError("点播管理凭证未配置")
    req=urllib.request.Request(VOD_API+"/api/admin/"+("replace" if replace else "resolve"),
        data=json.dumps(payload).encode(),method="POST",headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    try:
        with api_http.urlopen(req,timeout=config.TRANSFER_TIMEOUT+20) as response:
            data=json.loads(response.read(65536))
        if not data.get("ok"): raise ValueError("新片源保存或读取尚未就绪")
        return data
    except urllib.error.HTTPError as exc:
        try: error=json.loads(exc.read(65536)).get("error","点播请求失败")
        except Exception: error="点播请求失败，请稍后重试"
        raise ValueError(error) from None


def replace_to_library(payload):
    selected=_selected(payload)
    reason=payload.get("reason","corrupted")
    if reason not in ("dv_color_issue","wrong_audio","wrong_episode","hardcoded_ad","corrupted"):
        raise ValueError("请选择有效的换源原因")
    if selected["candidate"] is None: raise ValueError("请选择其他片源")
    work=selected["work"]
    apply_season = payload.get('apply_season', work['item'].get('media_type') == 'tv')
    if type(apply_season) is not bool: raise ValueError('apply_season 必须是布尔值')
    if not _slots.acquire(blocking=False): raise ValueError("点播任务繁忙，请稍后重试")
    key=(work["item"]["cat"],work["folder"],work["season"],work["episode"])
    ident=secrets.token_urlsafe(18)
    job={"key":key,"work":work,"stage":"queued","message":"已排队换源","refresh_ok":False,"refresh_attempted":False,"replace":True,"reason":reason,"variant":work.get("variant",""),"apply_season":apply_season}
    _remember(_jobs,ident,job,ttl=3600)
    try: _pool.submit(_do_add,selected,job)
    except Exception: _slots.release(); raise
    return {"code":0,"job":ident,"msg":"已开始校验新片源"}


def populate_season(payload):
    selected = _selected(payload)
    work = selected['work']
    candidate = selected.get('candidate')
    if candidate is None or work.get('item', {}).get('media_type') != 'tv' or work.get('season', 0) <= 0:
        raise ValueError('请选择有效的剧集分享')
    try:
        result = _sync_season_entries(Path(CINEMA2)/work['item']['cat']/work['folder'],
            work, candidate, selected_video=selected.get('inspection'), update_preference=True)
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError('分享检查或本季占位同步暂时失败') from None
    if not result['matched_episodes']:
        raise ValueError('该分享中未找到本季已播出的匹配剧集，未写入占位')
    db.pin_item(work['item']['cat'], work['folder'], reason='manual_add')
    refresh_ok = _refresh_work(work)
    return {'code': 0, 'msg': f"已同步本季 {len(result['matched_episodes'])} 集有效播放入口",
            'refresh_ok': bool(refresh_ok), **result}


def replace_source(cat,title,season,episode,candidate,reason="quality_upgrade",*,variant="",selected_fid=""):
    selected={"work":{"item":{"cat":cat},"folder":title,"season":season,"episode":episode,
                      "variant":db.validate_variant(variant)},
              "candidate":candidate,"selected_fid":selected_fid}
    return _core_resolve(selected,replace=True,reason=reason)


def catalogue(payload):
    from quark_vod import season_preferences
    variant=db.validate_variant(payload.get("variant",""))
    kind=payload.get("media_type"); ident=int(payload.get("id") or 0)
    if kind not in ("movie","tv") or ident<=0: raise ValueError("作品无效")
    detail=_tmdb(f"{kind}/{ident}",append_to_response="alternative_titles,translations")
    detail["media_type"]=kind
    _remember(_details,(kind,ident),detail)
    item=_summary(detail)
    seasons=[{"number":row["season_number"],"name":row.get("name",""),"episodes":row.get("episode_count",0),"air_date":row.get("air_date","")}
             for row in detail.get("seasons",[]) if row.get("season_number",-1)>=0]
    season=int(payload.get("season",next((x["number"] for x in seasons if x["number"]>0),0)))
    existing=_library_folder(item["cat"],item["title"],item["year"],ident) if kind=='tv' else None
    folder=existing.name if existing else (f"{item['title']} ({item['year']})" if item.get('year') else item['title'])
    from quark_vod.panshare_matrix import canonical_share
    pref = season_preferences.get_season_preference(item['cat'], folder, season, variant=variant) if kind == 'tv' and season > 0 else None
    if pref and db.is_dead_source(pref.get('share_url', '')):
        pref = None
    episodes=[]
    library_count = saved_count = aired_count = 0
    if kind=="tv" and any(row["number"]==season for row in seasons):
        data=_tmdb(f"tv/{ident}/season/{season}")
        _remember(_details,(kind,ident,season),data)
        list_mapped = getattr(db, 'list_season_strm_episodes', None)
        mapped = list_mapped(item['cat'], folder, season, variant=variant) if callable(list_mapped) else {}
        for ep in data.get("episodes",[]):
            number=ep.get("episode_number",0)
            if number<=0: continue
            row=db.get_transfer(item["cat"],folder,season,number,variant=variant)
            saved=bool(row and row["status"]=="done")
            local_path=Path(mapped[number]) if number in mapped else None
            exists=False
            state='none'
            if local_path and not local_path.is_symlink() and local_path.is_file():
                try:
                    resolved=local_path.resolve(strict=True)
                    if resolved.is_relative_to(Path(CINEMA2).resolve()):
                        exists=True
                        content=local_path.read_text(encoding='utf-8')
                        if strm_manager.is_live(content):state='live'
                        elif strm_manager.is_pending(content):state='pending'
                except (OSError,ValueError,UnicodeError):
                    pass
            get_audit = getattr(db, 'get_source_audit', None)
            audit = get_audit(item['cat'], folder, season, number, variant=variant) if callable(get_audit) else None
            locked_tier=('4k' if audit and audit['has_quark_source'] and audit['is_4k'] else
                         'hd' if audit and audit['has_quark_source'] else '')
            if (pref and audit and audit['has_quark_source']
                    and canonical_share(audit['best_share_url']) == canonical_share(pref['share_url'])
                    and pref.get('preferred_tier') not in ('', 'unknown', None)):
                locked_tier = pref['preferred_tier']
            aired=tmdb_populate.is_episode_aired(ep,season,number,detail)
            in_library=bool(exists or saved)
            library_count+=int(in_library)
            saved_count+=int(saved)
            aired_count+=int(aired)
            episodes.append({"number":number,"name":ep.get("name",""),"air_date":ep.get("air_date",""),
                             "aired":aired,"saved":saved,"in_library":in_library,
                             "strm_state":state,"locked_tier":locked_tier})
    season_lock=None
    if kind=='tv':
        from quark_vod import season_preferences as _season_preferences
        if pref:
            season_lock={**_season_preferences.public_season_preference(pref),
                'has_lock':True,'locked_episodes':len(pref.get('locked_episodes') or []),
                'library_episodes':library_count,'saved_episodes':saved_count,
                'aired_episodes':aired_count}
        else:
            season_lock={'has_lock':False,'share_title':'','share_url':'','preferred_tier':'',
                'quality_label':'','dir_prefix':'','source':'','locked_episodes':0,
                'library_episodes':library_count,'saved_episodes':saved_count,
                'aired_episodes':aired_count,'updated_at':0}
            get_sticky = getattr(db, 'get_season_sticky_shares', None)
            sticky = get_sticky(item['cat'], folder, season, variant=variant, limit=1) if callable(get_sticky) else []
            if sticky:
                source = sticky[0]
                season_lock.update(has_lock=True, source=source['origin'],
                    share_title=source['share_title'], share_url=source['share_url'],
                    preferred_tier='4k' if source['is_4k'] else 'unknown',
                    locked_episodes=len(source['episodes']), updated_at=source['updated_at'])
    result={"code":0,"item":item,"seasons":seasons,"season":season,"episodes":episodes,"variant":variant}
    if kind=='tv':result['season_lock']=season_lock
    return result


def subscribe_season(payload):
    work=_work(payload);item=work["item"];detail=work["detail"]
    if item["media_type"]!="tv": raise ValueError("仅剧集支持整季追更")
    next_ep=detail.get("next_episode_to_air") or {}
    db.upsert_airing_calendar(item["id"],item["cat"],work["folder"],work["season"],
        next_ep.get("air_date") or time.strftime("%Y-%m-%d"),is_user_watching=True,
        metadata={"item":detail,"folder":work["folder"]})
    db.pin_item(item["cat"],work["folder"],reason="subscribed")
    return {"code":0,"msg":"已订阅本季自动追更"}


def _inspect_profile(selected, *, timeout=12, force=False, include_tree=False):
    started = time.monotonic()
    candidate = selected['candidate']
    if not candidate:
        raise ValueError('已保存文件无需展开分享')
    if not _inspect_slots.acquire(timeout=min(1, max(0, timeout))):
        raise ValueError('正在检查其他片源，请稍后重试')
    try:
        work = selected['work']
        transfer = _share_service(candidate.share_url)
        profile = share_profile.inspect_share_profile(transfer, candidate.share_url,
            title=work['item']['title'], aliases=_aliases(work), season=work['season'],
            share_title=candidate.name, timeout=max(0.01, timeout-(time.monotonic()-started)),
            force=force, allow_truncated=True)
        summary = _profile_summary(profile, work, candidate.name, transfer=transfer,
                                   include_tree=include_tree, share_url=candidate.share_url)
        result = {'state': share_profile.inspection_state(profile, summary),
                  'summary': summary, 'match_count': summary['match_count'],
                  'quality': share_profile.summary_quality(summary), 'error': profile.get('error', '')}
        with _lock:
            selected.update(summary=summary, inspection_state=result['state'],
                            match_count=result['match_count'], quality=result['quality'])
        return result
    finally:
        _inspect_slots.release()


def inspect_batch(payload):
    tokens = payload.get('tokens')
    if (not isinstance(tokens, list) or not 1 <= len(tokens) <= 8
            or any(not isinstance(t, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', t) for t in tokens)
            or 'force' in payload and type(payload['force']) is not bool
            or set(payload) - {'tokens', 'force'}):
        raise ValueError('无效的批量检查请求')
    selected = [_selected({'token': token}) for token in tokens]
    deadline = time.monotonic() + 18
    results, futures = {}, {}

    def run(choice):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('检查预算耗尽')
            result = _inspect_profile(choice, timeout=min(8, remaining), force=payload.get('force', False))
            return dict(result, summary=share_profile.public_summary(result['summary']))
        except Exception:
            return {'state': 'error', 'match_count': 0, 'quality': quality_hint(''),
                    'summary': {}, 'error': '分享暂时不可读，请稍后重试'}
        finally:
            db.close()

    for index, choice in enumerate(selected):
        if not _batch_slots.acquire(blocking=False):
            results[index] = {'state': 'error', 'match_count': 0, 'quality': quality_hint(''),
                              'summary': {}, 'error': '正在检查其他片源，请稍后重试'}
            continue
        try:
            future = _batch_pool.submit(run, choice)
            future.add_done_callback(lambda _: _batch_slots.release())
            futures[future] = index
        except Exception:
            _batch_slots.release()
            raise
    try:
        for future in as_completed(futures, timeout=max(0, deadline-time.monotonic())):
            results[futures[future]] = future.result()
    except FutureTimeout:
        pass
    finally:
        for future in futures:
            future.cancel()
    return {'code': 0, 'results': [dict(results.get(index, {
        'state': 'error', 'match_count': 0, 'quality': quality_hint(''), 'summary': {},
        'error': '检查超时，请稍后重试'}), token=token) for index, token in enumerate(tokens)]}


def inspect_raw_share(payload):
    token = payload.get('token')
    if (not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', token)
            or set(payload) != {'token'}):
        raise ValueError('无效的分享检查请求')
    candidate = _recall(_raw_candidates, token)
    if candidate is None:
        raise ValueError('片源列表已过期，请重新搜索')
    if not _inspect_slots.acquire(timeout=1):
        raise ValueError('正在检查其他片源，请稍后重试')
    try:
        transfer = _share_service(candidate.share_url)
        profile = share_profile.inspect_share_profile(transfer, candidate.share_url,
                                                       share_title=candidate.name, allow_truncated=True)
        summary = _profile_summary(profile, None, candidate.name, transfer=transfer, include_tree=True)
        return {'code': 0, 'name': candidate.name, 'share_url': candidate.share_url,
                'state': _raw_profile_state(profile), 'quality': share_profile.summary_quality(summary),
                'summary': share_profile.public_summary(summary), 'tree': summary['tree']}
    finally:
        _inspect_slots.release()


def list_source_files(payload):
    selected = _selected(payload)
    candidate, work = selected['candidate'], selected['work']
    result = _inspect_profile(selected, include_tree=True)
    rows = []
    for chosen in result['summary']['matched_files'][:100]:
        fid = str((chosen.get('share') or {}).get('fid') or chosen.get('fid') or '')
        if not fid:
            continue
        ident = secrets.token_urlsafe(18)
        raw = chosen.get('share') or {}
        path = chosen.get('path') or raw.get('relative_path') or chosen['name']
        quality = video_quality_hint(raw or chosen['name'], relative_path=path, share_title=candidate.name)
        child = {'work': work, 'candidate': candidate, 'selected_fid': fid,
                 'inspection': {'name': chosen['name'], 'size': chosen.get('size', 0), 'fid': fid,
                                'quality': quality, 'status': 'file_found', 'checked_at': int(time.time())}}
        _remember(_candidates, ident, child, ttl=600, limit=320)
        rows.append({'token': ident, 'name': chosen['name'], 'size': chosen.get('size', 0),
                     'path': path, 'duration': raw.get('duration') or raw.get('video_duration') or 0,
                     'quality': quality})
    return {'code': 0, 'files': rows, 'summary': share_profile.public_summary(result['summary']),
            'quality': result['quality'],
            'tree': result['summary']['tree'], 'state': result['state'],
            'identity_options': _source_identity_options(selected, result['summary'])}


def _source_identity_options(selected, summary):
    from quark_vod import source_bindings
    resolution = summary.get('_resolution')
    if resolution is None or summary.get('truncated'):
        return []
    profile = share_profile.get_cached_profile(selected['candidate'].share_url)
    if not profile or profile.get('status') != 'ok' or profile.get('truncated'):
        return []
    context = _source_context(selected['work'])
    revision, rows = source_bindings.binding_status(selected['candidate'].share_url, context, profile['files'])
    directories = sorted({(item.get('relative_path') or item['file_name']).rsplit('/', 1)[0]
                          if '/' in (item.get('relative_path') or '') else '' for item in profile['files']})
    options = []
    for directory in directories[:24]:
        files = source_bindings.scope_files(profile['files'], directory)
        if not files:
            continue
        bound = next((row for row in rows if row['directory'] == directory), None)
        pending = [item for item in files if resolution.decisions.get(
            (str(item.get('fid', '')), item.get('relative_path') or item['file_name'])).state == 'needs_resolution']
        if not pending and not bound:
            continue
        token = secrets.token_urlsafe(18)
        choice = {'selected': selected, 'directory': directory, 'profile': profile,
                  'revision': revision, 'snapshot': resolution.inventory_revision,
                  'scope': source_bindings.share_scope(selected['candidate'].share_url),
                  'context': context, 'binding_id': bound['id'] if bound else '', 'single_key': None}
        _remember(_identity_options, token, choice, ttl=600, limit=320)
        options.append({'token': token, 'directory': directory or '根目录', 'files': len(files),
                        'bound': bool(bound and bound['valid']), 'stale': bool(bound and not bound['valid'])})
        for item in pending[:8]:
            token = secrets.token_urlsafe(18)
            _remember(_identity_options, token, dict(choice, single_key=(str(item.get('fid', '')),
                item.get('relative_path') or item['file_name']), binding_id=''), ttl=600, limit=320)
            options.append({'token': token, 'directory': directory or '根目录', 'files': 1,
                            'name': item['file_name'], 'bound': False, 'stale': False})
    return options


def _identity_choice(token):
    from quark_vod import source_bindings
    choice = _recall(_identity_options, token)
    if choice is None:
        raise ValueError('身份确认已过期，请重新查包')
    if choice['scope'] != source_bindings.share_scope(choice['selected']['candidate'].share_url):
        raise source_bindings.BindingConflict('分享访问账号已变化，请重新查包并预览')
    return choice


def preview_source_identity(payload):
    from quark_vod import source_bindings, source_resolution
    choice = _identity_choice(payload['token'])
    selected = choice['selected']
    task = _recall(_identity_tasks, choice['scope']+choice['snapshot']+choice['context'].revision) or {}
    mapping, files, excluded = source_resolution.plan_confirmation(TransferService(None),
        choice['profile']['files'], choice['context'], choice['directory'],
        single_key=choice['single_key'], suggestions=task.get('suggestions'))
    token = secrets.token_urlsafe(18)
    frozen = dict(choice, mapping=mapping)
    _remember(_identity_previews, token, frozen, ttl=300, limit=64)
    item = selected['work']['item']
    return {'code': 0, 'preview_token': token, 'title': item['title'], 'year': item.get('year', ''),
            'season': choice['context'].season, 'directory': choice['directory'] or '根目录',
            'files': files, 'excluded': excluded, 'expires_in': 300,
            'message': '确认只保存当前分享目录的身份和分集映射，不转存或播放'}


def confirm_source_identity(payload):
    from quark_vod import source_bindings, source_resolution
    from quark_vod.source_identity import inventory_fingerprint
    choice = _recall(_identity_previews, payload['token'])
    if choice is None:
        raise ValueError('预览已过期，请重新核对映射')
    selected = choice['selected']
    if choice['scope'] != source_bindings.share_scope(selected['candidate'].share_url):
        raise source_bindings.BindingConflict('分享访问账号已变化，请重新查包并预览')
    transfer = _share_service(selected['candidate'].share_url)
    profile = share_profile.inspect_share_profile(transfer, selected['candidate'].share_url,
        title=choice['context'].title, season=choice['context'].season,
        force=True, timeout=12, allow_truncated=False)
    if profile.get('status') != 'ok' or profile.get('truncated'):
        raise ValueError('分享目录未能完整重新核验，未保存确认')
    if inventory_fingerprint(profile['files']) != choice['snapshot']:
        raise source_bindings.BindingConflict('目录内容已变化，请重新查包并预览')
    if (choice['scope'] != source_bindings.share_scope(selected['candidate'].share_url)
            or _source_context(selected['work']).revision != choice['context'].revision):
        raise source_bindings.BindingConflict('作品资料或分享访问账号已变化，请重新预览')
    # The preview contains exact immutable signatures, no browser-selected path or fid.
    binding_id = source_bindings.confirm(selected['candidate'].share_url, choice['context'],
        profile['files'], choice['directory'], choice['mapping'], choice['revision'])
    selected.pop('inspection', None)
    return {'code': 0, 'binding_saved': True, 'binding_id': binding_id,
            'msg': '已记住当前目录的身份，尚未转存或播放'}


def revoke_source_identity(payload):
    from quark_vod import source_bindings
    choice = _identity_choice(payload['token'])
    if not choice['binding_id']:
        raise ValueError('当前目录没有可撤销的确认')
    source_bindings.revoke(choice['selected']['candidate'].share_url, choice['context'],
                           choice['binding_id'], choice['revision'])
    choice['selected'].pop('inspection', None)
    return {'code': 0, 'msg': '已撤销目录身份确认，未删除任何媒体'}


def resolve_source_identity(payload):
    from quark_vod import source_bindings, source_resolution
    from quark_vod.source_identity import inventory_fingerprint
    selected = _selected(payload)
    candidate = selected.get('candidate')
    if not candidate:
        raise ValueError('已保存文件无需解析分享')
    profile = share_profile.get_cached_profile(candidate.share_url)
    if not profile or profile.get('status') != 'ok' or profile.get('truncated'):
        raise ValueError('请先完整检查包内文件')
    context = _source_context(selected['work'])
    key = source_bindings.share_scope(candidate.share_url)+inventory_fingerprint(profile['files'])+context.revision
    with _lock:
        current = _recall(_identity_tasks, key)
        if current is not None and current['state'] in ('running', 'complete'):
            return {'code': 0, 'state': current['state'], 'message': current.get('message', '')}
        if not _batch_slots.acquire(blocking=False):
            raise ValueError('解析任务繁忙，请稍后重试')
        task = {'state': 'running', 'message': '正在解析命名，尚未修改身份映射'}
        _remember(_identity_tasks, key, task, ttl=600, limit=64)

    def run():
        try:
            from quark_vod import source_bindings
            result = source_resolution.contextual_suggestions(context, profile['files'],
                scope=source_bindings.share_scope(candidate.share_url))
            with _lock:
                task.update(result)
        finally:
            _batch_slots.release()
            db.close()
    try:
        _batch_pool.submit(run)
    except BaseException:
        _batch_slots.release()
        raise
    return {'code': 0, 'state': task['state'], 'message': task['message']}


def source_identity_status(payload):
    from quark_vod import source_bindings
    from quark_vod.source_identity import inventory_fingerprint
    selected = _selected(payload)
    candidate = selected.get('candidate')
    profile = share_profile.get_cached_profile(candidate.share_url) if candidate else None
    context = _source_context(selected['work'])
    key = (source_bindings.share_scope(candidate.share_url)+inventory_fingerprint(profile['files'])+context.revision
           if profile else '')
    task = _recall(_identity_tasks, key)
    return {'code': 0, 'state': task['state'] if task else 'expired',
            'message': task.get('message', '') if task else '解析已过期，请重新检查'}


def _jf_request(path,method="GET",payload=None):
    key=config.get_jellyfin2_key()
    if not key: return None
    data=json.dumps(payload).encode() if payload is not None else b"" if method=="POST" else None
    headers={"Authorization":'MediaBrowser Token="'+key+'"'}
    if payload is not None:headers['Content-Type']='application/json'
    req=urllib.request.Request(config.JELLYFIN2_API+path,method=method,data=data,headers=headers)
    with api_http.urlopen(req,timeout=6) as response:
        raw=response.read(2*1024*1024+1)
        if len(raw)>2*1024*1024: raise ValueError("Jellyfin response too large")
        return json.loads(raw) if raw else {}


def _jellyfin_id(cat,title,tmdb_id=None):
    from quark_vod.identity import same_title
    if tmdb_id:
        query=urllib.parse.urlencode({"Recursive":"true","AnyProviderIdEquals":"tmdb."+str(tmdb_id),"Fields":"Path,ProviderIds","Limit":100})
    else:
        query=urllib.parse.urlencode({"Recursive":"true","SearchTerm":search.sanitize_title(title),"Fields":"Path,ProviderIds","Limit":100})
    data=_jf_request("/Items?"+query) or {}
    root=(Path(CINEMA2)/cat/title).resolve()
    for item in data.get("Items",[]):
        path=str(item.get("Path") or "")
        valid_path=path.startswith("/cinema2/"+cat+"/"+title+"/") or path=="/cinema2/"+cat+"/"+title or path==str(root) or path.startswith(str(root)+"/")
        if valid_path and (not tmdb_id or str((item.get("ProviderIds") or {}).get("Tmdb"))==str(tmdb_id)):
            return item.get("Id")
    return None


def _refresh_work(work):
    if not work: return False
    try:
        item=work.get("item") or {}
        ident=_jellyfin_id(item.get("cat",""),work.get("folder",""),item.get("id"))
        if ident:
            return _jf_request("/Items/"+urllib.parse.quote(ident,safe="")+"/Refresh?Recursive=true",method="POST") is not None
        # A newly created work cannot have an item ID yet. Notify Jellyfin of
        # this exact existing directory; never fall back to a full-library scan.
        cat=item.get('cat','');folder=work.get('folder','')
        if any(not value or value in ('.','..') or '/' in value or '\\' in value for value in (cat,folder)):
            return False
        root=Path(CINEMA2)/cat/folder
        if root.is_symlink() or not _has_library_media(root):return False
        relative=root.resolve().relative_to(Path(CINEMA2).resolve())
        container_path=config.JELLYFIN_LIBRARY_ROOT.rstrip('/')+'/'+relative.as_posix()
        return _jf_request('/Library/Media/Updated',method='POST',
            payload={'Updates':[{'Path':container_path,'UpdateType':'Created'}]}) is not None
    except Exception: return False


def playback_links(key, *, variant=""):
    params=urllib.parse.urlencode({**dict(zip(("cat","t","s","e"),key)),**({"variant":variant} if variant else {})})
    result={"play_url":"/services/vod/play?"+params,"jellyfin_item_id":None}
    try: result["jellyfin_item_id"]=_jellyfin_id(key[0],key[1])
    except Exception: pass
    return result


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
        if (not isinstance(item, dict)
                or str(item.get("id")) != str(row["tmdb_id"])
                or item.get("media_type", "tv") != "tv"):
            continue
        poster_path = item.get("poster_path")
        if isinstance(poster_path, str) and len(poster_path) <= 255:
            poster = _local_tmdb_poster(IMG_BASE + "/w500" + poster_path)
            if poster:
                return poster
    return ""


def discovery():
    groups={"saved":[],"watching":[],"trending":[]}
    local_posters={}
    rows=db._conn().execute("SELECT DISTINCT cat,title FROM transfers WHERE status='done' ORDER BY updated_at DESC LIMIT 30")
    for row in rows:
        path=Path(CINEMA2)/row["cat"]/row["title"]
        for kind,name in (("movie","movie.nfo"),("tv","tvshow.nfo")):
            try:
                nfo=ET.parse(path/name).getroot()
                ident=nfo.findtext("tmdbid") or next((v.text for v in nfo.findall("uniqueid") if v.get("type")=="tmdb"),None)
                if not ident: continue
                poster=_nfo_poster(nfo)
                if poster:
                    local_posters[(kind,int(ident))]=poster
                groups["saved"].append({"id":int(ident),"media_type":kind,"title":search.sanitize_title(row["title"]),
                    "cat":row["cat"],"poster":poster,"year":nfo.findtext("year") or "","source_status":"saved"})
                break
            except (OSError,ET.ParseError,ValueError): pass
    for row in db.list_airing_calendar(limit=30):
        groups["watching"].append({"id":row["tmdb_id"],"media_type":"tv","title":search.sanitize_title(row["title"]),
            "cat":row["cat"],"year":"","poster":_calendar_poster(row) or local_posters.get(("tv",row["tmdb_id"]),""),
            "next_air_date":row["next_air_date"]})
    global _TRENDING_CACHE, _TRENDING_INFLIGHT
    snapshot = None
    stale = False
    error = False
    owner = False
    with _TRENDING_CACHE_LOCK:
        if _TRENDING_CACHE and time.monotonic() - _TRENDING_CACHE[0] < TRENDING_TTL:
            snapshot = list(_TRENDING_CACHE[1])
        elif _TRENDING_INFLIGHT is None:
            holder = {"event": threading.Event(), "snapshot": None,
                      "stale": False, "error": False}
            _TRENDING_INFLIGHT = holder
            owner = True
        else:
            holder = _TRENDING_INFLIGHT
    if owner:
        error = True
        try:
            data = _tmdb("trending/all/day")
            results = data.get("results", []) if isinstance(data, dict) else []
            snapshot = [item for item in results if isinstance(item, dict) and item.get("media_type") in ("tv", "movie")]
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
    return {"code":0,**groups}


def _wishlist_query(text, links):
    """Remove only recognized, enabled share spans and their extraction codes."""
    import html
    from quark_vod.drives import DriveError, parse_share
    from quark_vod.panshare_matrix import canonical_share
    normalized = html.unescape(text).replace("\\/", "/")
    accepted = {canonical_share(link) for link in links}
    codes = {canonical_share(link): parse_share(link).password for link in links}
    matches = list(re.finditer(r"""https?://[^\s"'<>，；】》」』]+""", normalized, re.I))
    spans = []
    for anchor in re.finditer(r"""<a\b[^>]*\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))[^>]*>.*?</a\s*>""",
                              normalized, re.I | re.S):
        href = next(value for value in anchor.groups() if value is not None)
        if canonical_share(href) in accepted:
            spans.append(anchor.span())
    delimiters = ".,。;；,，:：)）]}\\" + chr(34) + "'" + chr(96) + "】》」』"
    for index, match in enumerate(matches):
        raw = match.group().rstrip(delimiters)
        try:
            ref = parse_share(raw)
        except (DriveError, ValueError):
            continue
        if ref.canonical_url not in accepted:
            continue
        spans.append((match.start(), match.start() + len(raw)))
        end = matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        tail = normalized[match.end():min(end, match.end() + 120)]
        code = re.search(r"(?:提取码|访问码|密码)\s*[:：=]?\s*([A-Za-z0-9]{4,8})(?![A-Za-z0-9])",
                         re.sub(r"<[^>]*>", lambda match: " " * len(match[0]), tail))
        if code and code[1] == codes.get(ref.canonical_url):
            spans.append((match.end() + code.start(), match.end() + code.end()))
    merged = []
    for begin, end in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    for begin, end in reversed(merged):
        normalized = normalized[:begin] + " " + normalized[end:]
    return " ".join(re.sub(r"<[^>]*>", " ", normalized).split()).strip(" :：,，")


def submit_wishlist(text,source="bot"):
    text=str(text).strip()
    if not text or len(text)>500: raise ValueError("请发送片名或已启用网盘的分享链接")
    from quark_vod.panshare_matrix import extract_drive_links_and_pwd
    links=extract_drive_links_and_pwd(text)
    query=_wishlist_query(text, links) if links else text
    if links and not query:
        return {"status":"needs_title","message":"请在分享链接旁附上片名和年份，用于确认作品身份"}
    results=search_all(query[:100])
    exact=[item for item in results if search.sanitize_title(item["title"]).casefold()==search.sanitize_title(query).casefold()
           or f"{item['title']} ({item['year']})".casefold()==query.casefold()]
    if len(exact)!=1:
        return {"status":"needs_choice","candidates":results[:5],"message":"请补充年份或完整片名后重试"}
    item=exact[0]
    db.upsert_staging_media(item["id"],item["cat"],item["title"],item["year"],item["media_type"],
        metadata={"wishlist_source":source,"item":item,"share_urls":links})
    # Real saves still pass the server-side TMDB identity and transfer selector.
    try:
        if links:
            from quark_vod.panshare_matrix import canonical_share
            work=_work({"id":item["id"],"media_type":item["media_type"]})
            candidates=[]
            for link in links[:5]:
                if not canonical_share(link): continue
                candidate=search.SearchResult(engine="panshare",source="wishlist",name=work["folder"],
                    year=item["year"],poster="",episodes=[],share_url=link,pan_type=_pan_type(link),sources=[source])
                ident=secrets.token_urlsafe(18)
                _remember(_candidates,ident,{"work":work,"candidate":candidate},ttl=1200,limit=320)
                candidates.append({"token":ident})
        else:
            candidates=source_search({"id":item["id"],"media_type":item["media_type"]}).get("candidates",[])
        if candidates:
            result=add_to_library({"token":candidates[0]["token"]})
            return {"status":"queued","job":result["job"],"item":item}
    except ValueError: pass
    return {"status":"staged","item":item,"message":"已加入心愿单，出源后自动上架"}
