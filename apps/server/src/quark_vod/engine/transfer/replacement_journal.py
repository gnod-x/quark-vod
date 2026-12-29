"""Durable candidate identity and publication evidence under the work lock."""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.storage import private

_LIMIT = 256 * 1024
_PHASES = {"preparing", "activating", "committed"}


class ReplacementUnavailable(RuntimeError):
    def __init__(self, message, code="replacement_unavailable", status=409):
        super().__init__(message)
        self.code, self.status = code, status


class RecoveryUnavailable(ReplacementUnavailable):
    def __init__(self, message, code='recovery_unavailable', status=409):
        super().__init__(message, code, status)


def isolated_identity(work, transfer_id, identity):
    """Use a distinct stable directory only for an explicitly recovered save."""
    state = read(work)
    if state and state.get('preserve_old') and state.get('candidate_id') == transfer_id:
        return identity + repr(('manual_recovery', transfer_id)).encode()
    return identity


def recovery_selection(work, transfer_id, selected_fid):
    state = read(work)
    if state and state.get('preserve_old') and state.get('candidate_id') == transfer_id:
        expected = state['selected_fid']
        if selected_fid and selected_fid != expected:
            raise RecoveryUnavailable('所选文件与恢复任务不同', 'recovery_conflict')
        return expected
    return selected_fid


def path_for(work):
    root = Path(config.DATA_DIR) / "replacement_intents"
    return root / (hashlib.sha256(repr(work.key).encode()).hexdigest() + ".json")


def row_digest(row):
    """Bind recovery to the original persistent columns without copying credentials."""
    data = dict(row)
    data.pop("identity_strm_path", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _validate(state):
    candidate = state.get("candidate_id")
    old = state.get("old_id")
    entries = state.get("strm")
    if (
        type(candidate) is not int
        or candidate <= 0
        or "old_id" not in state
        or old is not None
        and (type(old) is not int or old <= 0 or old == candidate)
        or not isinstance(state.get("phase"), str)
        or state["phase"] not in _PHASES
        or not isinstance(state.get("selected_fid"), str)
        or not isinstance(state.get("reason"), str)
        or not isinstance(entries, list)
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("content"), str)
            for item in entries
        )
    ):
        raise ReplacementUnavailable("换源记录证据不完整，停止自动处理")
    if len({entry["path"] for entry in entries}) != len(entries):
        raise ReplacementUnavailable("换源入口记录重复")
    for field in ("old_digest", "retiring_row", "deleted_row"):
        if field in state and (old is None or not isinstance(state[field], str)
                               or not re.fullmatch("[a-f0-9]{64}", state[field])):
            raise ReplacementUnavailable("旧源登记证据不完整")
    if "retiring_row" in state and (
        state["phase"] != "committed" or state.get("preserve_old")
        or state.get("old_digest", state["retiring_row"]) != state["retiring_row"]
    ):
        raise ReplacementUnavailable("删除凭证与发布状态冲突")
    if "deleted_row" in state and state["deleted_row"] != state.get("retiring_row"):
        raise ReplacementUnavailable("删除回执与原登记不符")
    if "source_signature" in state and (
        not isinstance(state["source_signature"], str)
        or not re.fullmatch("[a-f0-9]{64}", state["source_signature"])
    ):
        raise ReplacementUnavailable("换源文件签名无法确认")
    if "resolved_fid" in state and (
        not isinstance(state["resolved_fid"], str)
        or not state["resolved_fid"]
        or "source_signature" not in state
    ):
        raise ReplacementUnavailable("换源文件身份无法确认")
    if {"preserve_old", "duplicate_risk_accepted", "recovery_key"} & state.keys():
        if (
            old is None
            or state.get("preserve_old") is not True
            or state.get("duplicate_risk_accepted") is not True
            or not isinstance(state.get("recovery_key"), str)
            or not state["recovery_key"]
            or not state["selected_fid"]
        ):
            raise ReplacementUnavailable("隔离恢复证据不完整，保留原任务")
    return state


@contextmanager
def _journal_directory(path, failure, *, create=False):
    """Translate storage failures without swallowing the exception that rolls back a reservation."""
    try:
        with private.directory(path.parent, create=create) as directory:
            yield directory
    except private.StateError:
        raise ReplacementUnavailable(failure) from None


def read(work):
    path = path_for(work)
    with _journal_directory(path, "换源记录无法读取，已保留所有状态") as directory:
        if directory is None:
            return None
        state = private.read_json(directory, path.name, _LIMIT)
        return None if state is None else _validate(state)


def write(work, state, *, initial=False):
    """Transitions preserve the reservation. A confirmed deletion is append-only."""
    path = path_for(work)
    _validate(state)
    with _journal_directory(path, "换源记录写入结果无法确认，停止自动处理", create=initial) as directory:
        if directory is None:
            raise ReplacementUnavailable("换源日志丢失，停止自动处理")
        previous = private.read_json(directory, path.name, _LIMIT)
        if initial:
            if previous is not None or state["phase"] != "preparing":
                raise ReplacementUnavailable("换源记录已存在，停止预留")
        else:
            if previous is None:
                raise ReplacementUnavailable("换源日志丢失，停止自动处理")
            expected = {**_validate(previous), "phase": state["phase"]}
            if previous["phase"] == "committed":
                if "retiring_row" in state:
                    expected.setdefault("retiring_row", state["retiring_row"])
                if "retiring_row" in previous and "deleted_row" in state:
                    expected.setdefault("deleted_row", state["deleted_row"])
            if expected != state:
                raise ReplacementUnavailable("换源记录已变化，保留所有状态")
            if previous["phase"] == "committed" and state["phase"] != "committed":
                raise ReplacementUnavailable("已发布的换源不能回退")
        private.write_json(directory, path.name, state, _LIMIT, create_only=initial)


def finish(work, state, *, archive=False):
    """Retire one exact intent. An archive is durable before the active name disappears."""
    path = path_for(work)
    with _journal_directory(path, "换源记录整理结果无法确认，停止自动处理") as directory:
        previous = private.read_json(directory, path.name, _LIMIT) if directory is not None else None
        if (previous is None or _validate(previous) != _validate(state)
                or (state["phase"] == "committed" and not publication_receipt(state))):
            raise ReplacementUnavailable("换源记录已变化，停止整理")
        if archive:
            if state["phase"] != "committed" or not publication_receipt(state):
                raise ReplacementUnavailable("未确认发布的记录不能归档")
            suffix = f"preserved-{state['old_id']}" if state.get("preserve_old") else "cleanup"
            name = f"{path.stem}.{suffix}-{state['candidate_id']}.json"
            prior = private.read_json(directory, name, _LIMIT)
            if prior is None:
                private.write_json(directory, name, state, _LIMIT, create_only=True)
            elif prior != state:
                raise ReplacementUnavailable("换源归档与当前记录不一致，停止整理")
        private.remove(directory, path.name)


def publication_receipt(state):
    # A dedicated receipt is committed in the same SQLite transaction as the
    # audit and ban. Comparing share URLs is insufficient when selecting another
    # file from the same share. STRM activation does not publish a transfer.
    receipt = db.replacement_receipt(state["candidate_id"])
    if receipt and (receipt["old_transfer_id"] != state.get("old_id") or state["phase"] == "preparing"
                    or type(receipt["committed_at"]) is not int or receipt["committed_at"] <= 0):
        raise ReplacementUnavailable("候选发布收据与换源记录不一致")
    if state["phase"] == "committed" and not receipt:
        raise ReplacementUnavailable("缺少候选发布收据，停止自动处理")
    return receipt
