"""Authoritative leaf validation and conservative restoration of stale STRMs.

Discovery/network scans do not hold the library mutation lock. A missing file
is checked again under an exclusive lease immediately before restoration. New
playback and maintenance therefore cannot overwrite each other's source state.
"""
import os
import time
import urllib.parse
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_owners
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.database.coordination import maintenance_window, strm_write_lock, Busy
from quark_vod.engine.drives.drives import driver_for_row, persisted_drive_id
from quark_vod.engine.drives.drive_plugins import protect_service, DrivePluginError


def _iter_live_strms():
    """遍历 cinema2 下所有 live strm，返回 [(path, remote_path)]。"""
    out = []
    base = config.CINEMA2_DIR
    if not os.path.isdir(base):
        return out
    for root, _dirs, files in os.walk(base):
        for fn in files:
            if not fn.endswith(".strm"):
                continue
            p = os.path.join(root, fn)
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read().strip()
            except Exception:
                continue
            if not strm_manager.is_live(content):
                continue
            remote = strm_manager.parse_live_remote_path(content)
            if remote:
                out.append((p, remote))
    return out


@protect_service
def _remote_exists_batch(tr, remote_paths):
    """Only an authoritative negative can trigger recovery of an entry."""
    from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
    adapter = getattr(tr, "drive", None)
    if isinstance(adapter, QuarkDrive):
        return adapter.exists_many(remote_paths)
    result = dict.fromkeys(remote_paths, True)
    for path in result:
        try:
            if tr.paths.contains(path) and tr.remote_exists(tr.paths.write(path)) is False:
                result[path] = False
        except Exception:
            # Read failures leave the object registered for the next pass.
            continue
    return result


def _pending_from_map(strm_path):
    rows = db._conn().execute(
        'SELECT cat,title,season,episode,variant FROM strm_map WHERE strm_path=?', (strm_path,)).fetchall()
    if len(rows) != 1:
        return ''
    parts = os.path.relpath(strm_path, config.CINEMA2_DIR).split(os.sep)
    row = rows[0]
    cat, title = (parts[0],parts[1]) if len(parts)>=3 and '..' not in parts else (row['cat'],row['title'])
    query=urllib.parse.urlencode({'cat':cat,'t':title,'s':row['season'],'e':row['episode'],**({'variant':row['variant']} if row['variant'] else {})})
    return strm_manager.PENDING_PREFIX+'?'+query


def _invalidate_db_by_remote(remote, drive_id, *, transfer_ids, service, expected=None):
    """Only the verified drive and registration set may be reconciled."""
    if drive_id != service.drive_id or not transfer_ids:
        return
    paths = (service.paths.write(remote), service.paths.play(remote))
    query = ("UPDATE transfers SET status='cleaned',remote_path=NULL,"
             "error='remote file missing',updated_at=? WHERE status='done' "
             "AND remote_path IN (?,?)")
    args = [db.now(), *paths]
    if drive_id == "quark":
        query += " AND (pan_type IS NULL OR pan_type='' OR pan_type='quark')"
    else:
        query += " AND pan_type=?"
        args.append(drive_id)
    ids = sorted(set(transfer_ids))
    query += " AND id IN (" + ",".join("?" for _ in ids) + ")"
    args.extend(ids)
    with db._conn() as con:
        if expected is not None:
            con.execute("BEGIN IMMEDIATE")
            for row in expected:
                current = db.get_transfer_by_id(row["id"])
                if not current or any(current[k] != row[k] for k in current.keys()):
                    return False
            if cleanup._has_unresolved_overlap(remote, cleanup._unresolved_cloud_references(con), service):
                return False
        return con.execute(query, args).rowcount == len(ids)


def _same_parent(service, rows):
    try:
        for row in rows:
            drive_owners.verify_parent(row, service, drive_owners.require(row, service))
        return True
    except Exception:
        return False


def _restore_missing_entry(service, path, expected):
    with strm_write_lock(path):
        root = os.path.realpath(config.CINEMA2_DIR)
        if (os.path.realpath(path) != os.path.abspath(path)
                or os.path.commonpath((root, os.path.realpath(path))) != root
                or not os.path.isfile(path)):
            return False
        current = strm_manager.read_strm(path)
        params = strm_manager.parse_pending_params(_pending_from_map(path))
        if not params:
            return False
        if strm_manager.parse_pending_params(current) == params:
            return True
        remote = strm_manager.parse_live_remote_path(current)
        if not remote or service.paths.write(remote) != expected:
            return False
        strm_manager.restore_pending(path, **params)
        return strm_manager.parse_pending_params(strm_manager.read_strm(path)) == params


def _services(rows, initial=None):
    services = dict(initial or {})
    for row in rows:
        drive_id = persisted_drive_id(row)
        if drive_id not in services:
            try:
                services[drive_id] = driver_for_row(row, capability="playback")
            except Exception:
                continue
    return services


