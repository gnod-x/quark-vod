#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded daily discovery, episode updates, library refresh and protected cleanup. Writes a durable stage report; incomplete or deferred stages return nonzero."""

from quark_vod.integrations.hometheater import paths
from quark_vod import api_http
from quark_vod import config as host_config

import datetime
import json
import os
import re
import sys
import time
import shutil
import sqlite3
import stat
from contextlib import closing
import subprocess
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

BASE = paths.BASE_DIR
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod import automation_settings, cleanup, db as vod_db, runtime_settings, strm_manager
from quark_vod.coordination import maintenance, Busy
from quark_vod.identity import Work, normalize

CINEMA2 = paths.CINEMA2_DIR
DATA_DIR = paths.DATA_DIR
LOG_DIR = paths.LOG_DIR
QUARK_DB = str(__import__("quark_vod.config", fromlist=["STATE_DB"]).STATE_DB)
JF_DB = paths.JELLYFIN2_DB

# ── 配置策略 ──────────────────────────────────────────
# 单专区最大保留影片/剧集数（超过时触发淘汰，剧集整部算 1 部）
MAX_PER_CATEGORY = host_config._number("VOD_HOST_MAX_PER_CATEGORY", 200, 1, 100000)
# 永久保护免淘汰专区（经典永存）
PROTECTED_CATEGORIES = set()  # 港台经典不设免死保护，所有专区均受配额与淘汰治理
TV_CATEGORIES = {name for name, cfg in tmdb_populate.CATEGORIES.items() if cfg['kind'] == 'series'}
LIBRARY_REFRESH_MAX_WAIT = 2700
REPORT_FILE = automation_settings.DAILY_REPORT_FILE
RESUMABLE_STAGES = frozenset({
    'staging', 'tmdb', 'episodes', 'episode_artwork', 'ghosts', 'sources', 'canary',
})

CURRENT_YEAR = datetime.datetime.now().year
_YEAR_RE = re.compile(r"\((\d{4})\)$")


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [DailyPrune] {msg}", flush=True)


def get_item_year(full_path):
    """解析影视资源的上映/首播年份（先查目录名，再查 nfo 标签）。"""
    base_name = os.path.basename(full_path)
    m = _YEAR_RE.search(base_name)
    if m:
        return int(m.group(1))

    for nfo_name in ("tvshow.nfo", "movie.nfo"):
        nfo_p = os.path.join(full_path, nfo_name)
        if os.path.isfile(nfo_p):
            try:
                tree = ET.parse(nfo_p)
                root = tree.getroot()
                y = root.findtext("year")
                if y and y.isdigit():
                    return int(y)
                for date_tag in ("premiered", "aired", "releasedate"):
                    p = root.findtext(date_tag)
                    if p and len(p) >= 4 and p[:4].isdigit():
                        return int(p[:4])
            except Exception:
                pass
    return None


def get_protected_titles():
    """Share viewing/pin policy. Local pruning also preserves every active transfer."""
    if not os.path.isfile(QUARK_DB):
        raise RuntimeError("转存保护数据库不可访问，停止清理")
    protected = set(cleanup.get_protected_titles(JF_DB))
    try:
        uri = "file:" + urllib.parse.quote(QUARK_DB, safe="/") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as con:
            rows = con.execute("""
                SELECT DISTINCT t.title FROM transfers t
                LEFT JOIN playback_access a ON a.transfer_id=t.id
                WHERE t.status IN ('done','saving','searching','pending','found')
                   OR t.save_started_at IS NOT NULL OR t.save_target IS NOT NULL
                   OR t.save_task_id IS NOT NULL OR t.save_file_fid IS NOT NULL
                   OR a.accessed_at >= ?
            """, (vod_db.now() - vod_db.ACCESS_GRACE_SECONDS,))
            for (title,) in rows:
                if not title or not title.strip():
                    raise RuntimeError("转存保护缺少作品名称")
                protected.add(title.strip())
    except sqlite3.Error as exc:
        raise RuntimeError("读取转存保护失败，停止清理") from exc
    return _protection_keys(protected)


def _protection_keys(titles):
    # A dated protected work must not become an undated wildcard for remakes.
    if isinstance(titles, cleanup.ProtectedTitles):
        return titles
    return cleanup.ProtectedTitles(set(titles) | {normalize(title).casefold() for title in titles})


def title_protected(name, protected):
    return cleanup.protected_title(name, protected)


_SIDECARS = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".xml"}


def _valid_placeholder(value):
    if (not strm_manager.is_pending(value) or not value.startswith(strm_manager.PENDING_PREFIX + "?")
            or any(ord(c) < 32 for c in value) or "#" in value
            or re.search(r"%(?![0-9a-fA-F]{2})", value)):
        return False
    parsed = urllib.parse.urlsplit(value)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True,
                                  max_num_fields=5, errors="strict")
    if (parsed.path != "/pending" or not {"cat", "t"} <= query.keys()
            or query.keys() - {"cat", "t", "s", "e", "variant"}
            or any(len(values) != 1 for values in query.values())
            or any(not re.fullmatch(r"[0-9]{1,9}", query[k][0]) for k in ("s", "e") if k in query)):
        return False
    params = strm_manager.parse_pending_params(value)
    return bool(params and Work(**params).cat)


