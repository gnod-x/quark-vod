"""Explicit recovery of unidentifiable saves, preserving the original intent.

Inspection never submits a cloud write. A short-lived frozen preview is required
for execution. The existing replacement journal and publication receipt make
repeated requests resume one candidate, including after an API restart.
"""
from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace

from . import config, coordination, db, strm_manager
from .drives import DriveError, driver_for_row, parse_share, require_drive_id
from .identity import Work
from . import replacement

_previews = OrderedDict()
_preview_lock = threading.Lock()
PREVIEW_TTL = 600


class RecoveryUnavailable(replacement.ReplacementUnavailable):
    def __init__(self, message, code='recovery_unavailable', status=409):
        super().__init__(message, code, status)


def _path(work):
    return Path(config.DATA_DIR) / 'replacement_intents' / (
        hashlib.sha256(repr(work.key).encode()).hexdigest() + '.json')


def _state(work):
    path = _path(work)
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_size > 256 * 1024:
        raise RecoveryUnavailable('恢复记录无效，已保留所有状态')
    try:
        result = json.loads(path.read_text())
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (ValueError, OSError) as exc:
        raise RecoveryUnavailable('恢复记录无法读取，已保留所有状态') from exc


def isolated_identity(work, transfer_id, identity):
    """Use a distinct stable directory only for an explicitly recovered save."""
    state = _state(work)
    if state and state.get('preserve_old') and state.get('candidate_id') == transfer_id:
        return identity + repr(('manual_recovery', transfer_id)).encode()
    return identity


def recovery_selection(work, transfer_id, selected_fid):
    state = _state(work)
    if state and state.get('preserve_old') and state.get('candidate_id') == transfer_id:
        expected = state['selected_fid']
        if selected_fid and selected_fid != expected:
            raise RecoveryUnavailable('所选文件与恢复任务不同', 'recovery_conflict')
        return expected
    return selected_fid


def recovery_origin(row):
    try:
        state = _state(_work(row))
        if state and state.get('preserve_old') and state.get('candidate_id') == row['id']:
            return state['old_id']
    except RecoveryUnavailable:
        pass
    return None


def _row(transfer_id):
    row = db.get_transfer_by_id(transfer_id)
    if not row:
        raise RecoveryUnavailable('记录不存在', 'transfer_not_found', 404)
    return dict(row)


def _work(row):
    return Work(row['cat'], row['title'], row['season'], row['episode'], row['variant'])


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


from .drive_plugins import protect_row


@protect_row
def _inspect(row, transfer):
    try:
        try:
            drive_id = str(row["pan_type"] or "quark")
        except (KeyError, IndexError, TypeError):
            drive_id = "quark"
        require_drive_id(drive_id, "inspect")
        row_transfer = driver_for_row(
            row, getattr(transfer, "ol", None), "inspect", preferred=transfer)
        if parse_share(row["share_url"]).drive_id != drive_id:
            raise DriveError("分享所属网盘与持久任务不一致")
    except DriveError as exc:
        raise RecoveryUnavailable(str(exc), "unsupported_drive", 422) from None
    work = _work(row)
    state = _state(work)
    latest = db.get_transfer(*work.args, **work.options)
    candidate = None
    if state:
        if not state.get('preserve_old') or state.get('old_id') != row['id']:
            raise RecoveryUnavailable('此作品已有其他换源任务，请先处理原任务', 'replacement_in_progress')
        candidate = _row(state['candidate_id'])
        if _work(candidate) != work or latest['id'] != candidate['id']:
            raise RecoveryUnavailable('恢复任务与当前作品状态冲突', 'recovery_conflict')
        action = 'resume_recovery'
        summary = '将继续已有恢复任务，不创建第二个转存任务。旧提交记录继续保留。'
        selected_fid = state['selected_fid']
        entries = None
    else:
        if not latest or latest['id'] != row['id'] or not row['save_started_at'] or row['remote_path']:
            raise RecoveryUnavailable('此记录不是当前未决转存，请刷新任务', 'recovery_conflict')
        target = row_transfer.paths.write(row["save_target"] or "")
        parts = row_transfer.paths.leaf_parts(target)
        if len(parts) != 2:
            raise RecoveryUnavailable("目标边界无法确认", "transfer_target_rejected")
        entries = row_transfer.list_remote(target.rsplit("/", 1)[0])
        matches = [item for item in entries if not item["is_dir"] and (
            str(item["fid"]) == str(row["save_file_fid"])
            if row["save_file_fid"] else item["name"] == parts[1])]
        if len(matches) > 1:
            raise RecoveryUnavailable("原转存文件身份不唯一，停止恢复")
        if len(matches) == 1 and (not row['file_size'] or matches[0]['size'] == row['file_size']):
            action, summary = 'resume', '已找到准确目标文件，将接续原转存，不重新提交。'
            selected_fid = ''
        elif row['save_task_id']:
            action, summary = 'resume', '原任务 ID 已保留，将查询并接续原任务，不重新提交。'
            selected_fid = ''
        else:
            if entries:
                raise RecoveryUnavailable('原目录含未确认对象，请先人工核验')
            search_title, aliases = strm_manager.library_search_identity(*work.args[:3])
            checked = row_transfer.inspect_share_video(row['share_url'], search_title, row['season'], row['episode'],
                timeout=30, aliases=aliases, **work.options,
                work_context=strm_manager.library_work_context(*work.args, **work.options))
            if not checked or not checked.get('share', {}).get('fid'):
                raise RecoveryUnavailable('源文件未通过作品与季集核验')
            if row['file_size'] and checked['size'] != row['file_size']:
                raise RecoveryUnavailable('源文件大小已变化，请先人工核验')
            selected_fid = str(checked['share']['fid'])
            action = 'restart'
            summary = '原提交缺少任务 ID，当前目标为空，源文件核验通过。可保留旧任务，在独立目录重新转存；旧任务迟到完成可能产生重复文件。'
    snapshots = replacement._snapshot(work)
    frozen = {'row': row, 'candidate': candidate, 'state': state, 'entries': entries,
              'strm': snapshots, 'action': action, 'selected_fid': selected_fid}
    return frozen, summary


