"""Drive-backed share traversal and exact selection shared by previews and saves."""

import copy
from functools import partial
import heapq
import itertools
import os
import time

from quark_vod.domain.media_quality import quality_hint, video_rank
from quark_vod.domain.transfer_errors import SelectionError, TransferFailed, TransferNotReady
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.matching import name_parser
from quark_vod.engine.transfer.transfer_runtime import (
    SUBTITLE_EXTS,
    _EXTRAS_RE,
    _SHARE_TREE_CACHE,
    _SHARE_TREE_CACHE_LIMIT,
    _SHARE_TREE_CACHE_LOCK,
    is_candidate_video,
)
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.http.request_context import request_context as _request_context


class ShareInspection(DriveSession):
    """Inspect with the same drive leases and matching rules used at save time."""

    def inspect_share_video(self, share_url, title, season=0, episode=0, timeout=60, *,
                            aliases=(), variant="", selected_fid="", preferred_dir="",
                            preferred_tier="", aired="", episode_title="", work_context=None,
                            share_title=""):
        """Read-only bounded share inspection; reuse the real transfer selector."""
        previous = getattr(_request_context, 'deadline', None)
        _request_context.deadline = min(previous, time.monotonic()+timeout) if previous else time.monotonic()+timeout
        try:
            token, pwd_id, roots = self.drive.resolve_share(share_url)
            files = self.share_files(token, pwd_id, roots, season=season if episode else None)
            return self.select_share_video(files, title, season, episode, aliases=aliases, variant=variant,
                                           selected_fid=selected_fid, preferred_dir=preferred_dir,
                                           preferred_tier=preferred_tier, share_title=share_title,
                                           aired=aired, episode_title=episode_title,
                                           work_context=work_context, share_url=share_url)
        finally:
            _request_context.deadline = previous

    @staticmethod
    def extract_episode_num(path_or_name, season=1):
        from quark_vod.domain.season_coverage import extract_episode_num
        return extract_episode_num(path_or_name, season)

    @classmethod
    def prefetch_episodes(cls, names, season=1):
        """AI 文件名解析预热（2026-11-13 试点）。

        对一组文件名做「一次批量」AI 复核并回填缓存，返回 {name: episode}。
        之后同一组文件在各处调用 extract_episode_num 时会直接命中缓存，
        不再逐条触发模型请求——这正是本设计避免 N×RT 的关键。

        AI 不可用/关闭/熔断时自动退回纯规则结果，语义与 extract_episode_num 一致。
        """
        if (not names or getattr(_request_context, 'profile_read_only', False)
                or getattr(_request_context, 'saving', False)):
            return {}
        try:
            return name_parser.parse_names_batch(names, season)
        except Exception as e:
            print(f"[{config.SERVICE_NAME}] [NameParser] 预热异常，回落规则: {e}", flush=True)
            return {}

    @classmethod
    def _lookup_ep(cls, path_or_name, season, prefetched=None):
        """供批量上下文使用：优先取预热结果，否则回退原规则。"""
        if prefetched:
            base = os.path.basename(path_or_name)
            if base in prefetched:
                return prefetched[base]
        return cls.extract_episode_num(path_or_name, season)

    @classmethod
    def match_episode_video(cls, vids, season=0, episode=0):
        matched = cls.match_episode_videos(vids, season, episode)
        return matched[0] if matched else None

    @classmethod
    def match_episode_videos(cls, vids, season=0, episode=0):
        """从视频列表中精确挑选目标剧集/电影（杜绝张冠李戴）。"""
        rank = partial(video_rank, max_size=config.MAX_FILE_SIZE)
        if not vids:
            return []
        # 电影：选体积最大的最高画质正片
        if not episode:
            # 严格防范短剧/剧集冒充电影：
            # 如果转存的目录包含多个不同集数的剧集特征（如 70 集短剧或 10 集电视剧），
            # 坚决拒绝从中随机抽一集充当电影！
            #
            # 2026-11-08：与 transfer 验票同口径的「强证据优先」。
            #   优先保底：只要存在 >= 500MB 且无集数标记的正片，即认定为本片电影，
            #   取其中体积最大者（杜绝 52GB 4K 正片被同包 d3 1/d3 2 分卷信号拖累）。
            # A confirmed movie leaf can contain a weak numeric version
            # marker. Hard episode and edition conflicts were rejected earlier.
            big_unmarked = [
                v for v in vids if (
                    v.get("_confirmed_episode") == 0
                    or ((v.get("size") or 0) >= 500 * 1024 * 1024
                        and cls.extract_episode_num(v["path"], 1) is None)
                )
            ]
            if big_unmarked:
                return sorted(big_unmarked, key=rank, reverse=True)
            if len(vids) > 1:
                ep_counts = 0
                for v in vids:
                    ep_val = cls.extract_episode_num(v["path"], 1)
                    if ep_val is not None and ep_val > 0:
                        ep_counts += 1
                if ep_counts >= 2 or (len(vids) >= 3 and ep_counts >= 1):
                    # 检测到明显的剧集/短剧大包特征，拒绝冒充单部电影
                    return []
            return sorted(vids, key=rank, reverse=True)

        # 剧集：必须精确匹配集数，同集多版本优先选体积最大的（如 4K HDR > 4K SDR）
        ep_s = cls.prefetch_episodes([v["path"] for v in vids if '_confirmed_episode' not in v], season=season)
        matched = []
        for v in vids:
            ep = (v['_confirmed_episode'] if '_confirmed_episode' in v
                  else cls._lookup_ep(v["path"], season, ep_s))
            if ep == episode:
                matched.append(v)

        # Every returned candidate must satisfy the original TV size floor.
        return sorted((v for v in matched if season == 0 or v['size'] >= 80*1024**2),
                      key=rank, reverse=True)

    def walk_share_tree(self, stoken, pwd_id, items, *, max_entries=5000, max_depth=8,
                        max_dirs=120, season=None, priority_terms=(), allow_truncated=False,
                        include_extras=None):
        """Read a bounded inventory. Partial results never become strict snapshots."""
        from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage
        scope, account = self.drive.inventory_scope(pwd_id)
        key = (scope, account, season)
        now = time.monotonic()
        include_extras = season is None if include_extras is None else include_extras
        with _SHARE_TREE_CACHE_LOCK:
            keys = () if getattr(_request_context, "fresh_inventory", False) else ((scope, account, None), key)
            for cache_key in keys:
                cached = _SHARE_TREE_CACHE.get(cache_key)
                if cached and cached[0] > now:
                    tree = cached[1]
                    if (tree['entry_count'] <= max_entries and tree['dir_count'] <= max_dirs
                            and tree['max_depth_seen'] <= max_depth
                            and (not include_extras or not tree.get('extras_skipped'))):
                        _SHARE_TREE_CACHE.move_to_end(cache_key)
                        return copy.deepcopy(tree)
                elif cached:
                    _SHARE_TREE_CACHE.pop(cache_key, None)
        result = {'files': [], 'other_counts': {'archives': 0, 'images': 0, 'other': 0},
                  'dirs': [], 'dir_count': 0, 'max_depth_seen': 0, 'entry_count': 0,
                  'truncated': False, 'truncation_reason': '', 'scan_season': season,
                  'extras_skipped': False}
        seen, season_structure = set(), set()
        pending, sequence = [], itertools.count()
        terms = tuple(str(term).casefold() for term in priority_terms if term)
        priority_seasons = set().union(*(_extract_season_coverage(term) or set() for term in terms)) if terms else set()
        if season is not None:
            priority_seasons = {season}

        def truncate(reason):
            if not allow_truncated:
                if getattr(_request_context, "saving", False):
                            raise SelectionError("inventory_incomplete")
                raise TransferFailed('分享目录检查不完整: ' + reason)
            result['truncated'] = True
            if not result['truncation_reason']:
                result['truncation_reason'] = reason

        def near_deadline():
            deadline = getattr(_request_context, 'deadline', None)
            return deadline is not None and deadline - time.monotonic() <= 0.15

        def collect(entries, parent, path, depth):
            for item in entries:
                if result['entry_count'] >= max_entries:
                    truncate('max_entries')
                    return
                result['entry_count'] += 1
                name = item.get('file_name', '')
                if not isinstance(name, str) or not name or '/' in name or '\\' in name or name in ('.', '..'):
                    continue
                relative = '/'.join((*path, name))
                if item.get('dir'):
                    covered = _extract_season_coverage(name)
                    if covered:
                        season_structure.update(covered)
                    if season is not None and covered is not None and season not in covered:
                        continue
                    extra = bool(_EXTRAS_RE.search(name))
                    if extra and not include_extras and season != 0:
                        result['extras_skipped'] = True
                        continue
                    fid = str(item.get('fid') or '')
                    if not fid or fid in seen:
                        continue
                    seen.add(fid)
                    if depth >= max_depth:
                        truncate('max_depth')
                        continue
                    priority = (int(extra), -int(any(term in relative.casefold() for term in terms)),
                                -int(bool(covered and priority_seasons.intersection(covered))),
                                -int(quality_hint(name)['tier'] != 'unknown'), depth)
                    heapq.heappush(pending, (priority, next(sequence), fid, (*path, name), depth + 1))
                elif (is_candidate_video(name, item.get('size') or 0)
                      or os.path.splitext(name)[1].lower() in SUBTITLE_EXTS
                      and 0 < (item.get('size') or 0) < 15*1024**2):
                    result['files'].append(dict(item, parent_fid=parent, relative_path=relative))
                else:
                    ext = os.path.splitext(name)[1].lower()
                    kind = ('archives' if ext in {'.zip', '.rar', '.7z', '.tar', '.gz', '.iso', '.bz2'}
                            else 'images' if ext in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'} else 'other')
                    result['other_counts'][kind] += 1

        collect(items, '0', (), 0)
        while pending:
            if result['entry_count'] >= max_entries:
                truncate('max_entries')
                break
            if result['dir_count'] >= max_dirs:
                truncate('max_dirs')
                break
            if near_deadline():
                truncate('deadline')
                break
            _, _, fid, path, depth = heapq.heappop(pending)
            try:
                entries = self.drive.list_share_children(stoken, pwd_id, fid)
            except (TransferFailed, TransferNotReady) as exc:
                if near_deadline():
                    truncate('deadline')
                    break
                if '分页不完整' in str(exc):
                    truncate('pagination')
                    collect(getattr(exc, 'partial_items', ()), fid, path, depth)
                    continue
                raise
            result['dirs'].append('/'.join(path))
            result['dir_count'] += 1
            result['max_depth_seen'] = max(result['max_depth_seen'], depth)
            collect(entries, fid, path, depth)
        for item in result['files']:
            item['season_structure'] = sorted(season_structure)
        if not result['truncated']:
            with _SHARE_TREE_CACHE_LOCK:
                _SHARE_TREE_CACHE[key] = (time.monotonic() + 600, copy.deepcopy(result))
                _SHARE_TREE_CACHE.move_to_end(key)
                while len(_SHARE_TREE_CACHE) > _SHARE_TREE_CACHE_LIMIT:
                    _SHARE_TREE_CACHE.popitem(last=False)
        return result

    def share_files(self, stoken, pwd_id, items, max_entries=3000, max_depth=8, *, season=None):
        """Strict complete snapshot used by transfer and auditor callers."""
        return self.walk_share_tree(stoken, pwd_id, items, max_entries=max_entries,
                                    max_depth=max_depth, season=season)['files']

    def select_share_video(self, files, title, season, episode, *, aliases=(), variant="",
                           selected_fid="", episode_offset=0, aired="", share_title="",
                           preferred_dir="", preferred_tier="", episode_title="",
                           work_context=None, share_url="", inventory_revision=None):
        matches = self.match_share_videos(files, title, season, episode, aliases=aliases,
                                         variant=variant, selected_fid=selected_fid,
                                         episode_offset=episode_offset, aired=aired,
                                         share_title=share_title, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier, episode_title=episode_title,
                                         work_context=work_context, share_url=share_url,
                                         inventory_revision=inventory_revision)
        result = getattr(_request_context, 'last_match_resolution', None)
        if (not matches and not selected_fid and not episode and result
                and any(d.code == "multiple_unproven_features" for d in result.decisions.values())):
            raise SelectionError("multiple_unproven_features")
        if selected_fid:
            exact = [match for match in matches if str(match["share"].get("fid")) == str(selected_fid)]
            return exact[0] if len(exact) == 1 else None
        return matches[0] if matches else None

    def match_share_videos(self, files, title, season, episode, *, aliases=(), variant="",
                           selected_fid="", episode_offset=0, aired="", share_title="",
                           preferred_dir="", preferred_tier="", episode_title="",
                           work_context=None, share_url="", inventory_revision=None, complete=True):
        from quark_vod.engine.matching.source_identity import WorkContext, resolve_inventory
        context = work_context or WorkContext(title, season, episode, tuple(aliases), variant,
                                              aired, episode_title, episode_offset=episode_offset)
        if work_context is not None and episode_offset:
            from dataclasses import replace
            context = replace(context, episode_offset=episode_offset)
        from quark_vod.engine.matching import source_bindings
        bindings = source_bindings.get_bindings(share_url, context, files) if share_url else {}
        resolution = resolve_inventory(self, files, context, selected_fid=selected_fid,
            share_title=share_title, preferred_dir=preferred_dir, preferred_tier=preferred_tier,
            bindings=bindings, inventory_revision=inventory_revision, complete=complete)
        saving = getattr(_request_context, "saving", False)
        if (complete and not resolution.matches and resolution.selection_code != "selection_stale"
                and not getattr(_request_context, "profile_read_only", False)):
            try:
                from quark_vod.engine.matching.source_identity_ai import adjudicate_identity
                checked = adjudicate_identity(
                    self, files, context, resolution, share_title=share_title, preferred_dir=preferred_dir,
                    preferred_tier=preferred_tier, bindings=bindings, share_url=share_url,
                    cache_only=saving or bool(selected_fid),
                )
                if not selected_fid:
                    resolution = checked
                elif checked is not resolution:
                    exact = [v for v in checked.matches if str(v["share"].get("fid")) == str(selected_fid)]
                    if len(exact) == 1:
                        from dataclasses import replace
                        resolution = replace(checked, matches=exact, selection_code="matched")
            except Exception:
                pass  # Optional identity assistance must never interrupt playback.
        _request_context.last_match_resolution = resolution
        return resolution.matches