def is_item_active_or_done(full_path, cat, name):
    """Only a complete, local inventory of pending entries permits pruning."""
    def walk_error(error):
        raise error

    if (not cat or cat in (".", "..") or os.path.basename(cat) != cat
            or os.path.realpath(full_path) != os.path.abspath(full_path)
            or os.path.dirname(os.path.abspath(full_path)) != os.path.abspath(os.path.join(CINEMA2, cat))):
        return True
    strm_count = 0
    try:
        for root, dirs, files in os.walk(full_path, onerror=walk_error):
            if any(os.path.islink(os.path.join(root, entry)) for entry in dirs + files):
                return True
            for filename in files:
                path = os.path.join(root, filename)
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return True
                suffix = os.path.splitext(filename)[1].casefold()
                if suffix in _SIDECARS:
                    continue
                if suffix != ".strm" or info.st_size > 16384:
                    return True
                with open(path, encoding="utf-8") as stream:
                    if not _valid_placeholder(stream.read().strip()):
                        return True
                strm_count += 1
    except (OSError, ValueError):
        return True
    return strm_count == 0


def _prune_pending(path, cat, title):
    if (not title or title != os.path.basename(path)
            or is_item_active_or_done(path, cat, title)):
        return False
    with closing(sqlite3.connect("file:" + urllib.parse.quote(QUARK_DB, safe="/") + "?mode=rw",
                                 uri=True, timeout=2)) as con, con:
        if vod_db.is_pinned(title, cat) or is_item_active_or_done(path, cat, title):
            return False
        shutil.rmtree(path)
        vod_db.remove_strm_maps_below(path, con)
    return True


def prune_category(cat, protected_titles, limit=MAX_PER_CATEGORY, current_year=CURRENT_YEAR):
    """Prune unprotected pending entries by the rolling three-year window and quota."""
    cat_dir = os.path.join(CINEMA2, cat)
    if not os.path.isdir(cat_dir):
        return 0

    if cat in PROTECTED_CATEGORIES:
        log(f"专区【{cat}】属于经典保护区，跳过淘汰")
        return 0

    entries = [d for d in os.listdir(cat_dir) if not d.startswith(".")]
    pruned = 0
    failures = 0

    protected_titles = _protection_keys(protected_titles)
    remaining_entries = []
    for d in entries:
        full_p = os.path.join(cat_dir, d)
        if not os.path.isdir(full_p):
            continue

        is_user_protected = (
            title_protected(d, protected_titles) or
            is_item_active_or_done(full_p, cat, d)
        )

        item_year = get_item_year(full_p)
        if item_year is not None and item_year < current_year - 2 and not is_user_protected:
            try:
                if not _prune_pending(full_p, cat, d):
                    continue
                log(f"已清理滚动三年窗口之外的资源: 【{cat}】{d} (年份: {item_year})")
                pruned += 1
            except Exception as e:
                failures += 1
                log(f"删除老旧资源失败 {full_p}: {type(e).__name__}")
        else:
            remaining_entries.append((d, full_p, is_user_protected))

    rem_total = len(remaining_entries)
    if rem_total > limit:
        excess = rem_total - limit
        log(f"专区【{cat}】清理后尚存 {rem_total} 部，超出配额上限 {excess} 部，执行配额淘汰")
        candidates = []
        for d, full_p, is_user_protected in remaining_entries:
            if is_user_protected:
                continue
            mtime = os.path.getmtime(full_p)
            try:
                nfo = next((os.path.join(full_p, f) for f in ('movie.nfo','tvshow.nfo')
                            if os.path.isfile(os.path.join(full_p,f))), None)
                rating = float(ET.parse(nfo).getroot().findtext('rating') or 0) if nfo else 0.0
                audit = vod_db._conn().execute(
                    "SELECT MAX(is_4k) FROM source_audits WHERE cat=? AND title=? AND has_quark_source=1",
                    (cat, d)).fetchone()
                has_4k = int(bool(audit and audit[0]))
            except Exception:
                # Unknown source or malformed metadata cannot justify eviction.
                continue
            candidates.append(((has_4k, rating, mtime), d, full_p))

        candidates.sort(key=lambda x: x[0])
        to_delete = candidates[:excess]
        for _, name, path in to_delete:
            try:
                if not _prune_pending(path, cat, name):
                    continue
                log(f"已按配额淘汰资源: 【{cat}】{name}")
                pruned += 1
            except Exception as e:
                failures += 1
                log(f"配额删除失败 {path}: {type(e).__name__}")

    remaining_count = len([d for d in os.listdir(cat_dir) if not d.startswith(".")])
    log(f"专区【{cat}】清理完成，共淘汰/释放 {pruned} 部资源，现保留 {remaining_count} 部 (近三年作品+预热保留)")
    if failures:
        raise RuntimeError(f'专区清理未完成: {failures}')
    return pruned


