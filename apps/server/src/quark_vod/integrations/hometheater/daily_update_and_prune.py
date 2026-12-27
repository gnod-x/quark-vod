#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded daily discovery, episode updates, library refresh and protected cleanup. Writes a durable stage report; incomplete or deferred stages return nonzero."""

from quark_vod.integrations.hometheater import paths
from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config as host_config

import datetime
import json
import math
import os
import re
import sys
import time
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
import subprocess
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.infrastructure.config import automation_settings, runtime_settings
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.database import db as vod_db
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.database.coordination import maintenance, Busy
from quark_vod.engine.matching.identity import Work

CINEMA2 = paths.CINEMA2_DIR
DATA_DIR = paths.DATA_DIR
QUARK_DB = host_config.STATE_DB
JF_DB = paths.JELLYFIN2_DB

# ── 配置策略 ──────────────────────────────────────────
# 单专区最大保留影片/剧集数（超过时触发淘汰，剧集整部算 1 部）
MAX_PER_CATEGORY = host_config._number("VOD_HOST_MAX_PER_CATEGORY", 200, 1, 100000)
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


def _transfer_titles(con):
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
        yield title.strip()


def _require_state_db():
    if not os.path.isfile(QUARK_DB) or not os.path.samefile(QUARK_DB, host_config.STATE_DB):
        raise RuntimeError("转存保护数据库不可访问或与当前状态库不一致，停止清理")


def get_protected_titles():
    """Local pruning adds active transfers to the shared viewing and pin snapshot."""
    _require_state_db()
    protected = vod_db.protection_snapshot(cleanup.get_protected_titles(JF_DB))
    try:
        uri = "file:" + urllib.parse.quote(QUARK_DB, safe="/") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as con:
            return protected.including(_transfer_titles(con))
    except sqlite3.Error as exc:
        raise RuntimeError("读取转存保护失败，停止清理") from exc


_protection_keys = vod_db.protection_snapshot
title_protected = cleanup.protected_title


_SIDECARS = {".nfo", ".jpg", ".jpeg", ".png", ".webp", ".xml"}


def _placeholder(value, path, cat, title):
    """Require one pending identity, consistent with the physical work and episode."""
    if (not strm_manager.is_pending(value) or not value.startswith(strm_manager.PENDING_PREFIX + "?")
            or any(ord(c) < 32 for c in value) or "#" in value
            or re.search(r"%(?![0-9a-fA-F]{2})", value)):
        return None
    parsed = urllib.parse.urlsplit(value)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True,
                                  max_num_fields=5, errors="strict")
    if (parsed.path != "/pending" or not {"cat", "t"} <= query.keys()
            or query.keys() - {"cat", "t", "s", "e", "variant"}
            or any(len(values) != 1 for values in query.values())
            or any(not re.fullmatch(r"[0-9]{1,9}", query[k][0]) for k in ("s", "e") if k in query)):
        return None
    params = strm_manager.parse_pending_params(value)
    if not params:
        return None
    work = Work(**params)
    if work != Work(cat, title, work.season, work.episode, work.variant):
        return None
    if work.variant != strm_manager.variant_from_path(path):
        return None
    entry = Path(path)
    folder = Path(CINEMA2) / cat / title
    episode = re.search(r"(?:^| - )S([0-9]+)E([0-9]+)(?: - |$)", entry.stem, re.I)
    if work.episode:
        if entry.parent != folder / f"Season {work.season:02d}":
            return None
        if not episode or tuple(map(int, episode.groups())) != (work.season, work.episode):
            return None
    elif entry.parent != folder or episode:
        return None
    return work


def _consistent_maps(con, entries, *, directory=None):
    """Validate all mappings the transaction would delete, including stale and duplicate aliases."""
    if directory is not None:
        prefix = os.path.abspath(directory).rstrip(os.sep) + os.sep
        clause, values = "substr(strm_path,1,?)=?", (len(prefix), prefix)
    else:
        (path,) = entries
        clause, values = "strm_path=?", (path,)
    rows = con.execute(
        "SELECT strm_path,cat,title,season,episode,variant FROM strm_map WHERE " + clause, values
    )
    for path, cat, title, season, episode, variant in rows:
        work = entries.get(path)
        try:
            mapped = Work(cat, title, season, episode, variant)
        except (TypeError, ValueError):
            return False
        if work != mapped:
            return False
    return True


