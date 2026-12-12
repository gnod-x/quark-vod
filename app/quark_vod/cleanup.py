
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
夸克网盘点播资源定时清理与账号容量自适应配额治理引擎
========================================================================
核心机制：
  1. 账号容量自适应配额：每日查询账号真实容量，整盘使用率超 85% 时按 LRU 淘汰至 70%。
     点播低于 200GB 时永不淘汰（避免因 /视频、/游戏 等其它目录占满而误删点播资源）。
  2. LRU 智能淘汰排序：
     - 永久保护：Jellyfin 收藏、未看完进度、显式用户置顶；近 6 小时访问另有临时保护。
     - 其他候选按最后访问时间由旧到新淘汰；从未访问优先，访问时间相同则大目录优先。
     - 已看历史和自动预热/入库/播放标记不构成永久保护。
  3. 后端确认删除：仅处理身份与引用可确认的云端对象，不假设回收站语义。
  4. 虚拟解耦与 strm 还原：先原子还原对应 .strm 为 pending，再删除云端视频，
     保留本地高清海报与 NFO 元数据，用户随时可二次点击秒级转存。
  5. 到期常规清理：原有 7 天未重播到期清理任务（KEEP_DAYS 机制）。
"""

import os
import sys
import time
import sqlite3
import stat
from contextlib import closing

from .coordination import Busy, maintenance
from . import config
from . import db
from . import strm_manager
from .openlist_client import OpenListClient, OpenListError
from .drives import driver_for_row
from contextlib import ExitStack
from .drive_plugins import operation

JF_DB = config.JELLYFIN2_DB

# ── 配额水位（2026-11-13 改为按账号容量动态推导）──────────────
#
# 旧实现硬编码 2TB / 1TB，与账号真实容量脱钩。实测：
#   账号总容量 6TB、已用 3541GB（57.6%），而 /夸克/点播 仅占 4.7GB。
#   由于点播永远到不了 2TB，配额淘汰形同虚设；即便触发，从 2TB 清到 1TB
#   对 6TB 账号也是过度清理（用户可能正需要这些资源）。
#
# 现改为「按整盘使用率」治理，而非按点播绝对体积：
#   整盘使用率 >= VOD_QUOTA_TRIGGER_PCT(85%)  → 淘汰点播至 VOD_QUOTA_TARGET_PCT(70%)
#   同时保留绝对下限保护：点播低于 VOD_MIN_EVICT_BYTES 时不做任何淘汰，
#   避免因其它目录（视频/游戏等）占满空间而误删用户正在看的点播资源。
VOD_QUOTA_TRIGGER_PCT = 0.85
VOD_QUOTA_TARGET_PCT = 0.70
VOD_MIN_EVICT_BYTES = 200 * 1024 * 1024 * 1024      # 点播不足 200GB 时永不淘汰
# 触发淘汰时，点播最多淘汰到自身体积的 30%（保留 70% 现有资源，防止一次清空）
VOD_KEEP_FLOOR_PCT = 0.70

# 兼容旧引用：作为「账号容量未知」时的兜底阈值
MAX_VOD_BYTES = 2 * 1024 * 1024 * 1024 * 1024       # 2TB (2,199,023,255,552 字节)
TARGET_VOD_BYTES = 1 * 1024 * 1024 * 1024 * 1024    # 1TB (1,099,511,627,776 字节)
PROTECTED_CATEGORIES = set()  # 港台经典不设免死保护，所有专区均受配额与淘汰治理


def resolve_quotas(max_bytes=None, target_bytes=None):
    """仅查询夸克账号容量。返回 (触发上限, 目标水位, 账号总量, 已用)。

    账号容量查询失败时退化为旧常量，保证行为不劣化。
    """
    try:
        from .drive_plugins import operation
        service = driver_for_row({"pan_type": "quark"}, capability="inspect")
        with operation(service):
            d = service._request(
                "https://drive.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc", method="GET").get("data", {})
        total = int(d.get("total_capacity") or 0)
        used = int(d.get("use_capacity") or 0)
    except Exception as e:
        print(f"[quota] 账号容量查询失败，退化为固定阈值: {e}", flush=True)
        return (max_bytes or MAX_VOD_BYTES), (target_bytes or TARGET_VOD_BYTES), 0, 0
    if total <= 0:
        return (max_bytes or MAX_VOD_BYTES), (target_bytes or TARGET_VOD_BYTES), 0, 0
    return (max_bytes or int(total * VOD_QUOTA_TRIGGER_PCT),
            target_bytes or int(total * VOD_QUOTA_TARGET_PCT),
            total, used)


def get_protected_titles():
    """仅返回收藏和未看完的在看片目；已看历史与临时预热由 LRU 管理。"""
    from contextlib import closing
    protected = set()
    if not os.path.isfile(JF_DB):
        raise RuntimeError('Jellyfin 保护数据库缺失或不可访问，停止清理')

    # 1. 查询 jellyfin.db 中已收藏或在看条目（包含电影与剧集，免锁只读）
    try:
        with closing(sqlite3.connect(f"file:{JF_DB}?mode=ro", uri=True, timeout=2)) as con:
            cur = con.cursor()
            cur.execute("""
                SELECT b.Type, b.Name, b.SeriesName FROM BaseItems b
                JOIN UserData u ON b.Id = u.ItemId
                WHERE u.IsFavorite = 1
                   OR (u.PlaybackPositionTicks > 0 AND COALESCE(u.Played, 0) = 0)
            """)
            for row in cur.fetchall():
                item_type, name, series_name = row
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

    return protected


def protected_title(title, protected):
    from .identity import split_title
    return title in protected or split_title(title)[0] in protected


MAX_VOD_DISK_ENTRIES = 10000


class QuotaResult(tuple):
    """Preserve the public three-value result while exposing incomplete work."""
    def __new__(cls, evicted, freed, remaining, *, failed=0, deferred=0):
        value = super().__new__(cls, (evicted, freed, remaining))
        value.failed, value.deferred = failed, deferred
        return value


class CleanupCount(int):
    def __new__(cls, count, *, failed=0, deferred=0):
        value = super().__new__(cls,count)
        value.failed, value.deferred = failed,deferred
        return value


def get_vod_disk_usage(ol, max_depth=4, max_entries=MAX_VOD_DISK_ENTRIES):
    """统计 /夸克/点播 目录下所有影视目录及文件的实际字节占用。

    2026-10-20 修复（网盘爆满 500GB 无感知）：原实现只展开【一层】子目录。
    第三方 4K 大包普遍是三层结构（`分享根 → 片名目录 → 集数区间目录 → 视频文件`），
    视频文件全在第二层，导致占用被严重低估——实测现行算法 1929 GB，
    递归后 2496 GB（低估 30%），配额检测因此判定"容量在限制内"从不淘汰，
    最终网盘仅剩 1.83 GB，任何 4K 转存必失败（save_as_top_fids: []）。

    与铁律十六（转存验票必须递归展开子目录）同一模式：那次修的是验票层，
    这次修的是配额层。限深 4 层、限 10,000 项，兼顾准确度与夸克 API 风控。
    """
    vod_root = config.QUARK_VOD_ROOT  # /夸克/点播
    items = []
    total_bytes = 0
    visited_entries = 0
    truncated = False

    def validated_entries(path):
        entries = ol.list(path)
        if not isinstance(entries, list):
            raise OpenListError("点播目录响应结构无效，停止配额统计")
        for entry in entries:
            if not isinstance(entry, dict):
                raise OpenListError("点播目录条目无效，停止配额统计")
            name, is_dir, size = entry.get("name"), entry.get("is_dir"), entry.get("size")
            if (not isinstance(name, str) or not name or name in (".", "..")
                    or "/" in name or "\\" in name or chr(0) in name
                    or type(is_dir) is not bool or type(size) is not int or size < 0):
                raise OpenListError("点播目录字段无效，停止配额统计")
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
    rows = con.execute(
        "SELECT * FROM transfers WHERE status<>'done' OR save_target IS NOT NULL "
        "OR save_task_id IS NOT NULL OR save_started_at IS NOT NULL "
        "OR save_file_fid IS NOT NULL").fetchall()
    for row in rows:
        if ((row["save_target"] or row["save_task_id"] or row["save_started_at"]
             or row["save_file_fid"] or row["status"] == "saving")
                and not (row["save_target"] or row["remote_path"])):
            raise OpenListError("未决保存意图缺少可核对路径，停止云端删除")
    return rows


def _drive_id(row):
    try:
        value = row["pan_type"]
    except (KeyError, IndexError, TypeError):
        value = None
    return str(value or "quark")


def _overlap(left, right):
    return bool(left and right) and (
        left == right or left.startswith(right + "/") or right.startswith(left + "/"))


def _reference_paths(row, service=None):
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
        if service is not None and _drive_id(row) == service.drive_id:
            values.append(service.paths.write(value).rstrip("/"))
        elif _drive_id(row) == "quark":
            values.append(config.write_path(value).rstrip("/"))
        else:
            try:
                owner = driver_for_row(row, capability="playback")
                values.append(owner.paths.write(value).rstrip("/"))
            except Exception:
                pass
    return values


def _has_unresolved_overlap(remote, references, service=None):
    root = (service.paths.write(remote) if service is not None
            else config.write_path(remote or "")).rstrip("/")
    return any(_overlap(root, value)
               for row in references for value in _reference_paths(row, service))


def _foreign_overlap(remote, rows, service):
    """Same physical OpenList paths on different drives are ambiguous."""
    root = service.paths.write(remote or "").rstrip("/")
    return any(_drive_id(row) != service.drive_id and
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
        if path in owned and owned[path] != size:
            return False
        owned[path] = size
    seen, budget = set(), [0]

    def visit(path, depth):
        if depth > 4:
            return False
        entries = service.list_remote(path)
        if not isinstance(entries, list) or not entries:
            return False
        names = set()
        for entry in entries:
            budget[0] += 1
            if not isinstance(entry, dict) or budget[0] > max_entries:
                return False
            name, kind, size = entry.get('name'), entry.get('is_dir'), entry.get('size')
            if (not isinstance(name,str) or not name or name in ('.','..') or name in names
                    or any(c in name for c in ('/', '\\', '\x00'))
                    or type(kind) is not bool or type(size) is not int or size < 0):
                return False
            names.add(name)
            child = path + '/' + name
            if kind:
                if not visit(child, depth+1):
                    return False
            elif owned.get(child) != size or child in seen:
                return False
            else:
                seen.add(child)
        return True

    try:
        return bool(owned) and visit(remote,1) and seen == set(owned)
    except Exception:
        return False


def _exact_file(service, remote, size, *, listing=None, fid=None):
    """Recheck one exact leaf's type/size immediately before destructive I/O."""
    if type(size) is not int or size <= 0:
        return False
    parent, name = remote.rsplit('/',1)
    try:
        entries = listing(parent) if listing else service.list_remote(parent)
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            return False
        matches = [entry for entry in entries if entry.get('name') == name]
        return (len(matches) == 1 and matches[0].get('is_dir') is False
                and type(matches[0].get('size')) is int and matches[0]['size'] == size
                and (not fid or str(matches[0].get('fid', '')) == str(fid)))
    except Exception:
        return False


