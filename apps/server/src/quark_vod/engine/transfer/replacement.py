"""Restart-safe source replacement: stage and verify before retiring the old object.

Callers hold the maintenance lease. A small durable journal keeps the candidate
row separate from the currently playable row and permits the same request to
resume an uncertain save without submitting it again.
"""
from pathlib import Path
from contextlib import ExitStack, contextmanager

from quark_vod.domain.identity import Work, normalize
from quark_vod.domain.transfer_state import TransferConflict, pending_save, persisted_drive_id
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
import quark_vod.infrastructure.library.work_metadata as library_context
from quark_vod.integrations.strm import strm_manager
from quark_vod.domain.shares import DriveError
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.infrastructure.drives.catalogue import parse_share, same_share
from quark_vod.engine.drives.admission import require_drive
from quark_vod.engine.transfer import replacement_journal
from quark_vod.engine.transfer.replacement_journal import ReplacementUnavailable
from quark_vod.domain.transfer_errors import TransferNotReady


def _service_for_row(row, existing, capability):
    return TransferService.for_row(
        row,
        getattr(existing, "ol", None),
        capability=capability,
        preferred=existing,
    )


def _snapshot(work):
    if not config.VOD_JELLYFIN_ENABLED:
        return []
    snapshots = []
    for name in strm_manager.activation_paths(*work.args, **work.options):
        path = Path(name)
        if path.is_symlink() or not path.resolve().is_relative_to(Path(config.CINEMA2_DIR).resolve()):
            raise ReplacementUnavailable("片库入口边界无法确认，已保留旧源")
        snapshots.append({"path": str(path), "content": path.read_bytes().decode("utf-8")})
    if not snapshots:
        raise ReplacementUnavailable('片库入口尚未就绪，已保留旧源')
    return snapshots


@contextmanager
def _entry_locks(state):
    with ExitStack() as locks:
        for path in sorted(saved["path"] for saved in state["strm"]):
            locks.enter_context(coordination.strm_write_lock(path))
        yield


def _candidate_entry(work, service, remote, path, content):
    """An arbitrary URL carrying the same remote parameter is not our activation."""
    if not remote:
        return False
    target = service.paths.write(remote)
    return any(
        content.strip() == strm_manager.play_url(
            path, work.season, work.episode, alias, variant=work.variant
        ) for alias in service.paths.aliases(target)
    )


def _restore(work, state, remote, service):
    with _entry_locks(state):
        _restore_locked(work, state, remote, service)


def _restore_locked(work, state, remote, service):
    """Undo only this replacement's writes, never an unrelated concurrent edit."""
    for saved in state["strm"]:
        path = Path(saved["path"])
        if (path.is_symlink() or not path.is_file()
                or not path.resolve().is_relative_to(Path(config.CINEMA2_DIR).resolve())):
            raise ReplacementUnavailable("旧入口恢复失败；已保留两端云文件", "rollback_failed")
        current = path.read_bytes().decode("utf-8")
        if current == saved["content"]:
            continue
        if not _candidate_entry(work, service, remote, str(path), current):
            raise ReplacementUnavailable("入口已变化，停止自动覆盖；已保留两端云文件", "rollback_failed")
        strm_manager._atomic_write(str(path), saved["content"], exact=True)
        if path.read_bytes().decode("utf-8") != saved["content"]:
            raise ReplacementUnavailable("旧入口回读不一致，保留两端文件", "rollback_failed")


def _entries_match(work, state, service, remote):
    if not config.VOD_JELLYFIN_ENABLED:
        return not state["strm"]
    if not work or not state["strm"]:
        return False
    current = _snapshot(work)
    return (
        {item["path"] for item in current} == {item["path"] for item in state["strm"]}
        and all(_candidate_entry(work, service, remote, item["path"], item["content"]) for item in current)
    )


def _publication_current(state, candidate, service, work):
    """Revalidate the exact publication after potentially slow native listings."""
    if not replacement_journal.publication_receipt(state):
        return False
    if db.get_transfer_by_id(candidate["id"]) != candidate:
        return False
    with _entry_locks(state):
        return _entries_match(work, state, service, candidate["remote_path"])


