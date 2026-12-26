#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
点播状态库（SQLite）

记录三部曲：转存 -> 播放 -> 清理。
连接与业务事务。建表、约束核验和版本升级集中在 state_schema。
"""

import os
import datetime as dt
import json
import logging
import re
import sqlite3
import threading
import time
from itertools import groupby

from . import config
from .identity import matches_protection, media_kind, normalize, protection_key, same_title, split_title

from . import state_schema
from .state_schema import SCHEMA_VERSION as SCHEMA_VERSION, DatabaseUpgradeError
_BUSY_TIMEOUT = 30
_local = threading.local()
_log = logging.getLogger(__name__)
ACCESS_SESSION_SECONDS = 30 * 60


def _title_core(title):
    return protection_key(title)[0]


def _pin_matches(pinned, title):
    core, year = protection_key(pinned)
    return matches_protection(title, {core: (year,)})


def _raw_conn():
    """Return this thread's connection without triggering initialization."""
    if not hasattr(_local, "conn"):
        os.makedirs(os.path.dirname(config.STATE_DB), exist_ok=True)
        con = sqlite3.connect(config.STATE_DB, timeout=_BUSY_TIMEOUT)
        con.row_factory = sqlite3.Row
        con.create_function("qv_title_core", 1, _title_core, deterministic=True)
        con.create_function("qv_pin_matches", 2, _pin_matches, deterministic=True)
        con.create_function("qv_mapped_folder", 4, _mapped_folder)
        _local.conn = con
        _local.initialized = False
    return _local.conn


def _conn():
    return init_db()


def _ensure_wal(con):
    # A peer can briefly hold a read lock between our commit and the mode change.
    deadline = time.monotonic() + _BUSY_TIMEOUT
    while True:
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            if mode == "wal" or con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal":
                return
            break
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if exc.sqlite_errorcode & 0xff != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise DatabaseUpgradeError("cannot enable WAL on compatible state database; retry startup") from exc
            time.sleep(min(0.05, remaining))
    raise DatabaseUpgradeError("SQLite refused WAL for the state database; check its filesystem")


def init_db():
    """Open or upgrade the state database in one transactional, retryable step.

    Databases created before schema versioning report ``user_version=0`` and
    receive the idempotent version-1 migration.  A database newer than this
    binary is rejected without writes; downgrade requires restoring a backup.
    """
    try:
        con = _raw_conn()
    except (OSError, sqlite3.Error) as exc:
        raise DatabaseUpgradeError("cannot open state database") from exc
    if _local.initialized:
        return con
    if con.in_transaction:
        raise DatabaseUpgradeError("cannot initialize state database during an active transaction")
    try:
        # Serialize startup too, so an older process cannot observe a peer's migration midway.
        con.execute("BEGIN IMMEDIATE")
        state_schema.upgrade(con)
        con.commit()
        _ensure_wal(con)
        _local.initialized = True
    except BaseException as exc:
        # Closing also releases a failed transaction, including on a failed commit.
        close()
        if isinstance(exc, sqlite3.Error):
            raise DatabaseUpgradeError(f"cannot validate or migrate state database: {exc}") from exc
        raise
    return con


def close():
    """Close this thread's state connection, primarily for tests and maintenance."""
    con = getattr(_local, "conn", None)
    if con is not None:
        con.close()
        del _local.conn
    _local.initialized = False


def save_source_audit(cat, title, season, episode, has_quark_source, is_4k,
                      best_share_url="", best_share_title="", check_status="unknown", *,
                      variant="", preserve_manual=False):
    """保存或更新片源预检审计结果。"""
    now_ts = now()
    con = _conn()
    try:
        con.execute("""
            INSERT INTO source_audits
            (cat, title, season, episode, has_quark_source, is_4k, best_share_url, best_share_title, checked_at, check_status, variant)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cat,title,season,episode,variant) DO UPDATE SET
                has_quark_source=excluded.has_quark_source, is_4k=excluded.is_4k,
                best_share_url=excluded.best_share_url, best_share_title=excluded.best_share_title,
                checked_at=excluded.checked_at, check_status=excluded.check_status
            WHERE NOT (? AND source_audits.check_status='selected_file')
        """, (cat, title, season, episode, int(has_quark_source), int(is_4k),
              best_share_url, best_share_title, now_ts, check_status, validate_variant(variant), preserve_manual))
        con.commit()
    except Exception as exc:
        con.rollback()
        _log.error("state write failed: save_source_audit (%s)", type(exc).__name__)
        raise


def get_source_audit(cat, title, season=0, episode=0, *, variant=""):
    """获取指定条目的最新片源预检记录。"""
    try:
        return _conn().execute("""
            SELECT * FROM source_audits
            WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?
            LIMIT 1
        """, (cat, title, season, episode, validate_variant(variant))).fetchone()
    except Exception:
        return None


def get_locked_4k_share(cat, title, season=0, episode=0, *, variant=""):
    """提取经预检验证存活且为 4K 的锁定夸克分享源。

    2026-11-08：追加 check_status 过滤。旧实现只看 has_quark_source 与
    best_share_url，审计已判 dead / 空心分享并作废后若仍有残留字段，
    仍会把它当成最高优先级片源调取，导致播放/预热永远死在这条源上。
    """
    row = get_source_audit(cat, title, season, episode, variant=variant)
    if row and row["has_quark_source"] and row["best_share_url"]:
        if str(row["check_status"] or "").lower() in ("dead", "not_found", "invalid", "expired"):
            return None, False, ""
        # 再次确保不在黑名单中
        if not is_dead_source(row["best_share_url"]):
            return row["best_share_url"], bool(row["is_4k"]), row["best_share_title"]
    return None, False, ""