def _exact_cleanup_target(service, remote, affected):
    """Prove a queued leaf or a fully owned directory at the deletion boundary."""
    parent,name=remote.rsplit('/',1)
    try:
        matches=[entry for entry in service.list_remote(parent) if entry.get('name')==name]
    except Exception:
        return False
    if len(matches)!=1:
        return False
    entry=matches[0]
    if entry.get('is_dir') is False:
        return (all(service.paths.write(item['remote_path'] or '').rstrip('/')==remote
                    and item['file_size']==entry.get('size') and entry.get('size',0)>0
                    for item in affected))
    if entry.get('is_dir') is True:
        return _owned_directory(service,remote,affected)
    return False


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

    # 淘汰量按「点播自身能释放多少」推导，不能直接拿整盘目标水位相减。
    #
    # 2026-11-13 实测缺陷：target_bytes 源自整盘容量（6TB×70%），而点播可能只有
    # 几百 GB，两者相减会得到负数（实测输出「释放至少 -3500.80 GB」）。
    # 正确口径：
    #   ① 整盘需要腾出的量 = 整盘used - 目标水位；
    #   ② 点播最多能腾出 = 点播体积 - 保留线(VOD_KEEP_FLOOR_PCT 的点播体积)；
    #   ③ 实际淘汰量 = min(①, ②)，且不超过全部可淘汰候选之和。
    if acct_total:
        need_total = max(0, acct_used - target_bytes)
        # 点播保留线：只淘汰多余的部分，至少保留 70% 的现有资源兜底
        keep_floor = int(total_bytes * VOD_KEEP_FLOOR_PCT)
        max_evict = max(0, total_bytes - keep_floor)
        evict_goal = min(need_total, max_evict)
    else:
        evict_goal = max(0, total_bytes - target_bytes)

    excess_gb = evict_goal / gb
    print(f"[quota] ⚠️ 使用率超过水位！准备淘汰点播释放最多 {excess_gb:.2f} GB "
          f"(整盘需腾出 {max(0, acct_used - target_bytes) / gb:.2f} GB)...", flush=True)

    protected_titles = get_protected_titles()

    # 读取 transfers 表中所有 done 的记录
    con = db._conn()
    cur = con.cursor()
    cur.execute("SELECT * FROM transfers WHERE status='done'")
    done_transfers = cur.fetchall()
    all_transfers = con.execute("SELECT * FROM transfers WHERE status<>'cleaned'").fetchall()
    quota_service = driver_for_row({"pan_type": "quark"}, ol, capability="remove")
    # A complete directory deletion must account for every nonterminal intent,
    # not only the done rows used to form eviction candidates.
    unresolved = _unresolved_cloud_references(con)

    # 2026-10-20 修复（淘汰后残留 151 条死链）：原实现按目录名匹配到
    # 【第一条】done 记录就 break，淘汰时只还原这一条的 strm、只把这一条
    # 标 cleaned。而一部剧通常有 33~47 条 done 记录（每集一条），其余记录
    # 仍是 done、strm 仍指向已删直链 → 客户端拿到 500 死链且永不恢复
    # （《墨雨云间》39 集、太平年 47 集实测）。
    # 现按 (cat, title) 聚合该影片的【全部】done 记录，淘汰时统一还原 + 作废。
    by_title = {}
    for tr in done_transfers:
        if _drive_id(tr) == "quark":
            by_title.setdefault((tr["cat"], tr["title"]), []).append(tr)

    # 建立目录/路径到 transfer 记录的映射
    candidates = []
    for item in items:
        if _foreign_overlap(item["remote_path"], all_transfers, quota_service):
            continue
        if _has_unresolved_overlap(item["remote_path"], unresolved, quota_service):
            continue
        # Delete only exact registered leaves. A directory prefix, naming
        # convention or one owned video cannot authorize its unknown siblings.
        for leaf in item['files']:
            remote = leaf['remote_path']
            matched_group = [tr for trs in by_title.values() for tr in trs
                             if config.write_path(tr['remote_path'] or '') == remote]
            if not matched_group or any(not tr['file_size'] or tr['file_size'] != leaf['size']
                                        for tr in matched_group):
                continue
            from .drive_owners import require as require_owner
            try:
                for tr in matched_group:
                    require_owner(tr, quota_service)
            except Exception:
                continue
            candidates.append({'item':leaf, 'matched_group':matched_group,
                               'matched_tr':matched_group[0], 'title':matched_group[0]['title'],
                               'cat':matched_group[0]['cat'], 'size':leaf['size']})

    eligible = []
    for candidate in candidates:
        matched_group = candidate['matched_group']
        matched_tr = matched_group[0]
        cat = matched_tr["cat"] if matched_tr else ""
        title = matched_tr["title"]

        # 检查是否受白名单保护（除用户收藏外，其他均不设永久保护）
        is_protected = False
        if cat in PROTECTED_CATEGORIES:
            is_protected = True
        elif protected_title(title, protected_titles) or any(protected_title(tr["title"], protected_titles) for tr in matched_group):
            is_protected = True

        if any(db.recently_accessed(tr['id']) for tr in matched_group):
            is_protected = True
        if is_protected:
            if verbose:
                print(f"  [白名单保护] {title}（用户已收藏，豁免淘汰）", flush=True)
            continue

        # playback_access is the active signal written by real playback routes.
        # The legacy plays table may be empty and is used only as a fallback timestamp.
        transfer_ids = [tr["id"] for tr in matched_group]
        placeholders = ",".join("?" for _ in transfer_ids)
        access = con.execute(
            f"SELECT MAX(accessed_at) AS at FROM playback_access WHERE transfer_id IN ({placeholders})",
            transfer_ids).fetchone()
        legacy_play = con.execute(
            f"SELECT MAX(played_at) AS at FROM plays WHERE transfer_id IN ({placeholders})",
            transfer_ids).fetchone()
        last_accessed = max(access["at"] or 0, legacy_play["at"] or 0)

        candidate['last_accessed'] = last_accessed
        eligible.append(candidate)

    # Least recently accessed entries go first; completed history is not a hard pin.
    eligible.sort(key=lambda x: (x["last_accessed"], -x["size"]))

    evicted_cnt = 0
    freed_bytes = 0
    failed = 0

    per_item_cap = max(evict_goal * 2, VOD_MIN_EVICT_BYTES)

    for cand in eligible:
        # 按「本次淘汰目标」判断，而不是拿点播体积去比整盘目标水位（见上方推导）
        if freed_bytes >= evict_goal:
            break

        item = cand["item"]
        remote = item["remote_path"]
        sz = item["size"]
        title = cand["title"]

        # A leaf is indivisible; cap both a single file and the total eviction
        # budget so even the final file cannot cross the keep-at-least-70% floor.
        if sz > per_item_cap or (acct_total and sz > max_evict - freed_bytes):
            if verbose:
                print(f"  [跳过] {title} ({sz / gb:.1f}GB，超过单文件或剩余淘汰预算)",
                      flush=True)
            continue

        if dry_run:
            print(f"  [配额预演] 将删除已登记文件: {remote} ({title}, 释放 {sz / gb:.2f} GB)", flush=True)
            total_bytes -= sz
            freed_bytes += sz
            evicted_cnt += 1
            continue

        matched_group = cand.get("matched_group") or ([cand["matched_tr"]] if cand["matched_tr"] else [])
        restored_ids = [] if config.RESTORE_STRM_AFTER_CLEAN else [tr['id'] for tr in matched_group]
        if config.RESTORE_STRM_AFTER_CLEAN:
            for tr in matched_group:
                if _restore_all(tr, verbose=verbose):
                    restored_ids.append(tr["id"])
            if len(restored_ids) != len(matched_group):
                failed += 1
                if verbose:
                    print("  [跳过] STRM 未全部恢复，保留远端资源和 DB 状态", flush=True)
                continue

        # STRM restoration may take time. Re-enumerate after it, immediately
        # before deletion, to catch changed type/size or new siblings.
        if not _exact_file(quota_service,remote,sz,
                           listing=lambda parent: ol.list(parent,refresh=True)):
            continue

        removed = True
        try:
            with operation(quota_service):
                if not quota_service.delete_remote(remote):
                    raise OpenListError("存储后端未确认删除")
            print(f"  [后端已确认删除] {remote} ({title}, 释放 {sz / gb:.2f} GB)", flush=True)
        except Exception as e:
            removed = False
            failed += 1
            print(f"  [删除异常] {remote}: {e}（仍将还原 strm 状态）", flush=True)

        # Invalidate only the records referencing this confirmed deleted leaf.
        if matched_group:
            try:
                if removed and restored_ids:
                    con.execute(
                        f"UPDATE transfers SET status='cleaned', remote_path=NULL, updated_at=? "
                        f"WHERE id IN ({','.join('?' * len(restored_ids))})",
                        [db.now(), *restored_ids])
                    con.commit()
                    if verbose:
                        print(f"  [状态同步] {title}: {len(restored_ids)} 条记录已作废", flush=True)
            except Exception as e:
                failed += 1
                print(f"  [警告] 作废记录失败 {title}: {e}", flush=True)

        if removed:
            total_bytes -= sz
            freed_bytes += sz
            evicted_cnt += 1

    if not dry_run and freed_bytes < evict_goal:
        from .operational_events import emit
        emit('quota_cleanup_blocked')
    print(f"[quota] 配额淘汰完成！共清理 {evicted_cnt} 个已登记文件，释放 {freed_bytes / gb:.2f} GB，当前点播网盘占用: {total_bytes / gb:.2f} GB",
          flush=True)
    return QuotaResult(evicted_cnt, freed_bytes, total_bytes,
                       failed=failed, deferred=int(freed_bytes < evict_goal))


