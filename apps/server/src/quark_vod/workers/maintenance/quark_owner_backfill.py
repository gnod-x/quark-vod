"""Explicitly reconcile legacy Quark transfers. Never submit, rename or delete cloud files.

Inspection has two passes. First collect all claims, including FIDs discovered
late in the scan. Only then can a unique claim be written. Inventory is a
separate read-only report and never grants authority to bind or delete.
"""

from collections import Counter, defaultdict, deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import re

from quark_vod.domain.transfer_state import (
    pending_save, persisted_drive_id, valid_remote_id,
)
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_protocol, drive_owners
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.infrastructure.storage import private
from quark_vod.engine.drives.drive_common import safe_name
from quark_vod.domain.transfer_errors import TransferNotReady


_MAX_DEPTH = 4
# Only native generated slots are public. Never echo free-form legacy labels.
_SLOT = re.compile(r"vod_[0-9a-f]{24}")


def validate_adoption(*, dry_run, adopt_legacy, expected_digest):
    """Validate the operator's opt-in before acquiring locks or reading the drive."""
    if expected_digest is not None and not adopt_legacy:
        raise ValueError("--expected-digest requires --adopt-legacy")
    if adopt_legacy and not dry_run and not drive_owners._digest(expected_digest):
        raise ValueError("--adopt-legacy --apply requires --expected-digest from dry-run")
    if expected_digest is not None and not drive_owners._digest(expected_digest):
        raise ValueError("--expected-digest must be 64 lowercase hexadecimal characters")


@contextmanager
def _archive(root):
    """Use only the original STATE_DB namespace and private owner file format."""
    if root is None:
        yield None
        return
    directory, _ = drive_owners._location(1)
    target = os.path.join(root, os.path.basename(directory))
    fd = private.open_directory(target)
    if fd is None:
        raise ValueError("missing owner namespace")
    try:
        yield fd
    finally:
        os.close(fd)


class _Rejected(Exception):
    """Only fixed reason codes may reach the report."""


@dataclass(frozen=True)
class _Candidate:
    row: dict
    remote: str
    folder: str | int
    fid: str
    binding: dict | None
    archive: dict | None

    @property
    def parent(self):
        return self.remote.rsplit("/", 1)[0]


def _remote(service, value):
    if not isinstance(value, str) or not value.strip():
        return None
    path = service.paths.write(value)
    if not service.paths.contains(path) or not all(safe_name(part) for part in path.split("/")[1:]):
        return None
    return path


def _inspect(service, row, binding, archive, *, adopt_legacy):
    remote = _remote(service, row["remote_path"])
    if not remote:
        raise _Rejected("invalid_path")
    size = row["file_size"]
    if type(size) is not int or size <= 0:
        raise _Rejected("invalid_size")
    if pending_save(row):
        raise _Rejected("unresolved_intent")

    # A live listing cannot prove historical ownership. Only an explicitly
    # frozen adoption may supply a missing ID, never replace existing evidence.
    expected = row["save_file_fid"]
    saved = None
    if archive is not None:
        _, name = drive_owners._location(row["id"])
        saved = drive_owners._read(archive, name)
    if saved is not None:
        if drive_owners._binding_scope(saved) != drive_owners._scope(service):
            raise _Rejected("backup_scope_mismatch")
        if "object" in saved:
            leaf = saved["object"]
            if (leaf != drive_owners._object(remote, leaf["fid"], size)
                    or expected is not None and str(expected) != leaf["fid"]):
                raise _Rejected("backup_object_mismatch")
            expected = leaf["fid"]
    if not (adopt_legacy and expected is None):
        if not binding and not (saved and "object" in saved):
            raise _Rejected("missing_owner_evidence")
        if not valid_remote_id(expected):
            raise _Rejected("missing_target_evidence")

    parent, name = remote.rsplit("/", 1)
    folder = service.drive.folder_id(parent)
    if not valid_remote_id(folder):
        raise _Rejected("invalid_folder")
    identity = drive_owners.folder_identity(service.drive, folder)
    drive_protocol.verify_destination(binding, parent, identity)
    drive_protocol.verify_destination(saved, parent, identity)
    entry = cleanup.exact_remote_file(service.list_remote(parent), name, size)
    if entry is None or not valid_remote_id(entry.get("fid")):
        raise _Rejected("file_mismatch")
    fid = str(entry["fid"])
    if expected is not None and fid != str(expected):
        raise _Rejected("fid_mismatch")
    cache = getattr(service.drive, "_path_fids", None)
    if isinstance(cache, dict):
        cache.pop(parent, None)
    if service.drive.folder_id(parent) != folder:
        raise _Rejected("folder_changed")
    return _Candidate(row, remote, identity, fid, binding, saved)


