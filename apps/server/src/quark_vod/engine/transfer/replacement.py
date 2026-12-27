"""Restart-safe source replacement: stage and verify before retiring the old object.

Callers hold the maintenance lease. A small durable journal keeps the candidate
row separate from the currently playable row and permits the same request to
resume an uncertain save without submitting it again.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from contextlib import ExitStack, contextmanager

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.drives.drives import (
    DriveError,
    driver_for_row,
    driver_for_share,
    parse_share,
    persisted_drive_id,
    require_drive,
)
from quark_vod.engine.matching.identity import Work, normalize
from quark_vod.engine.transfer.transfer_runtime import TransferNotReady, pending_save


class ReplacementUnavailable(RuntimeError):
    def __init__(self, message, code="replacement_unavailable", status=409):
        super().__init__(message)
        self.code, self.status = code, status


def _service_for_row(row, existing, capability):
    return driver_for_row(
        row,
        getattr(existing, "ol", None),
        capability=capability,
        preferred=existing,
    )


def _share_identity(value):
    try:
        ref = parse_share(value)
        return ref.drive_id, ref.share_id, ref.password
    except DriveError:
        return None


def _same_share(left, right):
    identity = _share_identity(left)
    return identity is not None and identity == _share_identity(right)


def _journal_path(work):
    root = Path(config.DATA_DIR) / "replacement_intents"
    return root / (hashlib.sha256(repr(work.key).encode()).hexdigest() + ".json")


def read_journal(work):
    path = _journal_path(work)
    try:
        if path.is_symlink():
            raise ValueError()
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > 256 * 1024:
            raise ValueError()
        result = json.loads(path.read_bytes())
        if not isinstance(result, dict) or type(result.get("candidate_id")) is not int:
            raise ValueError()
        return result
    except (ValueError, OSError, RecursionError) as exc:
        raise ReplacementUnavailable("换源记录无法读取，已保留所有状态") from exc


def _write(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".replacement-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _snapshot(work):
    if not config.VOD_JELLYFIN_ENABLED:
        return []
    snapshots = []
    for name in strm_manager.activation_paths(*work.args, **work.options):
        path = Path(name)
        if path.is_symlink() or not path.resolve().is_relative_to(Path(config.CINEMA2_DIR).resolve()):
            raise ReplacementUnavailable("片库入口边界无法确认，已保留旧源")
        snapshots.append({"path": str(path), "content": path.read_text(encoding="utf-8")})
    if not snapshots:
        raise ReplacementUnavailable('片库入口尚未就绪，已保留旧源')
    return snapshots


@contextmanager
def _entry_locks(state):
    with ExitStack() as locks:
        for path in sorted(saved["path"] for saved in state["strm"]):
            locks.enter_context(coordination.strm_write_lock(path))
        yield


def _restore(state, remote, service):
    with _entry_locks(state):
        _restore_locked(state, remote, service)


def _restore_locked(state, remote, service):
    """Undo only this replacement's writes, never an unrelated concurrent edit."""
    for saved in state["strm"]:
        path = Path(saved["path"])
        if (path.is_symlink() or not path.is_file()
                or not path.resolve().is_relative_to(Path(config.CINEMA2_DIR).resolve())):
            raise ReplacementUnavailable("旧入口恢复失败；已保留两端云文件", "rollback_failed")
        current = path.read_text(encoding="utf-8")
        if current == saved["content"]:
            continue
        pointed = strm_manager.parse_live_remote_path(current.strip())
        if not pointed or service.paths.write(pointed) != service.paths.write(remote or ""):
            raise ReplacementUnavailable("入口已变化，停止自动覆盖；已保留两端云文件", "rollback_failed")
        strm_manager._atomic_write(str(path), saved["content"].rstrip("\n"))


def _retire_old(state, transfer):
    old = db.get_transfer_by_id(state.get("old_id")) if state.get("old_id") else None
    if not old or old["status"] == "cleaned" or not old["remote_path"]:
        return True
    if not db._conn().execute(
            "SELECT 1 FROM replacement_commits WHERE candidate_id=? AND old_transfer_id=?",
            (state["candidate_id"], old["id"])).fetchone():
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
    from quark_vod.workers.cleanup import cleanup
    if (pending_save(old) or not cleanup.exclusive_leaf(old_service, target, old)
            or not cleanup._registered_leaf(old_service, target, [old])):
        return False
    candidate = db.get_transfer_by_id(state["candidate_id"])
    if not candidate or candidate["status"] != "done" or not candidate["remote_path"]:
        return False
    if config.VOD_JELLYFIN_ENABLED and not state["strm"]:
        return False
    candidate_target = old_service.paths.write(candidate["remote_path"])
    for saved in state["strm"]:
        current = strm_manager.parse_live_remote_path(strm_manager.read_strm(saved["path"]))
        if not current or old_service.paths.write(current) != candidate_target:
            return False
    try:
        if (not cleanup.exclusive_leaf(old_service, target, old)
                or not cleanup._registered_leaf(old_service, target, [old])
                or not cleanup.delete_verified(old_service, target, [old])):
            return False
        cleanup._commit_cleaned([dict(old)], mismatch=False)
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
    with coordination.file_lock(coordination.work_lock_name(work.cat, work.title, work.season, work.variant), timeout=2):
        return _replace_locked(work, req, transfer, finish, invalidate)