@maintenance
def prune_ai_shows():
    """全库扫描并自动淘汰清理所有 AI剧/AI短剧/AIGC 劣质生成条目。"""
    log("=== 开始执行 AI剧 / AIGC 劣质资源智能清理过滤 ===")
    total_ai_pruned = 0
    failures = 0
    protected = _protection_keys(get_protected_titles())
    if not os.path.isdir(CINEMA2):
        return 0

    # 预加载 Jellyfin 标签缓存以实现高效判定
    jf_tags_cache = {}
    tmdb_key = None
    try:
        tmdb_key = tmdb_populate.read_tmdb_key()
    except Exception:
        pass
    if os.path.exists(JF_DB):
        try:
            with closing(sqlite3.connect(f"file:{JF_DB}?mode=ro", uri=True, timeout=2)) as con:
                for row in con.cursor().execute("SELECT Path, Tags FROM BaseItems WHERE Tags IS NOT NULL"):
                    if row[0] and row[1]:
                        norm_p = row[0].replace("/cinema2", CINEMA2)
                        jf_tags_cache[norm_p] = [t.strip().lower() for t in row[1].split("|")]
        except Exception:
            pass

    for cat in os.listdir(CINEMA2):
        cat_dir = os.path.join(CINEMA2, cat)
        if not os.path.isdir(cat_dir) or cat.startswith("."):
            continue
        for show_dir_name in sorted(os.listdir(cat_dir)):
            if show_dir_name.startswith("."):
                continue
            show_path = os.path.join(cat_dir, show_dir_name)
            if not os.path.isdir(show_path):
                continue
            if title_protected(show_dir_name, protected) or is_item_active_or_done(show_path, cat, show_dir_name):
                continue
            # Only unprotected pending entries may be filtered.

            is_ai, reason = tmdb_populate.is_ai_directory(show_path, jf_tags_cache=jf_tags_cache, cat=cat, tmdb_key=tmdb_key)
            # 对于电影，检查内部 strm 在 jf_tags_cache 中的标签
            if not is_ai:
                for f in os.listdir(show_path):
                    if f.endswith(".strm"):
                        strm_full = os.path.join(show_path, f)
                        strm_tags = jf_tags_cache.get(strm_full, [])
                        if any(t in tmdb_populate.AI_KEYWORD_NAMES for t in strm_tags):
                            is_ai = True
                            reason = f"strm_tag:{strm_tags}"
                            break

            if is_ai:
                try:
                    if not _prune_pending(show_path, cat, show_dir_name):
                        continue
                    log(f"已清理 AI 影视资源: 【{cat}】{show_dir_name} (原因: {reason})")
                    total_ai_pruned += 1
                except Exception as e:
                    failures += 1
                    log(f"删除 AI 影视资源失败 {show_path}: {type(e).__name__}")

    log(f"=== AI剧清理完成，全库共移除 {total_ai_pruned} 部 AI剧/AIGC 劣质资源 ===")
    if failures:
        raise RuntimeError(f'内容过滤清理未完成: {failures}')
    return total_ai_pruned


@maintenance
def run_pruning():
    """全库执行存储配额与年份智能治理。"""
    log(f"=== 开始执行当前年度 ({CURRENT_YEAR}) 资源保留、历史老旧清理与上限 ({MAX_PER_CATEGORY}部/区) 智能治理 ===")
    # 0. 优先执行 AI 剧/AIGC 伪劣资源全量清理
    ai_pruned = prune_ai_shows()

    # 1. 清理连载更新中剧集内的未播出未来 pending 占位
    unaired_pruned = prune_unaired_pending_strms()

    protected = get_protected_titles()
    log(f"当前共锁定 {len(protected)} 个受保护的作品名称")

    total_pruned = ai_pruned + unaired_pruned
    if os.path.isdir(CINEMA2):
        for cat in os.listdir(CINEMA2):
            if os.path.isdir(os.path.join(CINEMA2, cat)) and not cat.startswith("."):
                total_pruned += prune_category(cat, protected, limit=MAX_PER_CATEGORY)

    log(f"=== 治理清理结束，全库共移除 {total_pruned} 部非当前年度/超额旧资源/AI资源/未更新占位 ===")
    return total_pruned