@maintenance
def run_cleanup(dry_run=False, verbose=True):
    """Expire exact objects using the drive recorded by their transfer."""
    ol = OpenListClient()
    protected_titles = get_protected_titles()
    rows = db.due_cleanups(limit=100)
    unresolved = _unresolved_cloud_references(db._conn())
    ok = fail = skip = 0

    for row in rows:
        qid = row["id"]
        tid = row["transfer_id"]
        tr = db.get_transfer_by_id(tid)
        if not tr:
            skip += 1
            continue
        with ExitStack() as runtime:
            try:
                service = driver_for_row(tr, ol, capability="remove")
                runtime.enter_context(operation(service))
                remote = service.paths.write(row["remote_path"] or "").rstrip("/")
                if not service.paths.contains(remote):
                    fail += 1
                    continue
            except Exception:
                skip += 1
                continue

            def within(path):
                path = service.paths.write(path or "").rstrip("/")
                return path == remote or path.startswith(remote + "/")

            if not within(tr["remote_path"]) or tr["status"] != "done":
                if not dry_run:
                    db._conn().execute("UPDATE cleanup_queue SET cleaned=1 WHERE id=?", (qid,))
                    db._conn().commit()
                skip += 1
                continue
            all_transfers = db._conn().execute(
                "SELECT * FROM transfers WHERE status<>'cleaned'").fetchall()
            if (_foreign_overlap(remote, all_transfers, service)
                    or _has_unresolved_overlap(remote, unresolved, service)):
                skip += 1
                continue
            affected = [item for item in all_transfers
                        if item["status"] == "done" and _drive_id(item) == service.drive_id
                        and within(item["remote_path"])]
            # A service cached for one row cannot authorize another row's
            # immutable account binding, even when both claim the same leaf.
            from .drive_owners import require as require_owner
            try:
                for item in affected:
                    require_owner(item, service)
            except Exception:
                skip += 1
                continue
            if any(service.paths.write(item['remote_path'] or '').rstrip('/') != remote for item in affected):
                if not _owned_directory(service,remote,affected):
                    skip += 1
                    continue
            future = db._conn().execute(
                "SELECT q.remote_path AS queued_path,t.* FROM cleanup_queue q "
                "LEFT JOIN transfers t ON t.id=q.transfer_id "
                "WHERE q.cleaned=0 AND q.due_at>?", (db.now(),)).fetchall()
            if any(item["id"] is None or
                   (_drive_id(item) == service.drive_id and within(item["queued_path"]))
                   for item in future):
                skip += 1
                continue
            if any(db.recently_accessed(item["id"]) for item in affected):
                if not dry_run:
                    db.defer_cleanup(qid)
                skip += 1
                continue
            if any(protected_title(item["title"], protected_titles) for item in affected):
                if not dry_run:
                    db.defer_cleanup(qid)
                skip += 1
                continue
            if dry_run:
                if verbose:
                    print(f"  [预演] 将删除 {remote} ({tr['title']})", flush=True)
                ok += 1
                continue
            if config.RESTORE_STRM_AFTER_CLEAN:
                restored = [_restore_all(item, verbose=verbose) for item in affected]
                if not all(restored):
                    fail += 1
                    continue
            if not _exact_cleanup_target(service,remote,affected):
                skip += 1
                continue
            try:
                if not service.delete_remote(remote):
                    raise OpenListError("存储后端未确认删除")
            except Exception as exc:
                fail += 1
                if verbose:
                    print(f"  [删除失败] {type(exc).__name__}；保留保存状态", flush=True)
                continue
            con = db._conn()
            with con:
                con.execute("UPDATE cleanup_queue SET cleaned=1 WHERE id=?", (qid,))
                for item in affected:
                    con.execute(
                        "UPDATE transfers SET status='cleaned',remote_path=NULL,updated_at=? "
                        "WHERE id=? AND status='done' AND remote_path=?",
                        (db.now(), item["id"], item["remote_path"]))
            ok += 1
            if verbose:
                print(f"  [已清理] {tr['title']} S{tr['season']}E{tr['episode']}", flush=True)
    return ok, fail, skip


