"""Explicit recovery of unidentifiable saves, preserving the original intent.

Inspection never submits a cloud write. A short-lived frozen preview is required
for execution. The existing replacement journal and publication receipt make
repeated requests resume one candidate, including after an API restart.
"""
from collections import OrderedDict
import hashlib
import json
import secrets
import threading
import time
from types import SimpleNamespace

from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_state import (
    TransferConflict, empty_destination_recovery, persisted_drive_id, require_intent,
    valid_remote_id, verified_target,
)
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.drives import drive_protocol, drive_owners
import quark_vod.infrastructure.library.work_metadata as library_context
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.infrastructure.drives.runtime import protect_row
from quark_vod.domain.shares import DriveError
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.engine.drives.admission import require_drive_id
from quark_vod.engine.transfer import replacement, replacement_journal
from quark_vod.engine.transfer.replacement_journal import RecoveryUnavailable

_previews = OrderedDict()
_preview_lock = threading.Lock()
PREVIEW_TTL = 600


def recovery_origin(row):
    try:
        state = replacement_journal.read(_work(row))
        if state and state.get('preserve_old') and state.get('candidate_id') == row['id']:
            return state['old_id']
    except replacement_journal.ReplacementUnavailable:
        pass
    return None


def _row(transfer_id):
    if type(transfer_id) is not int or not 0 < transfer_id < 2**63:
        raise RecoveryUnavailable('记录不存在', 'transfer_not_found', 404)
    row = db.get_transfer_by_id(transfer_id)
    if not row:
        raise RecoveryUnavailable('记录不存在', 'transfer_not_found', 404)
    return dict(row)