@maintenance
def prune_unaired_pending_strms(dry_run=False):
    """清理正在连载/更新中（status != 'Ended'）剧集内未来尚未播出的 pending 占位符。

    保护铁律：
    1. status == 'Ended' 的已完结剧集所有集数均为有效正片，绝不误删；
    2. live、未知/不可读入口以及用户保护条目保留；
    3. 仅清理已确认 pending 且 NFO 明确显示未来播出的单集，缺失信息保留；
    4. 同步移除关联的分集 nfo、剧照及 strm_map 数据库映射；
    5. 仅回收空目录，保留其他元数据和未登记文件。
    """
    log("=== 开始检查并清理连载剧集中未播出的未来占位 (消灭未更新占位) ===")
    today_str = datetime.date.today().isoformat()
    total_pruned_strms = 0
    failures = 0
    protected = get_protected_titles()

    if not os.path.isdir(CINEMA2):
        return 0

    to_delete_strm_paths = []

    for cat in os.listdir(CINEMA2):
        if cat not in TV_CATEGORIES:
            continue
        cat_dir = os.path.join(CINEMA2, cat)
        if not os.path.isdir(cat_dir):
            continue

        for show_dir_name in os.listdir(cat_dir):
            if show_dir_name.startswith("."):
                continue
            show_path = os.path.join(cat_dir, show_dir_name)
            if not os.path.isdir(show_path) or os.path.realpath(show_path) != os.path.abspath(show_path):
                continue

            nfo_path = os.path.join(show_path, "tvshow.nfo")
            if not os.path.isfile(nfo_path) or os.path.islink(nfo_path):
                continue

            try:
                tree = ET.parse(nfo_path)
                status = tree.getroot().findtext("status")
            except Exception:
                continue

            # 已完结剧集所有集数均已播出，绝不清理
            if status == "Ended":
                continue

            if title_protected(show_dir_name, protected):
                continue

            # 遍历该连载剧各季
            season_dirs = [d for d in os.listdir(show_path) if d.startswith("Season ") and os.path.isdir(os.path.join(show_path, d))]
            for s_dir_name in season_dirs:
                s_dir = os.path.join(show_path, s_dir_name)
                if os.path.islink(s_dir):
                    continue
                for f_name in os.listdir(s_dir):
                    if not f_name.endswith(".strm"):
                        continue
                    strm_path = os.path.join(s_dir, f_name)

                    if os.path.islink(strm_path) or not os.path.isfile(strm_path):
                        continue
                    try:
                        with open(strm_path, "r", encoding="utf-8") as f:
                            head = f.read().strip()
                    except (OSError, UnicodeError):
                        continue
                    if not strm_manager.is_pending(head) or urllib.parse.urlsplit(head).path != '/pending':
                        continue

                    # 2. 检查对应 nfo 的 aired 属性
                    base_name = f_name[:-5]
                    ep_nfo_path = os.path.join(s_dir, f"{base_name}.nfo")
                    ep_thumb_path = os.path.join(s_dir, f"{base_name}-thumb.jpg")

                    is_unaired = False
                    if os.path.isfile(ep_nfo_path) and not os.path.islink(ep_nfo_path):
                        try:
                            etree = ET.parse(ep_nfo_path)
                            aired = etree.getroot().findtext("aired")
                            is_unaired = datetime.date.fromisoformat((aired or '').strip()) > datetime.date.fromisoformat(today_str)
                        except Exception:
                            continue

                    if is_unaired:
                        if not dry_run:
                            try:
                                if (os.path.realpath(strm_path) != os.path.abspath(strm_path)
                                        or strm_manager.read_strm(strm_path).strip() != head):
                                    continue
                                os.remove(strm_path)
                                to_delete_strm_paths.append(strm_path)
                                total_pruned_strms += 1
                                if os.path.isfile(ep_nfo_path):
                                    os.remove(ep_nfo_path)
                                if os.path.isfile(ep_thumb_path):
                                    os.remove(ep_thumb_path)
                            except Exception as err:
                                failures += 1
                                log(f"删除未更新占位异常 {strm_path}: {type(err).__name__}")
                        else:
                            total_pruned_strms += 1

                if not dry_run and not os.listdir(s_dir):
                    os.rmdir(s_dir)

            if not dry_run and not os.listdir(show_path):
                os.rmdir(show_path)

    # 同步清理 strm_map 记录
    if to_delete_strm_paths and not dry_run:
        try:
            con = vod_db._conn()
            for p in to_delete_strm_paths:
                con.execute("DELETE FROM strm_map WHERE strm_path = ?", (p,))
            con.commit()
            log(f"已同步从 strm_map 移除 {len(to_delete_strm_paths)} 条未播出占位映射")
        except Exception as err:
            failures += 1
            log(f"清理 strm_map 异常: {type(err).__name__}")

    log(f"=== 未更新占位清理完成，共移除 {total_pruned_strms} 个未播出的未来 pending 占位符 ===")
    if failures:
        raise RuntimeError(f'未来占位清理未完成: {failures}')
    return total_pruned_strms