@protect_service
def _restore_missing_batch(tr, groups, *, rows_by_remote):
    """A missing object can only trigger local repair, never a cloud deletion."""
    restored = failed = 0
    drive_id = tr.drive_id
    with maintenance_window():
        current_rows = db._conn().execute(
            "SELECT * FROM transfers WHERE status='done' AND remote_path IS NOT NULL").fetchall()
        services = _services(current_rows, {drive_id: tr})
        current_groups, blocked = _drive_path_index(current_rows, services)
        unresolved = cleanup._unresolved_cloud_references(db._conn())
        eligible = set()
        for remote in groups:
            planned = {row["id"]: dict(row) for row in rows_by_remote.get(remote, [])}
            current = {row["id"]: dict(row) for row in current_groups.get((drive_id, remote), [])}
            if (current and planned == current and (drive_id, remote) not in blocked
                    and not cleanup._has_unresolved_overlap(remote, unresolved, tr)):
                eligible.add(remote)
        # Reconcile only after every persisted owner has been checked. Invalid
        # ownership is not permission to enumerate the current account's cloud.
        exists = _remote_exists_batch(tr, list(eligible)) if eligible else {}
        for remote, paths in groups.items():
            if remote not in eligible or not _same_parent(tr, rows_by_remote[remote]):
                failed += max(1, len(paths))
                continue
            if exists.get(remote, True):
                continue
            local_failed = 0
            expected = tr.paths.write(remote)
            for path in paths:
                try:
                    if _restore_missing_entry(tr, path, expected):
                        restored += 1
                    else:
                        local_failed += 1
                except Exception:
                    local_failed += 1
            if not local_failed:
                rows = rows_by_remote[remote]
                if (any(_row_path(tr, row) != remote for row in rows) or not _same_parent(tr, rows)
                        or not _invalidate_db_by_remote(
                            remote, drive_id, transfer_ids=[row["id"] for row in rows],
                            service=tr, expected=rows)):
                    local_failed += 1
            failed += local_failed
    return restored, failed


def _row_path(service, row):
    try:
        remote = row["remote_path"] or ""
    except (KeyError, IndexError, TypeError):
        return ""
    if not remote or service is None:
        return ""
    from quark_vod.engine.drives.drive_owners import require as require_owner
    try:
        require_owner(row, service)
    except Exception:
        return ""
    normalized = service.paths.write(remote)
    return normalized if service.paths.contains(normalized) else ""


def _unverified_aliases(row, service):
    """Unknown bindings retain all path claims; they cannot authorize a repair."""
    raw = str(row["remote_path"] or "").rstrip("/")
    aliases = {raw} if raw else set()
    if service is not None and raw:
        aliases.update((service.paths.write(raw).rstrip("/"),
                        service.paths.play(raw).rstrip("/")))
    return aliases


def _drive_path_index(rows, services):
    """Return path ownership; duplicate paths across drives are ambiguous."""
    owners = {}
    grouped_rows = {}
    unverified = set()
    for row in rows:
        drive_id = persisted_drive_id(row)
        service = services.get(drive_id)
        if service is None:
            unverified.update(_unverified_aliases(row, None))
            continue
        remote = _row_path(service, row)
        if not remote:
            unverified.update(_unverified_aliases(row, service))
            continue
        key = (drive_id, remote)
        grouped_rows.setdefault(key, []).append(row)
        aliases = {str(row["remote_path"]).rstrip("/"), remote}
        aliases.add(service.paths.play(remote).rstrip("/"))
        for alias in aliases:
            if alias:
                owners.setdefault(alias, set()).add(drive_id)
    ambiguous = {alias for alias, ids in owners.items() if len(ids) > 1}
    blocked = set()
    for (drive_id, remote), grouped in grouped_rows.items():
        aliases = {str(row["remote_path"]).rstrip("/") for row in grouped}
        aliases.update((remote, services[drive_id].paths.play(remote).rstrip("/")))
        if aliases & (ambiguous | unverified):
            blocked.add((drive_id, remote))
    return grouped_rows, blocked


def _unique_row_scope(remote, rows, services):
    """Find the single persisted drive owner for a URL/path or reject ambiguity."""
    raw = str(remote or "").rstrip("/")
    unknown = set()
    for row in rows:
        service = services.get(persisted_drive_id(row))
        if service is None or not _row_path(service, row):
            unknown.update(_unverified_aliases(row, service))
    candidate_aliases = {raw}
    for service in services.values():
        candidate_aliases.add(service.paths.write(raw).rstrip("/"))
    if candidate_aliases & unknown:
        return None
    matches = []
    for row in rows:
        drive_id = persisted_drive_id(row)
        service = services.get(drive_id)
        if service is None:
            continue
        normalized = _row_path(service, row)
        if not normalized:
            continue
        aliases = {str(row["remote_path"]).rstrip("/"), normalized,
                   service.paths.play(normalized).rstrip("/")}
        candidate_aliases = {raw, service.paths.write(raw).rstrip("/")}
        if aliases & candidate_aliases:
            matches.append((drive_id, normalized, row, service))
    drive_ids = {item[0] for item in matches}
    if len(drive_ids) != 1:
        return None
    drive_id = next(iter(drive_ids))
    selected = [item for item in matches if item[0] == drive_id]
    if len({item[1] for item in selected}) != 1:
        return None
    return drive_id, selected[0][1], [item[2] for item in selected], selected[0][3]