def _restore_all(tr, verbose=True):
    """本次 remote 对应的 STRM 全部恢复才返回 True；其他源的文件不动。"""
    cat, title = tr["cat"], tr["title"]
    season, episode = tr["season"], tr["episode"]
    variant=dict(tr).get("variant","")
    opts={"variant":variant} if variant else {}
    paths = set()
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

    # 1) strm_map 精确
    p = db.get_strm_path(cat, title, season, episode, **opts)
    if p and os.path.isfile(p):
        paths.add(p)
    # 2) strm_map 仅按 title
    for q in strm_manager._all_strm_paths_by_title(title, season, episode, **opts):
        paths.add(q)
    # 3) 路径推导 + 模糊查找
    for q in (strm_manager.strm_path_for(cat, title, season, episode, **opts),
              strm_manager._fuzzy_find(cat, title, season, episode, **opts)):
        if q and os.path.isfile(q):
            paths.add(q)

    failed = False
    for q in paths:
        try:
            current = strm_manager.read_strm(q)
            current_remote = strm_manager.parse_live_remote_path(current)
            if current_remote and service.paths.write(current_remote) != expected:
                continue
            if strm_manager.is_live(current) and not current_remote:
                failed = True
                continue
            parts = os.path.relpath(q, config.CINEMA2_DIR).split(os.sep)
            target_cat, target_title = (parts[0], parts[1]) if len(parts)>=3 else (cat, title)
            changed = strm_manager.restore_pending(q, target_cat, target_title, season, episode, **opts)
            if not strm_manager.is_pending(strm_manager.read_strm(q)):
                failed = True
            if changed and verbose:
                print(f"  [已还原占位] {q}", flush=True)
        except Exception as e:
            failed = True
            if verbose:
                print(f"  [警告] 还原失败 {q}: {e}", flush=True)
    return not failed