def sync_airing_episodes():
    """检索本地连载中的热播剧，向 TMDB 差量同步最新上线的集数（纯轻量占位，零预转存）。"""
    log("=== 开始检查未完结连载剧集的新集数更新 (追新同步) ===")
    key = tmdb_populate.read_tmdb_key()
    total_added_eps = 0
    failures = 0

    if not os.path.isdir(CINEMA2):
        return 0

    for cat in os.listdir(CINEMA2):
        if cat not in TV_CATEGORIES:
            continue
        cat_dir = os.path.join(CINEMA2, cat)
        if not os.path.isdir(cat_dir):
            continue

        for show_dir_name in os.listdir(cat_dir):
            if show_dir_name.startswith("."):
                continue
            show_path = os.path.join(cat_dir, show_dir_name)
            if not os.path.isdir(show_path):
                continue

            # 若为 AI 剧，直接跳过追新同步
            if tmdb_populate.is_ai_directory(show_path)[0]:
                continue

            nfo_path = os.path.join(show_path, "tvshow.nfo")
            if not os.path.isfile(nfo_path):
                continue

            tmdbid = None
            status = None
            title = show_dir_name.rsplit(" (", 1)[0].strip() if " (" in show_dir_name else show_dir_name
            try:
                tree = ET.parse(nfo_path)
                root = tree.getroot()
                tmdbid = root.findtext("tmdbid")
                status = root.findtext("status")
            except Exception:
                failures += 1
                continue

            if status == "Ended" or not tmdbid:
                continue

            try:
                url = f"https://api.themoviedb.org/3/tv/{tmdbid}?api_key={key}&language=zh-CN"
                detail = tmdb_populate.tmdb_object(url, 'seasons')
                if str(detail.get('id')) != str(tmdbid):
                    raise ValueError('mismatched TMDB identity')
            except Exception as e:
                failures += 1
                log(f"查询 TMDB 详情失败 《{title}》(id:{tmdbid}): {type(e).__name__}")
                continue

            latest_status = detail.get("status")
            show_failures = failures

            seasons = [s for s in detail.get("seasons", []) if s.get("season_number", 0) >= 1]
            total_show_eps = sum(s.get("episode_count") or 0 for s in seasons)
            if total_show_eps > 300:
                continue

            today_str = datetime.date.today().isoformat()

            for s in seasons:
                s_num = s.get("season_number")
                tmdb_ep_total = s.get("episode_count") or 0
                if tmdb_ep_total <= 0:
                    continue

                # 同步获取该季分集详情：随新集上线同步提取剧照 (still_path) 与分集剧情、播出日期
                ep_info_map = {}
                try:
                    s_url = f"https://api.themoviedb.org/3/tv/{tmdbid}/season/{s_num}?api_key={key}&language=zh-CN"
                    s_detail = tmdb_populate.tmdb_object(s_url, 'episodes')
                    for ep_obj in s_detail.get("episodes", []):
                        e_no = ep_obj.get("episode_number")
                        if e_no:
                            ep_info_map[e_no] = ep_obj
                    if not ep_info_map:
                        raise ValueError('empty season details')
                except Exception:
                    failures += 1
                    continue

                # 仅筛选已正式播出的有效集数（严禁为连载剧未来未播出集数创建虚假占位）
                aired_ep_list = [
                    e for e in range(1, tmdb_ep_total + 1)
                    if tmdb_populate.is_episode_aired(ep_info_map.get(e), s_num, e, detail, today_str)
                ]
                if not aired_ep_list:
                    continue

                s_dir = os.path.join(show_path, f"Season {s_num:02d}")
                os.makedirs(s_dir, exist_ok=True)

                # 检查哪些已播集数本地尚未创建
                missing_eps = []
                for ep in aired_ep_list:
                    ep_path = tmdb_populate.episode_strm_path(s_dir, title, s_num, ep)
                    base_ep = os.path.basename(ep_path)[:-5]
                    if not os.path.isfile(ep_path):
                        missing_eps.append((ep, ep_path, base_ep))

                if missing_eps:
                    log(f"发现新集上线！《{title}》第 {s_num} 季: 新增播出 {len(missing_eps)} 集 (最新播出至第 {max(aired_ep_list)} 集)")

                    created = []
                    for ep, ep_path, base_ep in missing_eps:
                        ep_data = ep_info_map.get(ep, {})
                        thumb_file = f"{base_ep}-thumb.jpg"
                        ep_nfo_file = f"{base_ep}.nfo"

                        thumb_path = os.path.join(s_dir, thumb_file)
                        ep_nfo_path = os.path.join(s_dir, ep_nfo_file)

                        # 1. 随追更同步下载分集高清剧照
                        still_p = ep_data.get("still_path")
                        if still_p and not os.path.isfile(thumb_path):
                            tmdb_populate.download_image(f"{tmdb_populate.IMG_BASE}/w500{still_p}", thumb_path)

                        # 2. 随追更同步生成单集 NFO
                        if not os.path.isfile(ep_nfo_path):
                            tmdb_populate.gen_episode_nfo(ep_nfo_path, ep_data.get("name"), s_num, ep, ep_data)

                        # 3. 写入占位 strm
                        if tmdb_populate.write_pending_strm(ep_path, cat, show_dir_name, s_num, ep):
                            created.append((cat, show_dir_name, s_num, ep, ep_path))

                    if created:
                        try:
                            con = vod_db._conn()
                            for c, t, s_idx, e_idx, p in created:
                                con.execute(
                                    "INSERT OR REPLACE INTO strm_map (cat, title, season, episode, strm_path) VALUES (?, ?, ?, ?, ?)",
                                    (c, t, s_idx, e_idx, p)
                                )
                            con.commit()
                        except Exception as err:
                            failures += 1
                            log(f"strm_map 登记异常: {type(err).__name__}")
                        total_added_eps += len(created)

            # Mark ended only after successful season processing, so failures
            # are retried on the next run instead of permanently skipped.
            if latest_status == 'Ended' and failures == show_failures:
                status_node = root.find('status')
                if status_node is None:
                    status_node = ET.SubElement(root, 'status')
                status_node.text = 'Ended'
                tmp = nfo_path + '.tmp'
                tree.write(tmp, encoding='utf-8', xml_declaration=True)
                os.replace(tmp, nfo_path)
            time.sleep(0.05)

    log(f"=== 连载追新检查结束，追加 {total_added_eps} 个占位，失败 {failures} 项 ===")
    if failures:
        raise RuntimeError(f'追新未完成：新增 {total_added_eps}，失败 {failures}')
    return total_added_eps


def run_update():
    """每日自动拉取 TMDB 最新热映/热播资源（纯轻量刮削，零预转存）。"""
    log("=== 开始拉取各大平台最新热播影视资源 (TMDB 增量发现) ===")
    cmd = [sys.executable, "-m", "quark_vod.integrations.hometheater.tmdb_populate", "--limit", "15"]
    subprocess.run(cmd, check=True, timeout=3600)
    log("最新热播资源增量抓取完成")


