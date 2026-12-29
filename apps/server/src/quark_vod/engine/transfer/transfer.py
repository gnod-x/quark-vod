"""One transfer lifecycle shared by every drive adapter."""

import hashlib
import re
import time
import urllib.request

from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_state import (
    VIDEO_EXTS, TransferConflict, incomplete_save, persisted_drive_id, require_intent, require_work,
)
from quark_vod.engine.transfer import companions, replacement_journal
import quark_vod.infrastructure.library.work_metadata as library_context
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import download_http
from quark_vod.engine.transfer.share_inspection import ShareInspection
from quark_vod.engine.transfer.transfer_confirmation import SaveConfirmation, guard_other_intents, source_identity
from quark_vod.domain.shares import DriveError
from quark_vod.infrastructure.drives.catalogue import parse_share as parse_drive_share, same_share
from quark_vod.engine.drives.admission import require_drive
from quark_vod.engine.transfer.transfer_runtime import (
    is_poisoned_fake_header,
    detect_video_magic,
    _transfer_semaphore,
)
from quark_vod.domain.transfer_errors import SelectionError, TransferNotReady, TransferNeedsReview, TransferFailed, ConfirmedNonVideo
from quark_vod.infrastructure.http.request_context import request_context as _request_context


class TransferService(ShareInspection):
    """Provider-neutral inspection, selection, durable save and recovery."""

    def source_slot(self, work, share_ref, selected_fid, transfer_id=None):
        # Keep existing Quark deterministic slots readable after upgrade.
        identity = repr((*work.args, work.variant, share_ref.share_id, selected_fid)).encode()
        if self.drive.drive_id != "quark":
            identity += repr((self.drive.drive_id, self.drive.account_scope())).encode()
            from quark_vod.infrastructure.drives.runtime import implementation
            identity += implementation(self.drive.drive_id).encode()
        identity = replacement_journal.isolated_identity(work, transfer_id, identity)
        return self.drive.paths.root.rstrip("/") + "/vod_" + hashlib.sha256(identity).hexdigest()[:24]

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

    def transfer(self, cat, title, season, episode, share_url, share_pwd="", *, variant='', selected_fid='', transfer_id=None,
                 preferred_dir="", preferred_tier="", share_title="", selection_ref="", expected_file="",
                 resume_expected=None):
        """Select, save and confirm a single target under the shared work lock."""
        from quark_vod.infrastructure.database.coordination import playback_lease, file_lock
        work = Work(cat, title, season, episode, variant)
        if transfer_id is not None and (type(transfer_id) is not int or not 0 < transfer_id < 2**63):
            raise TransferNeedsReview("候选转存编号无效")
        _request_context.last_selected_video = None
        name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
        prior_deadline = getattr(_request_context, 'deadline', None)
        deadline = time.monotonic() + config.TRANSFER_TIMEOUT
        if prior_deadline is not None:
            deadline = min(deadline, prior_deadline)
        with playback_lease(), file_lock(name, timeout=max(0, deadline - time.monotonic())):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _transfer_semaphore.acquire(timeout=remaining):
                raise coordination.Busy("转存执行槽等待超时，请重试")
            try:
                _request_context.deadline = deadline
                if resume_expected is not None:
                    # Explicit recovery has no path back to selection or submission.
                    current = dict(db.get_transfer(*work.args, **work.options) or {})
                    if (not current or current != resume_expected or current["share_url"] != share_url
                            or transfer_id is not None or replacement_journal.read(work) is not None):
                        raise TransferNeedsReview("原任务已变化，请重新核验")
                    require_work(work, current)
                    require_intent(current)
                    if (persisted_drive_id(current) != self.drive_id
                            or parse_drive_share(share_url).drive_id != self.drive_id):
                        raise TransferNeedsReview("原任务网盘已变化，请重新核验")
                    self.drive.ensure_ready()
                    return self._resume_save(work, current)
                return self._do_transfer(*work.args, share_url, share_pwd, variant=variant, selected_fid=selected_fid,
                                         _transfer_id=transfer_id, preferred_dir=preferred_dir,
                                         preferred_tier=preferred_tier, share_title=share_title,
                                         selection_ref=selection_ref, expected_file=expected_file)
            except TransferConflict as exc:
                raise TransferNotReady(str(exc)) from exc
            finally:
                _request_context.deadline = prior_deadline
                _transfer_semaphore.release()

    def check_resume_selection(self, work, previous, share_ref, selected_fid):
        """A new choice must not claim the success of a different in-flight save."""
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

    def _do_transfer(self, cat, title, season, episode, share_url, share_pwd='', *, variant='', selected_fid='',
                     _transfer_id=None, preferred_dir='', preferred_tier='', share_title='',
                     selection_ref="", expected_file=""):
        """Save one selected video into a deterministic work/source directory.

        A durable save intent plus task ID prevents blind duplicate saves after a
        timeout/restart. Readback uses exact names inside this work's directory.
        No whole-package copying, filename prefix guesses or speculative sibling
        activation. Repeated requests reuse the saved leaf before any write.
        """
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
                from quark_vod.engine.matching import season_preferences
                from quark_vod.infrastructure.drives.catalogue import canonical_share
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
        if previous:
            require_work(work, previous)
        observed = previous
        previous = dict(previous) if previous else {}
        journal = replacement_journal.read(work)
        if journal and not replacement_journal.publication_receipt(journal):
            # A journal rename can survive a rolled-back SQLite reservation.
            # Never recreate its missing candidate or reuse its numeric ID.
            if not previous or journal["candidate_id"] != previous["id"]:
                raise TransferNeedsReview("候选记录与换源日志不一致，停止保存")
            if not same_share(previous["share_url"], share_url):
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
                    selection_ref, work, library_context.library_work_context(*work.args, **work.options),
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
        searching = db.transfers().begin_search(
            work, observed, drive_id=share_ref.drive_id, share_url=share_url,
            share_pwd=share_pwd, candidate=_transfer_id is not None,
        )
        tid = searching["id"]
        attempt = SaveConfirmation(self, work, searching, staged=_transfer_id is not None)
        try:
            drive_owners.bind(tid, self)
            selected_fid = replacement_journal.recovery_selection(work, tid, selected_fid)
            from quark_vod.engine.matching import selection_snapshot

            context = library_context.library_work_context(*work.args, **work.options)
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
                offset = library_context.episode_context(*work.args)[0] if episode else 0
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
            if (source_identity(selected) != identity or type(best["size"]) is not int or best["size"] != identity[3]
                    or selected.get("ban") is True or selected.get("bad_content") is True):
                raise selection_snapshot.SelectionError("selection_stale")
            slot = self.source_slot(work, share_ref, selected["fid"], transfer_id=tid)
            tid, target = attempt.confirm(slot + "/" + selected["file_name"], best["size"],
                                          prepared=prepared)
            try:
                if self.drive.drive_id == 'quark':
                    companions.queue_companions(self, work, tid, files, selected, share_url, slot)
            except Exception as subtitle_error:
                print(f'[{config.SERVICE_NAME}] 外挂字幕暂缓: {type(subtitle_error).__name__}',flush=True)
            return tid, target
        except Exception as exc:
            attempt.fail(exc)
            raise

    def _discard_confirmed_nonvideo(self, work, previous, item, slot):
        """Terminal invalid media may fall back only after exact cleanup succeeds."""
        from quark_vod.engine.transfer import verified_delete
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
            return (verified_delete.exclusive_leaf(self, target, previous)
                    and self.drive.folder_id(slot) == slot_fid
                    and str(deletion_fid(previous, self)) == str(item["fid"])
                    and verified_delete._registered_leaf(self, target, [previous],
                        listing=lambda _: self.drive.list_folder(slot_fid)))

        if not still_owned():
            raise TransferNotReady('无法核实非视频文件归属，已保留原记录')
        if previous.get('id') and not verified_delete._restore_all(previous, verbose=False):
            raise TransferNotReady('伪装文件入口恢复失败')
        if not still_owned():
            raise TransferNotReady('非视频文件身份已变化，已保留原记录')
        if not verified_delete.delete_verified(self, target, [previous]):
            raise TransferNotReady("非视频删除未确认")
        db.transfers().reject_save(work, previous, removed_fid=str(item["fid"]))
        if previous.get('share_url'):
            db.mark_dead_source(previous['share_url'],'panshare','分享内为非视频伪装文件')
