"""Construct synthetic history (including malformed rows) outside the installed package.

Only fixture setup or deliberately concurrent changes use seed(). Assertions
about transitions, completion, expiry and crash recovery exercise the ledger.
"""

from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_state import TargetReadback
from quark_vod.infrastructure.database import db


def insert(cat, title, season, episode, *, variant="", **values):
    now = db.now()
    data = dict(cat=cat, title=title, season=season, episode=episode, variant=variant,
                created_at=now, updated_at=now, **values)
    with db._conn() as con:
        result = con.execute(
            f"INSERT INTO transfers ({','.join(data)}) VALUES ({','.join('?' for _ in data)})",
            tuple(data.values()),
        )
    return result.lastrowid


def seed(cat, title, season, episode, *, variant="", row_id=None, **values):
    """Seed a test slot or simulate an independent writer changing its data."""
    row = (db.get_transfer_by_id(row_id) if row_id is not None else
           db.get_transfer(cat, title, season, episode, variant=variant))
    if row is None:
        assert row_id is None
        return insert(cat, title, season, episode, variant=variant, **values)
    assert tuple(row[k] for k in ("cat", "title", "season", "episode", "variant")) == (
        cat, title, season, episode, variant
    )
    values["updated_at"] = db.now()
    with db._conn() as con:
        con.execute(
            "UPDATE transfers SET " + ", ".join(f"{k}=?" for k in values) + " WHERE id=?",
            (*values.values(), row["id"]),
        )
    return row["id"]


def saved(cat, title, season, episode, remote, size, due_at, *, variant="", row_id=None):
    work = Work(cat, title, season, episode, variant)
    tid = seed(*work.args, variant=variant, row_id=row_id, status="searching")
    return db.transfers().confirm(
        work, db.get_transfer_by_id(tid), TargetReadback(remote, size, "fixture"), due_at, staged=False
    )["id"]


def expiry(tid, remote, due_at):
    """Legacy queues can point at a directory, a missing row or a shared leaf."""
    with db._conn():
        db.transfers()._schedule(tid, remote, due_at)
