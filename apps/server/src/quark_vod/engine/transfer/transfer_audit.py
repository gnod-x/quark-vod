"""Bounded private transfer diagnostics, without URLs, credentials or raw bodies."""

from pathlib import Path
import time

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private


def record(transfer_id, phase, *, outcome, code=None, error_type=None, diagnostic=None):
    # Diagnostic I/O must not turn an already confirmed save into a failed row.
    # Durable save intent and the DB transaction remain the recovery authority.
    try:
        return _record(
            transfer_id, phase, outcome=outcome, code=code, error_type=error_type, diagnostic=diagnostic
        )
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _record(transfer_id, phase, *, outcome, code=None, error_type=None, diagnostic=None):
    if (
        type(transfer_id) is not int
        or transfer_id <= 0
        or phase not in _PHASES
        or outcome not in _OUTCOMES
    ):
        return False
    root = Path(config.DATA_DIR) / "transfer_audits"
    name = f"{transfer_id}.json"
    event = {"at": int(time.time()), "phase": phase, "outcome": outcome}
    if type(code) is int:
        event["code"] = code
    elif error_type == "SelectionError" and isinstance(code, str):
        from quark_vod.engine.matching.selection_snapshot import MESSAGES
        if code in MESSAGES:
            from quark_vod.engine.matching.source_identity import PARSER_VERSION
            event["reason_code"] = code
            event["parser_version"] = PARSER_VERSION
    if error_type:
        event["error_type"] = error_type
    from quark_vod.infrastructure.http.upstream_diagnostics import safe_diagnostic

    event.update(safe_diagnostic(diagnostic))
    with private.locked(root) as directory:
        events = private.read_json(directory, name, 65536, kind=list) or []
        private.write_json(directory, name, (events + [event])[-16:], 65536)
    return True


_PHASES = frozenset(("inspect_source", "prepare_target", "submit_save", "query_task", "verify_target"))
_OUTCOMES = frozenset(("started", "accepted", "saved", "failed", "unknown"))


def latest(transfer_id):
    """Only a closed vocabulary crosses the administration API boundary."""
    if type(transfer_id) is not int or transfer_id <= 0:
        return None
    try:
        with private.directory(Path(config.DATA_DIR) / "transfer_audits") as directory:
            if directory is None:
                return None
            events = private.read_json(directory, f"{transfer_id}.json", 65536, kind=list)
        if not isinstance(events, list) or not 1 <= len(events) <= 16:
            return None
        event = events[-1]
        if (
            not isinstance(event, dict)
            or type(event.get("at")) is not int
            or not 0 < event["at"] <= 253402300799
            or event.get("phase") not in _PHASES
            or event.get("outcome") not in _OUTCOMES
        ):
            return None
        return {field: event[field] for field in ("at", "phase", "outcome")}
    except (OSError, ValueError, TypeError, RecursionError):
        return None