class _Claims:
    """Index every active path and recorded ID, even for offline or failed targets."""

    def __init__(self, con, service, archive, *, observed=(), adopt_legacy=False):
        self.done = {}
        self.paths = defaultdict(set)
        self.fids = defaultdict(set)
        self.done_paths = set()
        self.intent_ids = set()
        self.intent_paths = set()
        self.errors = 0
        # Register all native observations before verifying even the first row.
        for candidate in observed:
            self.fids[candidate.fid].add(candidate.row["id"])
        quark_ids = set()
        directory, _ = drive_owners._location(1)
        active = private.open_directory(directory)
        try:
            if active is None and os.path.lexists(directory):
                self.errors += 1
            for row in con.execute("SELECT * FROM transfers ORDER BY id"):
                tid = row["id"]
                quark = persisted_drive_id(row) == "quark"
                # Strict recovery indexes live objects. Adoption also excludes
                # any target still referenced by an older cleaned row.
                if not adopt_legacy and row["status"] == "cleaned" and not pending_save(row):
                    continue
                if quark and row["status"] == "done":
                    self.done[tid] = dict(row)
                is_intent = quark and (pending_save(row) or row["status"] not in ("done", "cleaned"))
                if is_intent:
                    self.intent_ids.add(tid)
                for field in ("remote_path", "save_target"):
                    path = service.paths.write(row[field] or "").rstrip("/")
                    if path:
                        self.paths[path].add(tid)
                        if is_intent:
                            self.intent_paths.add(path)
                        elif tid in self.done and field == "remote_path":
                            self.done_paths.add(path)
                if not quark:
                    continue
                quark_ids.add(tid)
                if row["save_file_fid"]:
                    self.fids[str(row["save_file_fid"])].add(tid)
            for fd in (active, archive):
                if fd is not None:
                    self._read_owners(fd, quark_ids, adopt_legacy)
        finally:
            if active is not None:
                os.close(active)

    def _read_owners(self, fd, quark_ids, adopt_legacy):
        ids = set(quark_ids)
        if adopt_legacy:
            # A restored namespace can include an object absent from this DB.
            ids.update(
                int(name[:-5]) for name in os.listdir(fd)
                if re.fullmatch(r"[1-9][0-9]*\.json", name)
            )
        for tid in ids:
            try:
                owner = drive_owners._read(fd, f"{tid}.json")
            except (TransferNotReady, OSError):
                self.errors += 1
                continue
            if owner and "object" in owner and (tid in quark_ids or owner.get("drive_id") == "quark"):
                self.fids[owner["object"]["fid"]].add(tid)

    def verify(self, candidate):
        tid = candidate.row["id"]
        if self.done.get(tid) != candidate.row:
            raise _Rejected("transfer_changed")
        if self.errors:
            raise _Rejected("claims_unconfirmed")
        if self.fids[candidate.fid] != {tid}:
            raise _Rejected("conflicting_claim")
        if any(ids != {tid} and cleanup._overlap(candidate.remote, path)
               for path, ids in self.paths.items()):
            raise _Rejected("conflicting_claim")

    def classify(self, path, entry, owned):
        fid = str(entry.get("fid") or "")
        claims = self.fids.get(fid, ())
        if any(tid in self.intent_ids for tid in claims) or any(
            ancestor in self.intent_paths for ancestor in _ancestors(path)
        ):
            return "unresolved_intent_match"
        if path in self.done_paths or any(tid in self.done for tid in claims):
            if owned.get(path) == (fid, entry["size"]):
                return "owned_done"
            return "unowned_done"
        return "untracked_orphan"