@maintenance
def clean_mismatched_short_dramas(dry_run=False, verbose=True):
    """自动巡检并清除误匹配的短剧/多集剧集大包（防 2TB 网盘配额被垃圾短剧占满）。

    针对电影（season=0, episode=0）记录，若转存路径包含明显短剧命名（如（xx集）、短剧），
    或其实际目录下散落多个带集数的小视频文件，触发自动清理并作废记录，还原 strm 为 pending。
    """
    import re
    ol = OpenListClient()
    con = db._conn()
    cur = con.cursor()

    cur.execute("SELECT * FROM transfers WHERE season=0 AND episode=0 AND status='done' AND remote_path IS NOT NULL")
    done_movies = cur.fetchall()
    unresolved = _unresolved_cloud_references(con)
    protected_titles = get_protected_titles()

    cleaned_count = 0
    failed = deferred = 0
    series_pats = [r"[（\(]?\s*\d+\s*集\s*[）\)]?", r"短剧", r"全\s*\d+\s*集"]

    for row in done_movies:
        if protected_title(row["title"], protected_titles) or db.recently_accessed(row['id']):
            continue
        with ExitStack() as runtime:
            try:
                tr_engine = driver_for_row(row, ol, capability="remove")
                runtime.enter_context(operation(tr_engine))
                rpath = tr_engine.paths.write(row["remote_path"] or "")
                if not tr_engine.paths.contains(rpath):
                    continue
            except Exception:
                deferred += 1
                continue
            # 1. 检查路径是否包含明显短剧特征
            is_bad = any(re.search(p, rpath) for p in series_pats)

            # 2. 如果路径存在，检查是否为目录且内部含有多集小视频
            target_dir = rpath.rsplit("/", 1)[0] if rpath.endswith((".mp4", ".mkv", ".ts")) else rpath
            if not is_bad and target_dir and target_dir != tr_engine.paths.root:
                try:
                    sub_entries = tr_engine.list_remote(target_dir)
                    videos = [it for it in sub_entries if not it["is_dir"] and any(it["name"].lower().endswith(ext) for ext in (".mp4", ".mkv", ".ts"))]
                    # Trailers/extras alongside a full movie are not a drama pack.
                    if len(videos) >= 5 and all(re.search(r"(?i)S\d+E\d+|第\d+集", it["name"]) for it in videos):
                        is_bad = True
                except Exception:
                    pass

            if is_bad:
                write_dir = tr_engine.paths.write(target_dir)
                if not tr_engine.paths.contains(write_dir):
                    continue
                if rpath == write_dir:
                    deferred += 1
                    continue
                if _has_unresolved_overlap(write_dir, unresolved, tr_engine):
                    continue
                # A directory also used by a valid series/movie is not disposable
                # merely because one movie identity was matched incorrectly.
                siblings = con.execute(
                    "SELECT * FROM transfers WHERE status='done' AND id<>?",
                    (row["id"],)).fetchall()
                if any(_overlap(write_dir, value)
                       for other in siblings for value in _reference_paths(other, tr_engine)):
                    continue
                print(f"  [发现错配短剧脏数据] {row['title']} -> {rpath}", flush=True)
                if dry_run:
                    cleaned_count += 1
                    continue
                # 执行删除与清理
                restored = _restore_all(dict(row), verbose=verbose)
                if not restored:
                    failed += 1
                    continue
                if not _exact_file(tr_engine,rpath,row['file_size']):
                    deferred += 1
                    continue
                removed = True
                try:
                    # Do not expand a bad movie's leaf into deletion of its
                    # package: unregistered personal files may share it.
                    if not tr_engine.delete_remote(rpath):
                        raise OpenListError("存储后端未确认删除")
                    print(f"  [已删除错配文件] {rpath}", flush=True)
                except Exception as e:
                    removed = False
                    failed += 1
                    print(f"  [删除短剧失败] {e}", flush=True)

                if not removed or not restored:
                    continue
                cur.execute("UPDATE transfers SET status='cleaned', remote_path=NULL, error='[自动巡检] 清除错配文件', updated_at=? WHERE id=?",
                            (db.now(), row["id"]))
                con.commit()
                cleaned_count += 1

    if cleaned_count > 0:
        print(f"[cleanup] 错配短剧治理完成，共清理 {cleaned_count} 个已登记错配文件", flush=True)
    return CleanupCount(cleaned_count,failed=failed,deferred=deferred)