def precheck_newly_added(limit=35):
    """每日片源存活健康巡检与真 4K 锁源闭环：
    1. 自动巡检存量已锁定的分享链接，若原作者取消或失效，当场拉黑并自动多源打捞全新活源替换！
    2. 对当天新上架的新片及未锁定资源进行多源矩阵打捞并锁存 4K 源。
    """
    log("=== 开始执行每日片源存活性健康巡检、死链自动换新与增量 4K 锁源 ===")
    try:
        from quark_vod.auditor import VodAuditor
        auditor = VodAuditor()
        # 1. 存量已锁源每日存活体检与失效自愈换新
        heal_stats = auditor.check_and_heal_locked_shares(limit=25)
        log(f"存量锁源检查结束: 实查={heal_stats.get('checked')}/{heal_stats.get('total')}, 分享可读={heal_stats.get('healthy')}, 未确认={heal_stats.get('unknown')}, 换源4K标注={heal_stats.get('healed_4k')}, 其他标注={heal_stats.get('healed_hd')}")
        # 2. 增量新片 4K 验票锁源
        stats = auditor.audit_entire_library(limit=limit)
        log(f"片源审计结束: 实查={stats.get('checked')}/{stats.get('total_shows')}, 全目标4K标注={stats.get('valid_4k')}, 其他完整覆盖={stats.get('valid_hd')}, 未确认完整覆盖={stats.get('no_source')}")
        # 3. 仅统计已保存记录，不改动云文件名。
        total_fixed = auditor.fix_disguised_vod_files()
        log(f"当前已保存视频记录: {total_fixed} 个")
        return {'locked': heal_stats, 'audit': stats, 'saved': total_fixed,
                'checked': stats.get('checked', 0), 'unknown': stats.get('no_source', 0),
                'errors': stats.get('errors', 0) + heal_stats.get('errors', 0)}
    except Exception as e:
        log(f"片源前置预检与自愈异常: {type(e).__name__}")
        raise


def refresh_jellyfin():
    """Refresh is confirmed by a new successful task result, not a POST status."""
    log("通知配置的 Jellyfin 执行媒体库全量刷新...")
    from quark_vod import config as vod_cfg
    previous = _refresh_task(vod_cfg).get('LastExecutionResult')
    req = urllib.request.Request(f"{vod_cfg.JELLYFIN2_API}/Library/Refresh", data=b"", method="POST")
    if vod_cfg.JELLYFIN2_KEY:
        req.add_header("Authorization", f'MediaBrowser Token="{vod_cfg.JELLYFIN2_KEY}"')
    with api_http.urlopen(req, timeout=10) as resp:
        if resp.status not in (200, 204):
            raise RuntimeError('Jellyfin refresh not accepted')
        log(f"Jellyfin 刷新命令已送达: HTTP {resp.status}")
    if not _wait_library_refresh(vod_cfg, previous=previous):
        raise RuntimeError('未确认本次 Jellyfin 扫描成功结束')
    return {'confirmed': True}


def _refresh_task(vod_cfg):
    req = urllib.request.Request(f'{vod_cfg.JELLYFIN2_API}/ScheduledTasks')
    if vod_cfg.JELLYFIN2_KEY:
        req.add_header('Authorization', f'MediaBrowser Token="{vod_cfg.JELLYFIN2_KEY}"')
    with api_http.urlopen(req, timeout=10) as resp:
        tasks = json.loads(resp.read(2 * 1024 ** 2))
    if not isinstance(tasks, list):
        raise ValueError('invalid ScheduledTasks response')
    task = next((t for t in tasks if isinstance(t, dict) and t.get('Key') == 'RefreshLibrary'), None)
    if task is None:
        raise ValueError('RefreshLibrary missing')
    return task


def _wait_library_refresh(vod_cfg, max_wait=LIBRARY_REFRESH_MAX_WAIT, interval=15, previous=None):
    """Require observed completion or a changed result for a fast scan."""
    t0 = time.monotonic()
    seen_running = False
    while time.monotonic() - t0 < max_wait:
        try:
            task = _refresh_task(vod_cfg)
            state = task.get('State')
            result = task.get('LastExecutionResult') or {}
            if state == "Running":
                seen_running = True
            elif state == 'Idle' and result and result != previous:
                if result.get('Status') == 'Completed':
                    log(f'Jellyfin2 扫描已确认完成（{int(time.monotonic() - t0)}s，观察到运行={seen_running}）')
                    return True
                log('Jellyfin2 扫描结束但未成功')
                return False
        except Exception:
            pass
        time.sleep(interval)
    log(f"等待 Jellyfin2 扫描确认超时（{max_wait}s），后续元数据清理暂缓")
    return False


def clean_orphan_people():
    """清理孤立的剧照、海报、演职人员头像图片与僵尸元数据，释放 SSD 空间。"""
    purge_script = "quark_vod.integrations.hometheater.purge_orphan_metadata"
    if not __import__("importlib.util", fromlist=["find_spec"]).find_spec(purge_script):
        raise FileNotFoundError("metadata cleanup module missing")
    env = os.environ.copy()
    env['JELLYFIN_API_BASE'] = host_config.JELLYFIN2_API
    try:
        subprocess.run([sys.executable, "-m", purge_script], env=env, check=True, timeout=600)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 75:
            raise Busy('孤儿元数据清理暂缓') from exc
        raise


