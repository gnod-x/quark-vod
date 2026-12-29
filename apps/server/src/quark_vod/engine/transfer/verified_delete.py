"""Verify registered cloud objects and restore their STRM entries under caller-held leases.

Callers retain their own protection policy and ledger commit. Nothing here infers
permission to delete from inventory alone or commits a failed remote operation.
"""

import os

from quark_vod.domain.identity import normalize, same_title
from quark_vod.domain.transfer_state import (
    TransferConflict, pending_save, persisted_drive_id, unresolved, valid_remote_id,
)
from quark_vod.engine.drives.drive_common import MountedDrive, safe_name
from quark_vod.engine.drives.drive_owners import deletion_fid, require as require_owner, same_parent
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
import quark_vod.infrastructure.library.work_metadata as work_metadata
from quark_vod.integrations.openlist.openlist_client import OpenListError
import quark_vod.integrations.strm.strm_manager as strm_manager

MAX_VOD_DISK_ENTRIES = 10000


def _unresolved_cloud_references(con):
    """All non-done and durable-intent paths constrain every cloud deletion."""
    rows = []
    for row in con.execute("SELECT * FROM transfers"):
        if not unresolved(row):
            continue
        if pending_save(row) and not (row["save_target"] or row["remote_path"]):
            raise OpenListError("未决保存意图缺少可核对路径，停止云端删除")
        rows.append(row)
    return rows


def _overlap(left, right):
    return bool(left and right) and (
        left == right or left.startswith(right + "/") or right.startswith(left + "/"))


def _reference_paths(row, service):
    """Retain raw and canonical aliases when an object's scope is uncertain."""
    values = []
    for field in ("remote_path", "save_target"):
        try:
            value = row[field] or ""
        except (KeyError, IndexError, TypeError):
            continue
        if not value:
            continue
        values.append(str(value).rstrip("/"))
        # A different account may still share this service's OpenList aliases.
        values.append(service.paths.write(value).rstrip("/"))
        if persisted_drive_id(row) == service.drive_id:
            continue
        if persisted_drive_id(row) == "quark":
            values.append(config.write_path(value).rstrip("/"))
        else:
            try:
                owner = DriveSession.for_row(row, capability="playback")
                values.append(owner.paths.write(value).rstrip("/"))
            except Exception:
                pass
    return values


def _has_unresolved_overlap(remote, references, service):
    root = service.paths.write(remote).rstrip("/")
    return any(_overlap(root, value)
               for row in references for value in _reference_paths(row, service))


def _foreign_overlap(remote, rows, service):
    """Same physical OpenList paths on different drives are ambiguous."""
    root = service.paths.write(remote or "").rstrip("/")
    return any(persisted_drive_id(row) != service.drive_id and
               any(_overlap(root, value) for value in _reference_paths(row, service))
               for row in rows)


def _owned_directory(service, remote, rows, *, max_entries=MAX_VOD_DISK_ENTRIES):
    """A queued directory may only contain the exact registered media leaves.

    Empty directories, auxiliary files, unknown sizes and partial listings are
    insufficient ownership evidence. They remain available for manual review.
    """
    owned = {}
    for row in rows:
        path = service.paths.write(row['remote_path'] or '').rstrip('/')
        size = row['file_size']
        if not path.startswith(remote + '/') or not size or size < 0:
            return False
        try:
            identity = (size, deletion_fid(row, service))
        except Exception:
            return False
        if path in owned and owned[path] != identity:
            return False
        owned[path] = identity
    if len({fid for _, fid in owned.values()}) != len(owned):
        return False
    seen, budget = set(), [0]

    def visit(path, depth):
        if depth > 4:
            return False
        entries = service.list_remote(path)
        if not entries or not _valid_listing(entries):
            return False
        budget[0] += len(entries)
        if budget[0] > max_entries:
            return False
        for entry in entries:
            name, kind, size = entry["name"], entry["is_dir"], entry["size"]
            child = path + '/' + name
            if kind:
                if not visit(child, depth+1):
                    return False
            elif (child not in owned or child in seen or owned[child][0] != size
                  or not owned[child][1] or str(entry.get('fid', '')) != str(owned[child][1])):
                return False
            else:
                seen.add(child)
        return True

    try:
        return bool(owned) and visit(remote,1) and seen == set(owned)
    except Exception:
        return False