def preview(transfer_id, transfer):
    row = _row(transfer_id)
    work = _work(row)
    with coordination.playback_lease(), coordination.file_lock(coordination.work_lock_name(work.cat, work.title, work.season, work.variant), timeout=2):
        frozen, summary = _inspect(_row(transfer_id), transfer)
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
    if not request.accept_duplicate_risk:
        raise RecoveryUnavailable('需要明确确认恢复后果', 'recovery_consent_required', 422)
    with _preview_lock:
        frozen = _previews.get(request.preview_id)
    if (not frozen or frozen['expires_at'] <= time.time() or frozen['transfer_id'] != transfer_id
            or frozen['revision'] != request.revision):
        raise RecoveryUnavailable('核验已失效，请重新核验', 'recovery_preview_expired')
    row = _row(transfer_id)
    try:
        row_transfer = driver_for_row(
            row, getattr(transfer, "ol", None), "resume", preferred=transfer)
    except DriveError as exc:
        raise RecoveryUnavailable(str(exc), "unsupported_drive", 422) from None
    from .drive_plugins import operation
    with operation(row_transfer):
        return _execute_with_service(transfer_id, request, transfer, finish, invalidate,
                                     row, row_transfer)


def _execute_with_service(transfer_id, request, transfer, finish, invalidate, row, row_transfer):
    work = _work(row)
    with coordination.file_lock(coordination.work_lock_name(work.cat, work.title, work.season, work.variant), timeout=2):
        # The durable journal wins after execution starts, even if the HTTP reply
        # was lost. Repeated execution resumes that candidate rather than saving again.
        state = _state(work)
        if state and state.get('preserve_old') and state.get('old_id') == transfer_id:
            checked, _ = _inspect(row, transfer)
            if state.get('recovery_key') != request.idempotency_key:
                # A fresh preview can explicitly resume a pre-existing candidate.
                if _digest(checked) != request.revision:
                    raise RecoveryUnavailable('恢复状态已变化，请重新核验', 'recovery_conflict')
        else:
            checked, _ = _inspect(row, transfer)
            if _digest(checked) != request.revision:
                raise RecoveryUnavailable('源文件、目录或入口已变化，请重新核验', 'recovery_conflict')
            if checked['action'] == 'resume':
                tid, remote = row_transfer.transfer(*work.args, row['share_url'], transfer_id=transfer_id, **work.options)
                finish(work, tid, remote)
                db.upsert_transfer(*work.args, _transfer_id=tid, status='done', error=None, **work.options)
                invalidate(tid)
                return {'ok': True, 'transfer_id': tid, 'state': 'ready', 'cleanup_pending': False}
            # Reserve the journal and candidate together before any cloud write.
            snapshots = checked['strm']
            con = db._conn()
            con.execute('BEGIN IMMEDIATE')
            try:
                timestamp = db.now()
                cursor = con.execute('INSERT INTO transfers(cat,title,season,episode,variant,share_url,share_pwd,pan_type,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                     (*work.args, work.variant, row['share_url'], row['share_pwd'], row['pan_type'] or 'quark', 'pending', timestamp, timestamp))
                state = {'candidate_id': cursor.lastrowid, 'old_id': transfer_id, 'phase': 'preparing',
                         'selected_fid': checked['selected_fid'], 'reason': '管理员确认保留旧提交并隔离恢复',
                         'strm': snapshots, 'preserve_old': True, 'duplicate_risk_accepted': True,
                         'recovery_key': request.idempotency_key}
                replacement._write(replacement._journal_path(work), state)
                con.commit()
            except BaseException:
                con.rollback()
                raise
        if not db.get_transfer_by_id(state['candidate_id']):
            raise RecoveryUnavailable('恢复记录尚未完整提交，请人工核验')
        req = SimpleNamespace(cat=work.cat, title=work.title, season=work.season, episode=work.episode,
                              variant=work.variant, share_url=row['share_url'], selected_fid=state['selected_fid'],
                              reason=state['reason'])
        return replacement._replace_locked(work, req, transfer, finish, invalidate, recovery_from=transfer_id)
