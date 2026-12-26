"""Leased storage cleanup. Inventory and scheduling never grant delete authority."""

import re
from dataclasses import dataclass
from urllib.parse import quote
import os
import sys
import time
import sqlite3
from collections import Counter
from contextlib import closing, ExitStack

from .coordination import Busy, maintenance
from . import config
from . import db
from . import strm_manager
from . import work_metadata
from .identity import matches_protection, protection_key, same_title
from .openlist_client import OpenListClient, OpenListError
from .drives import driver_for_row, persisted_drive_id
from .drive_plugins import operation
from .drive_owners import deletion_fid, require as require_owner
from .transfer_runtime import pending_save
from .drive_common import MountedDrive, safe_name

JF_DB = config.JELLYFIN2_DB

VOD_QUOTA_TRIGGER_PCT = 0.85
VOD_QUOTA_TARGET_PCT = 0.70
VOD_MIN_EVICT_BYTES = 200 * 1024 * 1024 * 1024      # 点播不足 200GB 时永不淘汰
# 触发淘汰时，点播最多淘汰到自身体积的 30%（保留 70% 现有资源，防止一次清空）
VOD_KEEP_FLOOR_PCT = 0.70

# 账号容量未知时使用点播目录的独立阈值。
MAX_VOD_BYTES = 2 * 1024 * 1024 * 1024 * 1024       # 2TB (2,199,023,255,552 字节)
TARGET_VOD_BYTES = 1 * 1024 * 1024 * 1024 * 1024    # 1TB (1,099,511,627,776 字节)


def resolve_quotas(max_bytes=None, target_bytes=None):
    """仅查询夸克账号容量。返回 (触发上限, 目标水位, 账号总量, 已用)。

    账号容量查询失败时退化为旧常量，保证行为不劣化。
    """
    try:
        service = driver_for_row({"pan_type": "quark"}, capability="inspect")
        with operation(service):
            total, used = service.drive.capacity()
    except Exception as e:
        print(f"[quota] 账号容量查询失败，退化为固定阈值 {type(e).__name__}", flush=True)
        return (max_bytes or MAX_VOD_BYTES), (target_bytes or TARGET_VOD_BYTES), 0, 0
    if total <= 0:
        return (max_bytes or MAX_VOD_BYTES), (target_bytes or TARGET_VOD_BYTES), 0, 0
    return (max_bytes or int(total * VOD_QUOTA_TRIGGER_PCT),
            target_bytes or int(total * VOD_QUOTA_TARGET_PCT),
            total, used)


def get_protected_titles(database=None):
    """仅返回收藏和未看完的在看片目；已看历史与临时预热由 LRU 管理。"""
    database = database or JF_DB
    protected = set()
    if not os.path.isfile(database):
        raise RuntimeError('Jellyfin 保护数据库缺失或不可访问，停止清理')

    # 1. 查询 jellyfin.db 中已收藏或在看条目（包含电影与剧集，免锁只读）
    try:
        with closing(sqlite3.connect("file:" + quote(str(database), safe="/") + "?mode=ro", uri=True, timeout=2)) as con:
            cur = con.cursor()
            cur.execute("""
                SELECT b.Type, b.Name, b.SeriesName FROM BaseItems b
                JOIN UserData u ON b.Id = u.ItemId
                WHERE u.IsFavorite = 1
                   OR (u.PlaybackPositionTicks > 0 AND COALESCE(u.Played, 0) = 0)
            """)
            for row in cur.fetchall():
                item_type, name, series_name = row
                if not str(name or "").strip() and not str(series_name or "").strip():
                    raise RuntimeError("无法识别受保护作品")
                if str(item_type or '').endswith('.Episode'):
                    if not series_name or not series_name.strip():
                        raise RuntimeError('无法确认受保护剧集的所属作品')
                    protected.add(series_name.strip())
                else:
                    if name:
                        protected.add(name.strip())
                    if series_name:
                        protected.add(series_name.strip())
    except Exception as e:
        raise RuntimeError("无法读取 Jellyfin 保护状态，停止清理") from e

    # 2. Only explicit pins/favorites are permanent. Legacy automatic preheat,
    # portal add and playback markers must not turn retention into an infinite pin.
    try:
        pinned = db.get_all_pinned_titles()
        protected.update(pinned)
    except Exception as e:
        raise RuntimeError("无法读取点播置顶状态，停止清理") from e

    return ProtectedTitles(protected)


class ProtectedTitles(frozenset):
    """Index one protection snapshot once for all files in a cleanup pass."""

    def __init__(self, titles):
        self.years = {}
        for title in self:
            core, year = protection_key(title)
            self.years.setdefault(core, set()).add(year)