def is_item_active_or_done(full_path, cat, name, *, con=None):
    """Only a complete, local inventory of pending entries permits pruning."""
    def walk_error(error):
        raise error

    if (not cat or cat in (".", "..") or os.path.basename(cat) != cat
            or os.path.realpath(full_path) != os.path.abspath(full_path)
            or os.path.dirname(os.path.abspath(full_path)) != os.path.abspath(os.path.join(CINEMA2, cat))):
        return True
    entries = {}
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
                    work = _placeholder(stream.read().strip(), path, cat, name)
                if not work:
                    return True
                entries[path] = work
    except (OSError, ValueError):
        return True
    return not entries or (con is not None and not _consistent_maps(con, entries, directory=full_path))


def _live_protection(con, cat, title):
    return vod_db.is_pinned(title, cat) or title_protected(title, _transfer_titles(con))


def _prune_pending(path, cat, title):
    """Recheck the inventory and current DB protections before removing the tree."""
    if not title or title != os.path.basename(path) or is_item_active_or_done(path, cat, title):
        return False
    _require_state_db()
    with vod_db._conn() as con:
        con.execute("BEGIN IMMEDIATE")
        if _live_protection(con, cat, title):
            return False
        if is_item_active_or_done(path, cat, title, con=con):
            return False
        vod_db.remove_strm_maps_below(path, con)
        shutil.rmtree(path)
    return True


def _eviction_rank(cat, name, path):
    """Prefer low-quality, poorly rated, then oldest pending works."""
    rating = 0.0
    for filename in ("movie.nfo", "tvshow.nfo"):
        nfo = os.path.join(path, filename)
        if os.path.isfile(nfo):
            rating = float(ET.parse(nfo).getroot().findtext("rating") or 0)
            if not math.isfinite(rating):
                raise ValueError("invalid rating")
            break
    audit = vod_db._conn().execute("""
        SELECT MAX(is_4k) FROM source_audits
        WHERE cat=? AND title=? AND has_quark_source=1
    """, (cat, name)).fetchone()
    return bool(audit[0]), rating, os.path.getmtime(path), name


def prune_category(cat, protected_titles, limit=MAX_PER_CATEGORY, current_year=CURRENT_YEAR):
    """Count every surviving work, including ones vetoed by a live recheck."""
    cat_dir = os.path.join(CINEMA2, cat)
    if not os.path.isdir(cat_dir):
        return 0
    protected = vod_db.protection_snapshot(protected_titles)
    recent = []
    failures = 0
    evicted_age = 0
    evicted_quota = 0

    def remove(name, path):
        nonlocal failures
        try:
            return _prune_pending(path, cat, name)
        except Exception as exc:
            failures += 1
            log(f"专区【{cat}】删除失败 {type(exc).__name__}")
            return False

    with os.scandir(cat_dir) as entries:
        works = [
            (entry.name, entry.path) for entry in entries
            if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)
        ]
    for name, path in works:
        if protected.matches(name, cat) or is_item_active_or_done(path, cat, name):
            continue
        year = get_item_year(path)
        if year is None or year >= current_year - 2:
            recent.append((name, path))
        else:
            removed = remove(name, path)
            if removed or not os.path.lexists(path):
                evicted_age += 1

    remaining = len(works) - evicted_age
    excess = max(0, remaining - limit)
    if excess:
        ranked = []
        for name, path in recent:
            try:
                ranked.append((_eviction_rank(cat, name, path), name, path))
            except (OSError, ValueError, ET.ParseError):
                # Incomplete metadata is not evidence for quota eviction.
                continue
        for _, name, path in sorted(ranked):
            if evicted_quota >= excess or failures:
                break
            removed = remove(name, path)
            if removed or not os.path.lexists(path):
                evicted_quota += 1

    log(f"专区【{cat}】按年份淘汰 {evicted_age} 部，按配额淘汰 {evicted_quota} 部，"
        f"现保留 {remaining - evicted_quota} 部")
    if failures:
        raise RuntimeError(f"专区清理未完成: {failures}")
    return evicted_age + evicted_quota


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
            if title_protected(show_dir_name, protected, cat) or is_item_active_or_done(show_path, cat, show_dir_name):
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


def _single_file(path, max_bytes=None):
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (max_bytes is None or info.st_size <= max_bytes))


def _running_show(show):
    try:
        nfo = show / "tvshow.nfo"
        if not _single_file(nfo, 1024 * 1024):
            return False
        root = ET.parse(nfo).getroot()
        status = (root.findtext("status") or "").strip()
        return root.tag == "tvshow" and bool(status) and status.casefold() != "ended"
    except (ET.ParseError, OSError, ValueError):
        return False