class MetadataCleanupError(RuntimeError):
    """A bounded diagnostic containing counts and categories, never file paths."""
    def __init__(self, code, **counts):
        self.code = code
        self.counts = counts
        super().__init__('Jellyfin metadata: ' + code + ''.join(
            f' {name}={count}' for name, count in sorted(counts.items())))


def _plan_orphan_metadata(lib_dir, *, library_prefix=None, external_roots=None, database=None):
    """Read the complete reference set and tree before allowing any deletion."""
    from contextlib import closing
    import stat
    database = JF_DB if database is None else database
    mapping = {key: value for key, value in {"library_prefix": library_prefix, "external_roots": external_roots}.items() if value is not None}
    if not os.path.exists(database) or not os.path.isdir(lib_dir):
        raise MetadataCleanupError('source_missing')
    if os.path.realpath(lib_dir) != lib_dir:
        raise MetadataCleanupError('unsafe_symlink')

    try:
        from urllib.parse import quote
        with closing(sqlite3.connect("file:" + quote(str(database), safe="/") + "?mode=ro", uri=True, timeout=2)) as con:
            referenced = _metadata_references(con, lib_dir, **mapping)
    except sqlite3.Error as exc:
        raise MetadataCleanupError('references_unavailable') from exc

    if len(referenced) < 100:
        raise MetadataCleanupError('reference_sample_too_small', references=len(referenced))

    candidates = []
    candidate_dirs = set()
    seen_references = set()
    failures = {}

    def fail(code):
        failures[code] = failures.get(code, 0) + 1

    def walk_error(_exc):
        fail('walk_failed')

    for root, dirs, files in os.walk(lib_dir, onerror=walk_error, followlinks=False):
        for name in dirs:
            if os.path.islink(os.path.join(root, name)):
                fail('unsafe_symlink')
        for name in files:
            path = os.path.join(root, name)
            try:
                info = os.lstat(path)
            except OSError:
                fail('stat_failed')
                continue
            if not stat.S_ISREG(info.st_mode):
                fail('unsafe_file_type')
            elif path in referenced:
                seen_references.add(path)
            else:
                candidates.append((path, info.st_size))
                candidate_dirs.add(root)
    denied_dirs = sum(not os.access(path, os.W_OK | os.X_OK) for path in candidate_dirs)
    if denied_dirs:
        failures['parent_permission_denied'] = denied_dirs
    if failures:
        raise MetadataCleanupError('preflight_failed', **failures)
    if seen_references != referenced:
        raise MetadataCleanupError('referenced_files_missing', missing=len(referenced - seen_references))
    return candidates