def protected_title(title, protected):
    if title in protected:
        return True
    if not isinstance(protected, ProtectedTitles):
        protected = ProtectedTitles(protected)
    return matches_protection(title, protected.years)


MAX_VOD_DISK_ENTRIES = 10000


class QuotaResult(tuple):
    """Preserve the public three-value result while exposing incomplete work."""
    def __new__(cls, evicted, freed, remaining, *, failed=0, deferred=0):
        value = super().__new__(cls, (evicted, freed, remaining))
        value.failed, value.deferred = failed, deferred
        return value


class CleanupCount(int):
    def __new__(cls, count, *, failed=0, deferred=0, released_bytes=0):
        value = super().__new__(cls,count)
        value.released_bytes = released_bytes
        value.failed, value.deferred = failed,deferred
        return value


def get_vod_disk_usage(ol, max_depth=4, max_entries=MAX_VOD_DISK_ENTRIES):
    """Enumerate the entire bounded quota tree or reject the inventory."""
    vod_root = config.QUARK_VOD_ROOT
    items = []
    total_bytes = 0
    visited_entries = 0
    truncated = False

    def validated_entries(path):
        entries = ol.list(path)
        if not isinstance(entries, list):
            raise OpenListError("点播目录响应结构无效，停止配额统计")
        names = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise OpenListError("点播目录条目无效，停止配额统计")
            name, is_dir, size = entry.get("name"), entry.get("is_dir"), entry.get("size")
            if (not safe_name(name) or name in names
                    or type(is_dir) is not bool or type(size) is not int or size < 0):
                raise OpenListError("点播目录字段无效，停止配额统计")
            names.add(name)
        return entries

    def _walk(path, depth, files):
        """递归统计目录字节数，返回 (总字节, 文件数)。超限深/超条目数即截断。"""
        nonlocal visited_entries, truncated
        if depth > max_depth:
            truncated = True
            return 0, 0
        total = 0
        nfiles = 0
        try:
            entries = validated_entries(path)
        except Exception as exc:
            raise OpenListError("点播目录未完整读取，停止配额统计") from exc
        for it in entries:
            visited_entries += 1
            if visited_entries > max_entries:
                truncated = True
                break
            if it.get("is_dir"):
                sub_size, sub_n = _walk(f"{path}/{it['name']}", depth + 1, files)
                total += sub_size
                nfiles += sub_n
            else:
                total += (it.get("size") or 0)
                nfiles += 1
                files.append({'remote_path':f"{path}/{it['name']}", 'size':it['size']})
        return total, nfiles

    for it in validated_entries(vod_root):
        visited_entries += 1
        if visited_entries > max_entries:
            truncated = True
            break
        name = it["name"]
        p = f"{vod_root}/{name}"
        if it.get("is_dir"):
            files = []
            sub_size, nfiles = _walk(p, 1, files)
            items.append({
                "name": name,
                "remote_path": p,
                "size": sub_size,
                "is_dir": True,
                "files": files,
                "file_count": nfiles,
            })
        else:
            sz = it.get("size", 0)
            items.append({
                "name": name,
                "remote_path": p,
                "size": sz,
                "is_dir": False,
                "files": [{'remote_path':p, 'size':sz}],
                "file_count": 1,
            })
        total_bytes += items[-1]["size"]

    if truncated:
        raise OpenListError(
            f"点播目录超过安全统计边界（深度>{max_depth} 或条目>{max_entries}），"
            "拒绝用不完整数据执行配额淘汰"
        )
    return total_bytes, items


def _unresolved_cloud_references(con):
    """All non-done and durable-intent paths constrain every cloud deletion."""
    rows = []
    for row in con.execute("SELECT * FROM transfers"):
        if pending_save(row):
            if not (row["save_target"] or row["remote_path"]):
                raise OpenListError("未决保存意图缺少可核对路径，停止云端删除")
        elif row["status"] in ("done", "cleaned"):
            continue
        rows.append(row)
    return rows


def _overlap(left, right):
    return bool(left and right) and (
        left == right or left.startswith(right + "/") or right.startswith(left + "/"))


def _reference_paths(row, service):
    """Retain raw and canonical aliases when an object's scope is uncertain."""
    values = []
    for field in ("remote_path", "save_target"):
        try:
            value = row[field] or ""
        except (KeyError, IndexError, TypeError):
            continue
        if not value:
            continue
        values.append(str(value).rstrip("/"))
        if persisted_drive_id(row) == service.drive_id:
            values.append(service.paths.write(value).rstrip("/"))
        elif persisted_drive_id(row) == "quark":
            values.append(config.write_path(value).rstrip("/"))
        else:
            try:
                owner = driver_for_row(row, capability="playback")
                values.append(owner.paths.write(value).rstrip("/"))
            except Exception:
                pass
    return values