def _retire_old(state, transfer, *, work=None):
    old = db.get_transfer_by_id(state.get("old_id")) if state.get("old_id") else None
    if not state.get("old_id"):
        return True
    if not old or not replacement_journal.publication_receipt(state) or state.get("preserve_old"):
        return False
    if old["status"] == "cleaned":
        return not old["remote_path"] and not pending_save(old)
    digest = replacement_journal.row_digest(old)
    if state.get("old_digest", state.get("retiring_row", digest)) != digest or pending_save(old):
        return False
    if not old["remote_path"]:
        return "deleted_row" not in state
    if old["status"] != "done":
        return False
    try:
        old_service = _service_for_row(old, transfer, "remove")
        old_drive = old_service.drive_id
        candidate = db.get_transfer_by_id(state["candidate_id"])
        candidate_service = _service_for_row(candidate, transfer, "inspect") if candidate else None
    except (DriveError, TransferNotReady):
        return False
    if candidate_service is None or candidate_service.drive_id != old_drive:
        return False
    target = old_service.paths.write(old["remote_path"] or "")
    parts = old_service.paths.leaf_parts(target)
    if len(parts) != 2:
        return False
    from quark_vod.engine.transfer import verified_delete
    if not verified_delete.exclusive_leaf(old_service, target, old):
        return False
    candidate = db.get_transfer_by_id(state["candidate_id"])
    if (not candidate or candidate["status"] != "done" or not candidate["remote_path"]
            or pending_save(candidate)):
        return False
    try:
        if not _publication_current(state, candidate, candidate_service, work):
            return False
        if "deleted_row" in state:
            # The provider already acknowledged this exact deletion. Never
            # replay it, even if an eventually consistent listing still shows it.
            if state["deleted_row"] != digest:
                return False
            db.transfers().retire_deleted([old])
            return True
        if "retiring_row" in state:
            # A crash can lose the deletion reply. Only authoritative absence
            # in the unchanged native parent permits local reconciliation.
            from quark_vod.engine.drives import drive_owners
            binding = drive_owners.require(old, old_service)
            fid = drive_owners.deletion_fid(old, old_service)
            parent, name = target.rsplit("/", 1)
            listing = old_service.list_remote(parent)
            if not verified_delete._valid_listing(listing):
                return False
            if not any(normalize(item["name"]).casefold() == normalize(name).casefold()
                       or str(item.get("fid")) == fid for item in listing):
                if not binding or not binding.get("destination") or not all(item.get("fid") for item in listing):
                    return False
                if not _publication_current(state, candidate, candidate_service, work):
                    return False
                return verified_delete.retire_missing(old_service, target, [old])
        if not verified_delete._registered_leaf(old_service, target, [old]) or work is None:
            return False
        if "retiring_row" not in state:
            retiring = dict(state, retiring_row=digest)
            replacement_journal.write(work, retiring)
            state.update(retiring)

        def still_published():
            return (verified_delete.exclusive_leaf(old_service, target, old)
                    and _publication_current(state, candidate, candidate_service, work))

        if not verified_delete.delete_verified(old_service, target, [old], before_delete=still_published):
            return False
        confirmed = dict(state, deleted_row=digest)
        replacement_journal.write(work, confirmed)
        state.update(confirmed)
        db.transfers().retire_deleted([old])
    except Exception:
        return False
    return True


def replace(req, transfer, finish, invalidate):
    work = Work(req.cat, req.title, req.season, req.episode, req.variant)
    try:
        # Saving is the first mutating capability. This also validates the
        # share belongs to a registered drive before any cloud inspection.
        require_drive(parse_share(req.share_url), "save")
    except DriveError as exc:
        raise ReplacementUnavailable(str(exc), status=422) from None
    key = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    with coordination.playback_lease(), coordination.file_lock(key, timeout=2):
        return _replace_locked(work, req, transfer, finish, invalidate)


