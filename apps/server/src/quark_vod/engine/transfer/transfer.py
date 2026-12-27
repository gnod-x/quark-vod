"""One transfer lifecycle shared by every drive adapter."""

import copy
import hashlib
import heapq
import itertools
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import download_http
from quark_vod.engine.matching import name_parser
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.drives.drive_protocol import Drive, LeasedOperations
from quark_vod.engine.transfer.transfer_confirmation import SaveConfirmation, guard_other_intents, source_identity
from quark_vod.engine.drives.drives import DriveError, parse_share as parse_drive_share, persisted_drive_id, require_drive
from quark_vod.engine.transfer.transfer_runtime import (
    VIDEO_EXTS, SUBTITLE_EXTS,
    is_candidate_video, is_poisoned_fake_header, detect_video_magic,
    TransferNotReady, TransferNeedsReview, TransferFailed,
    ConfirmedNonVideo, _request_context, _transfer_semaphore,
    _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK, _SHARE_TREE_CACHE_LIMIT,
    _EXTRAS_RE,
)


class TransferService(LeasedOperations):
    """Provider-neutral inspection, selection, durable save and recovery."""

    def __init__(self, drive: Drive):
        self.drive = drive

    @property
    def drive_id(self):
        return self.drive.drive_id

    @property
    def paths(self):
        return self.drive.paths

    @property
    def ol(self):
        return self.drive.ol

    def is_ready(self):
        return self.drive.is_ready() is True

    def resolve_share(self, share_url, *, account="scout"):
        if account == "scout":
            return self.drive.resolve_share(share_url)
        return self.drive.resolve_share(share_url, account=account)

    def source_slot(self, work, share_ref, selected_fid, transfer_id=None):
        # Keep existing Quark deterministic slots readable after upgrade.
        identity = repr((*work.args, work.variant, share_ref.share_id, selected_fid)).encode()
        if self.drive.drive_id != "quark":
            identity += repr((self.drive.drive_id, self.drive.account_scope())).encode()
            from quark_vod.engine.drives.drive_plugins import implementation
            identity += implementation(self.drive.drive_id).encode()
        from quark_vod.engine.transfer.transfer_recovery import isolated_identity
        identity = isolated_identity(work, transfer_id, identity)
        return self.drive.paths.root.rstrip("/") + "/vod_" + hashlib.sha256(identity).hexdigest()[:24]

    def list_remote(self, path):
        if self.drive.paths.write(path) != self.drive.paths.root and not self.drive.paths.contains(path):
            raise TransferFailed("远端目录超出所属网盘点播根目录")
        return self.drive.list_path(path)

    def playback_url(self, path):
        if not self.drive.paths.contains(path):
            raise TransferFailed("播放路径超出所属网盘点播根目录")
        return self.drive.media_url(path)

    def remote_exists(self, path):
        if not self.drive.paths.contains(path):
            raise TransferFailed("文件路径超出所属网盘点播根目录")
        result = self.drive.exists(path)
        if type(result) is not bool:
            raise TransferNotReady("远端文件存在性尚未确认")
        return result

    def delete_remote(self, path, *, expected_fid=None, expected_size=None, destination=None):
        if not self.drive.paths.contains(path):
            raise TransferFailed("删除路径超出所属网盘点播根目录")
        options = {}
        if expected_fid is not None:
            options.update(expected_fid=expected_fid, expected_size=expected_size, destination=destination)
        if self.drive.remove(path, **options) is not True:
            raise TransferNotReady("所属网盘未确认删除，保存状态已保留")
        return True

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


    def sniff_and_fix_file(self, it, parent_path):
        """Inspect an exact saved object and repair its extension only after a valid prefix read."""
        fid = it.get("fid")
        name = it.get("name", "")
        size = it.get("size", 0)

        # 仅对大于 50MB 的非标准视频后缀文件进行嗅探
        if size < 50 * 1024 * 1024 or not fid:
            return None

        ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
        if ext in VIDEO_EXTS:
            return None

        # Require an exact 64-byte prefix and the persisted full object size.
        correct_ext = None
        head = b""
        real_path = f"{parent_path}/{name}"
        play_path = self.drive.paths.play(real_path)
        try:
            self.drive.refresh_playback(self.drive.paths.play(parent_path))
            url = self.drive.direct_url(play_path)
            if url:
                req = urllib.request.Request(url, headers={
                    "Range": "bytes=0-63", "Accept-Encoding": "identity", "User-Agent": "Mozilla/5.0",
                })
                with download_http.urlopen(req, timeout=5) as resp:
                    head = resp.read(65)
                    headers = getattr(resp, "headers", {})
                    content_range = headers.get("Content-Range", "") if headers else ""
                    content_length = headers.get("Content-Length") if headers else None
                    content_encoding = (headers.get("Content-Encoding", "identity") if headers else "identity").lower()
                    content_type = (headers.get("Content-Type", "") if headers else "").lower()
                    exact_range = bool(re.fullmatch(
                        rf"bytes 0-63/{int(size)}", str(content_range).strip(), re.IGNORECASE))
                    exact_length = content_length is None or str(content_length).strip() == "64"
                    valid_probe = (
                        getattr(resp, "status", None) == 206
                        and exact_range
                        and exact_length
                        and content_encoding in ("", "identity")
                        and len(head) == 64
                        and not any(kind in content_type for kind in ("text/", "html", "json", "xml"))
                    )
                    if valid_probe:
                        correct_ext = detect_video_magic(head)
                        if is_poisoned_fake_header(head):
                            correct_ext = detect_video_magic(head[8:])
                        if not correct_ext:
                            nonvideo_signatures = (
                                b"%PDF-", b"PK\x03\x04", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c",
                                b"\x1f\x8b", b"fLaC", b"MZ", b"SQLite format 3\x00",
                            )
                            if head.startswith(nonvideo_signatures):
                                raise ConfirmedNonVideo("文件头确认是已知非视频格式")
        except ConfirmedNonVideo:
            raise
        except Exception:
            pass

        # An unreadable header is transient even for .mkv1/.mp41.
        # The extension must never fabricate successful magic verification.
        if correct_ext:
            if ext:
                new_name = name[:len(name) - len(ext)] + correct_ext
            else:
                new_name = name + correct_ext

            ok = self.drive.rename_file(fid, new_name)
            if ok is True:
                print(f"[{config.SERVICE_NAME}] 已核实视频格式并改名为 {correct_ext} 后缀", flush=True)
                try:
                    self.drive.refresh_playback(self.drive.paths.play(parent_path))
                except Exception:
                    pass
                return {"path": f"{parent_path}/{new_name}", "name": new_name, "size": size, "fid": fid}
        return None


    @staticmethod
    def extract_episode_num(path_or_name, season=1):
        from quark_vod.engine.matching.episode_rules import extract_episode_num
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
        from quark_vod.engine.quality.quality import video_rank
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
                return sorted(big_unmarked, key=video_rank, reverse=True)
            if len(vids) > 1:
                ep_counts = 0
                for v in vids:
                    ep_val = cls.extract_episode_num(v["path"], 1)
                    if ep_val is not None and ep_val > 0:
                        ep_counts += 1
                if ep_counts >= 2 or (len(vids) >= 3 and ep_counts >= 1):
                    # 检测到明显的剧集/短剧大包特征，拒绝冒充单部电影
                    return []
            return sorted(vids, key=video_rank, reverse=True)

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
                      key=video_rank, reverse=True)


    def transfer(self, cat, title, season, episode, share_url, share_pwd="", *, variant='', selected_fid='', transfer_id=None,
                 preferred_dir="", preferred_tier="", share_title="", selection_ref="", expected_file=""):
        """Select, save and confirm a single target under the shared work lock."""
        from quark_vod.infrastructure.database.coordination import playback_lease, file_lock
        from quark_vod.engine.matching.identity import Work
        work = Work(cat, title, season, episode, variant)
        _request_context.last_selected_video = None
        name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
        with playback_lease(), file_lock(name, timeout=config.TRANSFER_TIMEOUT), _transfer_semaphore:
            prior_deadline = getattr(_request_context, 'deadline', None)
            _request_context.deadline = time.monotonic() + config.TRANSFER_TIMEOUT
            try:
                return self._do_transfer(*work.args, share_url, share_pwd, variant=variant, selected_fid=selected_fid,
                                         _transfer_id=transfer_id, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier, share_title=share_title,
                                         selection_ref=selection_ref, expected_file=expected_file)
            finally:
                _request_context.deadline = prior_deadline


    def walk_share_tree(self, stoken, pwd_id, items, *, max_entries=5000, max_depth=8,
                        max_dirs=120, season=None, priority_terms=(), allow_truncated=False,
                        include_extras=None):
        """Read a bounded inventory. Partial results never become strict snapshots."""
        from quark_vod.engine.search.search import _extract_season_coverage
        from quark_vod.engine.quality.quality import quality_hint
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
                    from quark_vod.engine.matching.selection_snapshot import SelectionError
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


    def check_resume_selection(self, work, previous, share_ref, selected_fid):
        """A new choice must not claim the success of a different in-flight save."""
        from quark_vod.engine.matching.selection_snapshot import SelectionError

        try:
            original = parse_drive_share(previous["share_url"] or "")
        except DriveError:
            raise TransferNeedsReview("原分享身份不完整，请先核验原任务") from None
        if original.scope_key != share_ref.scope_key:
            raise SelectionError("save_intent_unconfirmed")
        if not selected_fid:
            # Ordinary playback resumes the original intent without a preview.
            return
        target = previous["save_target"]
        if not self.paths.leaf_parts(target):
            raise TransferNeedsReview("无法核验原转存目标，请先核验原任务")
        # Source IDs live in the deterministic slot. save_file_fid, if present,
        # identifies the destination and cannot be compared with a source ID.
        # HTTP carries strings, while a drive can return an integer ID. Preserve
        # the original type used to generate slots, including leading zeroes.
        ids = [selected_fid]
        if isinstance(selected_fid, str) and re.fullmatch(r"[1-9][0-9]{0,511}", selected_fid):
            ids.append(int(selected_fid))
        parent = self.paths.write(target).rsplit("/", 1)[0]
        if not any(self.source_slot(work, share_ref, fid, transfer_id=previous["id"]) == parent
                   for fid in ids):
            raise SelectionError("save_intent_unconfirmed")

    def _resume_save(self, work, previous, *, _transfer_id=None):
        """Read only the persisted destination. Never re-open a public share."""
        attempt = SaveConfirmation(self, work, previous, staged=_transfer_id is not None)
        return attempt.confirm(previous["save_target"], previous["file_size"])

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
            from quark_vod.engine.matching.selection_snapshot import SelectionError
            raise SelectionError("multiple_unproven_features")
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


    def _do_transfer(self, cat, title, season, episode, share_url, share_pwd='', *, variant='', selected_fid='',
                     _transfer_id=None, preferred_dir='', preferred_tier='', share_title='',
                     selection_ref="", expected_file=""):
        """Save one selected video into a deterministic work/source directory.

        A durable save intent plus task ID prevents blind duplicate saves after a
        timeout/restart. Readback uses exact names inside this work's directory.
        No whole-package copying, filename prefix guesses or speculative sibling
        activation. Repeated requests reuse the saved leaf before any write.
        """
        from quark_vod.engine.matching.identity import Work
        work = Work(cat, title, season, episode, variant)
        try:
            share_ref = parse_drive_share(share_url)
            require_drive(share_ref, "save")
        except DriveError as exc:
            raise TransferFailed(str(exc)) from None
        if share_ref.drive_id != self.drive.drive_id:
            raise TransferFailed("分享所属网盘与当前驱动不同")
        if season > 0 and not selected_fid and not (preferred_dir or preferred_tier):
            try:
                from quark_vod.application.automation import season_preferences
                from quark_vod.engine.search.panshare_matrix import canonical_share
                pref = season_preferences.get_season_preference(cat, title, season, variant=variant)
                if pref and not db.is_dead_source(pref.get('share_url', '')):
                    preferred_tier = pref.get('preferred_tier') or ''
                    if canonical_share(share_url) == pref.get('share_url'):
                        preferred_dir = pref.get('dir_prefix') or ''
            except Exception:
                preferred_dir = preferred_tier = ''
        previous = (db.get_transfer_by_id(_transfer_id) if _transfer_id is not None
                    else db.get_transfer(*work.args, **work.options))
        if _transfer_id is not None and not previous:
            raise TransferNeedsReview("候选转存记录不存在")
        if previous and (previous["cat"],previous["title"],previous["season"],previous["episode"],previous["variant"]) != (*work.args,work.variant):
            raise ValueError("transfer id does not match the requested work")
        previous = dict(previous) if previous else {}
        if previous and _transfer_id is None:
            from quark_vod.engine.transfer import replacement
            journal = replacement.read_journal(work)
            if (journal and journal["candidate_id"] == previous["id"]
                    and journal["phase"] != "committed"):
                if not replacement._same_share(previous["share_url"], share_url):
                    raise TransferNeedsReview("未发布候选只能接续原分享")
                # Automatic replacement may have resolved a file after the
                # original share-only request. A regular playback retry must
                # recheck that same leaf, including isolated recovery retries.
                original_fid = journal.get("resolved_fid") or journal["selected_fid"]
                if selected_fid and selected_fid != original_fid:
                    raise TransferNeedsReview("未发布候选只能接续原文件")
                selected_fid = original_fid
                expected_file = journal.get("source_signature") or expected_file
                # A normal playback retry may reconcile an unknown submission,
                # but only replacement can activate and publish the candidate.
                _transfer_id = previous["id"]
        from quark_vod.engine.transfer.transfer_runtime import incomplete_save
        if incomplete_save(previous):
            raise TransferNeedsReview("历史保存记录不完整，已保留原任务，请先核验网盘结果")
        if not previous.get("save_started_at") and not previous.get("remote_path"):
            guard_other_intents(work, previous.get("id"))
        if previous and persisted_drive_id(previous) != self.drive_id:
            if (_transfer_id is not None or previous.get("remote_path") or previous.get("save_started_at")
                    or previous["status"] not in ("pending", "searching", "failed", "cleaned")):
                raise TransferFailed("持久任务属于其他网盘，不能覆盖或接续")
            previous = {}
        from quark_vod.engine.drives import drive_owners
        if previous.get("status") == "cleaned":
            if _transfer_id is not None:
                raise TransferNeedsReview("候选已清理，不能重用原记录")
            previous = {}
        if previous:
            drive_owners.require(previous, self)
        if previous.get("save_started_at"):
            self.check_resume_selection(work, previous, share_ref, selected_fid)
            if selection_ref:
                from quark_vod.engine.matching import selection_snapshot
                if not selected_fid:
                    raise selection_snapshot.SelectionError("selection_stale")
                _, signature = selection_snapshot.verify(
                    selection_ref, work, strm_manager.library_work_context(*work.args, **work.options),
                    share_url, share_title, selected_fid, replacing=_transfer_id is not None,
                    pending=previous,
                )
                if expected_file and expected_file != signature:
                    raise selection_snapshot.SelectionError("selection_stale")
        self.drive.ensure_ready()
        if previous.get("save_started_at"):
            return self._resume_save(work, previous, _transfer_id=_transfer_id)
        if previous.get("remote_path"):
            if (previous["status"] == "done" and self.paths.contains(previous["remote_path"])
                    and previous["share_url"] == share_url and not selected_fid):
                return previous["id"], previous["remote_path"]
            raise TransferNeedsReview("已有保存对象，请通过换源流程处理")
        if previous:
            tid = db.upsert_transfer(*work.args, **work.options, _transfer_id=previous["id"], _expected=previous,
                                     status="searching", share_url=share_url, share_pwd=share_pwd,
                                     pan_type=share_ref.drive_id, error=None)
        else:
            tid = db.create_transfer(*work.args, **work.options, share_url=share_url,
                                     share_pwd=share_pwd, status="searching", pan_type=share_ref.drive_id)
        attempt = SaveConfirmation(self, work, db.get_transfer_by_id(tid), staged=_transfer_id is not None)
        try:
            drive_owners.bind(tid, self)
            from quark_vod.engine.transfer.transfer_recovery import recovery_selection
            selected_fid = recovery_selection(work, tid, selected_fid)
            from quark_vod.engine.matching import selection_snapshot

            context = strm_manager.library_work_context(*work.args, **work.options)
            if selection_ref:
                context, preview_file = selection_snapshot.verify(
                    selection_ref, work, context, share_url, share_title, selected_fid,
                    replacing=_transfer_id is not None,
                )
                if expected_file and preview_file != expected_file:
                    raise selection_snapshot.SelectionError("selection_stale")
                expected_file = preview_file
            if context.metadata_issue:
                raise selection_snapshot.SelectionError("metadata_conflict")
            previous_fresh = getattr(_request_context, "fresh_inventory", False)
            previous_saving = getattr(_request_context, "saving", False)
            _request_context.fresh_inventory = True
            _request_context.saving = True
            _request_context.last_match_resolution = None
            try:
                stoken, pwd_id, root_items = self.drive.resolve_share(share_url)
                files = self.share_files(stoken, pwd_id, root_items, season=season if episode else None)
                if expected_file:
                    selection_snapshot.check_target(files, selected_fid, expected_file)
                offset = strm_manager.episode_context(*work.args)[0] if episode else 0
                best = self.select_share_video(
                    files, context.title, season, episode, aliases=context.aliases, variant=variant,
                    selected_fid=selected_fid, episode_offset=offset, aired=context.aired,
                    episode_title=context.episode_title, preferred_dir=preferred_dir,
                    preferred_tier=preferred_tier, share_title=share_title, work_context=context,
                    share_url=share_url,
                )
            finally:
                _request_context.fresh_inventory = previous_fresh
                _request_context.saving = previous_saving
            if not best:
                raise selection_snapshot.failed_selection(_request_context.last_match_resolution)
            if not episode and best["size"] < 350 * 1024**2:
                raise selection_snapshot.SelectionError("short")
            selected = best['share']
            if (selected_fid and str(selected.get("fid")) != str(selected_fid)) or (
                sum(str(f.get("fid")) == str(selected.get("fid")) for f in files) != 1
            ):
                raise selection_snapshot.SelectionError("selection_stale")
            _request_context.last_selected_video = best
            identity = source_identity(selected)
            prepared = self.drive.prepare_save(share_url, stoken, pwd_id, selected)
            selected = prepared[2]
            if (source_identity(selected) != identity or best["size"] != identity[3]
                    or selected.get("ban") is True or selected.get("bad_content") is True):
                raise selection_snapshot.SelectionError("selection_stale")
            slot = self.source_slot(work, share_ref, selected["fid"], transfer_id=tid)
            tid, target = attempt.confirm(slot + "/" + selected["file_name"], best["size"],
                                          prepared=prepared)
            try:
                from quark_vod.application.playback.subtitles import queue_companions
                if self.drive.drive_id == 'quark':
                    queue_companions(self,work,tid,files,selected,share_url,slot)
            except Exception as subtitle_error:
                print(f'[{config.SERVICE_NAME}] 外挂字幕暂缓: {type(subtitle_error).__name__}',flush=True)
            return tid, target
        except Exception as exc:
            attempt.fail(exc)
            raise

    def _discard_confirmed_nonvideo(self, work, previous, item, slot):
        """Terminal invalid media may fall back only after exact cleanup succeeds."""
        from quark_vod.workers.cleanup import cleanup
        state_options = dict(work.options, _transfer_id=previous["id"], _expected=previous)
        expected=self.drive.paths.root+'/vod_'
        if not slot.startswith(expected) or '/' in slot[len(self.drive.paths.root)+1:]:
            raise TransferNotReady('伪装文件槽位边界无法确认')
        slot_fid=self.drive.folder_id(slot)
        if not slot_fid:raise TransferNotReady('伪装文件目录身份无法确认')
        entries=self.drive.list_folder(slot_fid)
        if (len(entries)!=1 or entries[0].get('is_dir')
                or str(entries[0].get('fid'))!=str(item.get('fid'))):
            raise TransferNotReady('伪装文件槽位含未确认内容，需管理员核查')
        con=db._conn()
        refs=con.execute("SELECT id FROM transfers WHERE id<>? AND "
                         "(remote_path LIKE ? OR save_target LIKE ?)",
                         (previous.get('id',-1),slot+'/%',slot+'/%')).fetchall()
        if refs: raise TransferNotReady('伪装文件槽位仍有共享引用')
        from quark_vod.engine.drives.drive_owners import deletion_fid
        target = slot + "/" + item["name"]

        def still_owned():
            return (cleanup.exclusive_leaf(self, target, previous)
                    and self.drive.folder_id(slot) == slot_fid
                    and str(deletion_fid(previous, self)) == str(item["fid"])
                    and cleanup._registered_leaf(self, target, [previous],
                        listing=lambda _: self.drive.list_folder(slot_fid)))

        if not still_owned():
            raise TransferNotReady('无法核实非视频文件归属，已保留原记录')
        if previous.get('id') and not cleanup._restore_all(previous, verbose=False):
            raise TransferNotReady('伪装文件入口恢复失败')
        if not still_owned():
            raise TransferNotReady('非视频文件身份已变化，已保留原记录')
        if not cleanup.delete_verified(self, target, [previous]):
            raise TransferNotReady("非视频删除未确认")
        db.upsert_transfer(*work.args,**state_options,save_started_at=None,save_target=None,
                           save_task_id=None,save_file_fid=None,remote_path=None,status='failed',
                           error='分享内为非视频伪装文件')
        if previous.get('share_url'):
            db.mark_dead_source(previous['share_url'],'panshare','分享内为非视频伪装文件')