def _valid_listing(entries):
    if not isinstance(entries, list):
        return False
    names, ids = set(), set()
    for item in entries:
        if (not isinstance(item, dict) or not safe_name(item.get("name"))
                or normalize(item["name"]).casefold() in names or type(item.get("is_dir")) is not bool
                or type(item.get("size")) is not int or item["size"] < 0):
            return False
        names.add(normalize(item["name"]).casefold())
        if "fid" in item:
            fid = item["fid"]
            if not valid_remote_id(fid) or str(fid) in ids:
                return False
            ids.add(str(fid))
    return True


def exact_remote_file(entries, name, size):
    """Return a unique regular file from a full, validated listing."""
    if type(size) is not int or size <= 0 or not _valid_listing(entries):
        return None
    return next((entry for entry in entries
                 if entry["name"] == name and not entry["is_dir"] and entry["size"] == size), None)


def _exact_file(service, remote, size, *, listing=None, fid=None):
    """Recheck one exact leaf immediately before destructive I/O."""
    parent, name = remote.rsplit("/", 1)
    try:
        entries = listing(parent) if listing else service.list_remote(parent)
        entry = exact_remote_file(entries, name, size)
        return entry is not None and (not fid or str(entry.get("fid", "")) == str(fid))
    except Exception:
        return False


def _registered_leaf(service, remote, rows, *, listing=None):
    """Check every persisted owner against one current native directory snapshot."""
    try:
        fids = {deletion_fid(row, service) for row in rows}
        sizes = {row["file_size"] for row in rows}
        if len(fids) != 1 or not all(fids) or len(sizes) != 1:
            return False
        if any(service.paths.write(row["remote_path"] or dict(row).get("save_target") or "") != remote
               for row in rows):
            return False
        return _exact_file(service, remote, sizes.pop(), listing=listing, fid=fids.pop())
    except Exception:
        return False


def _exact_cleanup_target(service, remote, affected):
    """Prove a queued leaf or a fully owned directory at the deletion boundary."""
    if all(service.paths.write(row["remote_path"]) == remote for row in affected):
        return _registered_leaf(service, remote, affected)
    parent, name = remote.rsplit("/", 1)
    try:
        entries = service.list_remote(parent)
        if not _valid_listing(entries):
            return False
        matches = [entry for entry in entries if entry["name"] == name]
        return (len(matches) == 1 and matches[0]["is_dir"] is True
                and _owned_directory(service, remote, affected))
    except Exception:
        return False


def exclusive_leaf(service, target, row):
    """Explicitly requested retirement must also respect other owners and intents."""
    current = db.get_transfer_by_id(row["id"])
    if not current or dict(current) != dict(row):
        return False
    others = db._conn().execute(
        "SELECT * FROM transfers WHERE status<>'cleaned' AND id<>?", (row["id"],))
    for other in others:
        paths = _reference_paths(other, service)
        if pending_save(other) and not paths:
            return False
        if any(_overlap(target, path) for path in paths):
            return False
    return True


def delete_verified(service, remote, rows, *, before_delete=None):
    """Check the last inventory after local protection checks and pin native IDs."""
    if not rows or not service.paths.contains(remote) or service.paths.write(remote) != remote:
        return False
    options = {}
    if isinstance(service.drive, MountedDrive):
        if not all(service.paths.write(row["remote_path"] or dict(row).get("save_target")) == remote
                   for row in rows):
            return False
        fids = {deletion_fid(row, service) for row in rows}
        if len(fids) != 1 or not all(fids):
            return False
        options["expected_fid"] = fids.pop()
        options["expected_size"] = rows[0]["file_size"]
        options["destination"] = require_owner(rows[0], service).get("destination")
    elif all(row["remote_path"] for row in rows):
        if not _exact_cleanup_target(service, remote, rows):
            return False
    elif not _registered_leaf(service, remote, rows):
        return False
    if any(dict(db.get_transfer_by_id(row["id"]) or {}) != dict(row) for row in rows):
        return False
    for row in rows:
        require_owner(row, service)
    if before_delete is not None and not before_delete():
        return False
    return service.delete_remote(remote, **options) is True