def _replace_locked(work, req, transfer, finish, invalidate, *, recovery_from=None):
    try:
        new_ref = parse_share(req.share_url)
        new_service = TransferService.for_share(
            new_ref, getattr(transfer, "ol", None), capability="save",
            preferred=transfer)
    except DriveError as exc:
        raise ReplacementUnavailable(str(exc), status=422) from None
    from quark_vod.infrastructure.drives.runtime import operation
    with operation(new_service):
        return _replace_with_service(work, req, transfer, finish, invalidate,
                                     new_service, new_ref, recovery_from=recovery_from)


def _require_upgrade_predecessor(work, req, state):
    """Check the automated decision again before an inspected candidate goes live."""
    expected_saved_id = getattr(req, "expected_saved_id", None)
    if expected_saved_id is None:
        return
    current = db.find_done_transfer(*work.args, **work.options)
    if (req.reason != "quality_upgrade" or not current or current["id"] != expected_saved_id
            or pending_save(current) or (state and state["old_id"] != expected_saved_id)):
        raise ReplacementUnavailable("原画质登记已变化，停止自动升级")
    from quark_vod.engine.matching.source_selection import allows_4k_upgrade
    from quark_vod.infrastructure.library import protection
    if (not allows_4k_upgrade(work.cat, work.title, work.season, work.variant)
            or not protection.title_protected(work.title, protection.pruning_titles(), work.cat)):
        raise ReplacementUnavailable("自动升级的作品保护或版本偏好已变化")