def scan_and_heal(dry_run=False, verbose=True):
    if not dry_run:
        # A historical done row without a path cannot represent a saved file.
        # Preserve history and the library source while correcting this row.
        if db._conn().execute(
                "SELECT 1 FROM transfers WHERE status='done' AND (remote_path IS NULL OR remote_path='') LIMIT 1").fetchone():
            with maintenance_window(), db._conn() as con:
                con.execute(
                    "UPDATE transfers SET status='failed',error='done record has no saved path',updated_at=? "
                    "WHERE status='done' AND (remote_path IS NULL OR remote_path='')", (db.now(),))

    all_done = db._conn().execute(
        "SELECT * FROM transfers WHERE status='done' AND remote_path IS NOT NULL AND remote_path<>''"
    ).fetchall()
    services = _services(all_done)
    grouped_rows, blocked = _drive_path_index(all_done, services)
    skipped = len(all_done) - sum(map(len, grouped_rows.values()))
    groups_by_drive = {}
    rows_by_drive = {}
    for (drive_id, remote), rows in grouped_rows.items():
        if (drive_id, remote) in blocked:
            skipped += 1
            continue
        groups_by_drive.setdefault(drive_id, {})[remote] = []
        rows_by_drive.setdefault(drive_id, {})[remote] = rows

    # Only attach a live STRM when a unique persisted row establishes its drive.
    for local_path, live_remote in _iter_live_strms():
        owner = _unique_row_scope(live_remote, all_done, services)
        if owner is None:
            skipped += 1
            continue
        drive_id, remote, _rows, _service = owner
        if (drive_id, remote) in blocked or remote not in groups_by_drive.get(drive_id, {}):
            skipped += 1
            continue
        groups_by_drive[drive_id][remote].append(local_path)

    broken = restored = 0
    for drive_id, groups in groups_by_drive.items():
        service = services[drive_id]
        exists = _remote_exists_batch(service, list(groups))
        missing = {}
        for remote, paths in groups.items():
            if exists.get(remote, True):
                continue
            broken += 1
            if not dry_run:
                missing[remote] = paths
        targets = list(missing)
        for start in range(0, len(targets), 32):
            batch = {remote: missing[remote] for remote in targets[start:start + 32]}
            batch_rows = {remote: rows_by_drive[drive_id][remote] for remote in batch}
            try:
                success, failures = _restore_missing_batch(
                    service, batch, rows_by_remote=batch_rows)
                restored += success
                skipped += failures
            except (Busy, DrivePluginError):
                skipped += sum(max(1, len(paths)) for paths in batch.values())

    if verbose:
        print(f"[selfheal] 检查 {len(grouped_rows)} 个视频；缺失 {broken}；恢复 {restored}；暂缓/失败 {skipped}", flush=True)
    return len(grouped_rows), broken, restored, skipped


def heal_remote(remote):
    rows = db._conn().execute(
        "SELECT * FROM transfers WHERE status='done' AND remote_path IS NOT NULL AND remote_path<>''"
    ).fetchall()
    services = _services(rows)
    owner = _unique_row_scope(remote, rows, services)
    if owner is None:
        return 0
    drive_id, normalized, matched, service = owner
    _grouped, blocked = _drive_path_index(rows, services)
    if (drive_id, normalized) in blocked:
        return 0
    paths = [path for path, target in _iter_live_strms()
             if service.paths.write(target).rstrip("/") == normalized]
    try:
        return _restore_missing_batch(service, {normalized: paths},
                                      rows_by_remote={normalized: matched})[0]
    except (Busy, DrivePluginError):
        return 0


def heal_loop(stop_event=None, verbose=True):
    def wait(seconds):
        if stop_event is not None:
            return stop_event.wait(seconds)
        time.sleep(seconds)
        return False
    if wait(config.SELFHEAL_INITIAL_DELAY):
        return
    while stop_event is None or not stop_event.is_set():
        interval=config.SELFHEAL_INTERVAL
        try:
            if config.VOD_MAINTENANCE_ENABLED:
                from quark_vod.application.playback.subtitles import schedule_pending
                schedule_pending()
                _,_,_,skipped=scan_and_heal(verbose=verbose)
                if skipped:
                    interval=max(900,min(1800,config.SELFHEAL_INTERVAL))
        except Exception as exc:
            interval=max(300,min(1800,config.SELFHEAL_INTERVAL))
            print(f'[selfheal] 检查失败: {type(exc).__name__}',flush=True)
        finally:
            db.close()
        if wait(interval):
            return


def main():
    import sys
    scan_and_heal(dry_run='--dry-run' in sys.argv)


if __name__=='__main__':
    main()