def _season_title_matches(cat, stored_title, season, variant, title):
    from .identity import same_title, split_title
    if same_title(title, stored_title):
        return True
    query_core, query_year = split_title(title)
    stored_core, stored_year = split_title(stored_title)
    if query_core.casefold() != stored_core.casefold():
        return False
    try:
        mapped = library_title(cat, stored_title, season, 1, variant=variant)
        mapped_core, mapped_year = split_title(mapped)
        if mapped_core.casefold() != query_core.casefold():
            return False
        rows = _conn().execute(
            "SELECT title,strm_path FROM strm_map WHERE cat=? AND season=? AND variant=?",
            (cat, season, variant)).fetchall()
        years = set()
        for row in rows:
            row_core, row_year = split_title(row['title'])
            if row_core.casefold() == query_core.casefold():
                resolved = library_title(cat, row['title'], season, 1, variant=variant)
                resolved_year = split_title(resolved)[1]
                if resolved_year:
                    years.add(resolved_year)
        known = {year for year in (query_year, stored_year) if year}
        if query_year and stored_year:
            return query_year == stored_year
        if len(years) != 1:
            return False
        proven_year = next(iter(years))
        return all(year == proven_year for year in known)
    except Exception:
        return False


def get_season_sticky_shares(cat, title, season, *, variant="", limit=4):
    """Return live same-work season sources in evidence-first order."""
    if int(season or 0) <= 0:
        return []
    variant = validate_variant(variant)
    limit = max(0, min(int(limit), 20))
    if not limit:
        return []
    con = _conn()
    dead_status = {'dead', 'not_found', 'invalid', 'expired', 'no_source'}
    # source_audits title is selected explicitly below to keep the compatibility
    # title check independent of the caller's exact year spelling.
    audit_rows = con.execute(
        "SELECT title,episode,has_quark_source,is_4k,best_share_url AS share_url,"
        "best_share_title AS share_title,check_status AS status,checked_at AS updated_at,"
        "'audit' AS origin FROM source_audits WHERE cat=? AND season=? AND variant=? "
        "AND has_quark_source=1 AND best_share_url<>''", (cat, season, variant)).fetchall()
    evidence = []
    for row in audit_rows:
        if not _season_title_matches(cat, row['title'], season, variant, title):
            continue
        status = str(row['status'] or '').lower()
        if status in dead_status or is_dead_source(row['share_url']):
            continue
        evidence.append(dict(row))
    # Transfer rows include a title for same-work compatibility.
    transfer_rows = con.execute(
        "SELECT title,episode,share_url,updated_at,'transfer' AS origin FROM transfers "
        "WHERE cat=? AND season=? AND variant=? AND status='done' AND share_url<>'' "
        "ORDER BY updated_at DESC,id DESC", (cat, season, variant)).fetchall()
    done = [dict(row) for row in transfer_rows
            if _season_title_matches(cat, row['title'], season, variant, title)
            and not is_dead_source(row['share_url'])]
    selected = [row for row in evidence if str(row['status'] or '').lower() == 'selected_file']
    others = [row for row in evidence if str(row['status'] or '').lower() != 'selected_file']
    from .panshare_matrix import canonical_share
    def coverage(url):
        return len({int(item['episode']) for item in evidence
                    if canonical_share(item.get('share_url') or '') == url})
    selected.sort(key=lambda row: (int(row['updated_at'] or 0),
                                   coverage(canonical_share(row['share_url'])),
                                   int(row['episode'] or 0)), reverse=True)
    done.sort(key=lambda row: (int(row['updated_at'] or 0), int(row['episode'] or 0)), reverse=True)
    others.sort(key=lambda row: (coverage(canonical_share(row['share_url'])),
                                 int(row.get('is_4k') or 0), int(row.get('updated_at') or 0)),
                reverse=True)
    result = []
    seen = set()
    for row in selected + done + others:
        url = canonical_share(row.get('share_url') or '')
        if not url or url in seen:
            continue
        seen.add(url)
        episodes = sorted({int(item['episode']) for item in evidence
                           if canonical_share(item.get('share_url') or '') == url})
        result.append({'share_url': url, 'share_title': str(row.get('share_title') or row.get('share_url') or '')[:200],
                       'is_4k': bool(row.get('is_4k')), 'origin': row['origin'],
                       'episodes': episodes, 'updated_at': int(row.get('updated_at') or 0)})
        if len(result) >= limit:
            break
    return result


def list_season_strm_episodes(cat, title, season, *, variant=""):
    if int(season or 0) <= 0:
        return {}
    variant = validate_variant(variant)
    rows = _conn().execute(
        "SELECT cat,title,season,episode,strm_path FROM strm_map "
        "WHERE cat=? AND season=? AND variant=? ORDER BY episode", (cat, season, variant)).fetchall()
    return {int(row['episode']): row['strm_path'] for row in rows
            if _season_title_matches(cat, row['title'], season, variant, title)}