def retire_missing(service, remote, rows):
    """The caller proved absence and restored the live entries under its leases."""
    if not rows or not same_parent(service, rows):
        return False
    references = _unresolved_cloud_references(db._conn())
    if _has_unresolved_overlap(remote, references, service):
        return False
    try:
        db.transfers().retire_missing(
            rows, drive_id=service.drive_id, paths=(service.paths.write(remote), service.paths.play(remote)),
            references=references,
        )
    except TransferConflict:
        return False
    return True


def _entry_paths(row):
    """Use identical candidate paths for pending restoration and rollback."""
    work = row["cat"], row["title"], row["season"], row["episode"]
    options = {"variant": dict(row).get("variant") or ""}
    folder = db.library_title(*work, **options)
    disk_work = work[0], folder, *work[2:]
    paths = set(strm_manager._all_strm_paths_by_title(*work[1:], **options))
    paths.update((
        strm_manager.strm_path_for(*disk_work, **options),
        strm_manager._fuzzy_find(*disk_work, **options),
    ))
    paths.update(path for name, path in db.library_entries(*work, **options) if name == folder)
    return sorted(path for path in paths if path and os.path.isfile(path))


def _restore_target(row, path):
    """Require a local, same-category identity and reject contradictory folder metadata."""
    parts = os.path.relpath(path, config.CINEMA2_DIR).split(os.sep)
    if len(parts) < 3 or parts[0] != row["cat"]:
        return None
    cat, title = parts[:2]
    variant = dict(row).get("variant") or ""
    if strm_manager.variant_from_path(path) != variant:
        return None
    if title != row["title"]:
        mapped = db.library_title(cat, row["title"], row["season"], row["episode"], variant=variant)
        if not same_title(title, mapped):
            return None
    other = "movie.nfo" if row["season"] or row["episode"] else "tvshow.nfo"
    if os.path.lexists(os.path.join(config.CINEMA2_DIR, cat, title, other)):
        return None
    meta = work_metadata.metadata(cat, title, row["season"], episode=row["episode"], allow_missing_title=True)
    if meta.issue:
        return None
    return dict(cat=cat, title=title, season=row["season"], episode=row["episode"], variant=variant)


def _restore_all(tr, verbose=True, *, verify_only=False):
    """本次 remote 对应的 STRM 全部恢复才返回 True；其他源的文件不动。"""
    season, episode = tr["season"], tr["episode"]
    variant = dict(tr).get("variant") or ""
    opts = {"variant": variant} if variant else {}
    try:
        service = DriveSession.for_row(tr, capability="playback")
        expected = service.paths.write(tr["remote_path"] or dict(tr).get("save_target") or "")
        if not service.paths.contains(expected):
            return False
        if _foreign_overlap(expected, db._conn().execute(
                "SELECT * FROM transfers WHERE status<>'cleaned'").fetchall(), service):
            return False
    except Exception:
        return False

    failed = False
    matched = False
    for q in _entry_paths(tr):
        try:
            if (os.path.realpath(q) != os.path.abspath(q)
                    or os.path.commonpath((os.path.realpath(config.CINEMA2_DIR), os.path.realpath(q)))
                    != os.path.realpath(config.CINEMA2_DIR)):
                return False
            current = strm_manager.read_strm(q)
            current_remote = strm_manager.parse_live_remote_path(current)
            if current_remote and service.paths.write(current_remote) != expected:
                continue
            if strm_manager.is_live(current) and not current_remote:
                failed = True
                continue
            expected_params = _restore_target(tr, q)
            if not expected_params:
                if current_remote:
                    return False
                continue
            if verify_only and current_remote:
                return False
            if not current_remote and strm_manager.parse_pending_params(current) != expected_params:
                return False
            matched = True
            if verify_only:
                continue
            from quark_vod.infrastructure.database.coordination import strm_write_lock
            with strm_write_lock(q):
                if strm_manager.read_strm(q) != current:
                    return False
                changed = strm_manager.restore_pending(
                    q, expected_params["cat"], expected_params["title"], season, episode, **opts)
            if strm_manager.parse_pending_params(strm_manager.read_strm(q)) != expected_params:
                failed = True
            if changed and verbose:
                print(f"  [已还原占位] {q}", flush=True)
        except Exception as e:
            failed = True
            if verbose:
                print(f"  [警告] 还原失败 {q}: {e}", flush=True)
    return not failed and (matched or not config.VOD_JELLYFIN_ENABLED)
