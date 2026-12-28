"""Read-only local evidence for lifecycle administration. Never authorizes deletion."""

from collections import Counter

from quark_vod.domain.transfer_state import pending_save
from quark_vod.engine.drives import drive_owners
from quark_vod.infrastructure.database import db

LIMIT = 500


def _pending(connection):
    # A replacement receipt proves publication only. The earlier cloud result
    # remains unresolved even when the successor has since been retired.
    query = """
        WITH pending AS (
            SELECT t.id,t.title,t.season,t.episode,t.variant,t.save_started_at,
              (SELECT r.candidate_id FROM replacement_commits r WHERE r.old_transfer_id=t.id
                ORDER BY committed_at DESC,candidate_id DESC LIMIT 1) AS successor
            FROM transfers t
            WHERE qv_pending_save(t.status,t.save_started_at,t.save_target,t.save_task_id,t.save_file_fid)
        )
        SELECT *,count(*) OVER () AS total,count(successor) OVER () AS replaced
        FROM pending ORDER BY successor IS NOT NULL,save_started_at,id LIMIT ?
    """
    rows = [dict(row) for row in connection.execute(query, (LIMIT,))]
    total = rows[0]["total"] if rows else 0
    replaced = rows[0]["replaced"] if rows else 0
    for row in rows:
        del row["total"], row["replaced"]
    return rows, total, replaced


def snapshot(connection, now):
    """Aggregate all registrations, but cap private file checks per request."""
    summary = dict(
        connection.execute("""
        SELECT count(*) AS saved,coalesce(sum(max(0,coalesce(file_size,0))),0) AS saved_bytes
        FROM transfers WHERE status='done'
    """).fetchone()
    )
    summary.update(
        connection.execute(
            """
        SELECT count(*) AS queued,count(CASE WHEN q.due_at<=? THEN 1 END) AS due,
               coalesce(sum(max(0,coalesce(t.file_size,0))),0) AS queued_bytes
        FROM cleanup_queue q LEFT JOIN transfers t ON t.id=q.transfer_id WHERE q.cleaned=0
    """,
            (now,),
        ).fetchone()
    )
    pending, summary["unresolved"], summary["replaced"] = _pending(connection)
    pins = db.protection_snapshot(db.get_all_pinned_titles())
    queue, exceptions = [], []
    owners = Counter()
    protected = 0
    for record in connection.execute(
        """
        SELECT t.id,t.cat,t.title,t.season,t.episode,t.pan_type,t.remote_path,t.status,
               t.file_size,t.save_file_fid,t.save_started_at,t.save_target,t.save_task_id,q.id AS queue_id,q.due_at,
               a.accessed_at
        FROM transfers t LEFT JOIN cleanup_queue q ON t.id=q.transfer_id AND q.cleaned=0
        LEFT JOIN playback_access a ON a.transfer_id=t.id
        WHERE t.status='done' OR q.id IS NOT NULL
        ORDER BY q.id IS NULL,q.due_at,q.id,t.id LIMIT ?
    """,
        (LIMIT,),
    ):
        owner = drive_owners.local_status(record)
        owners[owner] += 1
        reasons = []
        if owner != "matched":
            reasons.append(owner)
        if record["status"] != "done" or pending_save(record):
            reasons.append("unresolved")
        if pins.matches(record["title"], record["cat"]):
            reasons.append("pinned")
        if (record["accessed_at"] or 0) > now - db.ACCESS_GRACE_SECONDS:
            reasons.append("recent")
        item = {key: record[key] for key in ("cat", "title", "season", "episode", "file_size")}
        item.update(transfer_id=record["id"], owner=owner, protections=reasons)
        if reasons:
            protected += 1
            exceptions.append(item)
        if record["queue_id"] is not None:
            queue.append(dict(item, id=record["queue_id"], due_at=record["due_at"]))
    summary.update(owners=dict(owners), checked=sum(owners.values()), protected=protected)
    return dict(summary=summary, queue=queue, unresolved=pending, protected=exceptions)