def _has_unresolved_overlap(remote, references, service):
    root = service.paths.write(remote).rstrip("/")
    return any(_overlap(root, value)
               for row in references for value in _reference_paths(row, service))


def _foreign_overlap(remote, rows, service):
    """Same physical OpenList paths on different drives are ambiguous."""
    root = service.paths.write(remote or "").rstrip("/")
    return any(persisted_drive_id(row) != service.drive_id and
               any(_overlap(root, value) for value in _reference_paths(row, service))
               for row in rows)


def _owned_directory(service, remote, rows, *, max_entries=MAX_VOD_DISK_ENTRIES):
    """A queued directory may only contain the exact registered media leaves.

    Empty directories, auxiliary files, unknown sizes and partial listings are
    insufficient ownership evidence. They remain available for manual review.
    """
    owned = {}
    for row in rows:
        path = service.paths.write(row['remote_path'] or '').rstrip('/')
        size = row['file_size']
        if not path.startswith(remote + '/') or not size or size < 0:
            return False
        try:
            identity = (size, deletion_fid(row, service))
        except Exception:
            return False
        if path in owned and owned[path] != identity:
            return False
        owned[path] = identity
    if len({fid for _, fid in owned.values()}) != len(owned):
        return False
    seen, budget = set(), [0]

    def visit(path, depth):
        if depth > 4:
            return False
        entries = service.list_remote(path)
        if not entries or not _valid_listing(entries):
            return False
        budget[0] += len(entries)
        if budget[0] > max_entries:
            return False
        for entry in entries:
            name, kind, size = entry["name"], entry["is_dir"], entry["size"]
            child = path + '/' + name
            if kind:
                if not visit(child, depth+1):
                    return False
            elif (child not in owned or child in seen or owned[child][0] != size
                  or not owned[child][1] or str(entry.get('fid', '')) != str(owned[child][1])):
                return False
            else:
                seen.add(child)
        return True

    try:
        return bool(owned) and visit(remote,1) and seen == set(owned)
    except Exception:
        return False


def _valid_listing(entries):
    if not isinstance(entries, list):
        return False
    names, ids = set(), set()
    for item in entries:
        if (not isinstance(item, dict) or not safe_name(item.get("name"))
                or item["name"] in names or type(item.get("is_dir")) is not bool
                or type(item.get("size")) is not int or item["size"] < 0):
            return False
        names.add(item["name"])
        if "fid" in item:
            fid = item["fid"]
            if (type(fid) not in (str, int) or not str(fid).strip()
                    or str(fid) == "0" or str(fid) in ids):
                return False
            ids.add(str(fid))
    return True


def _exact_file(service, remote, size, *, listing=None, fid=None):
    """Recheck one exact leaf's type/size immediately before destructive I/O."""
    if type(size) is not int or size <= 0:
        return False
    parent, name = remote.rsplit('/',1)
    try:
        entries = listing(parent) if listing else service.list_remote(parent)
        if not _valid_listing(entries):
            return False
        matches = [entry for entry in entries if entry.get('name') == name]
        return (len(matches) == 1 and matches[0].get('is_dir') is False
                and type(matches[0].get('size')) is int and matches[0]['size'] == size
                and (not fid or str(matches[0].get('fid', '')) == str(fid)))
    except Exception:
        return False


def _registered_leaf(service, remote, rows, *, listing=None):
    """Check every persisted owner against one current native directory snapshot."""
    try:
        fids = {deletion_fid(row, service) for row in rows}
        sizes = {row["file_size"] for row in rows}
        if len(fids) != 1 or not all(fids) or len(sizes) != 1:
            return False
        if any(service.paths.write(row["remote_path"] or dict(row).get("save_target") or "") != remote
               for row in rows):
            return False
        return _exact_file(service, remote, sizes.pop(), listing=listing, fid=fids.pop())
    except Exception:
        return False


def _entry_paths(row):
    """Use identical candidate paths for pending restoration and rollback."""
    work = row["cat"], row["title"], row["season"], row["episode"]
    options = {"variant": dict(row).get("variant") or ""}
    folder = db.library_title(*work, **options)
    disk_work = work[0], folder, *work[2:]
    paths = set(strm_manager._all_strm_paths_by_title(*work[1:], **options))
    paths.update((
        strm_manager.strm_path_for(*disk_work, **options),
        strm_manager._fuzzy_find(*disk_work, **options),
    ))
    paths.update(path for name, path in db.library_entries(*work, **options) if name == folder)
    return sorted(path for path in paths if path and os.path.isfile(path))