def _replace_with_service(work, req, transfer, finish, invalidate,
                          new_service, new_ref, *, recovery_from=None):
    state = replacement_journal.read(work)
    _require_upgrade_predecessor(work, req, state)
    checked = None
    checked_quality = None
    if state:
        candidate = db.get_transfer_by_id(state["candidate_id"])
        if not candidate or not _belongs_to(candidate, work):
            raise ReplacementUnavailable("换源恢复记录不完整，已保留旧源")
        if persisted_drive_id(candidate) != new_ref.drive_id:
            raise ReplacementUnavailable("换源记录所属网盘不匹配", "unsupported_drive", 422)
        if recovery_from is not None and (not state.get('preserve_old') or state.get('old_id') != recovery_from):
            raise ReplacementUnavailable('已有其他换源任务，不能开始恢复', 'replacement_in_progress')
        old = db.get_transfer_by_id(state.get("old_id")) if state.get("old_id") else None
        if state.get("old_id") and (not old or not _belongs_to(old, work) or old["id"] == candidate["id"]):
            raise ReplacementUnavailable("换源记录与作品不符，已保留旧源")
        if old and persisted_drive_id(old) != new_ref.drive_id:
            raise ReplacementUnavailable(
                "新旧片源属于不同网盘，当前版本不会跨盘清理旧源",
                "cross_drive_replacement", 422)
        receipt = replacement_journal.publication_receipt(state)
        if state["phase"] == "activating" and receipt:
            state["phase"] = "committed"
            replacement_journal.write(work, state)
        different = (not same_share(candidate["share_url"], req.share_url)
                     or state["selected_fid"] != req.selected_fid)
        terminal_empty = (candidate["status"] in ("failed", "cleaned") and not pending_save(candidate)
                          and not candidate["remote_path"] and not candidate["save_file_fid"])
        if different and terminal_empty and not state.get("preserve_old") and state["phase"] == "preparing":
            replacement_journal.finish(work, state)
            return _replace_locked(work, req, transfer, finish, invalidate)
        if different and state["phase"] == "committed":
            if state.get('preserve_old'):
                # Preserve the original unknown submission without permanently
                # preventing a later replacement of the now-playable candidate.
                replacement_journal.finish(work, state, archive=True)
                return _replace_locked(work, req, transfer, finish, invalidate)
            if _retire_old(state, transfer, work=work):
                replacement_journal.finish(work, state)
            else:
                # Retain durable cleanup evidence without locking the work to
                # this already-published selection forever. The old transfer's
                # ordinary expiry queue also remains retryable.
                replacement_journal.finish(work, state, archive=True)
            return _replace_locked(work, req, transfer, finish, invalidate)
        if different:
            raise ReplacementUnavailable("此集有尚未结束的换源任务，请先重试原选择或核查候选任务", "replacement_in_progress")
        if receipt and (candidate["status"] != "done" or not candidate["remote_path"] or pending_save(candidate)):
            raise ReplacementUnavailable("已发布候选不再有效，停止接续")
    else:
        if recovery_from is not None:
            raise ReplacementUnavailable("隔离恢复日志缺失，保留原任务", "recovery_conflict")
        old = db.find_done_transfer(*work.args, **work.options) or db.get_transfer(*work.args, **work.options)
        if old and persisted_drive_id(old) != new_ref.drive_id:
            raise ReplacementUnavailable("新旧片源属于不同网盘，当前版本不会跨盘清理旧源", "cross_drive_replacement", 422)
        if old and same_share(old["share_url"], req.share_url) and not req.selected_fid:
            raise ReplacementUnavailable("新旧片源相同，请选择其他分享")
        if pending_save(old):
            raise ReplacementUnavailable("当前保存意图尚未确认，不能换源", "save_intent_unconfirmed")
        from quark_vod.engine.matching import selection_snapshot, source_bindings
        source_context = library_context.library_work_context(*work.args, **work.options)
        expected = ""
        if getattr(req, "selection_ref", ""):
            source_context, expected = selection_snapshot.verify(
                req.selection_ref, work, source_context, req.share_url, req.share_title,
                req.selected_fid, replacing=True, claim=False,
            )
        try:
            checked = new_service.inspect_share_video(
                req.share_url, source_context.title, req.season, req.episode,
                aliases=source_context.aliases, selected_fid=req.selected_fid,
                share_title=getattr(req, "share_title", ""), **work.options,
                work_context=source_context)
        except Exception as exc:
            raise ReplacementUnavailable("新片源尚未通过身份与季集校验", status=422) from exc
        if not checked:
            raise ReplacementUnavailable("新片源尚未通过身份与季集校验", status=422)
        actual = checked.get("share") or {}
        if expected and source_bindings.signature(actual) != expected:
            raise selection_snapshot.SelectionError("selection_stale")
        from quark_vod.engine.quality.quality import video_quality_hint
        checked_quality = video_quality_hint(checked.get('share') or checked.get('name', ''),
            relative_path=checked.get('path', ''))
        if old and req.selected_fid:
            # A different file in one share is a valid replacement; the same
            # deterministic slot would merely overwrite the current object.
            selected = checked.get("share") or {}
            slot = new_service.source_slot(work, new_ref, selected.get("fid"))
            if new_service.paths.write(old["remote_path"] or "").startswith(
                    new_service.paths.write(slot) + "/"):
                raise ReplacementUnavailable("所选文件已是当前片源，请选择其他文件")
        snapshots = _snapshot(work)
        try:
            with db.transfers().reserve_candidate(
                work, old, drive_id=new_ref.drive_id, share_url=req.share_url
            ) as tid:
                state = {"candidate_id": tid, "old_id": old["id"] if old else None,
                         "phase": "preparing", "selected_fid": req.selected_fid,
                         "reason": req.reason, "strm": snapshots}
                if old:
                    state["old_digest"] = replacement_journal.row_digest(old)
                if actual.get("fid"):
                    state["resolved_fid"] = str(actual["fid"])
                    state["source_signature"] = source_bindings.signature(actual)
                replacement_journal.write(work, state, initial=True)
        except TransferConflict as exc:
            raise ReplacementUnavailable(str(exc)) from exc
        candidate = db.get_transfer_by_id(tid)
    tid, remote = state["candidate_id"], candidate["remote_path"]
    if state["phase"] != "committed":
        if old and "old_digest" in state and replacement_journal.row_digest(old) != state["old_digest"]:
            raise ReplacementUnavailable("原登记与预留时不符，停止换源")
        staged = None
        try:
            if state["phase"] == "activating":
                _restore(work, state, remote, new_service)
                state["phase"] = "preparing"
                replacement_journal.write(work, state)
            if not remote or pending_save(candidate):
                options = dict(work.options)
                if getattr(req, "selection_ref", ""):
                    options["selection_ref"] = req.selection_ref
                if state.get("source_signature"):
                    options["expected_file"] = state["source_signature"]
                tid, remote = new_service.transfer(
                    *work.args, req.share_url,
                    selected_fid=state.get("resolved_fid", req.selected_fid),
                    transfer_id=tid, share_title=getattr(req, "share_title", ""), **options,
                )
            # This row must not supersede the still-live source until activation.
            current = dict(db.get_transfer_by_id(tid) or {})
            if (not current or current["remote_path"] != remote or pending_save(current)
                    or persisted_drive_id(current) != new_ref.drive_id
                    or not same_share(current["share_url"], req.share_url)):
                raise ReplacementUnavailable("候选记录已变化，停止激活")
            try:
                staged = db.transfers().stage(work, current)
            except TransferConflict as exc:
                raise ReplacementUnavailable(str(exc)) from exc
            if _snapshot(work) != state["strm"]:
                raise ReplacementUnavailable("入口已变化，停止激活")
            with ExitStack() as publication:
                def before_activate():
                    # Probe and login first. Take all entry locks only for the
                    # local compare, activation, readback and SQLite publication.
                    _require_upgrade_predecessor(work, req, state)
                    publication.enter_context(_entry_locks(state))
                    if _snapshot(work) != state["strm"]:
                        raise ReplacementUnavailable("入口已变化，停止激活")
                    state["phase"] = "activating"
                    replacement_journal.write(work, state)

                finish(work, tid, remote, before_activate=before_activate)
                if state["phase"] != "activating":
                    raise ReplacementUnavailable("候选未进入激活阶段")
                _publish(work, req, state, staged, new_service, old, checked, checked_quality)
                state["phase"] = "committed"
        except Exception as exc:
            # Publication can outlive a lost return from _publish or a failed
            # lock release. Never compensate a committed SQLite transaction.
            if state["phase"] == "committed" or replacement_journal.publication_receipt(state) is not None:
                state["phase"] = "committed"
                try:
                    replacement_journal.write(work, state)
                except Exception:
                    exc.add_note("换源已发布，日志更新失败，重试时将按发布收据接续")
                raise
            if state["phase"] == "activating":
                _restore(work, state, remote, new_service)
            if staged:
                try:
                    db.transfers().record_failure(work, staged, staged["error"])
                except TransferConflict:
                    pass  # The newer row wins. The old entry is already restored.
            state["phase"] = "preparing"
            replacement_journal.write(work, state)
            raise
        # A journal failure here leaves the receipt available for recovery.
        replacement_journal.write(work, state)
    if state.get("old_id"):
        invalidate(state["old_id"])
    invalidate(tid)
    if work.season > 0 and bool(getattr(req, 'apply_season', False)):
        try:
            _apply_season_hint(work, req, new_service, checked, checked_quality)
        except Exception:
            # The single-episode replacement has already committed. Season
            # hints are opportunistic and must never roll it back.
            pass
    if state.get('preserve_old'):
        return {'ok': True, 'transfer_id': tid, 'state': 'ready',
                'preserved_transfer_id': state['old_id'], 'cleanup_pending': True}
    retired = _retire_old(state, transfer, work=work)
    if retired:
        replacement_journal.finish(work, state)
    return {"ok": True, "transfer_id": tid, "state": "ready", "cleanup_pending": not retired}