@contextmanager
def _publication(candidate, scope):
    """SQLite rollback cannot undo sidecar writes. Restore only our exact changes."""
    parent = dict(scope, destination=drive_protocol.destination_digest(candidate.parent, candidate.folder))
    complete = dict(parent, object=drive_owners._object(
        candidate.remote, candidate.fid, candidate.row["file_size"],
    ))
    try:
        yield
    except BaseException:
        directory, name = drive_owners._location(candidate.row["id"])
        with private.locked(directory) as fd:
            current = drive_owners._read(fd, name)
            if current != candidate.binding and current in (scope, parent, complete):
                if candidate.binding is None:
                    private.remove(fd, name)
                else:
                    private.write_json(fd, name, candidate.binding, 8192)
        raise


def _apply(service, candidate, scope, archive, *, adopt_legacy):
    row = candidate.row
    key = coordination.work_lock_name(row["cat"], row["title"], row["season"], row["variant"])
    with coordination.file_lock(key, timeout=2):
        # Repeat native reads before the short SQLite barrier, never inside it.
        binding = drive_owners.require(row, service)
        refreshed = _inspect(service, row, binding, archive, adopt_legacy=adopt_legacy)
        if refreshed != candidate or drive_owners._scope(service) != scope:
            raise _Rejected("evidence_changed")
        with ExitStack() as writes:
            with db._conn() as con:
                con.execute("BEGIN IMMEDIATE")
                claims = _Claims(con, service, archive, observed=(candidate,), adopt_legacy=adopt_legacy)
                claims.verify(candidate)
                if drive_owners.require(row, service) != candidate.binding:
                    raise _Rejected("owner_changed")
                writes.enter_context(_publication(candidate, scope))
                drive_owners.bind(row["id"], service)
                destination = drive_owners.bind_destination(row, service, candidate.parent, candidate.folder)
                if drive_owners._binding_scope(destination) != scope:
                    raise _Rejected("owner_changed")
                drive_owners.remember_file(
                    row["id"], service, candidate.remote,
                    {"fid": candidate.fid, "size": row["file_size"]}, binding=destination,
                )
            if (drive_owners.deletion_fid(row, service) != candidate.fid
                    or drive_owners._scope(service) != scope
                    or dict(db.get_transfer_by_id(row["id"]) or {}) != row):
                raise _Rejected("verification_failed")


def _ancestors(path):
    """An unresolved save target may refer to the file or an entire folder."""
    while path:
        yield path
        path = path.rpartition("/")[0]


def _inventory(service, claims, owned):
    """Count files, never report file names, absolute paths, FIDs or raw errors."""
    groups = ("owned_done", "unowned_done", "unresolved_intent_match", "untracked_orphan")
    counts = {group: {"count": 0, "bytes": 0} for group in groups}
    slots = set()
    root = service.paths.root.rstrip("/")
    queue = deque([(root, 0)])
    scanned, errors = 0, claims.errors
    truncated = False
    while queue:
        remaining = cleanup.MAX_VOD_DISK_ENTRIES - scanned
        if not remaining:
            truncated = True
            break
        parent, depth = queue.popleft()
        try:
            entries = service.list_remote(parent)
        except Exception:
            errors += 1
            continue
        if isinstance(entries, list) and len(entries) > remaining:
            entries = entries[:remaining]
            truncated = True
        if isinstance(entries, list):
            scanned += len(entries)
        if not cleanup._valid_listing(entries):
            errors += 1
            continue
        for entry in entries:
            path = parent + "/" + entry["name"]
            if entry["is_dir"]:
                if depth < _MAX_DEPTH:
                    queue.append((path, depth + 1))
                else:
                    truncated = True
                continue
            group = claims.classify(path, entry, owned)
            if group == "untracked_orphan":
                slot, separator, _ = path[len(root) + 1:].partition("/")
                if separator and _SLOT.fullmatch(slot):
                    slots.add(slot)
            counts[group]["count"] += 1
            counts[group]["bytes"] += entry["size"]
    counts["untracked_orphan"]["slots"] = sorted(slots)
    return {**counts, "entries": scanned, "truncated": truncated, "errors": errors}