def _restore_target(row, path):
    """Require a local, same-category identity and reject contradictory folder metadata."""
    parts = os.path.relpath(path, config.CINEMA2_DIR).split(os.sep)
    if len(parts) < 3 or parts[0] != row["cat"]:
        return None
    cat, title = parts[:2]
    variant = dict(row).get("variant") or ""
    if strm_manager.variant_from_path(path) != variant:
        return None
    if title != row["title"]:
        mapped = db.library_title(cat, row["title"], row["season"], row["episode"], variant=variant)
        if not same_title(title, mapped):
            return None
    other = "movie.nfo" if row["season"] or row["episode"] else "tvshow.nfo"
    if os.path.lexists(os.path.join(config.CINEMA2_DIR, cat, title, other)):
        return None
    meta = work_metadata.metadata(cat, title, row["season"], episode=row["episode"], allow_missing_title=True)
    if meta.issue:
        return None
    return dict(cat=cat, title=title, season=row["season"], episode=row["episode"], variant=variant)


def _live_snapshots(row, service):
    """Capture only local live entries pointing at this exact cloud path."""
    row = dict(row)
    expected = service.paths.write(row.get("remote_path") or row.get("save_target") or "")
    root = os.path.realpath(config.CINEMA2_DIR)
    snapshots = {}
    for path in _entry_paths(row):
        try:
            if os.path.realpath(path) != os.path.abspath(path) or os.path.commonpath(
                    (root, os.path.realpath(path))) != root:
                continue
            content = strm_manager.read_strm(path)
            remote = strm_manager.parse_live_remote_path(content)
            if strm_manager.is_live(content) and remote and service.paths.write(remote) == expected:
                snapshots[path] = content
        except (OSError, ValueError):
            continue
    return snapshots


def _restore_live_snapshots(row, service, remote, snapshots):
    """Restore only this work's own unchanged pending entry and confirmed remote leaf."""
    from .coordination import strm_write_lock
    if not snapshots:
        return
    row = dict(row)
    leaf = service.paths.write(row.get("remote_path") or row.get("save_target") or "")
    if not (leaf == remote or leaf.startswith(remote.rstrip("/") + "/")):
        return
    if dict(db.get_transfer_by_id(row["id"]) or {}) != row or not _registered_leaf(service, leaf, [row]):
        return
    root = os.path.realpath(config.CINEMA2_DIR)
    for path, content in snapshots.items():
        try:
            original = strm_manager.parse_live_remote_path(content)
            if not original or service.paths.write(original) != leaf:
                continue
            with strm_write_lock(path):
                if (os.path.realpath(path) != os.path.abspath(path)
                        or os.path.commonpath((root, os.path.realpath(path))) != root):
                    continue
                current = strm_manager.read_strm(path)
                params = strm_manager.parse_pending_params(current)
                if not params or params != _restore_target(row, path):
                    continue
                strm_manager.write_live(path, content, force=True)
        except Exception:
            # An uncertain remote or a newer STRM must never be overwritten.
            continue


def _exact_cleanup_target(service, remote, affected):
    """Prove a queued leaf or a fully owned directory at the deletion boundary."""
    if all(service.paths.write(row["remote_path"]) == remote for row in affected):
        return _registered_leaf(service, remote, affected)
    parent, name = remote.rsplit("/", 1)
    try:
        entries = service.list_remote(parent)
        if not _valid_listing(entries):
            return False
        matches = [entry for entry in entries if entry["name"] == name]
        return (len(matches) == 1 and matches[0]["is_dir"] is True
                and _owned_directory(service, remote, affected))
    except Exception:
        return False


@dataclass(frozen=True)
class _Deletion:
    """A frozen request. Expand only an explicitly queued directory."""
    remote: str
    anchor: int
    queue_id: int | None = None
    inventory_root: str = ""
    inventory_size: int | None = None
    mismatch: bool = False


@dataclass(frozen=True)
class _Outcome:
    reason: str = ""
    failed: bool = False
    released: int = 0