def _belongs_to(row, work):
    if (row["cat"], row["season"], row["episode"], row["variant"]) != (
            work.cat, work.season, work.episode, work.variant):
        return False
    return row["title"] == work.title or normalize(db.library_title(
        row["cat"], row["title"], row["season"], row["episode"], variant=row["variant"])) == work.title


def _publish(work, req, state, staged, service, old, checked, quality):
    """Publish one verified activation while the entry locks are held."""
    from quark_vod.engine.drives import drive_owners
    if not _entries_match(work, state, service, staged["remote_path"]):
        raise ReplacementUnavailable("新入口激活未确认，已保留旧源")
    drive_owners.require(staged, service)
    ban_old_share = (
        (work.season == 0 or getattr(req, "apply_season", False) is True)
        and getattr(req, "reason", "") != "quality_upgrade"
        and old and old["share_url"] and not same_share(old["share_url"], req.share_url)
    )
    try:
        db.transfers().publish(
            work, staged, old, share_title=(checked or {}).get("name", ""),
            is_4k=bool(quality and quality.get("level") == "4k"),
            ban_reason=state["reason"] if ban_old_share else None,
            isolated=state.get("preserve_old", False),
        )
    except TransferConflict as exc:
        raise ReplacementUnavailable("原记录或候选已变化，停止发布") from exc