def _work(row):
    return Work(row['cat'], row['title'], row['season'], row['episode'], row['variant'])


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@protect_row
def _inspect(row, transfer):
    try:
        drive_id = persisted_drive_id(row)
        require_drive_id(drive_id, "inspect")
        row_transfer = TransferService.for_row(
            row, getattr(transfer, "ol", None), "inspect", preferred=transfer)
        if parse_share(row["share_url"]).drive_id != drive_id:
            raise DriveError("分享所属网盘与持久任务不一致")
    except DriveError as exc:
        raise RecoveryUnavailable(str(exc), "unsupported_drive", 422) from None
    work = _work(row)
    state = replacement_journal.read(work)
    source_signature = ""
    latest = db.get_transfer(*work.args, **work.options)
    candidate = None
    match = None
    if state:
        if not state.get('preserve_old') or state.get('old_id') != row['id']:
            raise RecoveryUnavailable('此作品已有其他换源任务，请先处理原任务', 'replacement_in_progress')
        candidate = _row(state['candidate_id'])
        if not latest or _work(candidate) != work or latest['id'] != candidate['id']:
            raise RecoveryUnavailable('恢复任务与当前作品状态冲突', 'recovery_conflict')
        action = 'resume_recovery'
        summary = '将继续已有恢复任务，不创建第二个转存任务。旧提交记录继续保留。'
        selected_fid = state['selected_fid']
        entries = None
    else:
        try:
            require_intent(row)
        except TransferConflict as exc:
            raise RecoveryUnavailable("保存意图不完整，请先人工核验", "recovery_conflict") from exc
        if not latest or latest['id'] != row['id']:
            raise RecoveryUnavailable('此记录不是当前未决转存，请刷新任务', 'recovery_conflict')
        target = row_transfer.paths.write(row["save_target"] or "")
        parts = row_transfer.paths.leaf_parts(target)
        if len(parts) != 2 or target != row["save_target"] or row_transfer.paths.write(
                row_transfer.paths.play(target)) != target:
            raise RecoveryUnavailable("目标边界无法确认", "transfer_target_rejected")
        parent = target.rsplit("/", 1)[0]
        folder = row_transfer.drive.folder_id(parent)
        if not valid_remote_id(folder):
            raise RecoveryUnavailable("无法核对原保存父目录")
        try:
            db.transfers().check_target(row["id"], drive_id, row_transfer.paths.aliases(target))
            identity = drive_owners.folder_identity(row_transfer.drive, folder)
            binding = drive_owners.require(row, row_transfer)
            drive_protocol.verify_destination(binding, parent, identity)
            entries = row_transfer.drive.list_folder(folder)
            match = verified_target(entries, parts[1], row["file_size"], row["save_file_fid"])
            if (row_transfer.drive.folder_id(parent) != folder
                    or drive_owners.folder_identity(row_transfer.drive, folder) != identity
                    or drive_owners.require(row, row_transfer) != binding):
                raise TransferNotReady("核验期间原目录或账号已变化")
        except (TransferNotReady, TransferFailed, TransferConflict) as exc:
            raise RecoveryUnavailable("原转存文件身份无法确认，停止恢复") from exc
        next_step = empty_destination_recovery(row, entries, exact_target=match is not None)
        if match:
            action, summary = 'resume', '已找到准确目标文件，将接续原转存，不重新提交。'
            selected_fid = ''
        elif next_step == "resume":
            action, summary = 'resume', '原任务 ID 已保留，将查询并接续原任务，不重新提交。'
            selected_fid = ''
        else:
            if next_step == "manual_review":
                raise RecoveryUnavailable('原目录含未确认对象，请先人工核验')
            from quark_vod.engine.matching.source_bindings import signature

            context = library_context.library_work_context(*work.args, **work.options)
            checked = row_transfer.inspect_share_video(
                row["share_url"], context.title, row["season"], row["episode"],
                timeout=30, aliases=context.aliases, **work.options, work_context=context,
            )
            if not checked or not valid_remote_id(checked.get('share', {}).get('fid')):
                raise RecoveryUnavailable('源文件未通过作品与季集核验')
            if type(checked.get('size')) is not int or checked['size'] != row['file_size']:
                raise RecoveryUnavailable('源文件大小已变化，请先人工核验')
            selected_fid = str(checked['share']['fid'])
            source_signature = signature(checked["share"])
            action = 'restart'
            summary = '原提交缺少任务 ID，当前目标为空，源文件核验通过。可保留旧任务，在独立目录重新转存；旧任务迟到完成可能产生重复文件。'
    snapshots = replacement._snapshot(work)
    frozen = {'row': row, 'candidate': candidate, 'state': state, 'entries': entries,
              'destination': None if state else str(identity),
              'strm': snapshots, 'action': action, 'selected_fid': selected_fid}
    if source_signature:
        frozen["source_signature"] = source_signature
    if match:
        frozen["target_fid"] = str(match["fid"])
    return frozen, summary


def preview(transfer_id, transfer):
    row = _row(transfer_id)
    work = _work(row)
    key = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    with coordination.playback_lease(), coordination.file_lock(key, timeout=2):
        if _row(transfer_id) != row:
            raise RecoveryUnavailable("原任务已变化，请重新核验", "recovery_conflict")
        frozen, summary = _inspect(row, transfer)
    preview_id = secrets.token_urlsafe(24)
    expires_at = time.time() + PREVIEW_TTL
    revision = _digest(frozen)
    with _preview_lock:
        for key, value in list(_previews.items()):
            if value['expires_at'] <= time.time():
                _previews.pop(key)
        _previews[preview_id] = {'transfer_id': transfer_id, 'revision': revision, 'expires_at': expires_at}
        while len(_previews) > 64:
            _previews.popitem(last=False)
    return {'preview_id': preview_id, 'revision': revision, 'expires_at': expires_at,
            'transfer_id': transfer_id, 'action': frozen['action'], 'summary': summary,
            'candidate_id': (frozen['candidate'] or {}).get('id'),
            'duplicate_risk': frozen['action'] == 'restart'}