def _registrations(service, request, protected):
    """Rebuild the exact owner set and all blocking claims from live state."""
    con = db._conn()
    remote = request.remote
    if not service.paths.contains(remote) or service.paths.write(remote) != remote:
        return "invalid_path", []
    if config.VOD_JELLYFIN_ENABLED and not config.RESTORE_STRM_AFTER_CLEAN:
        return "restore_disabled", []
    claims = con.execute("SELECT * FROM transfers WHERE status<>'cleaned' ORDER BY id").fetchall()
    scope = request.inventory_root or remote
    if request.mismatch:
        scope = remote.rsplit("/", 1)[0]
    if (_foreign_overlap(scope, claims, service)
            or _has_unresolved_overlap(scope, _unresolved_cloud_references(con), service)):
        return "overlap", []
    rows = []
    leaves = {}
    for item in claims:
        if item["status"] != "done" or persisted_drive_id(item) != service.drive_id:
            continue
        path = service.paths.write(item["remote_path"] or "")
        if request.mismatch and item["id"] != request.anchor and _overlap(scope, path):
            return "shared_directory", []
        if not _overlap(remote, path):
            continue
        if (not service.paths.contains(path) or path != remote and
                (request.queue_id is None or not path.startswith(remote + "/"))):
            return "overlap", []
        rows.append(dict(item))
        leaves[item["id"]] = path
    if request.anchor not in leaves:
        return "retired", []
    current = request.queue_id is None
    for queue in con.execute("SELECT * FROM cleanup_queue WHERE cleaned=0"):
        path = service.paths.write(queue["remote_path"] or "")
        tid = queue["transfer_id"]
        if tid not in leaves and not _overlap(path, remote):
            continue
        if (tid not in leaves or not service.paths.contains(path)
                or not (leaves[tid] == path or leaves[tid].startswith(path + "/"))):
            return "queue_conflict", []
        if type(queue["due_at"]) is not int or queue["due_at"] > db.now():
            return "extended", []
        if queue["id"] == request.queue_id and tid == request.anchor and path == remote:
            current = True
    if not current:
        return "retired", []
    if any(db.recently_accessed(row["id"]) for row in rows):
        return "recent", []
    if any(protected_title(row["title"], protected) for row in rows):
        return "protected", []
    if request.inventory_size is not None and any(
            row["file_size"] != request.inventory_size for row in rows):
        return "changed", []
    return "", rows


def exclusive_leaf(service, target, row):
    """Explicitly requested retirement must also respect other owners and intents."""
    current = db.get_transfer_by_id(row["id"])
    if not current or dict(current) != dict(row):
        return False
    others = db._conn().execute(
        "SELECT * FROM transfers WHERE status<>'cleaned' AND id<>?", (row["id"],))
    for other in others:
        paths = _reference_paths(other, service)
        if pending_save(other) and not paths:
            return False
        if any(_overlap(target, path) for path in paths):
            return False
    return True


def delete_verified(service, remote, rows):
    """Check the last inventory after local protection checks and pin native IDs."""
    if not rows or not service.paths.contains(remote) or service.paths.write(remote) != remote:
        return False
    options = {}
    if isinstance(service.drive, MountedDrive):
        if not all(service.paths.write(row["remote_path"] or dict(row).get("save_target")) == remote
                   for row in rows):
            return False
        fids = {deletion_fid(row, service) for row in rows}
        if len(fids) != 1 or not all(fids):
            return False
        options["expected_fid"] = fids.pop()
        options["expected_size"] = rows[0]["file_size"]
        options["destination"] = require_owner(rows[0], service).get("destination")
    elif all(row["remote_path"] for row in rows):
        if not _exact_cleanup_target(service, remote, rows):
            return False
    elif not _registered_leaf(service, remote, rows):
        return False
    if any(dict(db.get_transfer_by_id(row["id"]) or {}) != dict(row) for row in rows):
        return False
    for row in rows:
        require_owner(row, service)
    return service.delete_remote(remote, **options) is True


def _release_size(service, rows):
    # Only leaf registrations passed identity verification. Aliases count once.
    return sum({service.paths.write(row["remote_path"]): row["file_size"] for row in rows}.values())


def _commit_cleaned(rows, *, mismatch):
    """Atomically retire exactly the verified registrations and their active queues."""
    con = db._conn()
    con.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            current = db.get_transfer_by_id(row["id"])
            if not current or dict(current) != row:
                raise OpenListError("转存记录已变化，停止清理状态写回")
            error = "[自动巡检] 清除错配文件" if mismatch else row["error"]
            con.execute(
                "UPDATE transfers SET status='cleaned',remote_path=NULL,error=?,updated_at=? WHERE id=?",
                (error, db.now(), row["id"]),
            )
        con.commit()
    except BaseException:
        con.rollback()
        raise


def _delete_registered(service, request, protected, *, dry_run, verbose, inventory=None):
    """Under the library and drive leases, authorize, restore, recheck, delete, commit."""
    reason, rows = _registrations(service, request, protected)
    if reason:
        return _Outcome(reason)
    remote = request.remote
    if not _exact_cleanup_target(service, remote, rows):
        return _Outcome("identity")
    if dry_run:
        if verbose or inventory is not None:
            print(f"  [预演] 已登记目标 {remote}", flush=True)
        return _Outcome()

    snapshots = [(row, _live_snapshots(row, service)) for row in rows]
    removed = False
    try:
        if config.RESTORE_STRM_AFTER_CLEAN:
            for row in rows:
                if not _restore_all(row, verbose=verbose):
                    return _Outcome("restore_failed", failed=True)
        if inventory is not None and not _exact_file(
                service, remote, request.inventory_size,
                listing=lambda path: inventory.list(path, refresh=True)):
            return _Outcome("changed")
        if not _exact_cleanup_target(service, remote, rows):
            return _Outcome("changed")
        reason, current = _registrations(service, request, get_protected_titles())
        if reason or current != rows:
            return _Outcome(reason or "changed")
        if config.RESTORE_STRM_AFTER_CLEAN and not all(
                _restore_all(row, verbose=False, verify_only=True) for row in rows):
            return _Outcome("entry_changed", failed=True)
        try:
            removed = delete_verified(service, remote, rows)
        except Exception:
            return _Outcome("delete_failed", failed=True)
        if not removed:
            return _Outcome("delete_failed", failed=True)
        _commit_cleaned(rows, mismatch=request.mismatch)
        return _Outcome(released=_release_size(service, rows))
    finally:
        if not removed:
            for row, live in snapshots:
                _restore_live_snapshots(row, service, remote, live)


