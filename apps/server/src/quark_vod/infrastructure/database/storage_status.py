"""Read-only local evidence for lifecycle administration. Never authorizes deletion."""

from collections import Counter
import os

from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_owners
from quark_vod.infrastructure.config import runtime_settings as private
from quark_vod.engine.drives.drives import persisted_drive_id
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.transfer.transfer_runtime import TransferNotReady, pending_save

LIMIT = 500


def owner_status(row, quark):
    """Describe only what the local binding can prove, without loading plugins."""
    try:
        path, name = drive_owners._location(row["id"])
        directory = private._open_dir_readonly(path)
        if directory is None:
            return "unreadable" if os.path.lexists(path) else "missing"
        try:
            binding = drive_owners._read(directory, name)
        finally:
            os.close(directory)
        if binding is None:
            return "missing"
        scope = drive_owners._binding_scope(binding)
        if not scope.get("account") or not scope.get("drive_id"):
            return "unreadable"
        if scope["drive_id"] != persisted_drive_id(row):
            return "mismatch"
        if scope["drive_id"] != "quark" or not quark.drive.get_cookie():
            return "unchecked"
        if scope != drive_owners._scope(quark):
            return "mismatch"
        leaf = binding.get("object")
        if not isinstance(leaf, dict) or not row["remote_path"]:
            return "incomplete"
        expected = drive_owners._object(
            quark.paths.write(row["remote_path"]), leaf.get("fid"), row["file_size"]
        )
        if expected != leaf or (row["save_file_fid"] and str(row["save_file_fid"]) != expected["fid"]):
            return "mismatch"
        return "matched"
    except (
        TransferNotReady,
        private.RuntimeSettingsError,
        OSError,
        ValueError,
        TypeError,
        RecursionError,
    ):
        return "unreadable"


def _pending(connection):
    # A replacement receipt proves publication only. The earlier cloud result
    # remains unresolved even when the successor has since been retired.
    query = """
        WITH pending AS (
            SELECT t.id,t.title,t.season,t.episode,t.variant,t.save_started_at,
              (SELECT r.candidate_id FROM replacement_commits r WHERE r.old_transfer_id=t.id
                ORDER BY committed_at DESC,candidate_id DESC LIMIT 1) AS successor
            FROM transfers t
            WHERE t.status='saving' OR coalesce(t.save_started_at,0)<>0
              OR coalesce(t.save_target,'')<>'' OR coalesce(t.save_task_id,'')<>''
              OR (t.status NOT IN ('done','cleaned') AND coalesce(t.save_file_fid,'')<>'')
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
    pins = db.get_all_pinned_titles()
    quark = TransferService(QuarkDrive())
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
        owner = owner_status(record, quark)
        owners[owner] += 1
        reasons = []
        if owner != "matched":
            reasons.append(owner)
        if record["status"] != "done" or pending_save(record):
            reasons.append("unresolved")
        if cleanup.protected_title(record["title"], pins, record["cat"]):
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