def run_vod_canary_test(sample_count=10):
    """Read-only saved-media samples; source discovery is reported separately."""
    import random
    from quark_vod import download_http, media_probe
    from quark_vod.drive_plugins import operation
    from quark_vod.drives import driver_for_row

    rows = vod_db._conn().execute(
        "SELECT * FROM transfers WHERE status='done' AND remote_path IS NOT NULL"
    ).fetchall()
    # Equal path strings may belong to distinct providers or immutable owners.
    selected = random.sample(rows, min(sample_count, len(rows)))
    readable = 0
    for row in selected:
        try:
            service = driver_for_row(row, capability="playback")
            with operation(service):
                remote = row["remote_path"]
                if service.remote_exists(remote) is not True:
                    continue
                request = urllib.request.Request(
                    service.playback_url(remote), headers=media_probe.HEADERS)
                with download_http.urlopen(request, timeout=10) as response:
                    if media_probe.read_response(response, row['file_size']):
                        readable += 1
        except Exception:
            pass
    log(f'[Canary] 已转存视频短读取通过 {readable}/{len(selected)}；本检查不触发新转存，不代表完整播放')
    return {"sampled": len(selected), "readable": readable, "unknown": len(selected)-readable}


def _save_run_report(report):
    raw = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False).encode()
    directory = os.open(DATA_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        runtime_settings._write_atomic(directory, REPORT_FILE, raw)
    finally:
        os.close(directory)


def _resume_entries(started):
    """Only carry explicit successes from the last unfinished local day run."""
    try:
        directory = os.open(DATA_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            previous = automation_settings.read_daily_report(directory)
        finally:
            os.close(directory)
        status = previous.get('status')
        if (previous.get('prune_only') or not isinstance(status, str) or not status
                or status == 'complete' or not isinstance(previous.get('stages'), list)
                or not isinstance(previous.get('resume_pending', []), list)):
            return {}
        stamp = datetime.datetime.fromisoformat(previous['started_at'])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=started.tzinfo)
        if stamp.astimezone(started.tzinfo).date() != started.date():
            return {}
        # A second interruption may have occurred before the first resumed stage.
        entries = previous.get('resume_pending', []) + previous['stages']
        completed = {}
        for entry in entries:
            name = entry['name']
            if name in RESUMABLE_STAGES:
                if entry.get('status') == 'complete':
                    completed[name] = entry
                else:
                    completed.pop(name, None)
        return completed
    except (runtime_settings.RuntimeSettingsError, OSError, KeyError, ValueError, TypeError,
            OverflowError, RecursionError):
        return {}


@maintenance
def run_inline_cleanup():
    # The daily pipeline already owns vod_maintenance.lock. Calling main()
    # here would reacquire that flock in a separate descriptor and deadlock.
    from quark_vod.cleanup import clean_mismatched_short_dramas, enforce_vod_quota, run_cleanup
    from quark_vod.openlist_client import OpenListClient
    # Fail closed before any deletion. Each cleanup also rechecks its own
    # registration, viewing and pin protections under this exclusive lease.
    get_protected_titles()
    mismatched = clean_mismatched_short_dramas()
    quota = enforce_vod_quota(OpenListClient())
    expiry = run_cleanup()
    failed = expiry[1] + getattr(quota, 'failed', 0) + getattr(mismatched,'failed',0)
    deferred = getattr(quota, 'deferred', 0) + getattr(mismatched,'deferred',0)
    return {'complete': not failed and not deferred,
            'status': 'partial' if failed else 'deferred' if deferred else 'complete',
            'errors': failed, 'skipped': expiry[2], 'deferred': deferred,
            'released_bytes': (quota[1] + getattr(expiry, 'released_bytes', 0)
                               + getattr(mismatched, 'released_bytes', 0)),
            'expiry_reasons': getattr(expiry, 'reasons', {}), 'remaining':quota[2],
            'mismatched': int(mismatched), 'quota': quota, 'expiry': expiry}


def _stage_summary(entry):
    """Map internal reports to the bounded, credential-free task vocabulary."""
    result = entry.get('result')
    summary = {'name':entry['name'], 'status':entry['status']}
    if entry.get('resumed'):
        summary['reason'] = 'resumed'
    if entry.get('error_code'):
        summary['error_code'] = entry['error_code']
    if isinstance(result, dict):
        for target, source in (('count','checked'), ('total','sampled'), ('completed','readable'),
                               ('failed','errors'), ('skipped','skipped'), ('warnings','unknown'),
                               ('released_bytes','released_bytes'), ('remaining','remaining')):
            if type(result.get(source)) is int:
                summary[target] = result[source]
        summary['changed'] = sum(result.get(k,0) for k in ('added','published','retired','mismatched')
                                 if type(result.get(k,0)) is int)
        if isinstance(result.get('error_counts'), dict):
            summary['items'] = [{'name':code,'failed':count}
                                for code,count in sorted(result['error_counts'].items())
                                if isinstance(code,str) and type(count) is int][:12]
        if type(result.get('deferred')) is int:
            summary['skipped'] = summary.get('skipped',0) + result['deferred']
        if entry['name'] == 'episode_artwork':
            summary['warnings'] = result.get('pending', 0)
            summary['message'] = '分集补图按季检查，新增数仅包含媒体库已确认的图片。'
    return summary


def main():
    import fcntl
    from quark_vod.automation_events import emit
    lock_path = os.path.join(DATA_DIR, "vod_maintenance.lock")
    os.makedirs(DATA_DIR, exist_ok=True)
    lock_fp = open(lock_path, "a+")
    try:
        fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fp.close()
        log('其他影院维护任务尚未结束，跳过本次日更，等待下次调度')
        return 75

    def checkpoint():
        if pending:
            report['resume_pending'] = list(pending.values())
        else:
            report.pop('resume_pending', None)
        _save_run_report(report)

    def stage(name, action):
        if name in pending:
            entry = dict(pending.pop(name), resumed=True)
            report['stages'].append(entry)
            checkpoint()
            emit({'stage': name, **_stage_summary(entry), 'message': '复用当日已完成的阶段。'})
            return True
        entry = {'name': name, 'status': 'running'}
        report['stages'].append(entry)
        checkpoint()
        emit({'stage':name,'status':'running'})
        try:
            result = action()
            entry.update(status='complete', result=result)
            if isinstance(result, dict) and (result.get('errors') or result.get('partial')
                    or result.get('complete') is False or result.get('status') in ('partial','deferred')):
                entry['status'] = 'unconfirmed'
                if result.get('status') == 'deferred':
                    entry['status'] = 'deferred'
            if result is False:
                entry['status'] = 'unconfirmed'
            if name == 'jellyfin_refresh' and result is not True and not (
                    isinstance(result, dict) and result.get('confirmed') is True):
                entry['status'] = 'unconfirmed'
            if name == 'canary' and (not result['sampled'] or result['readable'] != result['sampled']):
                entry['status'] = 'unconfirmed'
            if name == 'sources' and result and (result['locked'].get('unknown') or
                    result['locked'].get('failed_dead') or result['locked'].get('errors') or
                    result['audit'].get('errors')):
                entry['status'] = 'unconfirmed'
        except Exception as exc:
            entry.update(status='deferred' if isinstance(exc, Busy) else 'failed', error=type(exc).__name__)
            entry['error_code'] = ('resource_busy' if isinstance(exc, Busy) else
                                   'stage_timeout' if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                                   else 'stage_failed')
            log(f'{name} {entry["status"]}: {type(exc).__name__}')
        if entry['status'] != 'complete' and 'error_code' not in entry:
            entry['error_code'] = 'stage_incomplete'
        checkpoint()
        emit({'stage':name, **_stage_summary(entry)})
        return entry['status'] == 'complete'

    try:
        zone = ZoneInfo(os.environ.get('TZ') or 'Asia/Shanghai')
        started = datetime.datetime.now(zone)
        job_deadline = time.monotonic() + host_config._number('VOD_AUTOMATION_TIMEOUT_SECONDS', 10800, 1, 86400)
        prune_only = '--prune-only' in sys.argv
        pending = {} if prune_only or '--fresh' in sys.argv else _resume_entries(started)
        report = {'started_at': started.isoformat(), 'stages': [], 'status': 'running',
                  'prune_only': prune_only, 'run_id': os.environ.get('VOD_AUTOMATION_RUN_ID','')}
        checkpoint()
        # A failed protection/prune stage stops the pipeline; destructive work
        # must never interpret unavailable protection data as an empty set.
        if stage('pruning', run_pruning):
            if not prune_only:
                from quark_vod.integrations.hometheater.vod_automation import run_staging, retire_ghosts, airing_chase
                stage('staging', lambda: run_staging(job_deadline=job_deadline))
                stage('tmdb', run_update)
                stage('episodes', airing_chase)
                from quark_vod.integrations.hometheater import episode_artwork
                stage('episode_artwork', episode_artwork.run)
                stage('ghosts', retire_ghosts)
                stage('sources', lambda: precheck_newly_added(limit=30))
            # Pruning or an interrupted publisher may have changed the library
            # without returning a count. Always require a new confirmed scan.
            if stage('jellyfin_refresh', refresh_jellyfin):
                stage('orphan_metadata', clean_orphan_people)
            else:
                report['stages'].append({'name': 'orphan_metadata', 'status': 'skipped',
                                         'reason': 'scan_not_confirmed'})
                checkpoint()
                emit({'stage':'orphan_metadata','status':'skipped','reason':'scan_not_confirmed'})
            if not prune_only:
                stage('canary', lambda: run_vod_canary_test(sample_count=10))
            stage('cleanup', run_inline_cleanup)
        report['status'] = ('complete' if all(s['status'] == 'complete' for s in report['stages']) else 'partial')
        report['finished_at'] = datetime.datetime.now(zone).isoformat()
        checkpoint()
        emit({'stage':'result', 'error_code':'daily_incomplete' if report['status'] != 'complete' else None,
              'result':{'status':report['status'], 'total':len(report['stages']),
                        'completed':sum(s['status']=='complete' for s in report['stages']),
                        'failed':sum(s['status'] in ('failed','unconfirmed') for s in report['stages']),
                        'skipped':sum(s['status'] in ('skipped','deferred') for s in report['stages']),
                        'items':[_stage_summary(s) for s in report['stages']]}})
        from quark_vod.notifier import notify
        if report['status'] != 'complete':
            notify('daily_partial', '影院日更未完成', '请检查宿主日更报告中的失败阶段。', level='P1')
        log('日更阶段执行结束: ' + report['status'] + '（统计不代表整片/设备播放验收）')
        return 0 if report['status'] == 'complete' else 1
    finally:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_UN)
            lock_fp.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