def _apply_season_hint(work, req, transfer, checked, quality):
    from quark_vod.engine.matching import season_preferences
    from quark_vod.engine.quality.quality import video_quality_hint
    if checked is None:
        checked = transfer.inspect_share_video(req.share_url, work.title, work.season, work.episode,
            selected_fid=req.selected_fid, share_title=getattr(req, "share_title", ""), **work.options,
            work_context=library_context.library_work_context(*work.args, **work.options))
    if not checked:
        return
    quality = quality or video_quality_hint(checked.get('share') or checked.get('name', ''),
                                             relative_path=checked.get('path', ''))
    directory = season_preferences.extract_dir_prefix(checked.get('path', ''))

    def save_preference(episodes):
        season_preferences.save_season_preference(cat=work.cat, title=work.title, season=work.season,
            variant=work.variant, share_url=req.share_url, share_title=checked.get('name', ''),
            dir_prefix=directory, preferred_tier=quality.get('tier', 'unknown'),
            quality_label=quality.get('label', ''), source='replace',
            locked_episodes=sorted(set(episodes) | {work.episode}))

    from quark_vod.infrastructure.database import db
    from quark_vod.engine.quality import share_profile
    try:
        profile = share_profile.get_cached_profile(req.share_url)
    except Exception:
        profile = None
    if profile is None:
        try:
            title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
            profile = share_profile.inspect_share_profile(transfer, req.share_url, title=title,
                aliases=aliases, season=work.season, share_title=checked.get('name', ''),
                timeout=8, allow_truncated=True)
        except Exception:
            profile = None
    if not profile or not isinstance(profile.get('files'), list):
        save_preference([work.episode])
        return
    title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
    entries = []
    selector = getattr(transfer, 'match_share_videos', None)
    if not callable(selector):
        save_preference([work.episode])
        return
    from quark_vod.engine.transfer.transfer import TransferService
    episodes = set(db.list_season_strm_episodes(*work.args[:3], variant=work.variant))
    for file in profile['files']:
        episode = TransferService.extract_episode_num(file.get('relative_path') or file.get('file_name', ''), work.season)
        if episode is not None and 1 <= episode <= 10000:
            episodes.add(episode)
    for episode in sorted(ep for ep in episodes if 1 <= ep <= 10000)[:500]:
        try:
            matched = selector(profile['files'], title, work.season, episode, aliases=aliases,
                               variant=work.variant, preferred_dir=directory,
                               preferred_tier=quality.get('tier', ''), share_url=req.share_url,
                               work_context=library_context.library_work_context(
                                   work.cat, work.title, work.season, episode, **work.options))
        except Exception:
            break
        if not matched:
            continue
        saved = db.get_transfer(work.cat, work.title, work.season, episode, **work.options)
        if saved and saved['status'] == 'done':
            continue
        video = matched[0]
        hint = video_quality_hint(video.get('share') or video,
            relative_path=video.get('path') or video.get('relative_path', ''),
            share_title=checked.get('name', ''))
        entries.append({'episode': episode, 'has_quark_source': 1,
            'is_4k': int(hint.get('level') == '4k'), 'best_share_url': req.share_url,
            'best_share_title': checked.get('name', ''), 'check_status': 'selected_file'})
    db.save_source_audit_batch(work.cat, work.title, work.season, entries,
                               variant=work.variant, preserve_manual=False)
    save_preference([entry['episode'] for entry in entries])