def _quota_candidates(service, items):
    """Map the complete inventory to registrations, then order by the latest use."""
    groups = {}
    for row in db._conn().execute("""
        SELECT t.*, max(coalesce(a.accessed_at,0), coalesce(
            (SELECT max(played_at) FROM plays WHERE transfer_id=t.id),0)) AS last_access
        FROM transfers t LEFT JOIN playback_access a ON a.transfer_id=t.id
        WHERE t.status='done'
    """):
        if persisted_drive_id(row) == service.drive_id:
            groups.setdefault(service.paths.write(row["remote_path"]), []).append(row)
    candidates = []
    seen = set()
    for item in items:
        for leaf in item["files"]:
            remote = leaf["remote_path"]
            group = groups.get(remote)
            if remote in seen:
                raise OpenListError("配额枚举存在重复文件，停止清理")
            seen.add(remote)
            if not group or type(leaf["size"]) is not int or leaf["size"] <= 0:
                continue
            request = _Deletion(remote, group[0]["id"], inventory_root=item["remote_path"],
                                inventory_size=leaf["size"])
            candidates.append((max(row["last_access"] for row in group), request))
    candidates.sort(key=lambda pair: (pair[0], -pair[1].inventory_size))
    return [request for _, request in candidates]


@maintenance
def enforce_vod_quota(ol=None, max_bytes=None, target_bytes=None,
                      dry_run=False, verbose=True):
    """
    按【账号整盘使用率】治理点播存储；若超水位，按 LRU 智能淘汰至目标水位。
    返回 (淘汰数量, 释放字节数, 剩余总字节数)。
    """
    if ol is None:
        ol = OpenListClient()

    # 淘汰上限不得超过点播自身的实际体积（否则会算出无意义的释放量）
    total_bytes, items = get_vod_disk_usage(ol)
    max_bytes, target_bytes, acct_total, acct_used = resolve_quotas(max_bytes, target_bytes)
    gb = 1024 ** 3
    tb = 1024 ** 4

    if verbose:
        if acct_total:
            print(f"[quota] 账号容量 {acct_used / gb:.1f} GB / {acct_total / gb:.1f} GB "
                  f"({acct_used / acct_total * 100:.1f}%)；点播目录占用 {total_bytes / gb:.2f} GB",
                  flush=True)
        else:
            print(f"[quota] 点播目录占用 {total_bytes / gb:.2f} GB / 上限 {max_bytes / tb:.2f} TB",
                  flush=True)

    # 触发条件：整盘使用率超阈值（账号可得时）或点播超过上限（兜底）
    trigger = acct_used >= max_bytes if acct_total else total_bytes > max_bytes

    if not trigger:
        if verbose:
            print("[quota] 使用率在配额水位内，无需执行淘汰。", flush=True)
        return QuotaResult(0, 0, total_bytes)

    # 安全护栏：点播本身很小时不做任何淘汰。
    # 空间被 /视频、/游戏 等非本系统目录占用时，删点播既救不了空间、又会误伤资源。
    if total_bytes <= VOD_MIN_EVICT_BYTES:
        if not dry_run:
            from .operational_events import emit
            emit('quota_cleanup_blocked')
        if verbose:
            print(f"[quota] ⚠️ 使用率超水位，但点播仅占 {total_bytes / gb:.2f} GB "
                  f"(低于 {VOD_MIN_EVICT_BYTES / gb:.0f}GB 淘汰底线)，不执行淘汰。"
                  f"请检查 /视频、/游戏 等非点播目录的占用。", flush=True)
        return QuotaResult(0, 0, total_bytes, deferred=1)

    max_evict = total_bytes - int(total_bytes * VOD_KEEP_FLOOR_PCT) if acct_total else total_bytes
    excess = (acct_used if acct_total else total_bytes) - target_bytes
    goal = min(max(0, excess), max_evict)
    protected = get_protected_titles()
    service = driver_for_row({"pan_type": "quark"}, ol, capability="remove")
    evicted = failed = released = planned = 0
    with operation(service):
        for request in _quota_candidates(service, items):
            if planned >= goal:
                break
            size = request.inventory_size
            if size > max(goal * 2, VOD_MIN_EVICT_BYTES) or size > max_evict - planned:
                continue
            result = _delete_registered(service, request, protected, dry_run=dry_run,
                                        verbose=verbose, inventory=ol)
            if result.reason:
                failed += int(result.failed)
                continue
            planned += size
            released += result.released
            evicted += 1
    if not dry_run and released < goal:
        from .operational_events import emit
        emit("quota_cleanup_blocked")
    return QuotaResult(evicted, released, total_bytes - released,
                       failed=failed, deferred=int(planned < goal))