def _unaired_files(entry, today, *, con=None):
    """Return only a complete, regular pending entry and its unshared sidecars."""
    nfo = entry.with_suffix(".nfo")
    thumb = entry.with_name(entry.stem + "-thumb.jpg")
    try:
        if not _single_file(entry, 16384) or not _single_file(nfo, 1024 * 1024):
            return ()
        with open(entry, encoding="utf-8") as stream:
            show = entry.parents[1]
            work = _placeholder(stream.read().strip(), entry, show.parent.name, show.name)
            if not work or (con is not None and not _consistent_maps(con, {str(entry): work})):
                return ()
        root = ET.parse(nfo).getroot()
        for field, number in (("season", work.season), ("episode", work.episode)):
            if any((item.text or "").strip() != str(number) for item in root.findall(field)):
                return ()
        if len(root.findall("aired")) != 1:
            return ()
        aired = (root.findtext("aired") or "").strip()
        date = datetime.date.fromisoformat(aired)
        if root.tag != "episodedetails" or date.isoformat() != aired or date <= today:
            return ()
        try:
            has_thumb = _single_file(thumb)
        except FileNotFoundError:
            return entry, nfo
        return (entry, nfo, thumb) if has_thumb else ()
    except (ET.ParseError, OSError, ValueError):
        return ()


def _prune_unaired_entry(entry, today, dry_run):
    show = entry.parents[1]
    if not _unaired_files(entry, today):
        return False
    _require_state_db()
    with vod_db._conn() as con:
        con.execute("BEGIN IMMEDIATE")
        if _live_protection(con, show.parent.name, show.name):
            return False
        if entry.resolve() != entry or not _running_show(show):
            return False
        files = _unaired_files(entry, today, con=con)
        if not files:
            return False
        if dry_run:
            return True
        con.execute("DELETE FROM strm_map WHERE strm_path=?", (str(entry),))
        entry.unlink()
    # Sidecar failures must never roll back removal of the deleted entry's map.
    for path in files[1:]:
        path.unlink(missing_ok=True)
    return True


@maintenance
def prune_unaired_pending_strms(dry_run=False):
    """Recheck pending entries and live protections inside the same transaction as map removal."""
    today = datetime.date.today()
    protected = get_protected_titles()
    removed = 0
    for cat in TV_CATEGORIES:
        directory = Path(CINEMA2) / cat
        if not directory.is_dir() or directory.resolve() != directory:
            continue
        for show in directory.iterdir():
            if show.name.startswith(".") or show.is_symlink() or not show.is_dir():
                continue
            if title_protected(show.name, protected, cat) or not _running_show(show):
                continue
            for season in show.glob("Season *"):
                if season.is_symlink() or not season.is_dir():
                    continue
                before = removed
                for entry in season.glob("*.strm"):
                    if _prune_unaired_entry(entry, today, dry_run):
                        removed += 1
                if not dry_run and removed > before and not any(season.iterdir()):
                    season.rmdir()
    log(f"未来占位清理{'预演' if dry_run else ''}完成，共 {removed} 集")
    return removed


def _checkpoint_identity(info):
    # TMDB publishes via os.replace. Also recognize rapid in-place writes
    # on filesystems where successive updates can share a clock tick.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _tmdb_state(path, started, previous):
    """Read only a bounded, regular final checkpoint attributable to this child."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_mtime_ns // 1_000_000_000 < started
                    or _checkpoint_identity(info) == previous):
                return {}
            limit = automation_settings.MAX_REPORT_BYTES
            state = runtime_settings.parse_json_bytes(stream.read(limit + 1), max_bytes=limit)
    except (OSError, runtime_settings.RuntimeSettingsError):
        return {}
    return state


def _metric(row, name, default=0):
    value = row.get(name, default)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 15:
        value = int(value)
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("invalid TMDB counter")
    return value


def _tmdb_result(state, returncode):
    """Only the child's final checkpoint can certify completion or supply counts."""
    incomplete = dict(checked=0, published=0, episodes_added=0, errors=1, partial=True, status="partial")
    # Running checkpoints may still contain counts from the previous child.
    if state.get("status") not in ("complete", "partial"):
        return incomplete
    categories = state.get("categories", {})
    if not isinstance(categories, dict) or not all(isinstance(row, dict) for row in categories.values()):
        return incomplete
    if not categories and "last_new" not in state and "total_new" not in state:
        return incomplete
    try:
        episodes = _metric(state, "last_eps")
        errors = _metric(state, "error_count")
        if categories:
            # Current producers replace categories but may carry legacy totals forward.
            new = sum(_metric(row, "new", None) for row in categories.values())
            skipped = sum(_metric(row, "skipped", None) for row in categories.values())
            published = _metric(state, "last_new", new)
            if published != new:
                return incomplete
        else:
            new = published = _metric(state, "last_new", state.get("total_new"))
            skipped = _metric(state, "total_skip")
        checked = new + skipped
    except ValueError:
        return incomplete

    complete = returncode == 0 and state["status"] == "complete" and not errors
    return {
        "checked": checked,
        "published": published,
        "episodes_added": episodes,
        "errors": errors or int(not complete),
        "partial": not complete,
        "status": "complete" if complete else "partial",
    }


