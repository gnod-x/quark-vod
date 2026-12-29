"""Per-job collaborators. Local stages fall back to their module implementation."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType

from quark_vod.infrastructure.database.coordination import file_lock, maintenance_window
from quark_vod.infrastructure.http.request_context import request_context
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.integrations.strm.library_entry import episode_nfo_present, present_entry, present_strm


STAGING_BUDGET_SECONDS = 900


def notify(event, title, message, level='P1'):
    from quark_vod.infrastructure.logging.notifier import notify as send
    return send(event, title, message, level=level)


def refresh_series(tmdb_id, title, cat):
    from quark_vod.application.cinema.library import notify_library
    return notify_library(cat, title, tmdb_id, series_only=True)


@dataclass(frozen=True, kw_only=True)
class AutomationDeps:
    clock: ModuleType = time
    budget_seconds: int = STAGING_BUDGET_SECONDS
    client_factory: Callable = OpenListClient
    file_lock: Callable = file_lock
    maintenance_window: Callable = maintenance_window
    notify: Callable = notify
    refresh_series: Callable = refresh_series
    episode_nfo_present: Callable = episode_nfo_present
    present_entry: Callable = present_entry
    present_strm: Callable = present_strm

    # Jobs can replace a whole stage without importing the facade or changing
    # other callers. Otherwise the next stage inherits this job's dependencies.
    stage: Callable | None = None
    seed_calendar: Callable | None = None
    source_evidence: Callable | None = None
    gate_media: Callable | None = None
    publish_staged: Callable | None = None
    partial_identity: Callable | None = None
    refresh_airing: Callable | None = None
    deliver_airing: Callable | None = None
    old_quality: Callable | None = None
    file_quality: Callable | None = None

    def remaining_budget(self, seconds=None):
        deadline = getattr(request_context, 'deadline', None)
        if deadline is None:
            return seconds
        remaining = deadline - self.clock.monotonic()
        if remaining < .05:
            raise TimeoutError('discovery budget exhausted')
        return min(seconds, remaining) if seconds is not None else remaining
