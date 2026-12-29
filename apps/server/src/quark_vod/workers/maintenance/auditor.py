#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only share/file checks with persistent per-episode source hints.

Never saves cloud media. File names provide resolution hints, not decoded
resolution or a guarantee of future playback. Inconclusive probes retain locks.
"""

import hashlib
import json
import os
import re
import tempfile
import time

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search as search_mod
import quark_vod.infrastructure.library.work_metadata as library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.integrations.openlist.openlist_client import OpenListClient

# Compatibility function: a name hint, never inferred from size/HDR/REMUX.
from quark_vod.engine.quality.quality import quality_hint, video_quality_hint
FOUR_K_REGEX = re.compile(r"(?i)2160p|4k|uhd")


def is_4k_candidate(filename, size_bytes=0, is_series=False):
    return quality_hint(filename)['level'] == '4k'


def _confirmed_dead(message):
    # Expired login/stoken/cookie is not an expired public share.
    text = str(message).lower()
    if any(word in text for word in ('cookie', 'token', '登录', '身份', '鉴权', '权限')):
        return False
    dead_codes = {41010, 41011, 41012, 41031}
    if (getattr(message, 'business_code', None) in dead_codes
            or getattr(message, 'code', None) in dead_codes):
        return True
    diagnostic = getattr(message, 'diagnostic', None)
    if isinstance(diagnostic, dict) and diagnostic.get('rejection') == 'share_unavailable':
        return True
    return ('分享链接内没有文件' in text or
            any(code in text for code in ('41010', '41011', '41012', '41031')) or
            (any(word in text for word in ('分享', '链接')) and
             any(word in text for word in ('已取消', '已失效', '已过期'))))


def _load_cursor(filename, with_share=False):
    try:
        with open(os.path.join(config.DATA_DIR, filename), encoding='utf-8') as stream:
            value = json.loads(stream.read(65536)).get('after')
        if (isinstance(value, list) and len(value) == (4 if with_share else 3) and
                all(isinstance(x, str) for x in value[:2]) and type(value[2]) is int and
                (not with_share or isinstance(value[3], str) and re.fullmatch(r'[0-9a-f]{64}', value[3]))):
            return tuple(value)
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _save_cursor(filename, position):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=config.DATA_DIR,
                                         prefix='.'+filename[:-5].replace('_', '-')+'-', delete=False) as stream:
            temporary = stream.name
            os.fchmod(stream.fileno(), 0o644)
            json.dump({'version': 1, 'after': list(position)}, stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, os.path.join(config.DATA_DIR, filename))
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _audit_cursor():
    return _load_cursor('source_audit_cursor.json')


def _advance_audit_cursor(cat, title, season):
    _save_cursor('source_audit_cursor.json', (cat, title, season))


def _locked_share_key(row):
    # Persist stable ordering without exposing a public-share URL in a 0644 file.
    keys = row.keys() if hasattr(row, 'keys') else ()
    variant = row['variant'] if 'variant' in keys else ''
    identity = row['best_share_url']
    if variant:
        identity += '\0' + str(variant)
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return row['cat'], row['title'], row['season'], digest


class VodAuditor:
    def __init__(self, transfer=None):
        self.ol = transfer.ol if transfer is not None else OpenListClient()
        self.tr = transfer

    def _audit_targets(self, cat, title, season, episodes, force, variant=''):
        """Use the same recursive file/identity selection as actual transfer."""
        requested = sorted(set(episodes))
        targets = requested[:500]
        truncated = len(requested) > len(targets)
        cached = {ep: db.get_source_audit(cat, title, season, ep, variant=variant) for ep in targets}
        invalid_status = {'dead', 'not_found', 'invalid', 'expired'}
        if not force and not truncated and targets and all(row and row['check_status'] == 'no_source'
                and db.now() - row['checked_at'] < 86400 for row in cached.values()):
            return False, False, '', 'cached scoped no_source'
        def hint_available(row):
            from quark_vod.domain.shares import DriveError
            from quark_vod.engine.drives.admission import require_drive
            try:
                require_drive(row["best_share_url"], "inspect")
            except DriveError:
                return False
            return True

        if not force and not truncated and all(row and row['has_quark_source'] and row['best_share_url']
                and str(row['check_status'] or '').lower() not in invalid_status
                and db.now()-row['checked_at'] < 86400 and not db.is_dead_source(row['best_share_url'])
                and hint_available(row) for row in cached.values()):
            return True, all(bool(row['is_4k']) for row in cached.values()), '', 'cached hints'
        search_title, aliases = strm_manager.library_search_identity(cat, title, season)
        from quark_vod.engine.matching import source_selection
        preference = source_selection.preference(cat, title, season, variant=variant)
        best = {}
        missing = set()
        attempted = set()
        search_complete = False
        inspection_errors = []
        episode_contexts = {}

        from quark_vod.infrastructure.drives.runtime import operation

        def inspect_source(url, label):
            if url in attempted or db.is_dead_source(url):
                return 'skipped'
            attempted.add(url)
            try:
                from quark_vod.engine.transfer.transfer import TransferService
                transfer = TransferService.for_share(url, self.ol, preferred=self.tr)
                with operation(transfer):
                    files = source_selection.share_inventory(transfer, url, season)
                    from quark_vod.engine.matching.source_identity import inventory_fingerprint
                    inventory_revision = inventory_fingerprint(files)
                    matched_here = False
                    for ep in targets:
                        if ep not in episode_contexts:
                            episode_contexts[ep] = library_context.library_work_context(
                                cat, title, season, ep, variant=variant)
                        video, state = source_selection.select_file(
                            transfer, files, episode_contexts[ep], url, pref=preference,
                            label=label, inventory_revision=inventory_revision)
                        if not video:
                            if state in ('needs_resolution', 'incomplete', 'conflict'):
                                inspection_errors.append('source_identity_unresolved')
                                continue
                            row = cached[ep]
                            if row and row['best_share_url'] == url:
                                missing.add(ep)
                            continue
                        matched_here = True
                        hint = video_quality_hint(video.get('share') or video['name'],
                                                  relative_path=video.get('path', ''), share_title=label)
                        is4k = hint['level'] == '4k'
                        if ep not in best or (is4k and not best[ep][0]):
                            best[ep] = (is4k, url, label)
                    has_files = any(not file.get('dir') for file in files)
                    return 'matched' if matched_here else ('unmatched' if has_files else 'empty')
            except Exception as exc:
                if _confirmed_dead(exc):
                    db.mark_dead_source(url, 'panshare', str(exc)[:200])
                    return 'dead'
                # A timeout or incomplete traversal does not prove a dead source.
                inspection_errors.append(True)
                return 'error'

        # Existing file evidence is independent of search coverage. Recheck up
        # to four locked shares, even when the current search cannot find them.
        locked = {}
        if preference and preference.get('share_url') and not db.is_dead_source(preference['share_url']):
            locked[preference['share_url']] = preference.get('share_title') or title
        for row in cached.values():
            if (row and row['has_quark_source'] and row['best_share_url'] and
                    str(row['check_status'] or '').lower() not in invalid_status):
                locked.setdefault(row['best_share_url'], row['best_share_title'] or title)
        for url, label in list(locked.items())[:4]:
            inspect_source(url, label)
        if not all(ep in best and best[ep][0] for ep in targets):
            report = {}
            try:
                report = search_mod.search_report(search_title, season=season,
                    episode=targets[0] if targets else 0, aliases=aliases)
                search_complete = source_selection.complete_search(report)
                candidates = source_selection.ranked(
                    report, search_title, season, targets[0] if targets else 0, cat, aliases)
                candidates = [entry for entry in candidates if entry.share_url not in attempted]
            except Exception:
                search_complete = False
                candidates = []
            can_deep_search = search_mod.deep_search_allowed(report)
            matched_checked = 0
            raw_checked = 0

            def budget_remaining():
                return matched_checked < 6 and raw_checked < 18

            def inspect_candidates(rows, *, batch_limit=18):
                nonlocal matched_checked, raw_checked
                checked = 0
                batch_checked = 0
                for idx, candidate in enumerate(rows):
                    if not budget_remaining() or batch_checked >= batch_limit:
                        break
                    status = inspect_source(candidate.share_url, candidate.name)
                    checked = idx + 1
                    if status != 'skipped':
                        raw_checked += 1
                        batch_checked += 1
                    if status == 'matched':
                        matched_checked += 1
                    if all(ep in best and best[ep][0] for ep in targets):
                        break
                return checked

            fast_limit = 12 if can_deep_search else 18
            checked_idx = inspect_candidates(candidates, batch_limit=fast_limit)
            covered = all(ep in best and best[ep][0] for ep in targets)
            if checked_idx < len(candidates) and not covered:
                search_complete = False
            if not covered and budget_remaining() and can_deep_search:
                try:
                    deep_report = search_mod.search_report_with_deep(
                        search_title, aliases=aliases, season=season,
                        episode=targets[0] if targets else 0, use_cache=False,
                        first_report=report, force=True,
                    )
                    search_complete = source_selection.complete_search(deep_report)
                    deep_candidates = source_selection.ranked(
                        deep_report, search_title, season, targets[0] if targets else 0,
                        cat, aliases)
                    deep_candidates = [entry for entry in deep_candidates
                                       if entry.share_url not in attempted]
                    fast_urls = {entry.share_url for entry in candidates}
                    deep_candidates.sort(key=lambda entry: entry.share_url in fast_urls)
                    checked_deep = inspect_candidates(deep_candidates, batch_limit=18)
                    if checked_deep < len(deep_candidates) and not all(
                            ep in best and best[ep][0] for ep in targets):
                        search_complete = False
                    if any(entry.share_url not in attempted for entry in candidates):
                        search_complete = False
                except Exception:
                    search_complete = False
        batch_entries = []
        if search_complete and not inspection_errors:
            for ep in set(targets) - best.keys() - missing:
                # Complete configured search plus successful enumerations is scoped absence evidence.
                batch_entries.append({'episode': ep, 'has_quark_source': 0, 'is_4k': 0,
                                      'check_status': 'no_source'})
        # Complete enumeration can disprove this episode without disproving the
        # public share or changing evidence for episodes outside this request.
        for ep in missing - best.keys():
            batch_entries.append({'episode': ep, 'has_quark_source': 0, 'is_4k': 0,
                                  'check_status': 'not_found'})
        for ep, (is4k, url, label) in best.items():
            batch_entries.append({'episode': ep, 'has_quark_source': 1, 'is_4k': int(is4k),
                'best_share_url': url, 'best_share_title': label,
                'check_status': 'valid_4k' if is4k else 'valid_hd'})
        if force:
            for entry in batch_entries:
                db.save_source_audit(cat, title, season, entry['episode'],
                    has_quark_source=entry.get('has_quark_source', 0),
                    is_4k=entry.get('is_4k', 0),
                    best_share_url=entry.get('best_share_url', ''),
                    best_share_title=entry.get('best_share_title', ''),
                    check_status=entry.get('check_status', 'unknown'),
                    variant=variant, preserve_manual=True)
        else:
            db.save_source_audit_batch(cat, title, season, batch_entries,
                                       variant=variant, preserve_manual=True)
        # A season is usable only when every requested episode has an exact file.
        # Partial enumeration must not be reported as a complete HD/4K source.
        complete = bool(targets) and len(best) == len(targets) and not truncated
        checked_status = f'checked files {len(best)}/{len(requested)}'
        status = checked_status + (' (limit 500)' if truncated else '') if best else (
            'target limit 500 reached' if truncated else 'unconfirmed')
        return complete, complete and all(x[0] for x in best.values()), \
            next(iter(best.values()))[1] if best else '', status

    def audit_tv_season(self, cat, title, season=1, existing_episodes=None, force=False, variant=''):
        return self._audit_targets(cat, title, season, existing_episodes or [1], force, variant=variant)

    def audit_single_item(self, cat, title, season=0, episode=0, force=False, variant=''):
        if season:
            return self.audit_tv_season(cat, title, season, [episode], force, variant=variant)
        done = db.find_done_transfer(cat, title, 0, 0, variant=variant)
        if done and done['remote_path']:
            is4k = quality_hint(os.path.basename(done['remote_path']))['level'] == '4k'
            return True, is4k, '', 'saved; resolution hint only'
        return self._audit_targets(cat, title, 0, [0], force, variant=variant)

    def check_and_heal_locked_shares(self, limit=None, yield_fn=None, timeout_fn=None):
        """Rotate root checks separately from per-episode file evidence.

        Callers bound each phase by count/time. Unknown results retain locks;
        only confirmed dead shares trigger replacement of their original targets.
        """
        con = db._conn()
        rows = con.execute("""
            SELECT cat, title, season, variant, best_share_url,
                   GROUP_CONCAT(episode) AS episodes
            FROM source_audits
            WHERE has_quark_source = 1 AND best_share_url != ''
            GROUP BY cat, title, season, variant, best_share_url
        """).fetchall()
        available = len(rows)
        rows.sort(key=_locked_share_key)
        cursor = _load_cursor('source_lock_cursor.json', with_share=True)
        if cursor:
            split = next((i for i, row in enumerate(rows) if _locked_share_key(row) > cursor), len(rows))
            rows = rows[split:] + rows[:split]
        if limit is not None:
            rows = rows[:max(0, limit)]

        print(f"[{config.SERVICE_NAME}] 本轮检查 {len(rows)}/{available} 组已锁源的分享根目录；不刷新分集文件证据。")
        stats = {"available": available, "total": len(rows), "checked": 0, "healthy": 0, "unknown": 0,
                 "healed_4k": 0, "healed_hd": 0, "failed_dead": 0, "errors": 0}

        for r in rows:
            if timeout_fn and timeout_fn():
                print(f"[{config.SERVICE_NAME}] 达到时间窗口上限，自愈巡检优雅收工。")
                break
            if yield_fn:
                yield_fn()
            if timeout_fn and timeout_fn():
                break

            stats["checked"] += 1
            try:
                outcome = self._check_locked_share(r)
                stats[outcome] += 1
            except Exception as exc:
                stats['unknown'] += 1
                stats['errors'] += 1
                print(f" - [检查异常] {r['cat']}/{r['title']} -> {type(exc).__name__}")
            finally:
                # Even inconclusive/error results yield their turn. A budget
                # stop before a request must not skip that unstarted group.
                _save_cursor('source_lock_cursor.json', _locked_share_key(r))
            time.sleep(1.0)

        print(f"\n[{config.SERVICE_NAME}] 存量锁源检查结束: 实查={stats['checked']}/{stats['total']}, 分享可读={stats['healthy']}, 未确认={stats['unknown']}, 换源4K标注={stats['healed_4k']}, 其他标注={stats['healed_hd']}, 待补源={stats['failed_dead']}")
        return stats

    def _check_locked_share(self, row):
        cat, title, season = row['cat'], row['title'], row['season']
        keys = row.keys() if hasattr(row, 'keys') else ()
        variant = (row['variant'] if 'variant' in keys else '') or ''
        share_url = row['best_share_url']
        tag = (f'S{season:02d}' if season else '电影') + (f'/{variant}' if variant else '')
        confirmed_dead = False
        unknown_reason = ''
        try:
            from quark_vod.engine.transfer.transfer import TransferService
            _, _, listed = TransferService.for_share(share_url, self.ol, preferred=self.tr).resolve_share(share_url)
            if listed:
                print(f" - [分享可读] 【{cat}】《{title}》({tag})，分集文件证据由片源审计更新")
                return 'healthy'
            confirmed_dead = True
        except TransferFailed as exc:
            confirmed_dead = _confirmed_dead(exc)
            unknown_reason = type(exc).__name__
        except Exception as exc:
            unknown_reason = type(exc).__name__
        if not confirmed_dead:
            print(f" - [待确认] 【{cat}】《{title}》({tag}) 探测未能判定源状态: {unknown_reason}，保留原锁源")
            return 'unknown'

        db.purge_audit_locked_share(cat, title, season, share_url, variant=variant)
        if not db.is_dead_source(share_url):
            db.mark_dead_source(share_url, 'panshare', '分享链接已失效或取消')
        print(f" - [死链检测] 【{cat}】《{title}》({tag}) 已确认失效，检查原目标的替代源。")
        if season > 0:
            episodes = sorted({int(x) for x in str(row['episodes'] or '').split(',') if x.isdigit()})
            ok, is_4k, new_url, status = self.audit_tv_season(
                cat, title, season=season, existing_episodes=episodes or [1],
                force=True, variant=variant)
        else:
            ok, is_4k, new_url, status = self.audit_single_item(
                cat, title, 0, 0, force=True, variant=variant)
        if ok and new_url:
            print(f"   [自动换源] 已确认原目标的替代文件 ({status})")
            return 'healed_4k' if is_4k else 'healed_hd'
        print('   [待补源] 本次搜索范围未确认覆盖原目标的替代源。')
        return 'failed_dead'

    def audit_entire_library(self, only_pending=True, limit=None, yield_fn=None, timeout_fn=None):
        """遍历全库执行片源可用性与 4K 质量审计（剧集以整季为单位大包审计）。支持观影感知避让与时间窗口截止。"""
        cinema2 = config.CINEMA2_DIR
        if not os.path.isdir(cinema2):
            return {"total_shows": 0, "checked": 0, "valid_4k": 0, "valid_hd": 0, "no_source": 0}

        targets = []
        for cat in sorted(os.listdir(cinema2)):
            cat_dir = os.path.join(cinema2, cat)
            if not os.path.isdir(cat_dir) or cat.startswith("."):
                continue

            for item_dir in sorted(os.listdir(cat_dir)):
                ipath = os.path.join(cat_dir, item_dir)
                if not os.path.isdir(ipath) or item_dir.startswith("."):
                    continue

                # The library layout, not a fixed category list, distinguishes
                # episodic works. This also covers new and user-defined categories.
                season_dirs = [sub for sub in sorted(os.listdir(ipath))
                               if sub.startswith("Season ")
                               and os.path.isdir(os.path.join(ipath, sub))]
                if season_dirs:
                    for sub in season_dirs:
                        s_dir = os.path.join(ipath, sub)
                        try:
                            s_num = int(sub.split()[1])
                        except Exception:
                            continue
                        ep_list = []
                        for fn in sorted(os.listdir(s_dir)):
                            if fn.endswith(".strm"):
                                import re
                                m = re.search(r"- S\d{2}E(\d+)\.strm$", fn)
                                if m:
                                    ep_list.append(int(m.group(1)))
                        if ep_list:
                            targets.append(("tv", cat, item_dir, s_num, ep_list))
                else:
                    targets.append(("movie", cat, item_dir, 0, [0]))

        targets.sort(key=lambda row: (row[1], row[2], row[3]))
        cursor = _audit_cursor()
        if cursor:
            split = next((i for i, row in enumerate(targets) if (row[1], row[2], row[3]) > cursor), len(targets))
            targets = targets[split:] + targets[:split]
        stale_batch = set()
        if limit is not None:
            # Keep the normal cursor moving while reserving half the daily budget
            # for older file-level evidence. Inconclusive checks also yield their turn.
            stale = set()
            if limit >= 2:
                stale = {tuple(r) for r in db._conn().execute("""
                    SELECT DISTINCT cat,title,season FROM source_audits
                    WHERE variant='' AND checked_at<? AND has_quark_source=1
                    """, (db.now() - 7 * 86400,))}
            stale_targets = sorted((row for row in targets if row[1:4] in stale), key=lambda r: r[1:4])
            after = _load_cursor('source_stale_cursor.json')
            if after:
                split = next((i for i, row in enumerate(stale_targets) if row[1:4] > after), len(stale_targets))
                stale_targets = stale_targets[split:] + stale_targets[:split]
            priority = stale_targets[:max(0, limit // 2)]
            stale_batch = {row[1:4] for row in priority}
            normal = [row for row in targets if row[1:4] not in stale_batch]
            targets = priority + normal[:max(0, limit - len(priority))]

        stats = {"total_shows": len(targets), "checked": 0, "valid_4k": 0, "valid_hd": 0, "no_source": 0, "errors": 0}
        print(f"[{config.SERVICE_NAME}] 本轮核验 {len(targets)} 组作品/季的目标文件与 4K 名称提示；不转存媒体。")

        for kind, cat, title, s_num, eps in targets:
            if timeout_fn and timeout_fn():
                print(f"[{config.SERVICE_NAME}] 达到时间窗口上限，片源审计优雅收工。")
                break
            if yield_fn:
                yield_fn()
            if timeout_fn and timeout_fn():
                break

            stats['checked'] += 1
            try:
                if kind == "tv":
                    has_src, is_4k, best_url, status_msg = self.audit_tv_season(cat, title, season=s_num, existing_episodes=eps)
                    print(f" - [{cat:<6}] 《{title}》 第{s_num}季 ({len(eps)}集) -> {status_msg}")
                else:
                    has_src, is_4k, best_url, status_str = self.audit_single_item(cat, title, 0, 0)
                    src_desc = "4K名称标注" if is_4k else ("其他分辨率标注" if has_src else "未确认有效源")
                    print(f" - [{cat:<6}] 《{title}》 (电影) -> {status_str} | {src_desc}")

                if has_src and is_4k:
                    stats["valid_4k"] += 1
                elif has_src:
                    stats["valid_hd"] += 1
                else:
                    stats["no_source"] += 1
            except Exception as err:
                stats['no_source'] += 1
                stats['errors'] += 1
                print(f" - [ERROR   ] {cat}/{title} -> {type(err).__name__}")
            finally:
                # Failed/empty targets also yield their turn; budget expiry
                # before a request leaves that target eligible for next run.
                if (cat, title, s_num) in stale_batch:
                    _save_cursor('source_stale_cursor.json', (cat, title, s_num))
                else:
                    _advance_audit_cursor(cat, title, s_num)

            time.sleep(1.2) # 轻量防频控

        print(f"\n[{config.SERVICE_NAME}] 审计结束: 实查={stats['checked']}/{stats['total_shows']}, 全目标4K标注={stats['valid_4k']}, 其他完整覆盖={stats['valid_hd']}, 未确认完整覆盖={stats['no_source']}")
        return stats

    def fix_disguised_vod_files(self):
        """Inspection-only inventory. Renaming live cloud files invalidates STRMs.

        Disguised input handling belongs to the selected-file transfer pipeline;
        scheduled broad scans must not rename existing media behind Jellyfin.
        """
        rows = db._conn().execute("SELECT COUNT(*) FROM transfers WHERE status='done'").fetchone()
        return rows[0]