def _replace_locked(work, req, transfer, finish, invalidate, *, recovery_from=None):
    try:
        new_ref = parse_share(req.share_url)
        new_service = driver_for_share(
            new_ref, getattr(transfer, "ol", None), capability="save",
            preferred=transfer)
    except DriveError as exc:
        raise ReplacementUnavailable(str(exc), status=422) from None
    from quark_vod.engine.drives.drive_plugins import operation
    with operation(new_service):
        return _replace_with_service(work, req, transfer, finish, invalidate,
                                     new_service, new_ref, recovery_from=recovery_from)


def _replace_with_service(work, req, transfer, finish, invalidate,
                          new_service, new_ref, *, recovery_from=None):
    path = _journal_path(work)
    state = read_journal(work)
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
        different = (not _same_share(candidate["share_url"], req.share_url)
                     or state["selected_fid"] != req.selected_fid)
        terminal_empty = (candidate["status"] in ("failed", "cleaned") and not any(
            candidate[key] for key in ("remote_path", "save_started_at", "save_task_id", "save_target", "save_file_fid")))
        if different and terminal_empty and not state.get("preserve_old") and state["phase"] == "preparing":
            path.unlink()
            return _replace_locked(work, req, transfer, finish, invalidate)
        if different and state["phase"] == "committed":
            if state.get('preserve_old'):
                # Preserve the original unknown submission without permanently
                # preventing a later replacement of the now-playable candidate.
                archive = path.parent / (path.stem + '.preserved-' + str(state['old_id']) + '-' + str(state['candidate_id']) + '.json')
                os.replace(path, archive)
                return _replace_locked(work, req, transfer, finish, invalidate)
            if _retire_old(state, transfer):
                path.unlink()
            else:
                # Retain durable cleanup evidence without locking the work to
                # this already-published selection forever. The old transfer's
                # ordinary expiry queue also remains retryable.
                archive = path.parent / (path.stem + ".cleanup-" + str(state["candidate_id"]) + ".json")
                os.replace(path, archive)
            return _replace_locked(work, req, transfer, finish, invalidate)
        if different:
            raise ReplacementUnavailable("此集有尚未结束的换源任务，请先重试原选择或核查候选任务", "replacement_in_progress")
    else:
        old = (db.get_transfer_by_id(recovery_from) if recovery_from is not None else
               db.find_done_transfer(*work.args, **work.options) or db.get_transfer(*work.args, **work.options))
        if old and persisted_drive_id(old) != new_ref.drive_id:
            raise ReplacementUnavailable("新旧片源属于不同网盘，当前版本不会跨盘清理旧源", "cross_drive_replacement", 422)
        if recovery_from is not None and (not old or not old['save_started_at'] or old['save_task_id']):
            raise ReplacementUnavailable('旧任务状态已改变，请重新核验', 'recovery_conflict')
        if recovery_from is None and old and _same_share(old["share_url"], req.share_url) and not req.selected_fid:
            raise ReplacementUnavailable("新旧片源相同，请选择其他分享")
        if recovery_from is None and pending_save(old):
            raise ReplacementUnavailable("当前保存意图尚未确认，不能换源", "save_intent_unconfirmed")
        from quark_vod.engine.matching import selection_snapshot, source_bindings
        source_context = strm_manager.library_work_context(*work.args, **work.options)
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
        tid = db.create_transfer(*work.args, share_url=req.share_url, pan_type=new_ref.drive_id, **work.options)
        state = {"candidate_id": tid, "old_id": old["id"] if old else None,
                 "phase": "preparing", "selected_fid": req.selected_fid,
                 "reason": req.reason, "strm": snapshots}
        if actual.get("fid"):
            state["resolved_fid"] = str(actual["fid"])
            state["source_signature"] = source_bindings.signature(actual)
        if recovery_from is not None:
            state['preserve_old'] = True
            state['duplicate_risk_accepted'] = True
        _write(path, state)
        candidate = db.get_transfer_by_id(tid)
    tid, remote = state["candidate_id"], candidate["remote_path"]
    # A dedicated receipt is committed in the same SQLite transaction as the
    # audit and ban. Comparing share URLs is insufficient when selecting another
    # file from the same share. STRM activation does not publish a transfer.
    receipt = db._conn().execute(
        "SELECT old_transfer_id FROM replacement_commits WHERE candidate_id=?", (tid,)).fetchone()
    if receipt and (receipt["old_transfer_id"] != state.get("old_id") or state["phase"] == "preparing"):
        raise ReplacementUnavailable("候选发布收据与换源记录不一致")
    if state["phase"] == "committed" and not receipt:
        raise ReplacementUnavailable("缺少候选发布收据，停止自动处理")
    if state["phase"] == "activating" and receipt:
        state["phase"] = "committed"
        _write(path, state)
    if state["phase"] != "committed":
        staged = None
        try:
            if state["phase"] == "activating":
                _restore(state, remote, new_service)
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
            if not current or current["remote_path"] != remote or pending_save(current):
                raise ReplacementUnavailable("候选记录已变化，停止激活")
            staged = db.upsert_transfer(*work.args, _transfer_id=tid, status="found",
                                        _snapshot=True, _expected=current, **work.options)
            with _entry_locks(state):
                if _snapshot(work) != state["strm"]:
                    raise ReplacementUnavailable("入口已变化，停止激活")
                state["phase"] = "activating"
                _write(path, state)
                finish(work, tid, remote)
                _publish(work, req, state, staged, new_service, old, checked, checked_quality)
            state["phase"] = "committed"
            _write(path, state)
        except Exception:
            if state["phase"] == "committed":
                raise
            if staged and dict(db.get_transfer_by_id(tid) or {}) == staged:
                db.upsert_transfer(*work.args, _transfer_id=tid, status="failed",
                                   _expected=staged, **work.options)
            if state["phase"] == "activating":
                _restore(state, remote, new_service)
            state["phase"] = "preparing"
            _write(path, state)
            raise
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
    retired = _retire_old(state, transfer)
    if retired:
        path.unlink()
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
    tid = staged["id"]
    if config.VOD_JELLYFIN_ENABLED:
        if not state["strm"]:
            raise ReplacementUnavailable("新入口为空，已保留旧源")
        for saved in state["strm"]:
            current = strm_manager.parse_live_remote_path(strm_manager.read_strm(saved["path"]))
            if not current or service.paths.write(current) != service.paths.write(staged["remote_path"]):
                raise ReplacementUnavailable("新入口激活未确认，已保留旧源")
    drive_owners.require(staged, service)
    timestamp = db.now()
    with db._conn() as con:
        con.execute("BEGIN IMMEDIATE")
        # find_done_transfer also projects a STRM identity column from the join.
        current_old = db.get_transfer_by_id(old["id"]) if old else None
        if (dict(db.get_transfer_by_id(tid) or {}) != staged
                or old and (not current_old or any(current_old[k] != old[k] for k in current_old.keys()))):
            raise ReplacementUnavailable("原记录或候选已变化，停止发布")
        con.execute("UPDATE transfers SET status='done',error=NULL,updated_at=? WHERE id=?", (timestamp, tid))
        con.execute("INSERT INTO replacement_commits(candidate_id,old_transfer_id,committed_at) VALUES(?,?,?)",
                    (tid, state.get("old_id"), timestamp))
        is_4k = int(bool(quality and quality.get("level") == "4k"))
        con.execute("INSERT OR REPLACE INTO source_audits(cat,title,season,episode,variant,"
                    "has_quark_source,is_4k,best_share_url,best_share_title,checked_at,check_status) "
                    "VALUES(?,?,?,?,?,1,?,?,?,?,'selected_file')",
                    (*work.args, work.variant, is_4k, req.share_url, (checked or {}).get("name", ""), timestamp))
        ban_old_share = (
            (work.season == 0 or getattr(req, 'apply_season', False) is True)
            and getattr(req, 'reason', '') != 'quality_upgrade'
        )
        if ban_old_share and old and old["share_url"] and not _same_share(old["share_url"], req.share_url):
            con.execute("INSERT OR REPLACE INTO dead_sources(source_url,source_type,reason,created_at,expires_at) "
                        "VALUES(?,'panshare',?,?,?)",
                        (old["share_url"], state["reason"], timestamp, timestamp + 7*86400))


def _apply_season_hint(work, req, transfer, checked, quality):
    from quark_vod.application.automation import season_preferences
    from quark_vod.integrations.strm import strm_manager
    from quark_vod.engine.quality.quality import video_quality_hint
    if checked is None:
        checked = transfer.inspect_share_video(req.share_url, work.title, work.season, work.episode,
            selected_fid=req.selected_fid, share_title=getattr(req, "share_title", ""), **work.options,
            work_context=strm_manager.library_work_context(*work.args, **work.options))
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
            from quark_vod.integrations.strm import strm_manager
            title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
            profile = share_profile.inspect_share_profile(transfer, req.share_url, title=title,
                aliases=aliases, season=work.season, share_title=checked.get('name', ''),
                timeout=8, allow_truncated=True)
        except Exception:
            profile = None
    if not profile or not isinstance(profile.get('files'), list):
        save_preference([work.episode])
        return
    from quark_vod.integrations.strm import strm_manager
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
                               work_context=strm_manager.library_work_context(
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