def _metadata_external_roots(lib_dir, library_prefix, *, external_roots=None):
    """Validate explicit mappings before excluding any non-library reference."""
    import json
    from pathlib import Path

    def canonical(value):
        if (not isinstance(value, str) or not value.startswith("/")
                or chr(0) in value or ".." in value.split("/")
                or os.path.normpath(value) != value or value == "/"):
            raise ValueError("invalid root")
        return value

    def overlaps(a, b):
        return a == b or a.startswith(b + "/") or b.startswith(a + "/")

    try:
        raw = config.JELLYFIN_METADATA_EXTERNAL_ROOTS if external_roots is None else external_roots
        if len(raw) > 32768:
            raise ValueError("oversized roots")
        def unique_fields(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate mapping field")
                result[key] = value
            return result

        entries = json.loads(raw, object_pairs_hook=unique_fields)
        if not isinstance(entries, list) or len(entries) > 32:
            raise ValueError("invalid roots")
        mappings = []
        prefixes = [canonical(library_prefix.rstrip("/"))]
        roots = [str(Path(lib_dir).resolve(strict=True))]
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"prefix", "root"}:
                raise ValueError("invalid mapping")
            prefix = canonical(entry["prefix"])
            root = canonical(entry["root"])
            resolved = str(Path(root).resolve(strict=True))
            if not Path(resolved).is_dir():
                raise ValueError("not a directory")
            if any(overlaps(prefix, old) for old in prefixes):
                raise ValueError("overlapping prefixes")
            if any(overlaps(resolved, old) for old in roots):
                raise ValueError("overlapping roots")
            prefixes.append(prefix)
            roots.append(resolved)
            mappings.append((prefix + "/", root, resolved))
        return mappings
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        raise MetadataCleanupError("invalid_external_reference_mapping") from exc

