"""Public state API and transaction-bound transfer reads."""

import sqlite3
import time
from contextlib import contextmanager
from functools import wraps

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import connection, library_state, season_queue_queries, source_audits, state_schema
from quark_vod.infrastructure.database.connection import (
    ACCESS_SESSION_SECONDS, _BUSY_TIMEOUT, _ensure_wal, _local, _log, _mapped_folder, _pin_matches,
    _raw_conn, _same_subscription, _title_core, close, inspect_state, now, staging_release_date,
)
from quark_vod.infrastructure.database.library_state import (
    ACCESS_GRACE_SECONDS, PinConflict, ProtectedTitles, _pin_title, _saved_library_query,
    explicit_pins, protection_snapshot, validate_variant,
)
from quark_vod.infrastructure.database.season_queue_queries import RELEASE_LEAD_DAYS, AiringAttemptChanged, chase_rows
from quark_vod.infrastructure.database.source_audits import _canonical_source
from quark_vod.infrastructure.database.state_schema import SCHEMA_VERSION, DatabaseUpgradeError
from quark_vod.infrastructure.database.transfer_ledger import TransferLedger


def _entry(operation):
    """Keep the native signature and scope overrides to this synchronous call."""
    @wraps(operation)
    def call(*args, **kwargs):
        with connection.using_facade(globals()):
            return operation(*args, **kwargs)

    return call


init_db = _entry(connection.init_db)
_conn = _entry(connection._conn)


@contextmanager
def _write(*, immediate=False, operation=None):
    with connection.using_facade(globals()), connection._write(immediate=immediate, operation=operation) as con:
        yield con


library_entries = _entry(library_state.library_entries)
library_title = _entry(library_state.library_title)
find_done_transfer = _entry(library_state.find_done_transfer)
get_name_parse_cache = _entry(library_state.get_name_parse_cache)
put_name_parse_cache = _entry(library_state.put_name_parse_cache)
save_strm_map = _entry(library_state.save_strm_map)
remove_strm_maps_below = _entry(library_state.remove_strm_maps_below)
get_strm_path = _entry(library_state.get_strm_path)
record_access = _entry(library_state.record_access)
recently_accessed = _entry(library_state.recently_accessed)
stats = _entry(library_state.stats)
pin_item = _entry(library_state.pin_item)
unpin_item = _entry(library_state.unpin_item)
is_pinned = _entry(library_state.is_pinned)
has_scoped_watch_interest = _entry(library_state.has_scoped_watch_interest)
get_all_pinned_titles = _entry(library_state.get_all_pinned_titles)

save_source_audit = _entry(source_audits.save_source_audit)
get_source_audit = _entry(source_audits.get_source_audit)
get_locked_4k_share = _entry(source_audits.get_locked_4k_share)
get_season_sticky_shares = _entry(source_audits.get_season_sticky_shares)
list_season_strm_episodes = _entry(source_audits.list_season_strm_episodes)
save_source_audit_batch = _entry(source_audits.save_source_audit_batch)
bump_audit_checked_at = _entry(source_audits.bump_audit_checked_at)
purge_audit_locked_share = _entry(source_audits.purge_audit_locked_share)
mark_dead_source = _entry(source_audits.mark_dead_source)
is_dead_source = _entry(source_audits.is_dead_source)
get_dead_sources_set = _entry(source_audits.get_dead_sources_set)
clear_source_audit = _entry(source_audits.clear_source_audit)
upgrade_candidates = _entry(source_audits.upgrade_candidates)

upsert_staging_media = _entry(season_queue_queries.upsert_staging_media)
list_staging_media = _entry(season_queue_queries.list_staging_media)
count_due_staging_media = _entry(season_queue_queries.count_due_staging_media)
list_due_staging_media = _entry(season_queue_queries.list_due_staging_media)
update_staging_media = _entry(season_queue_queries.update_staging_media)
defer_failed_staging = _entry(season_queue_queries.defer_failed_staging)
upsert_airing_calendar = _entry(season_queue_queries.upsert_airing_calendar)
watching_seasons = _entry(season_queue_queries.watching_seasons)
season_subscription = _entry(season_queue_queries.season_subscription)
unsubscribe_season = _entry(season_queue_queries.unsubscribe_season)
list_airing_calendar = _entry(season_queue_queries.list_airing_calendar)
partial_finished_series = _entry(season_queue_queries.partial_finished_series)
update_airing_calendar = _entry(season_queue_queries.update_airing_calendar)
mark_airing_refresh_pending = _entry(season_queue_queries.mark_airing_refresh_pending)
update_airing_delivery = _entry(season_queue_queries.update_airing_delivery)
require_airing_attempt = _entry(season_queue_queries.require_airing_attempt)
record_airing_attempt = _entry(season_queue_queries.record_airing_attempt)


def transfers() -> TransferLedger:
    """Each caller uses the current thread's initialized state connection and clock."""
    return TransferLedger(_conn(), now)


def get_transfer(cat, title, season, episode, *, variant=""):
    return _conn().execute(
        "SELECT * FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? AND variant=? "
        "ORDER BY updated_at DESC,id DESC LIMIT 1",
        (cat, title, season, episode, validate_variant(variant))).fetchone()


def saved_library_rows(*, limit, offset=0, before_id=None):
    """Read saved metadata only; do not initialize, upgrade or resolve media."""
    sql, params = _saved_library_query(limit=limit, offset=offset, before_id=before_id)
    with inspect_state() as con:
        return con.execute(sql, params).fetchall()


def replacement_receipt(candidate_id):
    return _conn().execute(
        "SELECT old_transfer_id,committed_at FROM replacement_commits WHERE candidate_id=?", (candidate_id,)
    ).fetchone()


def get_transfer_by_id(tid, *, connection=None):
    con = _conn() if connection is None else connection
    return con.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()


def notification_claim(fingerprint, event, level, dedupe_seconds=21600):
    with _write(immediate=True) as con:
        timestamp = now()
        row = con.execute(
            "SELECT created_at FROM notification_events WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
        if row and row["created_at"] > timestamp - dedupe_seconds:
            return False
        con.execute("""
            INSERT OR REPLACE INTO notification_events(fingerprint,event,level,created_at)
            VALUES(?,?,?,?)
        """, (fingerprint, event, level, timestamp))
        con.execute("DELETE FROM notification_events WHERE created_at<?", (timestamp - 30 * 86400,))
        return True
