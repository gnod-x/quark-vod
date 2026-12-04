"""Bounded private transfer diagnostics, without URLs, credentials or raw bodies."""
import json
from pathlib import Path
import time

from . import config
from .replacement import _write as _atomic_write


def record(transfer_id, phase, *, outcome, code=None, error_type=None, diagnostic=None):
    # Diagnostic I/O must not turn an already confirmed save into a failed row.
    # Durable save intent and the DB transaction remain the recovery authority.
    try:
        return _record(transfer_id, phase, outcome=outcome, code=code,
                       error_type=error_type, diagnostic=diagnostic)
    except (OSError, ValueError, TypeError):
        return False


def _record(transfer_id, phase, *, outcome, code=None, error_type=None, diagnostic=None):
    root = Path(config.DATA_DIR) / 'transfer_audits'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (str(int(transfer_id)) + '.json')
    if path.is_symlink() or path.exists() and path.stat().st_size > 64 * 1024:
        return False
    events = json.loads(path.read_text()) if path.exists() else []
    if not isinstance(events, list):
        return False
    event = {'at': int(time.time()), 'phase': phase, 'outcome': outcome}
    if type(code) is int:
        event['code'] = code
    if error_type:
        event['error_type'] = error_type
    from .upstream_diagnostics import safe_diagnostic
    event.update(safe_diagnostic(diagnostic))
    _atomic_write(path, (events + [event])[-16:])
    return True