def _metadata_references(connection, lib_dir, *, library_prefix=None, external_roots=None):
    from urllib.parse import urlsplit
    referenced = set()
    prefix = (config.JELLYFIN_METADATA_LIBRARY_PREFIX if library_prefix is None else library_prefix).rstrip("/") + "/"
    if prefix == "/" or not prefix.startswith("/") or ".." in prefix.split("/"):
        raise MetadataCleanupError("reference_mapping_unconfigured")
    external = _metadata_external_roots(lib_dir, prefix, **({"external_roots": external_roots} if external_roots is not None else {}))
    for (path,) in connection.execute("SELECT Path FROM BaseItemImageInfos"):
        if not isinstance(path, str) or not path or chr(0) in path:
            raise MetadataCleanupError("invalid_reference_path")
        # Remote image URLs cannot reference files in this local directory.
        # Other local path categories have no implicit mapping: stop rather
        # than silently omit a possibly relevant reference.
        if urlsplit(path).scheme in ("http", "https"):
            continue
        if path.startswith(prefix):
            path = os.path.join(lib_dir, path[len(prefix):])
        elif not path.startswith(lib_dir + os.sep):
            from pathlib import Path
            matched = False
            for external_prefix, root, resolved_root in external:
                if not path.startswith(external_prefix):
                    continue
                relative = path[len(external_prefix):]
                if ".." in relative.split("/") or not relative or chr(0) in relative:
                    raise MetadataCleanupError("invalid_reference_path")
                try:
                    resolved = str((Path(root) / relative).resolve(strict=False))
                except (OSError, RuntimeError, ValueError) as exc:
                    raise MetadataCleanupError("external_reference_unresolved") from exc
                if not resolved.startswith(resolved_root + os.sep):
                    raise MetadataCleanupError("external_reference_escape")
                if (resolved == os.path.realpath(lib_dir)
                        or resolved.startswith(os.path.realpath(lib_dir) + os.sep)):
                    raise MetadataCleanupError("external_reference_escape")
                try:
                    info = os.stat(resolved)
                except FileNotFoundError:
                    # A proven external namespace may contain stale image rows.
                    # Missing external files cannot reference this library.
                    info = None
                except OSError as exc:
                    raise MetadataCleanupError("external_reference_unresolved") from exc
                if info is not None and not stat.S_ISREG(info.st_mode):
                    raise MetadataCleanupError("external_reference_unresolved")
                matched = True
                break
            if matched:
                continue
            raise MetadataCleanupError("unmapped_reference_path")
        path = os.path.normpath(path)
        if not path.startswith(lib_dir + os.sep):
            raise MetadataCleanupError("invalid_reference_path")
        referenced.add(path)
    return referenced


@maintenance
def prune_jellyfin2_orphan_metadata(dry_run=False, verbose=True, strict=False):
    """Delete only unreferenced metadata after a complete, fail-closed preflight."""
    if not config.JELLYFIN_METADATA_LIBRARY_DIR or not config.JELLYFIN_METADATA_LIBRARY_PREFIX:
        if strict:
            raise MetadataCleanupError("metadata_cleanup_unconfigured")
        return 0, 0
    lib_dir = os.path.abspath(config.JELLYFIN_METADATA_LIBRARY_DIR)
    try:
        candidates = _plan_orphan_metadata(lib_dir)
    except MetadataCleanupError as exc:
        if strict:
            raise
        print(f'[cleanup] 孤儿图片清理未执行: {exc}', flush=True)
        return 0, 0

    removed_files = 0
    removed_bytes = 0
    try:
        from urllib.parse import quote
        with closing(sqlite3.connect("file:" + quote(str(JF_DB), safe="/") + "?mode=ro", uri=True, timeout=2)) as con:
            referenced = _metadata_references(con, lib_dir)
            for path, size in candidates:
                # The library lease excludes our own mutations; this second check
                # also protects against an item added after the first inventory.
                if path in referenced:
                    continue
                current = os.lstat(path)
                if not stat.S_ISREG(current.st_mode) or current.st_size != size:
                    raise MetadataCleanupError('file_changed_during_cleanup', removed=removed_files)
                if not dry_run:
                    os.remove(path)
                removed_files += 1
                removed_bytes += size
    except MetadataCleanupError as exc:
        if strict:
            raise
        print(f'[cleanup] 孤儿图片清理未完成: {exc}', flush=True)
        return removed_files, removed_bytes
    except (OSError, sqlite3.Error) as exc:
        error = MetadataCleanupError('file_removal_failed', removed=removed_files, errno=getattr(exc, 'errno', None) or 0)
        if strict:
            raise error from exc
        print(f'[cleanup] 孤儿图片清理未完成: {error}', flush=True)
        return removed_files, removed_bytes
    if verbose and (removed_files > 0 or dry_run):
        mb = round(removed_bytes / (1024 * 1024), 2)
        print(
            f"[cleanup] Jellyfin2 孤儿元数据清理: {'(预演) ' if dry_run else ''}"
            f"移除文件 {removed_files} 个 ({mb} MB)",
            flush=True,
        )
    return removed_files, removed_bytes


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