def save_source_audit_batch(cat, title, season, entries, *, variant="", preserve_manual=False):
    """Atomically persist a bounded set of episode source evidence."""
    if int(season or 0) < 0:
        return 0
    variant = validate_variant(variant)
    normalized = []
    for item in entries:
        episode = int(item.get('episode') or 0)
        if (season and not 0 < episode <= 10000) or (not season and episode != 0):
            continue
        if not season and 'episode' not in item:
            continue
        normalized.append((episode, int(bool(item.get('has_quark_source'))),
                           int(bool(item.get('is_4k'))), str(item.get('best_share_url') or '')[:500],
                           str(item.get('best_share_title') or '')[:200],
                           str(item.get('check_status') or 'unknown')[:32]))
    normalized = normalized[:500]
    if not normalized:
        return 0
    con = _conn()
    changed = 0
    con.execute('BEGIN IMMEDIATE')
    try:
        timestamp = now()
        for episode, has_source, is_4k, url, label, status in normalized:
            if preserve_manual:
                old = con.execute(
                    "SELECT has_quark_source,best_share_url,check_status FROM source_audits "
                    "WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?",
                    (cat, title, season, episode, variant)).fetchone()
                if (old and old['has_quark_source'] and old['check_status'] == 'selected_file'
                        and old['best_share_url'] and not is_dead_source(old['best_share_url'])):
                    from .panshare_matrix import canonical_share
                    if status == 'not_found':
                        pass
                    elif has_source and canonical_share(url) == canonical_share(old['best_share_url']):
                        status = 'selected_file'
                    else:
                        continue
            con.execute(
                "INSERT OR REPLACE INTO source_audits "
                "(cat,title,season,episode,has_quark_source,is_4k,best_share_url,best_share_title,checked_at,check_status,variant) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (cat, title, season, episode, has_source, is_4k, url, label, timestamp, status, variant))
            changed += 1
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return changed


def bump_audit_checked_at(cat, title, season, share_url, ts=None):
    """把同一分享源在该季下所有剧集的 checked_at 刷新到最新。

    2026-11-08（末路兼职锁源失效事故）：同一整季大包会被锁到该季所有剧集行，
    原内联 SQL 只更新单行且易随表结构演进失配。统一收敛到本函数，
    一次性推进整季锁源时间戳，避免「部分集数已过期判定」导致的反复重审。
    """
    if not share_url:
        return
    con = _conn()
    try:
        con = _conn()
        con.execute(
            "UPDATE source_audits SET checked_at = ? "
            "WHERE cat=? AND title=? AND season=? AND best_share_url=?",
            (ts if ts is not None else now(), cat, title, season, share_url)
        )
        con.commit()
    except Exception as exc:
        con.rollback()
        _log.error("state write failed: bump_audit_checked_at (%s)", type(exc).__name__)
        raise


def purge_audit_locked_share(cat, title, season, share_url, *, variant=None):
    """作废指定分享锁定的审计行，可将失效版本限制在一个 variant。"""
    if not share_url:
        return
    con = _conn()
    try:
        con = _conn()
        sql = (
            "UPDATE source_audits SET has_quark_source=0, is_4k=0, best_share_url='', best_share_title='', "
            "check_status='dead', checked_at=? WHERE cat=? AND title=? AND season=? AND best_share_url=?"
        )
        params = [now(), cat, title, season, share_url]
        if variant is not None:
            sql += " AND variant=?"
            params.append(validate_variant(variant))
        con.execute(sql, params)
        con.commit()
    except Exception as exc:
        con.rollback()
        _log.error("state write failed: purge_audit_locked_share (%s)", type(exc).__name__)
        raise


def mark_dead_source(source_url, source_type="panshare", reason="", ban_days=7):
    """记录死链/失效分享源，进行秒级熔断。"""
    if not source_url:
        return
    source_url = _canonical_source(source_url)
    now_ts = now()
    exp_ts = now_ts + ban_days * 86400
    con = _conn()
    try:
        con.execute(
            "INSERT OR REPLACE INTO dead_sources (source_url, source_type, reason, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (source_url.strip(), source_type, reason[:200], now_ts, exp_ts)
        )
        con.commit()
    except Exception as exc:
        con.rollback()
        _log.error("state write failed: mark_dead_source (%s)", type(exc).__name__)
        raise


def is_dead_source(source_url):
    """检查链接是否处于熔断黑名单中（未过期算死链）。"""
    if not source_url:
        return False
    source_url = _canonical_source(source_url)
    now_ts = now()
    try:
        r = _conn().execute(
            "SELECT 1 FROM dead_sources WHERE source_url=? AND expires_at > ? LIMIT 1",
            (source_url.strip(), now_ts)
        ).fetchone()
        return bool(r)
    except Exception:
        return False


def get_dead_sources_set(source_type=None):
    """批量获取当前有效的死链集合，供内存极速比对。"""
    now_ts = now()
    try:
        if source_type:
            rows = _conn().execute(
                "SELECT source_url FROM dead_sources WHERE source_type=? AND expires_at > ?",
                (source_type, now_ts)
            ).fetchall()
        else:
            rows = _conn().execute(
                "SELECT source_url FROM dead_sources WHERE expires_at > ?",
                (now_ts,)
            ).fetchall()
        return {r["source_url"] for r in rows}
    except Exception:
        return set()


def now():
    return int(time.time())


# ── transfers ─────────────────────────────────────────
def upsert_transfer(cat, title, season, episode, *, _cleanup_due_at=None, _transfer_id=None,
                    _expected=None, _snapshot=False, variant="", **fields):
    """Pin a save transition to the observed row under the SQLite write lock."""
    from .search import strip_invisible
    cat = strip_invisible(cat) or cat
    title = strip_invisible(title) or title
    variant = validate_variant(variant)
    con = _conn()
    allowed = {'status', 'share_url', 'share_pwd', 'pan_type', 'error', 'remote_path', 'file_size', 'save_task_id', 'save_target', 'save_started_at', 'save_file_fid'}
    if not fields.keys() <= allowed:
        raise ValueError('invalid transfer fields')
    if _cleanup_due_at is not None and ((fields.get("status") != "done" and not (_transfer_id is not None and fields.get("status") == "found")) or not fields.get("remote_path")):
        raise ValueError("cleanup scheduling requires a completed transfer and exact path")
    # Serialize SELECT+INSERT across threads and host cron processes.
    # Historical duplicates keep their queue/play references.
    con.execute("BEGIN IMMEDIATE")
    try:
        if _transfer_id is not None:
            row = con.execute(
                "SELECT * FROM transfers WHERE id=? AND cat=? AND title=? AND season=? AND episode=? AND variant=?",
                (_transfer_id, cat, title, season, episode, variant)).fetchone()
            if row is None:
                raise ValueError("transfer id does not match the requested work")
        else:
            row = con.execute(
                "SELECT * FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? AND variant=? "
                "ORDER BY updated_at DESC,id DESC LIMIT 1",
                (cat, title, season, episode, variant)).fetchone()
        if _expected is not None and (dict(row) if row else {}) != dict(_expected):
            from .transfer_runtime import TransferNotReady
            raise TransferNotReady("转存记录已变化，停止写回并保留原提交")
        if row:
            sets = [f"{k}=?" for k in fields] + ['updated_at=?']
            con.execute(f"UPDATE transfers SET {', '.join(sets)} WHERE id=?",
                        (*fields.values(), now(), row['id']))
            tid = row['id']
        else:
            cols = ['cat', 'title', 'season', 'episode', 'variant', 'created_at', 'updated_at', *fields.keys()]
            vals = [cat, title, season, episode, variant, now(), now(), *fields.values()]
            cur = con.execute(f"INSERT INTO transfers ({','.join(cols)}) VALUES ({','.join('?' for _ in vals)})", vals)
            tid = cur.lastrowid
        if _cleanup_due_at is not None:
            _enqueue_cleanup_tx(con, tid, fields["remote_path"], _cleanup_due_at)
        result = dict(get_transfer_by_id(tid)) if _snapshot else tid
        con.commit()
        return result
    except BaseException:
        con.rollback()
        raise


def create_transfer(cat, title, season, episode, *, variant="", share_url="", share_pwd="", status="pending", pan_type="quark"):
    """Create a distinct transfer row for a staged operation such as source replacement."""
    from .search import strip_invisible
    cat = strip_invisible(cat) or cat
    title = strip_invisible(title) or title
    variant = validate_variant(variant)
    if status not in ("pending", "searching", "saving"):
        raise ValueError("invalid initial transfer status")
    timestamp = now()
    from .drives import require_drive_id
    require_drive_id(pan_type, "save")
    con = _conn()
    with con:
        cur = con.execute(
            "INSERT INTO transfers (cat,title,season,episode,variant,share_url,share_pwd,pan_type,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (cat,title,season,episode,variant,share_url,share_pwd,pan_type,status,timestamp,timestamp))
    return cur.lastrowid


def complete_transfer(cat, title, season, episode, remote_path, file_size, due_at, *, variant="", _transfer_id=None, _staged=False, _expected=None):
    """Atomically finish a confirmed save and record its expiry work."""
    return upsert_transfer(
        cat, title, season, episode, status="found" if _staged else "done", remote_path=remote_path,
        file_size=file_size, error=None, save_target=None, save_task_id=None,
        save_started_at=None, save_file_fid=None, _cleanup_due_at=due_at,
        _transfer_id=_transfer_id, variant=variant, _expected=_expected,
    )


def get_transfer(cat, title, season, episode, *, variant=""):
    return _conn().execute(
        "SELECT * FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? AND variant=? "
        "ORDER BY updated_at DESC,id DESC LIMIT 1",
        (cat, title, season, episode, validate_variant(variant))).fetchone()


def get_transfer_by_id(tid):
    return _conn().execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()


def _mapped_folder(cat, title, mapped, path):
    """Compare normalized names, but only return actual components below this category."""
    if not path or not os.path.isabs(path) or os.path.abspath(path) != path:
        return None
    parts = os.path.relpath(path, config.CINEMA2_DIR).split(os.sep)
    if len(parts) < 3 or parts[0] != cat or cat in ("", ".", ".."):
        return None
    core, year = split_title(title)
    mapped_core, mapped_year = split_title(mapped)
    folder_core, folder_year = split_title(parts[1])
    if (core and core.casefold() == mapped_core.casefold() == folder_core.casefold()
            and (not year or year == folder_year)
            and (not mapped_year or mapped_year == folder_year)):
        return parts[1]
    return None


def library_entries(cat, title, season, episode, *, variant=""):
    """Return registered spellings and paths for a single episode and version."""
    rows = _conn().execute(
        "SELECT title,strm_path FROM strm_map WHERE cat=? AND season=? AND episode=? AND variant=? "
        "AND qv_title_core(title)=?",
        (cat, season, episode, validate_variant(variant), _title_core(title)))
    return [(folder, path) for mapped, path in rows
            if (folder := _mapped_folder(cat, title, mapped, path)) is not None]


def library_title(cat, title, season, episode, *, variant=""):
    """Restore the disk spelling or missing year only from an unambiguous mapping."""
    entries = library_entries(cat, title, season, episode, variant=variant)
    names = {folder for folder, _ in entries}
    return next(iter(names)) if len(names) == 1 else title


def find_done_transfer(cat, title, season, episode, *, variant=""):
    """Resolve exact work identity with one query, including legacy mapping years."""
    category = normalize(cat)
    core = _title_core(title)
    requested_year = split_title(title)[1]
    rows = _conn().execute(
        "SELECT t.*, m.strm_path AS identity_strm_path FROM transfers t "
        "LEFT JOIN strm_map m ON m.cat=t.cat AND qv_title_core(m.title)=? "
        "AND m.season=t.season AND m.episode=t.episode AND m.variant=t.variant "
        "AND qv_mapped_folder(t.cat,COALESCE(?,t.title),m.title,m.strm_path) IS NOT NULL "
        "WHERE t.season=? AND t.episode=? AND t.variant=? AND t.status='done' "
        "AND t.remote_path IS NOT NULL AND t.remote_path<>'' "
        "AND qv_title_core(t.title)=? "
        "AND NOT EXISTS (SELECT 1 FROM replacement_commits rc WHERE rc.old_transfer_id=t.id) "
        "ORDER BY t.cat<>?,t.updated_at DESC,t.id DESC",
        (core, None if requested_year else title, season, episode, validate_variant(variant), core, cat))
    for _, group in groupby(rows, key=lambda row: row["id"]):
        matches = list(group)
        row = matches[0]
        row_category = normalize(row["cat"])
        if cat and row_category != category:
            continue
        if not cat and media_kind(row_category, season) != media_kind(category, season):
            continue
        actual_title = row['title']
        requested = title
        actual_year = split_title(actual_title)[1]
        if not actual_year or not requested_year:
            if row_category != category:
                continue
            # An undated side needs the entire set, including other remake years.
            folders = {os.path.relpath(r["identity_strm_path"], config.CINEMA2_DIR).split(os.sep)[1]
                       for r in matches if r["identity_strm_path"]}
            if len(folders) > 1:
                continue
            if folders:
                folder = folders.pop()
                if not actual_year:
                    actual_title = folder
                if not requested_year:
                    requested = folder
        if same_title(requested, actual_title):
            return row
    return None


# ── name_parse_cache（AI 文件名解析缓存）────────────────
def get_name_parse_cache(keys, origin="ai"):
    """批量读取解析缓存。返回 {cache_key: episode_or_None}；未命中不出现在结果中。"""
    if not keys:
        return {}
    con = _conn()
    out = {}
    keys = list(keys)
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        q = ("SELECT cache_key, episode FROM name_parse_cache WHERE origin=? AND cache_key IN (%s)"
             % ",".join("?" * len(chunk)))
        for row in con.execute(q, [origin] + chunk):
            out[row["cache_key"]] = row["episode"]
    return out


def put_name_parse_cache(rows, origin="ai"):
    """批量写入解析缓存。rows = [(cache_key, file_name, season, episode, confidence)]"""
    if not rows:
        return
    con = _conn()
    now = int(time.time())
    con.executemany(
        "INSERT OR REPLACE INTO name_parse_cache "
        "(cache_key,file_name,season,episode,confidence,origin,created_at) VALUES (?,?,?,?,?,?,?)",
        [(k, n, s, ep, c, origin, now) for (k, n, s, ep, c) in rows])
    con.commit()


# ── strm_map ──────────────────────────────────────────
def save_strm_map(cat, title, season, episode, strm_path, *, variant=""):
    con = _conn()
    con.execute(
        "INSERT OR REPLACE INTO strm_map (cat,title,season,episode,strm_path,variant) VALUES (?,?,?,?,?,?)",
        (cat, title, season, episode, strm_path, validate_variant(variant)))
    con.commit()


def remove_strm_maps_below(directory, connection=None):
    con = connection or _conn()
    prefix = os.path.abspath(directory).rstrip(os.sep) + os.sep
    con.execute('DELETE FROM strm_map WHERE substr(strm_path,1,?)=?', (len(prefix), prefix))
    if connection is None:
        con.commit()


def get_strm_path(cat, title, season, episode, *, variant=""):
    row = _conn().execute(
        "SELECT strm_path FROM strm_map WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?",
        (cat, title, season, episode, validate_variant(variant))).fetchone()
    return row["strm_path"] if row else None


# ── plays ─────────────────────────────────────────────
def record_access(transfer_id):
    """Refresh retention on every request; count access sessions, not Range blocks."""
    con = _conn()
    con.execute('BEGIN IMMEDIATE')
    try:
        timestamp = now()
        previous = con.execute('SELECT accessed_at FROM playback_access WHERE transfer_id=?',
                               (transfer_id,)).fetchone()
        if previous is None or timestamp - previous['accessed_at'] >= ACCESS_SESSION_SECONDS:
            con.execute(
                'INSERT INTO plays(cat,title,season,episode,transfer_id,played_at,finished) '
                'SELECT cat,title,season,episode,id,?,0 FROM transfers WHERE id=?',
                (timestamp, transfer_id))
        con.execute('INSERT INTO playback_access(transfer_id,accessed_at) VALUES (?,?) '
                    'ON CONFLICT(transfer_id) DO UPDATE SET accessed_at=MAX(playback_access.accessed_at,excluded.accessed_at)',
                    (transfer_id,timestamp))
        con.commit()
    except BaseException:
        con.rollback()
        raise


ACCESS_GRACE_SECONDS = 6*3600

def recently_accessed(transfer_id, grace_seconds=ACCESS_GRACE_SECONDS):
    return bool(_conn().execute('SELECT 1 FROM playback_access WHERE transfer_id=? AND accessed_at>?',
                               (transfer_id,now()-grace_seconds)).fetchone())


# ── cleanup_queue ─────────────────────────────────────
def enqueue_cleanup(transfer_id, remote_path, due_at):
    con = _conn()
    with con:
        _enqueue_cleanup_tx(con, transfer_id, remote_path, due_at)


def _enqueue_cleanup_tx(connection, transfer_id, remote_path, due_at):
    """Maintain one exact active expiry per transfer, never swap its target."""
    result = connection.execute("""
        INSERT INTO cleanup_queue (transfer_id,remote_path,due_at) VALUES (?,?,?)
        ON CONFLICT(transfer_id) WHERE cleaned=0 DO UPDATE
        SET due_at=MAX(cleanup_queue.due_at,excluded.due_at)
        WHERE cleanup_queue.remote_path=excluded.remote_path
    """, (transfer_id, remote_path, due_at))
    if result.rowcount != 1:
        raise ValueError("active cleanup target differs from the transfer target")


def due_cleanups(limit=50):
    return _conn().execute(
        "SELECT * FROM cleanup_queue WHERE cleaned=0 AND due_at<=? ORDER BY due_at,id LIMIT ?",
        (now(), limit)).fetchall()


def defer_cleanup(queue_id, seconds=86400):
    with _conn() as con:
        con.execute('UPDATE cleanup_queue SET due_at=MAX(due_at,?) WHERE id=? AND cleaned=0',(now()+seconds,queue_id))


def stats():
    con = _conn()
    out = {}
    for s in ("pending", "searching", "found", "saving", "done", "failed", "cleaned"):
        out[s] = con.execute("SELECT COUNT(*) c FROM transfers WHERE status=?", (s,)).fetchone()["c"]
    out["plays"] = con.execute("SELECT COUNT(*) c FROM plays").fetchone()["c"]
    out["playback_access_sessions"] = out["plays"]
    out["cleanup_pending"] = con.execute(
        "SELECT COUNT(*) c FROM cleanup_queue WHERE cleaned=0").fetchone()["c"]
    return out


# ── user_pinned ───────────────────────────────────────
def _pin_title(title):
    # Pins keep the original spelling shown to users, including non-year suffixes.
    return re.sub(r"\s*[(（](?:19|20)\d{2}[)）]\s*$", "", title).strip()


def pin_item(cat, title, reason="preheated"):
    """Record an automatic marker without weakening an existing explicit pin."""
    if not title:
        return
    clean_title = _pin_title(title)
    try:
        with _conn() as con:
            con.execute("""
                INSERT INTO user_pinned (cat,title,reason,pinned_at) VALUES (?,?,?,?)
                ON CONFLICT(cat,title) DO UPDATE SET
                  reason=excluded.reason, pinned_at=excluded.pinned_at
                WHERE user_pinned.reason IN ('preheated','manual_add','played')
                   OR excluded.reason NOT IN ('preheated','manual_add','played')
            """, (cat or "",clean_title,reason,now()))
    except Exception as exc:
        _log.error("state write failed: pin_item (%s)", type(exc).__name__)
        raise


def is_pinned(title, cat=""):
    """检查条目是否处于用户置顶/预热保护状态。"""
    if not title:
        return False
    try:
        sql = "SELECT 1 FROM user_pinned WHERE "
        if cat:
            sql += "cat IN (?, '') AND "
        sql += "qv_pin_matches(title, ?) LIMIT 1"
        return _conn().execute(sql, (cat, title) if cat else (title,)).fetchone() is not None
    except Exception as exc:
        _log.error("protection query failed: is_pinned (%s)", type(exc).__name__)
        raise


def get_all_pinned_titles():
    """Retain explicit pins, including subscriptions coexisting with an older automatic marker."""
    rows = _conn().execute("""
        SELECT p.title FROM user_pinned AS p
        WHERE COALESCE(p.reason,'') NOT IN ('preheated','manual_add','played')
           OR (p.cat,qv_title_core(p.title)) IN (
               SELECT cat,qv_title_core(title) FROM airing_calendar
               WHERE is_user_watching=1 AND next_air_date<>'9999-12-31'
           )
    """)
    return {r['title'].strip() for r in rows if r['title']}


def validate_variant(variant):
    if variant not in ("", "hdr", "sdr", "dubbed", "remux"):
        raise ValueError("unsupported media variant")
    return variant


def _canonical_source(url):
    from .panshare_matrix import canonical_share
    return canonical_share(str(url)) or str(url).strip()


def clear_source_audit(cat, title, season, episode, *, variant=""):
    with _conn() as con:
        con.execute("DELETE FROM source_audits WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?",
                    (cat,title,season,episode,validate_variant(variant)))


def _metadata_row(row):
    data = dict(row)
    try:
        data["metadata"] = json.loads(data.get("metadata_json") or "{}")
    except (ValueError,TypeError,RecursionError):
        data["metadata"] = {}
    return data


def upsert_staging_media(tmdb_id, cat, title, year, media_type, popularity=0, release_date="",
                         status="pending", metadata=None, next_check_at=None, *, preserve_progress=False):
    if media_type not in ("tv","movie") or int(tmdb_id)<=0:
        raise ValueError("invalid staged identity")
    with _conn() as con:
        con.execute("""
            INSERT INTO staging_media(tmdb_id,cat,title,year,media_type,popularity,release_date,
                status,metadata_json,next_check_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(tmdb_id,media_type) DO UPDATE SET
                cat=excluded.cat,title=excluded.title,year=excluded.year,
                popularity=excluded.popularity,release_date=excluded.release_date,
                status=CASE WHEN ? THEN staging_media.status ELSE excluded.status END,
                metadata_json=CASE WHEN ? AND json_valid(staging_media.metadata_json)
                    THEN json_patch(staging_media.metadata_json,excluded.metadata_json)
                    ELSE excluded.metadata_json END,
                next_check_at=CASE WHEN ? THEN staging_media.next_check_at ELSE excluded.next_check_at END,
                updated_at=excluded.updated_at
            """, (int(tmdb_id), cat, title, str(year), media_type, popularity, release_date, status,
                  json.dumps(metadata or {}, ensure_ascii=False),
                  now() if next_check_at is None else int(next_check_at), now(), now(),
                  preserve_progress, preserve_progress, preserve_progress))
    return _metadata_row(_conn().execute("SELECT * FROM staging_media WHERE tmdb_id=? AND media_type=?",(tmdb_id,media_type)).fetchone())


def list_staging_media(due_before=None, limit=100, status="pending"):
    conditions=[]; args=[]
    if status is not None:
        conditions.append("status=?"); args.append(status)
    if due_before is not None:
        conditions.append("next_check_at<=?"); args.append(int(due_before))
    args.append(min(1000,max(1,int(limit))))
    query="SELECT * FROM staging_media"+(" WHERE "+" AND ".join(conditions) if conditions else "")+" ORDER BY next_check_at,popularity DESC LIMIT ?"
    return [_metadata_row(row) for row in _conn().execute(query,args)]


def count_due_staging_media(due_before):
    return _conn().execute("""
        SELECT COUNT(*) FROM staging_media WHERE status='pending' AND next_check_at<=?
    """, (int(due_before),)).fetchone()[0]


def list_due_staging_media(due_before, limit):
    """Alternate user/new releases with oldest due rows, fetching only selected metadata."""
    if limit <= 0:
        return []
    today = dt.date.fromtimestamp(due_before)
    rows = _conn().execute("""
        WITH candidates AS (
            SELECT s.rowid AS id, s.next_check_at, s.retry_count, s.popularity,
                   CASE
                       WHEN (s.media_type='tv' AND EXISTS (
                           SELECT 1 FROM airing_calendar a WHERE a.tmdb_id=s.tmdb_id
                           AND a.is_user_watching=1 AND a.next_air_date<>'9999-12-31'
                       )) OR EXISTS (
                           SELECT 1 FROM user_pinned p WHERE p.cat IN (s.cat,'')
                           AND qv_pin_matches(p.title,s.title)
                       ) THEN 0
                       WHEN s.retry_count<=2 AND
                           (s.release_date BETWEEN :recent AND :today OR s.popularity>=50)
                       THEN 1 ELSE 2
                   END AS priority
            FROM staging_media s WHERE s.status='pending' AND s.next_check_at<=:now
        ), preferred AS (
            SELECT id, ROW_NUMBER() OVER (
                ORDER BY priority, retry_count, popularity DESC, next_check_at, id
            ) AS pos
            FROM candidates WHERE priority<2 ORDER BY pos LIMIT :reserved
        ), oldest AS (
            SELECT rowid AS id, next_check_at FROM staging_media
            WHERE status='pending' AND next_check_at<=:now
              AND rowid NOT IN (SELECT id FROM preferred)
            ORDER BY next_check_at, rowid LIMIT :limit
        ), queue AS (
            SELECT id, 2*pos-1 AS slot FROM preferred
            UNION ALL
            SELECT id, 2*ROW_NUMBER() OVER (ORDER BY next_check_at, id) FROM oldest
            ORDER BY slot LIMIT :limit
        )
        SELECT s.* FROM queue q JOIN staging_media s ON s.rowid=q.id ORDER BY q.slot
    """, {"now": int(due_before), "today": today.isoformat(),
          "recent": (today - dt.timedelta(days=90)).isoformat(),
          "limit": limit, "reserved": (limit + 1) // 2})
    return [_metadata_row(row) for row in rows]


def update_staging_media(tmdb_id, media_type, **fields):
    return _update_metadata("staging_media", {"tmdb_id":tmdb_id,"media_type":media_type},fields,
                            {"cat","title","year","popularity","release_date","retry_count","next_check_at","status","metadata"})

def _calendar_payload(metadata):
    if not isinstance(metadata, dict) or metadata.keys() & {
            'last_attempt_at', 'source_failures', 'retry_after', 'last_issue',
            'refresh_pending', 'preheat_episode'}:
        raise ValueError("invalid calendar metadata")
    # Only a failed inspection can advance this hint. A replacement subscription
    # or a successful check must begin the next search at the top of the list.
    return json.dumps({k: v for k, v in metadata.items() if k != 'source_scan'},
                      ensure_ascii=False, allow_nan=False)


def upsert_airing_calendar(tmdb_id, cat, title, season, next_air_date, typical_air_hour=18,
                           is_user_watching=False, metadata=None, *, insert_only=False,
                           pin_subscription=False):
    """Discovery inserts only. A subscription can replace the schedule but not pending delivery."""
    with _conn() as con:
        con.execute("""
            INSERT INTO airing_calendar(tmdb_id,cat,title,season,next_air_date,typical_air_hour,
                                        is_user_watching,metadata_json,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(tmdb_id,season) DO UPDATE SET
                cat=excluded.cat,title=excluded.title,next_air_date=excluded.next_air_date,
                typical_air_hour=excluded.typical_air_hour,is_user_watching=excluded.is_user_watching,
                metadata_json=excluded.metadata_json,
                retry_after=0,
                last_attempt_at=CASE WHEN excluded.is_user_watching OR cat<>excluded.cat OR title<>excluded.title
                    OR next_air_date<>excluded.next_air_date THEN NULL ELSE last_attempt_at END,
                revision=revision+1, source_failures=0, last_issue=NULL,
                updated_at=excluded.updated_at
            WHERE NOT ?
        """, (tmdb_id,cat,title,season,next_air_date,typical_air_hour,int(is_user_watching),
              _calendar_payload(metadata if metadata is not None else {}),now(),insert_only))
        if pin_subscription and is_user_watching and not insert_only:
            # Keep the previous reason, including manual_add, through the whole subscription.
            con.execute("""
                INSERT INTO user_pinned(cat,title,reason,pinned_at) VALUES (?,?,'subscribed',?)
                ON CONFLICT(cat,title) DO NOTHING
            """, (cat, _pin_title(title), now()))
        return _metadata_row(con.execute(
            "SELECT * FROM airing_calendar WHERE tmdb_id=? AND season=?", (tmdb_id,season)
        ).fetchone())


def watching_seasons():
    rows = _conn().execute("""
        SELECT tmdb_id,cat,title,season,next_air_date,metadata_json FROM airing_calendar
        WHERE is_user_watching=1 AND next_air_date<>'9999-12-31'
        ORDER BY next_air_date,tmdb_id,season
    """)
    return [_metadata_row(row) for row in rows]


def season_subscription(tmdb_id, cat, title, season):
    row = _conn().execute("""
        SELECT title,metadata_json FROM airing_calendar
        WHERE tmdb_id=? AND season=? AND cat=?
          AND is_user_watching=1 AND next_air_date<>'9999-12-31'
    """, (tmdb_id, season, cat)).fetchone()
    return _metadata_row(row) if row and same_title(row["title"], title) else None


def unsubscribe_season(tmdb_id, cat, title, season):
    """Invalidate outstanding chase revisions without deleting delivery or calendar history."""
    with _conn() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("""
            SELECT title FROM airing_calendar WHERE tmdb_id=? AND season=? AND cat=?
        """, (tmdb_id, season, cat)).fetchone()
        if not row or not same_title(row["title"], title):
            raise ValueError("追更作品或季号不匹配")
        changed = con.execute("""
            UPDATE airing_calendar SET is_user_watching=0,revision=revision+1,updated_at=?
            WHERE tmdb_id=? AND season=? AND is_user_watching=1
        """, (now(), tmdb_id, season))
        if not changed.rowcount:
            return
        # The pin is shared by all seasons (and possibly remakes with the same title).
        others = con.execute("""
            SELECT title FROM airing_calendar
            WHERE cat=? AND is_user_watching=1 AND next_air_date<>'9999-12-31'
        """, (cat,))
        if any(_title_core(other["title"]) == _title_core(title) for other in others):
            return
        con.execute("""
            DELETE FROM user_pinned
            WHERE cat=? AND reason='subscribed' AND qv_title_core(title)=?
        """, (cat, _title_core(_pin_title(row["title"]))))


def list_airing_calendar(due_before=None, limit=100, *, fair=False):
    if fair:
        from .season_queue import chase_rows
        return [_metadata_row(row) for row in chase_rows(_conn(), due_before, min(1000, int(limit)), now())]

    limit = min(1000, max(1, int(limit)))
    query="SELECT * FROM airing_calendar"
    args=[]
    if due_before is not None:
        query+=" WHERE next_air_date<>'' AND next_air_date<=?"
        args.append(str(due_before))
    query+=" ORDER BY is_user_watching DESC,next_air_date"
    query+=" LIMIT ?"
    args.append(limit)
    return [_metadata_row(row) for row in _conn().execute(query,args)]


def partial_finished_series(due_before, limit):
    """Select only partly populated, published seasons without an active chase."""
    if limit <= 0:
        return []
    rows = _conn().execute("""
        WITH seasons AS (
            SELECT s.tmdb_id, s.cat, s.title,
                   json_extract(j.value,'$.season_number') AS season,
                   json_extract(j.value,'$.episode_count') AS total
            FROM staging_media s, json_each(
                CASE WHEN json_valid(s.metadata_json) THEN s.metadata_json ELSE '{}' END,
                '$.detail.seasons') j
            WHERE s.media_type='tv' AND s.status='live' AND s.next_check_at<=?
              AND CASE WHEN json_valid(s.metadata_json)
                  THEN json_extract(s.metadata_json,'$.detail.status') IN ('Ended','Canceled') END
              AND CASE WHEN j.type='object' THEN
                  json_type(j.value,'$.season_number')='integer' AND
                  json_type(j.value,'$.episode_count')='integer' END
        ), gaps AS (
            SELECT x.tmdb_id, MIN(x.season) AS partial_season
            FROM seasons x
            WHERE x.season BETWEEN 1 AND 1000 AND x.total BETWEEN 2 AND 500
              AND NOT EXISTS (SELECT 1 FROM airing_calendar a
                  WHERE a.tmdb_id=x.tmdb_id AND a.season=x.season
                    AND a.next_air_date NOT IN ('','9999-12-31'))
              AND (SELECT COUNT(*) FROM strm_map m
                  WHERE m.cat=x.cat AND m.title=x.title AND m.season=x.season
                    AND m.variant='' AND m.episode BETWEEN 1 AND x.total) BETWEEN 1 AND x.total-1
            GROUP BY x.tmdb_id
        )
        SELECT s.*, g.partial_season FROM gaps g JOIN staging_media s
          ON s.tmdb_id=g.tmdb_id AND s.media_type='tv'
        ORDER BY s.next_check_at,s.tmdb_id LIMIT ?
        """, (int(due_before), min(200, int(limit))))
    return [_metadata_row(row) for row in rows]


def upgrade_candidates(after=0, limit=500):
    """Paginate exact saved works by a stable key, independently of audit timestamps."""
    return _conn().execute("""
        SELECT a.*, t.id AS saved_id FROM transfers t JOIN source_audits a
            USING(cat,title,season,episode,variant)
        WHERE t.status='done' AND t.remote_path IS NOT NULL AND t.remote_path<>''
          AND a.has_quark_source=1 AND a.is_4k=0 AND a.check_status IN ('valid_hd','selected_file')
          AND t.id=(SELECT MAX(n.id) FROM transfers n
              WHERE n.status='done' AND n.cat=t.cat AND n.title=t.title
                AND n.season=t.season AND n.episode=t.episode AND n.variant=t.variant)
        ORDER BY (t.id<=?), t.id LIMIT ?
        """, (int(after), int(limit))).fetchall()


def update_airing_calendar(tmdb_id, season, *, attempted_at, revision, next_air_date, metadata):
    """Advance and reset retries only for the exact attempt owning this work."""
    with _conn() as con:
        result = con.execute("""
            UPDATE airing_calendar SET next_air_date=?, metadata_json=?, retry_after=0,
                 source_failures=0, last_issue=NULL, updated_at=?
            WHERE tmdb_id=? AND season=? AND last_attempt_at=?
              AND revision=? AND refresh_pending=0 AND preheat_episode IS NULL
        """, (next_air_date, _calendar_payload(metadata), now(), tmdb_id, season, attempted_at, revision))
        return result.rowcount == 1


def update_airing_delivery(tmdb_id, season, *, attempted_at, revision, **fields):
    if not fields or not fields.keys() <= {"refresh_pending", "preheat_episode"}:
        raise ValueError("invalid airing delivery state")
    updates = {}
    if "refresh_pending" in fields:
        if fields["refresh_pending"] is not None and type(fields["refresh_pending"]) is not bool:
            raise ValueError("invalid refresh delivery state")
        updates["refresh_pending"] = int(fields["refresh_pending"] is True)
    if "preheat_episode" in fields:
        episode = fields["preheat_episode"]
        if episode is not None and (type(episode) is not int or not 0 < episode <= 10000):
            raise ValueError("invalid preheat episode")
        updates["preheat_episode"] = episode
    with _conn() as con:
        result = con.execute(
            "UPDATE airing_calendar SET " + ",".join(f"{key}=?" for key in updates) +
            " WHERE tmdb_id=? AND season=? AND last_attempt_at IS ? AND revision=?",
            [*updates.values(), tmdb_id, season, attempted_at, revision])
        if result.rowcount != 1:
            raise ValueError("airing calendar metadata unavailable")


def record_airing_attempt(row):
    """Claim exactly the selected calendar state before any upstream work."""
    import math
    previous = row["last_attempt_at"]
    attempted_at = max(time.time(), math.nextafter(previous or 0, math.inf))
    with _conn() as con:
        result = con.execute("""
            UPDATE airing_calendar SET last_attempt_at=?,updated_at=?
            WHERE tmdb_id=? AND season=? AND last_attempt_at IS ?
              AND revision=? AND next_air_date=? AND metadata_json=? AND cat=? AND title=?
              AND is_user_watching=? AND retry_after=? AND source_failures=?
              AND refresh_pending=? AND preheat_episode IS ?
              AND CASE WHEN json_valid(metadata_json) THEN json_type(metadata_json)='object' ELSE 0 END
            """, (attempted_at, now(), row['tmdb_id'], row['season'], previous, row['revision'],
                  row['next_air_date'], row['metadata_json'], row['cat'], row['title'],
                  row['is_user_watching'], row['retry_after'], row['source_failures'],
                  row['refresh_pending'], row['preheat_episode']))
    if result.rowcount != 1:
        raise ValueError("airing calendar changed or metadata unavailable")
    return attempted_at


def _update_metadata(table, keys, fields, allowed):
    if not fields or not fields.keys()<=allowed:
        raise ValueError("invalid metadata fields")
    values={("metadata_json" if k=="metadata" else k):(json.dumps(v,ensure_ascii=False) if k=="metadata" else v) for k,v in fields.items()}
    values["updated_at"]=now()
    with _conn() as con:
        con.execute("UPDATE "+table+" SET "+",".join(k+"=?" for k in values)+" WHERE "+" AND ".join(k+"=?" for k in keys),[*values.values(),*keys.values()])
    row=_conn().execute("SELECT * FROM "+table+" WHERE "+" AND ".join(k+"=?" for k in keys),list(keys.values())).fetchone()
    return _metadata_row(row) if row else None


def notification_claim(fingerprint,event,level,dedupe_seconds=21600):
    con=_conn()
    con.execute("BEGIN IMMEDIATE")
    try:
        row=con.execute("SELECT created_at FROM notification_events WHERE fingerprint=?",(fingerprint,)).fetchone()
        if row and row["created_at"]>now()-dedupe_seconds:
            con.rollback(); return False
        con.execute("INSERT OR REPLACE INTO notification_events(fingerprint,event,level,created_at) VALUES(?,?,?,?)",(fingerprint,event,level,now()))
        con.execute("DELETE FROM notification_events WHERE created_at<?",(now()-30*86400,))
        con.commit(); return True
    except BaseException:
        con.rollback(); raise