def _inspect_rows(service, claims, archive, *, adopt_legacy):
    owned = {}
    candidates = []
    rejected = Counter()
    already_owned = 0
    for row in claims.done.values():
        remote = _remote(service, row["remote_path"])
        try:
            binding = drive_owners.require(row, service)
            if binding and "object" in binding:
                if not remote:
                    raise _Rejected("invalid_path")
                drive_owners.verify_parent(row, service, binding)
                leaf = binding["object"]
                owned[remote] = (leaf["fid"], leaf["size"])
                already_owned += 1
                continue
            candidate = _inspect(service, row, binding, archive, adopt_legacy=adopt_legacy)
            candidates.append(candidate)
        except _Rejected as exc:
            rejected[exc.args[0]] += 1
        except TransferNotReady:
            rejected["owner_unconfirmed"] += 1
        except Exception:
            rejected["inspection_failed"] += 1

    return candidates, owned, already_owned, rejected


def _adoption_digest(scope, candidates):
    """Freeze the entire transfer snapshot as well as the verified native object."""
    if not candidates:
        return ""
    evidence = [
        [c.row, c.remote, str(c.folder), c.fid, c.binding, c.archive]
        for c in sorted(candidates, key=lambda c: c.row["id"])
    ]
    payload = json.dumps([scope, evidence], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _reconcile(con, service, archive, *, dry_run, adopt_legacy, expected_digest):
    scope = drive_owners._scope(service)
    claims = _Claims(con, service, archive, adopt_legacy=adopt_legacy)
    scanned = len(claims.done)
    observed, owned, already_owned, rejected = _inspect_rows(
        service, claims, archive, adopt_legacy=adopt_legacy,
    )

    # Re-read DB and owner claims after the last remote lookup. No publication
    # is allowed until the entire eligible set has passed this barrier.
    candidates = []
    if observed:
        claims = _Claims(con, service, archive, observed=observed, adopt_legacy=adopt_legacy)
    for candidate in observed:
        try:
            claims.verify(candidate)
            if drive_owners._scope(service) != scope:
                raise _Rejected("account_changed")
            candidates.append(candidate)
        except _Rejected as exc:
            rejected[exc.args[0]] += 1
        except Exception:
            rejected["binding_unconfirmed"] += 1

    digest = _adoption_digest(scope, candidates) if adopt_legacy else ""
    report = {
        "dry_run": dry_run,
        "adopt_legacy": bool(adopt_legacy),
        "adoption_digest": digest,
        "scanned": scanned,
        "already_owned": already_owned,
        "eligible": len(candidates),
        "applied": 0,
    }
    if not dry_run and adopt_legacy and (not candidates or digest != expected_digest):
        report.update(ok=False, code="digest_mismatch")
    elif not dry_run:
        for candidate in candidates:
            try:
                _apply(service, candidate, scope, archive, adopt_legacy=adopt_legacy)
            except _Rejected as exc:
                rejected[exc.args[0]] += 1
            except Exception:
                rejected["binding_unconfirmed"] += 1
            else:
                owned[candidate.remote] = (candidate.fid, candidate.row["file_size"])
                report["applied"] += 1
        if not adopt_legacy:
            report["eligible"] = report["applied"]

    return {
        **report,
        "rejected": sum(rejected.values()),
        "reasons": dict(rejected),
        "reconciliation": _inventory(service, claims, owned),
    }


def backfill_quark_owners(
    *, dry_run=True, owner_backup_dir=None, adopt_legacy=False, expected_digest: str | None = None,
):
    """Only explicit apply may bind verified Quark objects to existing rows in the current schema."""
    validate_adoption(dry_run=dry_run, adopt_legacy=adopt_legacy, expected_digest=expected_digest)
    lease = coordination.playback_lease() if dry_run else coordination.file_lock("library")
    with lease, db.inspect_state() as con, _archive(owner_backup_dir) as archive:
        service = DriveSession.for_row({"pan_type": "quark"}, capability="inspect")
        with drive_runtime.operation(service):
            service.drive.ensure_ready()
            return _reconcile(
                con, service, archive,
                dry_run=dry_run, adopt_legacy=adopt_legacy, expected_digest=expected_digest,
            )
