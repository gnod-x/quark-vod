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

from . import config, coordination, db, download_http, name_parser, strm_manager
from .drives import DriveError, parse_share as parse_drive_share, require_drive
from .transfer_runtime import (
    UA, VIDEO_EXTS, DISGUISE_EXTS, REJECTED_EXTS, SUBTITLE_EXTS,
    DISGUISE_MIN_SIZE, is_candidate_video, is_poisoned_fake_header, detect_video_magic,
    TransferNotReady, TransferTaskFailed, TransferNeedsReview, TransferFailed,
    ConfirmedNonVideo, SaveRejected, _request_context, _transfer_semaphore,
    _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK, _SHARE_TREE_CACHE_LIMIT,
    _EXTRAS_RE, _is_structural_subdir,
)

class TransferService:
    """Provider-neutral inspection, selection, durable save and recovery."""

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if not name.startswith("_") and callable(value):
            from .drive_plugins import guard_callable
            return guard_callable(self, name, value)
        return value

    def __init__(self, drive):
        self.drive = drive

    def __getattr__(self, name):
        drive = self.__dict__.get("drive")
        if drive is None or drive is self:
            raise AttributeError(name)
        return getattr(drive, name)

    def source_slot(self, work, share_ref, selected_fid, transfer_id=None):
        # Keep existing Quark deterministic slots readable after upgrade.
        identity = repr((*work.args, work.variant, share_ref.share_id, selected_fid)).encode()
        if self.drive.drive_id != "quark":
            identity += repr((self.drive.drive_id, self.drive.account_scope())).encode()
            from .drive_plugins import implementation
            identity += implementation(self.drive.drive_id).encode()
        from .transfer_recovery import isolated_identity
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

    def delete_remote(self, path):
        if not self.drive.paths.contains(path):
            raise TransferFailed("删除路径超出所属网盘点播根目录")
        if self.drive.remove(path) is not True:
            raise TransferNotReady("所属网盘未确认删除，保存状态已保留")
        return True

    def inspect_share_video(self, share_url, title, season=0, episode=0, timeout=60, *,
                            aliases=(), variant="", selected_fid="", preferred_dir="",
                            preferred_tier="", aired="", episode_title="", work_context=None):
        """Read-only bounded share inspection; reuse the real transfer selector."""
        previous = getattr(_request_context, 'deadline', None)
        _request_context.deadline = min(previous, time.monotonic()+timeout) if previous else time.monotonic()+timeout
        try:
            token, pwd_id, roots = self.drive.resolve_share(share_url)
            files = self.share_files(token, pwd_id, roots, season=season if episode else None)
            return self.select_share_video(files, title, season, episode, aliases=aliases, variant=variant,
                                           selected_fid=selected_fid, preferred_dir=preferred_dir,
                                           preferred_tier=preferred_tier, share_title='',
                                           aired=aired, episode_title=episode_title,
                                           work_context=work_context, share_url=share_url)
        finally:
            _request_context.deadline = previous


    def sniff_and_fix_file(self, it, parent_path):
        """嗅探伪装格式视频（如 >50MB 的 .mp3/.pdf/.apk 或无后缀大文件），自动识别真实视频魔数并重命名扶正。"""
        fid = it.get("fid")
        name = it.get("name", "")
        size = it.get("size", 0)

        # 仅对大于 50MB 的非标准视频后缀文件进行嗅探
        if size < 50 * 1024 * 1024 or not fid:
            return None

        ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
        if ext in VIDEO_EXTS:
            return None

        # 优先通过 OpenList 直链（Range 0-15）低开销读取前 16 字节
        correct_ext = None
        head = b""
        real_path = f"{parent_path}/{name}"
        play_path = self.drive.paths.play(real_path)
        try:
            if self.drive:
                # OpenList may cache the destination slot immediately after save.
                self.drive.refresh_playback(self.drive.paths.play(parent_path))
            url = self.drive.direct_url(play_path) if self.drive else None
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
            if ok:
                print(f"[QuarkTransfer] [格式扶正] 发现伪装视频: {name} ({size/1024/1024:.1f}MB) -> 自动重命名为: {new_name}", flush=True)
                if self.drive:
                    try:
                        self.drive.refresh_playback(self.drive.paths.play(parent_path))
                    except Exception:
                        pass
                return {"path": f"{parent_path}/{new_name}", "name": new_name, "size": size, "fid": fid}
        return None


    def scan_videos(self, remote_dir, max_depth=3):
        """递归扫描目录下所有视频文件，返回 [{path, name, size, fid}]。

        2026-10-16 重构：改用夸克官方 API 列目录（实时），
        不再依赖 OpenList 的缓存列表（后者会误判转存失败）。
        集成伪装格式（如大体积 .mp3/.pdf 等）自动嗅探与重命名扶正。
        2026-10-19 修复：若传入的本身即为单个视频文件（非目录），直接返回自身，
        杜绝单片电影转存后因调用 _quark_list 误报“未在目录下找到任何视频文件”。
        """
        results = []

        # 1. 若 remote_dir 自身扩展名已是标准视频文件，直接作为单视频项返回
        ext_direct = ("." + remote_dir.rsplit(".", 1)[1].lower()) if "." in remote_dir else ""
        if ext_direct in VIDEO_EXTS:
            fname = remote_dir.rsplit("/", 1)[-1]
            return [{"path": remote_dir, "name": fname, "size": 0, "fid": None}]

        def _walk(path, depth):
            try:
                entries = self.drive.list_path(path)
            except Exception:
                return
            for it in entries:
                name = it["name"]
                p = f"{path}/{name}"
                if it["is_dir"]:
                    if depth < max_depth:
                        _walk(p, depth + 1)
                else:
                    ext = ("." + name.rsplit(".", 1)[1].lower()) if "." in name else ""
                    if ext in VIDEO_EXTS:
                        results.append({"path": p, "name": name, "size": it["size"], "fid": it.get("fid")})
                    elif it.get("size", 0) > 50 * 1024 * 1024:
                        fixed = self.sniff_and_fix_file(it, path)
                        if fixed:
                            results.append(fixed)

        _walk(remote_dir, 1)
        return results


    @staticmethod
    def extract_episode_num(path_or_name, season=1):
        from .episode_rules import extract_episode_num
        return extract_episode_num(path_or_name, season)


    @classmethod
    def prefetch_episodes(cls, names, season=1):
        """AI 文件名解析预热（2026-11-13 试点）。

        对一组文件名做「一次批量」AI 复核并回填缓存，返回 {name: episode}。
        之后同一组文件在各处调用 extract_episode_num 时会直接命中缓存，
        不再逐条触发模型请求——这正是本设计避免 N×RT 的关键。

        AI 不可用/关闭/熔断时自动退回纯规则结果，语义与 extract_episode_num 一致。
        """
        if getattr(_request_context, 'profile_read_only', False):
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
        from .quality import video_rank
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
            # 2026-11-13：整组一次性 AI 复核（只复核规则 weak/none 分区），
            # 避免下面三处循环逐文件触发模型请求。
            ep1 = cls.prefetch_episodes([v["path"] for v in vids], season=1)
            big_unmarked = [v for v in vids
                            if (v.get("size") or 0) >= 500 * 1024 * 1024
                            and cls._lookup_ep(v["path"], 1, ep1) is None]
            if big_unmarked:
                return sorted(big_unmarked, key=video_rank, reverse=True)
            if len(vids) > 1:
                ep_counts = 0
                for v in vids:
                    ep_val = cls._lookup_ep(v["path"], 1, ep1)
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


    @classmethod
    def match_all_episodes(cls, vids, season=1):
        """扫描多集视频列表，提取出同季每一集最佳画质视频映射 {episode: video_dict}。"""
        ep_map = {}
        ep_all = cls.prefetch_episodes([v["path"] for v in vids], season=season)
        for v in vids:
            ep = cls._lookup_ep(v["path"], season, ep_all)
            if ep and ep > 0:
                # 剔除小于 80MB 的超小片头/短剧视频，保障整季批量激活全部为高清正片
                if v.get("size", 0) < 80 * 1024 * 1024:
                    continue
                if ep not in ep_map or v["size"] > ep_map[ep]["size"]:
                    ep_map[ep] = v
        return ep_map


    def transfer(self, cat, title, season, episode, share_url, share_pwd="", *, variant='', selected_fid='', transfer_id=None,
                 preferred_dir="", preferred_tier=""):
        """完整转存流程：转存 -> 移入点播目录 -> 匹配视频文件 -> 入库排队清理。

        返回 (transfer_id, video_remote_path)。
        """
        from .coordination import playback_lease, file_lock
        from .identity import Work
        work = Work(cat, title, season, episode, variant)
        _request_context.last_selected_video = None
        name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
        with playback_lease(), file_lock(name, timeout=config.TRANSFER_TIMEOUT), _transfer_semaphore:
            prior_deadline = getattr(_request_context, 'deadline', None)
            _request_context.deadline = time.monotonic() + config.TRANSFER_TIMEOUT
            try:
                return self._do_transfer(*work.args, share_url, share_pwd, variant=variant, selected_fid=selected_fid,
                                         _transfer_id=transfer_id, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier)
            finally:
                _request_context.deadline = prior_deadline


    def walk_share_tree(self, stoken, pwd_id, items, *, max_entries=5000, max_depth=8,
                        max_dirs=120, season=None, priority_terms=(), allow_truncated=False,
                        include_extras=None):
        """Read a bounded inventory. Partial results never become strict snapshots."""
        from .search import _extract_season_coverage
        from .quality import quality_hint
        scope, account = self.drive.inventory_scope(pwd_id)
        key = (scope, account, season)
        now = time.monotonic()
        include_extras = season is None if include_extras is None else include_extras
        with _SHARE_TREE_CACHE_LOCK:
            for cache_key in ((key[0], key[1], None), key):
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


    def _resume_save(self, work, previous, *, _transfer_id=None):
        """Resolve persisted save intent even if the public share later disappears."""
        state_options = dict(work.options)
        if _transfer_id is not None:
            state_options["_transfer_id"] = _transfer_id
        target = previous['save_target']
        if not self.drive.paths.contains(target):
            raise TransferNotReady('转存目标记录无效，停止自动重试')
        parent, name = target.rsplit('/',1)
        fid = self.drive.folder_id(parent)
        if not fid:
            raise TransferNotReady('原转存目录缺失，需核对原任务状态')
        saved_fid = previous.get("save_file_fid")
        def lookup():
            matches = [f for f in self.drive.list_folder(fid) if not f["is_dir"]
                       and (str(f.get("fid")) == str(saved_fid) if saved_fid else f["name"] == name)]
            if len(matches) > 1:
                raise TransferNotReady("原转存文件身份不唯一，停止自动覆盖")
            return matches[0] if matches else None
        item = lookup()
        if item is None and previous.get('save_task_id'):
            try:
                self.drive.wait_task(previous['save_task_id'])
            except TransferTaskFailed:
                db.upsert_transfer(*work.args, **state_options,status='failed',save_target=None,save_task_id=None,save_started_at=None,save_file_fid=None)
                raise
            deadline = time.monotonic()+min(30,config.PROBE_VERIFY_TIMEOUT)
            while item is None and time.monotonic()<deadline:
                item=lookup()
                if item is None:
                    time.sleep(1)
        if item is None:
            if not previous.get('save_task_id'):
                raise TransferNeedsReview('原提交缺少任务 ID 且目标文件不存在，请在转存任务页核验并人工恢复')
            raise TransferNotReady('上次提交尚未确认，未重复转存；请稍后重试')
        expected = previous.get('file_size') or 0
        if expected and item['size'] != expected:
            raise TransferNotReady('原任务文件大小不符，停止自动覆盖')
        current_name = item.get("name", name)
        if not current_name or "/" in current_name or current_name in (".", ".."):
            raise TransferNotReady("原转存文件名无效")
        target = parent + "/" + current_name
        if os.path.splitext(current_name)[1].lower() not in VIDEO_EXTS:
            # A successful rename may precede a process crash or failed DB commit.
            # Persist the stable Quark file identity before changing its name.
            if not item.get("fid"):
                raise TransferNotReady("原转存文件身份尚未确认")
            db.upsert_transfer(*work.args, **state_options, save_file_fid=str(item["fid"]))
            try:
                fixed = self.sniff_and_fix_file(item, parent)
            except ConfirmedNonVideo:
                self._discard_confirmed_nonvideo(work, previous, item, parent, _transfer_id=_transfer_id)
                raise
            if not fixed:
                raise TransferNotReady("原转存文件格式尚未确认，请稍后重试")
            target = fixed["path"]
        tid = db.complete_transfer(*work.args, target, item['size'], db.now()+config.KEEP_DAYS*86400, _staged=_transfer_id is not None, **state_options)
        try:
            self.drive.refresh_playback(self.drive.paths.play(target))
        except Exception:
            pass
        return tid,target


    def select_share_video(self, files, title, season, episode, *, aliases=(), variant="",
                           selected_fid="", episode_offset=0, aired="", share_title="",
                           preferred_dir="", preferred_tier="", episode_title="",
                           work_context=None, share_url=""):
        matches = self.match_share_videos(files, title, season, episode, aliases=aliases,
                                         variant=variant, selected_fid=selected_fid,
                                         episode_offset=episode_offset, aired=aired,
                                         share_title=share_title, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier, episode_title=episode_title,
                                         work_context=work_context, share_url=share_url)
        return matches[0] if matches else None


    def match_share_videos(self, files, title, season, episode, *, aliases=(), variant="",
                           selected_fid="", episode_offset=0, aired="", share_title="",
                           preferred_dir="", preferred_tier="", episode_title="",
                           work_context=None, share_url=""):
        from .source_identity import WorkContext, resolve_inventory
        context = work_context or WorkContext(title, season, episode, tuple(aliases), variant,
                                              aired, episode_title, episode_offset=episode_offset)
        if work_context is not None and episode_offset:
            from dataclasses import replace
            context = replace(context, episode_offset=episode_offset)
        from . import source_bindings
        bindings = source_bindings.get_bindings(share_url, context, files) if share_url else {}
        resolution = resolve_inventory(self, files, context, selected_fid=selected_fid,
            share_title=share_title, preferred_dir=preferred_dir, preferred_tier=preferred_tier,
            bindings=bindings)
        _request_context.last_match_resolution = resolution
        return resolution.matches


    def _do_transfer(self, cat, title, season, episode, share_url, share_pwd='', *, variant='', selected_fid='',
                     _transfer_id=None, preferred_dir='', preferred_tier=''):
        """Save one selected video into a deterministic work/source directory.

        A durable save intent plus task ID prevents blind duplicate saves after a
        timeout/restart. Readback uses exact names inside this work's directory.
        No whole-package copying, filename prefix guesses or speculative sibling
        activation. Repeated requests reuse the saved leaf before any write.
        """
        import hashlib
        from .identity import Work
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
                from . import season_preferences
                from .panshare_matrix import canonical_share
                pref = season_preferences.get_season_preference(cat, title, season, variant=variant)
                if pref and not db.is_dead_source(pref.get('share_url', '')):
                    preferred_tier = pref.get('preferred_tier') or ''
                    if canonical_share(share_url) == pref.get('share_url'):
                        preferred_dir = pref.get('dir_prefix') or ''
            except Exception:
                preferred_dir = preferred_tier = ''
        state_options = dict(work.options)
        if _transfer_id is not None:
            state_options["_transfer_id"] = _transfer_id
        previous = (db.get_transfer_by_id(_transfer_id) if _transfer_id is not None
                    else db.get_transfer(*work.args, **work.options))
        if previous and (previous["cat"],previous["title"],previous["season"],previous["episode"],previous["variant"]) != (*work.args,work.variant):
            raise ValueError("transfer id does not match the requested work")
        previous = dict(previous) if previous else {}
        if previous and str(previous.get("pan_type") or "quark") != self.drive.drive_id:
            durable = any(previous.get(key) for key in (
                "remote_path", "save_target", "save_started_at", "save_task_id", "save_file_fid",
            ))
            if (_transfer_id is not None or durable
                    or previous.get("status") not in ("pending", "searching", "failed")):
                raise TransferFailed("持久任务属于其他网盘，不能覆盖或接续")
            # An inspection failure has no cloud save to recover. Keep its
            # history and owner unchanged, and pin this attempt to a new row.
            next_id = db.create_transfer(*work.args, **work.options,
                share_url=share_url, share_pwd=share_pwd,
                status="searching", pan_type=self.drive.drive_id)
            state_options["_transfer_id"] = next_id
            previous = {}
        if previous:
            from .drive_owners import require as require_owner
            require_owner(previous, self)
        self.drive.ensure_ready()
        if previous.get('save_started_at'):
            return self._resume_save(work, previous, _transfer_id=_transfer_id)
        tid = db.upsert_transfer(*work.args, **state_options, status='searching', share_url=share_url, share_pwd=share_pwd,
                                 pan_type=share_ref.drive_id, error=None)
        from .drive_owners import bind
        bind(tid, self)
        phase = 'inspect_source'
        try:
            from .transfer_recovery import recovery_selection
            selected_fid = recovery_selection(work, tid, selected_fid)
            stoken, pwd_id, root_items = self.drive.resolve_share(share_url)
            files = self.share_files(stoken, pwd_id, root_items, season=season if episode else None)
            search_title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
            episode_metadata = strm_manager.episode_metadata(work.cat, work.title, season, episode) if episode else {}
            episode_offset,_=strm_manager.episode_context(work.cat,work.title,season,episode) if episode else (0,'')
            best = self.select_share_video(files, search_title, season, episode, aliases=aliases, variant=variant,
                selected_fid=selected_fid, episode_offset=episode_offset, **episode_metadata,
                preferred_dir=preferred_dir, preferred_tier=preferred_tier, share_title='',
                work_context=strm_manager.library_work_context(work.cat, work.title, season, episode, variant=variant),
                share_url=share_url,
            )
            if not best or (not episode and best['size'] < 350 * 1024**2):
                raise TransferFailed('分享内没有匹配的正片或目标集')
            selected = best['share']
            _request_context.last_selected_video = best
            stoken, pwd_id, selected = self.drive.prepare_save(
                share_url, stoken, pwd_id, selected)
            slot = self.source_slot(work, share_ref, selected.get('fid'), transfer_id=tid)
            phase = 'prepare_target'
            self.drive.ensure_root()
            if not self.drive.mkdir(slot):
                raise TransferFailed('远程存储后端未确认创建转存目录')
            fid = self.drive.folder_id(slot)
            if not fid:
                raise TransferFailed('无法确认转存目标目录')
            target = slot + '/' + selected['file_name']

            def existing():
                found = [f for f in self.drive.list_folder(fid) if not f['is_dir'] and f['name'] == selected['file_name']]
                if len(found) > 1:
                    raise TransferFailed('转存目录同名文件不唯一')
                if found and int(found[0].get('size') or 0) == int(selected.get('size') or 0):
                    return found[0]
                if found:
                    raise TransferFailed('已有同名文件大小不符，保留并停止自动覆盖')
                return None

            saved = existing()
            if not saved:
                self.drive.check_write_ready()
                ok, _ = self.drive.check_capacity(best['size'])
                if not ok:
                    raise TransferFailed('网盘剩余空间不足以保存所选视频')
                db.upsert_transfer(*work.args, **state_options,status='saving',save_target=target,save_started_at=db.now(),save_task_id=None,save_file_fid=None,file_size=best['size'])
                phase = 'submit_save'
                from .transfer_audit import record
                record(tid, phase, outcome='started')
                try:
                    task_id = self.drive.submit_save(stoken, pwd_id, selected, fid)
                except SaveRejected:
                    db.upsert_transfer(*work.args, **state_options, save_started_at=None,
                                       save_target=None, save_task_id=None, save_file_fid=None)
                    raise
                if task_id:
                    db.upsert_transfer(*work.args, **state_options, save_task_id=str(task_id))
                    phase = 'query_task'
                    record(tid, phase, outcome='accepted')
                    self.drive.wait_task(str(task_id))
                phase = 'verify_target'
                deadline = time.monotonic() + min(30, config.PROBE_VERIFY_TIMEOUT)
                while time.monotonic() < deadline:
                    saved = existing()
                    if saved:
                        break
                    time.sleep(1)
                if not saved:
                    raise TransferNotReady('任务已提交，目标视频尚未可见；稍后重试将只核对原任务')
            # A disguised filename may be corrected only after inspecting it.
            ext = os.path.splitext(saved['name'])[1].lower()
            if ext not in VIDEO_EXTS:
                if not saved.get("fid"):
                    raise TransferNotReady("转存文件身份尚未确认")
                db.upsert_transfer(*work.args, **state_options, status="saving", save_target=target,
                                   save_started_at=previous.get("save_started_at") or db.now(),
                                   save_file_fid=str(saved["fid"]), file_size=best["size"])
                try:
                    fixed = self.sniff_and_fix_file(saved, slot)
                except ConfirmedNonVideo:
                    self._discard_confirmed_nonvideo(work, dict(db.get_transfer_by_id(tid)), saved, slot, _transfer_id=_transfer_id)
                    raise
                if not fixed:
                    raise TransferNotReady("转存文件格式尚未确认，请稍后重试")
                target = fixed["path"]
            tid = db.complete_transfer(*work.args, target, best['size'], db.now()+config.KEEP_DAYS*86400, _staged=_transfer_id is not None, **state_options)
            from .transfer_audit import record
            record(tid, 'verify_target', outcome='saved')
            try:
                from .subtitles import queue_companions
                if self.drive.drive_id == 'quark':
                    queue_companions(self,work,tid,files,selected,share_url,slot)
            except Exception as subtitle_error:
                print(f'[{config.SERVICE_NAME}] 外挂字幕暂缓: {type(subtitle_error).__name__}',flush=True)
            try:
                self.drive.refresh_playback(self.drive.paths.play(target))
            except Exception:
                pass
            return tid,target
        except Exception as exc:
            from .transfer_audit import record
            record(tid, phase, outcome='failed', code=getattr(exc, 'code', None), error_type=type(exc).__name__,
                   diagnostic=getattr(exc, 'diagnostic', None))
            if isinstance(exc, TransferTaskFailed):
                db.upsert_transfer(*work.args, **state_options,save_started_at=None,save_target=None,save_task_id=None,save_file_fid=None)
            db.upsert_transfer(*work.args, **state_options,status='failed',error=type(exc).__name__ + ': ' + str(exc)[:180])
            raise


    def _discard_confirmed_nonvideo(self, work, previous, item, slot, *, _transfer_id=None):
        """Terminal invalid media may fall back only after exact cleanup succeeds."""
        from . import cleanup
        state_options = dict(work.options)
        if _transfer_id is not None:
            state_options["_transfer_id"] = _transfer_id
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
        if previous.get('id') and not cleanup._restore_all(previous,verbose=False):
            raise TransferNotReady('伪装文件入口恢复失败')
        from .drive_common import MountedDrive
        target = slot+"/"+item["name"] if isinstance(self.drive, MountedDrive) else slot
        self.delete_remote(target)
        db.upsert_transfer(*work.args,**state_options,save_started_at=None,save_target=None,
                           save_task_id=None,save_file_fid=None,remote_path=None,status='failed',
                           error='分享内为非视频伪装文件')
        if previous.get('share_url'):
            db.mark_dead_source(previous['share_url'],'panshare','分享内为非视频伪装文件')



# Legacy public imports remain available without putting provider URLs in
# the shared runtime or state machine.
from .quark_drive import (
    QuarkDrive, QUARK_SHARE_TOKEN, QUARK_SHARE_DETAIL, QUARK_SHARE_SAVE,
    QUARK_TASK, QUARK_FILE_RENAME,
)


class QuarkTransfer(TransferService, QuarkDrive):
    """Compatibility facade using the shared lifecycle and Quark API adapter."""

    def __init__(self, openlist_client=None, *, storage=None):
        QuarkDrive.__init__(self, openlist_client, storage=storage)
        self.drive = self