def execute(transfer_id, request, transfer, finish, invalidate):
    if request.accept_duplicate_risk is not True:
        raise RecoveryUnavailable('需要明确确认恢复后果', 'recovery_consent_required', 422)
    with _preview_lock:
        frozen = _previews.get(request.preview_id)
    if (not frozen or frozen['expires_at'] <= time.time() or frozen['transfer_id'] != transfer_id
            or frozen['revision'] != request.revision):
        raise RecoveryUnavailable('核验已失效，请重新核验', 'recovery_preview_expired')
    row = _row(transfer_id)
    try:
        row_transfer = TransferService.for_row(
            row, getattr(transfer, "ol", None), "resume", preferred=transfer)
    except DriveError as exc:
        raise RecoveryUnavailable(str(exc), "unsupported_drive", 422) from None
    from quark_vod.infrastructure.drives.runtime import operation
    work = _work(row)
    key = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    with coordination.playback_lease(), coordination.file_lock(key, timeout=2), operation(row_transfer):
        # The durable journal wins after execution starts, even if the HTTP reply
        # was lost. Repeated execution resumes that candidate rather than saving again.
        if _row(transfer_id) != row:
            raise RecoveryUnavailable("原任务已变化，请重新核验", "recovery_conflict")
        checked, _ = _inspect(row, transfer)
        state = checked["state"]
        if time.time() >= frozen["expires_at"]:
            raise RecoveryUnavailable("核验已失效，请重新核验", "recovery_preview_expired")
        if (not state or state.get("recovery_key") != request.idempotency_key) and _digest(checked) != request.revision:
            raise RecoveryUnavailable("源文件、目录或入口已变化，请重新核验", "recovery_conflict")
        if not state:
            if checked['action'] == 'resume':
                # Pin the verified leaf before another enumeration. A same-name
                # replacement between execution and confirmation must not win.
                if checked.get("target_fid") and row["save_file_fid"] is None:
                    try:
                        row = db.transfers().identify_file(work, row, checked["target_fid"])
                    except TransferConflict as exc:
                        raise RecoveryUnavailable("原登记已变化，请重新核验", "recovery_conflict") from exc
                tid, remote = row_transfer.transfer(
                    *work.args, row['share_url'], resume_expected=row, **work.options
                )
                finish(work, tid, remote)
                invalidate(tid)
                return {'ok': True, 'transfer_id': tid, 'state': 'ready', 'cleanup_pending': False}
            # Reserve the journal and candidate together before any cloud write.
            snapshots = checked['strm']
            try:
                with db.transfers().reserve_candidate(
                    work, row, drive_id=persisted_drive_id(row), share_url=row["share_url"], isolated=True
                ) as tid:
                    if replacement_journal.read(work) is not None:
                        raise RecoveryUnavailable("恢复状态已变化，请重新核验", "recovery_conflict")
                    state = {
                        "candidate_id": tid, "old_id": transfer_id, "phase": "preparing",
                        "old_digest": replacement_journal.row_digest(row),
                        "selected_fid": checked["selected_fid"], "reason": "管理员确认保留旧提交并隔离恢复",
                        "strm": snapshots, "preserve_old": True, "duplicate_risk_accepted": True,
                        "source_signature": checked["source_signature"],
                        "recovery_key": request.idempotency_key,
                    }
                    replacement_journal.write(work, state, initial=True)
            except TransferConflict as exc:
                raise RecoveryUnavailable(str(exc), "recovery_conflict") from exc
        if not db.get_transfer_by_id(state['candidate_id']):
            raise RecoveryUnavailable('恢复记录尚未完整提交，请人工核验')
        req = SimpleNamespace(cat=work.cat, title=work.title, season=work.season, episode=work.episode,
                              variant=work.variant, share_url=row['share_url'], selected_fid=state['selected_fid'],
                              reason=state['reason'])
        return replacement._replace_locked(work, req, transfer, finish, invalidate, recovery_from=transfer_id)