def run_update():
    """Translate TMDB's complete/partial exit protocol into daily stage metrics."""
    cmd = [sys.executable, "-m", "quark_vod.integrations.hometheater.tmdb_populate", "--limit", "15"]
    path = os.path.join(DATA_DIR, "tmdb_populate_state.json")
    try:
        previous = _checkpoint_identity(os.lstat(path))
    except OSError:
        previous = None
    started = int(time.time())
    proc = subprocess.run(cmd, check=False, timeout=3600)
    if proc.returncode not in (0, 1):
        raise subprocess.CalledProcessError(proc.returncode, cmd)

    return _tmdb_result(_tmdb_state(path, started, previous), proc.returncode)


def precheck_newly_added(limit=35):
    """每日片源存活健康巡检与真 4K 锁源闭环：
    1. 自动巡检存量已锁定的分享链接，若原作者取消或失效，当场拉黑并自动多源打捞全新活源替换！
    2. 对当天新上架的新片及未锁定资源进行多源矩阵打捞并锁存 4K 源。
    """
    log("=== 开始执行每日片源存活性健康巡检、死链自动换新与增量 4K 锁源 ===")
    try:
        from quark_vod.workers.maintenance.auditor import VodAuditor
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
    from quark_vod.infrastructure.config import config as vod_cfg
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
    from quark_vod.infrastructure.http import download_http
    from quark_vod.application.playback import media_probe
    from quark_vod.engine.drives.drive_plugins import operation
    from quark_vod.engine.drives.drives import driver_for_row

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


@maintenance(timeout=30)
def run_inline_cleanup():
    # The daily pipeline already owns vod_maintenance.lock. Calling main()
    # here would reacquire that flock in a separate descriptor and deadlock.
    from quark_vod.workers.cleanup.cleanup import clean_mismatched_short_dramas, enforce_vod_quota, run_cleanup
    from quark_vod.integrations.openlist.openlist_client import OpenListClient
    # Fail closed before any deletion. Each cleanup also rechecks its own
    # registration, viewing and pin protections under this exclusive lease.
    get_protected_titles()
    mismatched = clean_mismatched_short_dramas()
    quota = enforce_vod_quota(OpenListClient())
    expiry = run_cleanup()
    failed = expiry[1] + getattr(quota, "failed", 0) + getattr(mismatched, "failed", 0)
    deferred = getattr(quota, "deferred", 0) + getattr(mismatched, "deferred", 0)
    released = quota[1] + sum(getattr(item, "released_bytes", 0) for item in (expiry, mismatched))
    return {
        "complete": not failed and not deferred,
        "status": "partial" if failed else "deferred" if deferred else "complete",
        "errors": failed, "skipped": expiry[2], "deferred": deferred,
        "released_bytes": released, "remaining": quota[2],
        "expiry_reasons": getattr(expiry, "reasons", {}),
        "mismatched": int(mismatched), "quota": quota, "expiry": expiry,
    }


def _stage_summary(entry):
    """Map internal reports to the bounded, credential-free task vocabulary."""
    result = entry.get("result")
    summary = {"name": entry["name"], "status": entry["status"]}
    if entry.get("resumed"):
        summary["reason"] = "resumed"
    if entry.get("error_code"):
        summary["error_code"] = entry["error_code"]
    if not isinstance(result, dict):
        return summary

    metrics = {
        "count": "checked", "total": "sampled", "completed": "readable", "failed": "errors",
        "skipped": "skipped", "warnings": "unknown", "released_bytes": "released_bytes",
        "remaining": "remaining",
    }
    for target, source in metrics.items():
        if type(result.get(source)) is int:
            summary[target] = result[source]
    summary["changed"] = sum(
        result[key] for key in ("added", "published", "retired", "mismatched")
        if type(result.get(key)) is int
    )
    if isinstance(result.get("error_counts"), dict):
        summary["items"] = [
            {"name": code, "failed": count}
            for code, count in sorted(result["error_counts"].items())
            if isinstance(code, str) and type(count) is int
        ][:12]
    for key in ("deferred", "deferred_unreleased"):
        if type(result.get(key)) is int:
            summary["skipped"] = summary.get("skipped", 0) + result[key]
    if entry["name"] == "episode_artwork":
        summary["warnings"] = result.get("pending", 0)
        summary["message"] = "分集补图按季检查，新增数仅包含媒体库已确认的图片。"
    return summary


def main():
    import fcntl
    from quark_vod.application.automation.automation_events import emit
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
        from quark_vod.application.automation.notifier import notify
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
