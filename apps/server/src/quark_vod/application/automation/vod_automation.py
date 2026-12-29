"""Public automation entry points and their dependency wiring.

Keep the existing call signatures and resolve overrideable collaborators here
when a job starts. Implementation modules never import this facade.
"""

import datetime as dt
import time

from quark_vod.application.automation import airing, digest, episode_artwork, ghost_retirement, programme_updates, staging
from quark_vod.application.automation import quality_upgrade as upgrades
from quark_vod.application.automation import source_evidence as discovery
from quark_vod.application.automation.airing import chase_incomplete
from quark_vod.application.automation.dependencies import (
    AutomationDeps, STAGING_BUDGET_SECONDS, notify, refresh_series,
)
from quark_vod.application.automation.staging import (
    _auto_watch_authorized, _future_release_defer_until, _partial_series_identity_matches, retry_delay,
    seed_calendar, stage,
)
from quark_vod.domain.identity import aliases_from_detail
from quark_vod.engine.matching import source_selection, variety
from quark_vod.engine.search import search
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import file_lock, maintenance_window
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.infrastructure.library import protection
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.integrations.strm import strm_manager
from quark_vod.integrations.strm.library_entry import (
    episode_nfo_present as _episode_nfo_present,
    present_entry as _present_entry,
    present_strm as _present_strm,
)

_upgrade_file_quality = upgrades._upgrade_file_quality


def _deps():
    return AutomationDeps(
        clock=time, budget_seconds=STAGING_BUDGET_SECONDS, client_factory=OpenListClient,
        file_lock=file_lock, maintenance_window=maintenance_window, notify=notify,
        refresh_series=refresh_series, refresh_airing=_refresh_airing, deliver_airing=_deliver_airing,
        episode_nfo_present=_episode_nfo_present, present_entry=_present_entry, present_strm=_present_strm,
        stage=stage, seed_calendar=seed_calendar, source_evidence=source_evidence,
        gate_media=gate_media, publish_staged=publish_staged, partial_identity=_partial_series_identity_matches,
        old_quality=_old_upgrade_quality, file_quality=_upgrade_file_quality,
    )


def _remaining_budget(seconds=None):
    return _deps().remaining_budget(seconds)


def source_evidence(cat, title, season, episodes, aliases=(), *, require_matrix=False, transfer=None,
                    table=(), tmdb_id=0, scan=source_selection.ScanPosition()):
    return discovery.source_evidence(
        cat, title, season, episodes, aliases, require_matrix=require_matrix, transfer=transfer,
        table=table, tmdb_id=tmdb_id, scan=scan, deps=_deps(),
    )


def _defer_unreleased(row, **learned):
    return staging._defer_unreleased(row, deps=_deps(), **learned)


def gate_media(item, detail, cat, title, kind, targets, *, episode_maps=None, issues=None,
               scans=None, update_schedule=True):
    return staging.gate_media(
        item, detail, cat, title, kind, targets, episode_maps=episode_maps, issues=issues,
        scans=scans, update_schedule=update_schedule, deps=_deps(),
    )


def publish_staged(row, *, max_episodes=500, only_season=None):
    return staging.publish_staged(row, max_episodes=max_episodes, only_season=only_season, deps=_deps())


def _run_staging(limit, deadline):
    return staging._run_staging(limit, deadline, deps=_deps())


def run_staging(limit=None, *, job_deadline=None):
    return staging.run_staging(limit, job_deadline=job_deadline, deps=_deps())


def retire_ghosts(limit=20):
    return ghost_retirement.retire_ghosts(limit, deps=_deps())


def _refresh_airing(row, attempted_at):
    return airing._refresh_airing(row, attempted_at, deps=_deps())


def _deliver_airing(row, attempted_at, *, resolve_playback):
    return airing._deliver_airing(
        row, attempted_at, resolve_playback=resolve_playback, deps=_deps(),
    )


def _chase(limit, resolve_playback):
    return airing._chase(limit, resolve_playback, deps=_deps())


def airing_chase(limit=20):
    from quark_vod.application.playback.coordinator import Playback

    with Playback() as playback:
        return _chase(limit, playback.resolve_playback)


def _old_upgrade_quality(row):
    return upgrades._old_upgrade_quality(row, deps=_deps())


def quality_upgrade(limit=10):
    return upgrades.quality_upgrade(limit, deps=_deps())


def daily_digest():
    return digest.send(notify)