class ExpiryResult(tuple):
    """Expiration counts with confirmed, de-duplicated registered bytes."""
    def __new__(cls, ok, failed, skipped, released_bytes, reasons):
        result = super().__new__(cls, (ok, failed, skipped))
        result.released_bytes = released_bytes
        result.reasons = reasons
        return result


@maintenance
def run_cleanup(dry_run=False, verbose=True):
    """Expire exact objects using the drive recorded by their transfer."""
    ol = OpenListClient()
    protected = get_protected_titles()
    ok = failed = skipped = released = 0
    reasons = Counter()
    attempted = set()
    # Process enclosing directories before their registered children, even
    # when a leaf queue has an earlier deadline. Never retry a failed subtree.
    for queue in sorted(db.due_cleanups(limit=100), key=lambda item: item["remote_path"].count("/")):
        tid = queue["transfer_id"]
        row = db.get_transfer_by_id(tid)
        if not row or row["status"] != "done":
            reasons["retired"] += 1
            skipped += 1
            if not dry_run:
                if not row or row["status"] == "cleaned":
                    with db._conn() as con:
                        con.execute("UPDATE cleanup_queue SET cleaned=1 WHERE id=? AND cleaned=0", (queue["id"],))
                else:
                    db.defer_cleanup(queue["id"], seconds=3600)
            continue
        with ExitStack() as runtime:
            try:
                service = driver_for_row(row, ol, capability="remove")
                runtime.enter_context(operation(service))
            except Exception:
                reasons["drive_unavailable"] += 1
                skipped += 1
                if not dry_run:
                    db.defer_cleanup(queue["id"], seconds=3600)
                continue
            remote = service.paths.write(queue["remote_path"])
            if any(drive == service.drive_id and _overlap(remote, prior)
                   for drive, prior in attempted):
                reasons["duplicate"] += 1
                skipped += 1
                continue
            attempted.add((service.drive_id, remote))
            request = _Deletion(remote, tid, queue_id=queue["id"])
            result = _delete_registered(service, request, protected, dry_run=dry_run, verbose=verbose)
            if not result.reason:
                ok += 1
                released += result.released
                continue
            reasons[result.reason] += 1
            if result.failed:
                failed += 1
            else:
                skipped += 1
                if not dry_run and result.reason in {"protected", "recent", "identity"}:
                    db.defer_cleanup(queue["id"])
                elif not dry_run and result.reason in {
                    "retired", "queue_conflict", "invalid_path", "overlap",
                    "restore_disabled", "shared_directory",
                }:
                    db.defer_cleanup(queue["id"], seconds=3600)
    return ExpiryResult(ok, failed, skipped, released, dict(reasons))


def _restore_all(tr, verbose=True, *, verify_only=False):
    """本次 remote 对应的 STRM 全部恢复才返回 True；其他源的文件不动。"""
    season, episode = tr["season"], tr["episode"]
    variant = dict(tr).get("variant") or ""
    opts = {"variant": variant} if variant else {}
    try:
        service = driver_for_row(tr, capability="playback")
        expected = service.paths.write(tr["remote_path"] or dict(tr).get("save_target") or "")
        if not service.paths.contains(expected):
            return False
        if _foreign_overlap(expected, db._conn().execute(
                "SELECT * FROM transfers WHERE status<>'cleaned'").fetchall(), service):
            return False
    except Exception:
        return False

    failed = False
    matched = False
    for q in _entry_paths(tr):
        try:
            if (os.path.realpath(q) != os.path.abspath(q)
                    or os.path.commonpath((os.path.realpath(config.CINEMA2_DIR), os.path.realpath(q)))
                    != os.path.realpath(config.CINEMA2_DIR)):
                return False
            current = strm_manager.read_strm(q)
            current_remote = strm_manager.parse_live_remote_path(current)
            if current_remote and service.paths.write(current_remote) != expected:
                continue
            if strm_manager.is_live(current) and not current_remote:
                failed = True
                continue
            expected_params = _restore_target(tr, q)
            if not expected_params:
                if current_remote:
                    return False
                continue
            if verify_only and current_remote:
                return False
            if not current_remote and strm_manager.parse_pending_params(current) != expected_params:
                return False
            matched = True
            if verify_only:
                continue
            from .coordination import strm_write_lock
            with strm_write_lock(q):
                if strm_manager.read_strm(q) != current:
                    return False
                changed = strm_manager.restore_pending(
                    q, expected_params["cat"], expected_params["title"], season, episode, **opts)
            if strm_manager.parse_pending_params(strm_manager.read_strm(q)) != expected_params:
                failed = True
            if changed and verbose:
                print(f"  [已还原占位] {q}", flush=True)
        except Exception as e:
            failed = True
            if verbose:
                print(f"  [警告] 还原失败 {q}: {e}", flush=True)
    return not failed and (matched or not config.VOD_JELLYFIN_ENABLED)


