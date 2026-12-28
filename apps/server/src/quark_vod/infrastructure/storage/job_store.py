"""Shared job files, size budgets and the stable automation lock.

Settings, queue, payloads, event streams, cursors and receipts share this
lock. Callers own their schemas, concurrency checks and recovery decisions.
"""

from contextlib import contextmanager

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private

SETTINGS = "automation-settings.json"
SETTINGS_LIMIT = 32768
STATE_MAX_BYTES = 65536
MAX_REPORT_BYTES = 1024 * 1024


class AutomationError(Exception):
    def __init__(self, code="automation_unavailable", status=503):
        super().__init__(code)
        self.code, self.status = code, status


@contextmanager
def locked():
    try:
        with private.locked(config.DATA_DIR, "automation.lock") as directory:
            yield directory
    except (OSError, ValueError, RecursionError):
        raise AutomationError() from None


def _limit(name):
    if name in (SETTINGS, "workbench-settings.json"):
        return SETTINGS_LIMIT
    return STATE_MAX_BYTES


def read_json(directory, name):
    try:
        return private.read_json(directory, name, _limit(name), kind=(dict, list))
    except private.TooLarge:
        raise AutomationError("automation_file_too_large") from None
    except private.StateError:
        raise AutomationError() from None


def write_json(directory, name, value, *, create_only=False):
    # Do not silently overwrite malformed documents, even for blind writes.
    read_json(directory, name)
    try:
        private.write_json(directory, name, value, _limit(name), create_only=create_only)
    except private.TooLarge:
        raise AutomationError("automation_file_too_large") from None
    except private.StateError:
        raise AutomationError() from None


def read_daily_report(directory):
    """Only a complete, trusted checkpoint can suppress a retry."""
    try:
        return private.read_daily_report(directory, MAX_REPORT_BYTES) or {}
    except private.StateError:
        return {}
