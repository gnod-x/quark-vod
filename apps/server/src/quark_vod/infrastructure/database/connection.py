"""SQLite connection ownership, registered SQL functions and scoped facade overrides."""

import datetime as dt
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from quark_vod.domain.identity import matches_protection, protection_key, split_title
from quark_vod.domain.transfer_state import has_save_intent
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import state_schema
from quark_vod.infrastructure.database.state_schema import SCHEMA_VERSION, DatabaseUpgradeError


_BUSY_TIMEOUT = 30
_local = threading.local()
_log = logging.getLogger(__name__)
ACCESS_SESSION_SECONDS = 30 * 60
_facade = ContextVar("state_facade", default={})


@contextmanager
def using_facade(namespace):
    """Only calls through db inherit its replaceable collaborators."""
    token = _facade.set(namespace)
    try:
        yield
    finally:
        _facade.reset(token)


def hook(name, default):
    return _facade.get().get(name, default)


def connect():
    return hook("_conn", _conn)()


def clock():
    return hook("now", now)()


def write(*, immediate=False, operation=None):
    return hook("_write", _write)(immediate=immediate, operation=operation)


def _title_core(title):
    return protection_key(title)[0]


def _pin_matches(pinned, title):
    core, year = protection_key(pinned)
    return matches_protection(title, {core: (year,)})


def _mapped_folder(cat, title, mapped, path):
    """Compare normalized names, but only return actual components below this category."""
    if not path or not os.path.isabs(path) or os.path.abspath(path) != path:
        return None
    parts = os.path.relpath(path, config.CINEMA2_DIR).split(os.sep)
    if len(parts) < 3 or parts[0] != cat or cat in ("", ".", ".."):
        return None
    core, year = split_title(title)
    mapped_core, mapped_year = split_title(mapped)
    folder_core, folder_year = split_title(parts[1])
    if (core and core.casefold() == mapped_core.casefold() == folder_core.casefold()
            and (not year or year == folder_year)
            and (not mapped_year or mapped_year == folder_year)):
        return parts[1]
    return None


def _same_subscription(cat, title, other_cat, other_title):
    """A legacy category or year may be missing. Different dated remakes never share ownership."""
    core, year = protection_key(title)
    other_core, other_year = protection_key(other_title)
    return (not cat or not other_cat or cat == other_cat) and core == other_core and (
        not year or not other_year or year == other_year
    )


def staging_release_date(raw, year):
    """Use a strict calendar date for both ordering and deferral, or the earliest day of a known year."""
    if raw is None or raw == "":
        raw = f"{year}-01-01"
    try:
        date = dt.date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return raw if date.isoformat() == raw else None


def _raw_conn():
    """Return this thread's connection without triggering initialization."""
    if not hasattr(_local, "conn"):
        Path(config.STATE_DB).parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(config.STATE_DB, timeout=_BUSY_TIMEOUT)
        try:
            con.row_factory = sqlite3.Row
            con.create_function("qv_pending_save", 5, has_save_intent, deterministic=True)
            con.create_function("qv_title_core", 1, _title_core, deterministic=True)
            con.create_function("qv_pin_matches", 2, _pin_matches, deterministic=True)
            con.create_function("qv_same_subscription", 4, _same_subscription, deterministic=True)
            con.create_function("qv_release_date", 2, staging_release_date, deterministic=True)
            con.create_function("qv_mapped_folder", 4, _mapped_folder)
        except BaseException:
            con.close()
            raise
        _local.conn = con
        _local.initialized = False
    return _local.conn


def _conn():
    return hook("init_db", init_db)()


def _ensure_wal(con):
    # A peer can briefly hold a read lock between our commit and the mode change.
    deadline = time.monotonic() + _BUSY_TIMEOUT
    while True:
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            if mode == "wal" or con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal":
                return
            break
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if getattr(exc, "sqlite_errorcode", 0) & 0xff != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise DatabaseUpgradeError("cannot enable WAL on compatible state database; retry startup") from exc
            time.sleep(min(0.05, remaining))
    raise DatabaseUpgradeError("SQLite refused WAL for the state database; check its filesystem")


def init_db():
    """Open or upgrade the state database in one transactional, retryable step.

    Migrate unversioned databases from version zero. Reject newer schemas before writes.
    """
    try:
        con = hook("_raw_conn", _raw_conn)()
    except (OSError, sqlite3.Error) as exc:
        raise DatabaseUpgradeError("cannot open state database") from exc
    if _local.initialized:
        return con
    if con.in_transaction:
        raise DatabaseUpgradeError("cannot initialize state database during an active transaction")
    try:
        # Serialize startup too, so an older process cannot observe a peer's migration midway.
        con.execute("BEGIN IMMEDIATE")
        state_schema.upgrade(con)
        con.commit()
        hook("_ensure_wal", _ensure_wal)(con)
        _local.initialized = True
    except BaseException as exc:
        # Closing also releases a failed transaction, including on a failed commit.
        hook("close", close)()
        if isinstance(exc, sqlite3.Error):
            raise DatabaseUpgradeError(f"cannot validate or migrate state database: {exc}") from exc
        raise
    return con


def close():
    """Close this thread's state connection, primarily for tests and maintenance."""
    con = getattr(_local, "conn", None)
    _local.initialized = False
    if con is not None:
        del _local.conn
        con.close()


@contextmanager
def _write(*, immediate=False, operation=None):
    """Own only our transaction. A nested call must not finish the caller's work."""
    con = connect()
    if con.in_transaction is True:
        raise sqlite3.OperationalError("cannot start a transaction within a transaction")
    if immediate:
        con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.commit()
    except BaseException as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            hook("close", close)()
            raise
        if operation:
            _log.error("state write failed: %s (%s)", operation, type(exc).__name__)
        raise


def now():
    return int(time.time())


@contextmanager
def inspect_state():
    """Open an existing, compatible database without creating or upgrading it."""
    uri = Path(config.STATE_DB).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT)) as con:
        con.row_factory = sqlite3.Row
        with con:
            con.execute("BEGIN")
            if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise DatabaseUpgradeError("inspection requires the current state schema")
            state_schema._validate_schema(con)
        yield con