@maintenance
def clean_mismatched_short_dramas(dry_run=False, verbose=True):
    """Classify movie mismatches without ever expanding deletion to the package."""
    ol = OpenListClient()
    protected = get_protected_titles()
    cleaned = failed = deferred = released = 0
    movies = db._conn().execute(
        "SELECT * FROM transfers WHERE season=0 AND episode=0 AND status='done' AND remote_path IS NOT NULL"
    ).fetchall()
    for row in movies:
        with ExitStack() as runtime:
            try:
                service = driver_for_row(row, ol, capability="remove")
                runtime.enter_context(operation(service))
                remote = service.paths.write(row["remote_path"])
                if not service.paths.contains(remote):
                    deferred += 1
                    continue
                parent = remote.rsplit("/", 1)[0]
                if not service.paths.contains(parent):
                    continue
                if not re.search(r"\d+\s*集|短剧", remote):
                    entries = service.list_remote(parent)
                    if not _valid_listing(entries):
                        deferred += 1
                        continue
                    videos = [item["name"] for item in entries if not item["is_dir"]
                              and item["name"].lower().endswith((".mp4", ".mkv", ".ts"))]
                    if len(videos) < 5 or not all(
                            re.search(r"(?i)S\d+E\d+|第\d+集", name) for name in videos):
                        continue
            except Exception:
                deferred += 1
                continue
            request = _Deletion(remote, row["id"], mismatch=True)
            result = _delete_registered(service, request, protected, dry_run=dry_run, verbose=verbose)
            if result.failed:
                failed += 1
            elif result.reason:
                deferred += 1
            else:
                cleaned += 1
                released += result.released
    return CleanupCount(cleaned, failed=failed, deferred=deferred, released_bytes=released)


MAINTENANCE_LOCK_WAIT = 3600


def _wait_maintenance_lock(stream, timeout=MAINTENANCE_LOCK_WAIT, interval=15):
    """Wait for the daily scan without running overlapping maintenance."""
    import fcntl
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if not announced:
                print('[cleanup] 其他维护任务未完成，等待维护锁（最多 %ss）' % timeout, flush=True)
                announced = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(interval, remaining))


def main():
    import sys
    import fcntl
    dry = "--dry-run" in sys.argv
    # Preserve the historical quota-only flag unless expiry is explicitly added.
    enforce_quota_only = "--enforce-quota" in sys.argv and "--with-expiry" not in sys.argv

    lock_path = os.path.join(config.DATA_DIR, "vod_maintenance.lock")
    os.makedirs(config.DATA_DIR, exist_ok=True)
    lock_fp = open(lock_path, "a+")
    try:
        if not dry and not _wait_maintenance_lock(lock_fp):
            print('[cleanup] 等待维护锁超时，本次清理未执行', flush=True)
            return 75
        print(f"[cleanup] 开始 {'预演' if dry else '执行'} @ {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
        ol = OpenListClient()

        # 1. 自动巡检并清理误匹配的短剧大包（防止占用网盘配额）
        clean_mismatched_short_dramas(dry_run=dry, verbose=True)

        # 2. 执行账号容量配额检测与 LRU 智能淘汰
        enforce_vod_quota(ol=ol, dry_run=dry, verbose=True)

        # Jellyfin images are maintained by the daily job after a confirmed scan.
        fail = 0
        if not enforce_quota_only:
            ok, fail, skip = run_cleanup(dry_run=dry)
            print(f"[cleanup] 到期清理完成: 成功 {ok} 失败 {fail} 跳过 {skip}", flush=True)
        print('[cleanup] 本轮结束: %s; scope=%s' % (
            'partial' if fail else 'finished', 'quota_and_mismatch' if enforce_quota_only else 'with_expiry'), flush=True)
        return 1 if fail else 0
    except Busy:
        print('[cleanup] 片库繁忙或播放状态不可确认，本轮维护未完成', flush=True)
        return 75
    finally:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_UN)
            lock_fp.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
