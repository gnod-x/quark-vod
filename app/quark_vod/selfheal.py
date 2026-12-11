"""Authoritative leaf validation and conservative restoration of stale STRMs.

Discovery/network scans do not hold the library mutation lock. A missing file
is checked again under an exclusive lease immediately before restoration. New
playback and maintenance therefore cannot overwrite each other's source state.
"""
import os
import time
import urllib.parse
from . import config, db, strm_manager
from .coordination import maintenance_window, Busy
from .openlist_client import OpenListClient
from .drives import driver_for_row
from .drive_plugins import protect_service, DrivePluginError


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


def _service_identity(service):
    drive_id = getattr(service, "drive_id", None)
    paths = getattr(service, "paths", None)
    if not isinstance(drive_id, str) or paths is None:
        return None
    return drive_id, paths


def _remote_exists_batch(tr, remote_paths):
    """Check exact paths; only authoritative absence is considered missing.

    Real transfer services provide a provider-native complete existence check.
    The legacy Quark listing path remains for callers that inject the historic
    QuarkTransfer test double.
    """
    identity = _service_identity(tr)
    if identity:
        _drive_id, paths = identity
        result = {}
        for original in remote_paths:
            normalized = paths.write(original)
            result[original] = True
            if not paths.contains(normalized):
                continue
            try:
                value = tr.remote_exists(normalized)
                if type(value) is bool:
                    result[original] = value
            except Exception:
                # Authentication, network, partial listings and unknown errors
                # are not proof that a remote object is absent.
                pass
        return result

    cache = {}
    fids = {}
    root = config.QUARK_VOD_ROOT.rstrip('/')

    def listing(path):
        if path not in cache:
            try:
                entries = (tr._quark_list_fid(fids[path]) if path in fids and
                           callable(getattr(tr, '_quark_list_fid', None)) else tr._quark_list(path))
                if not isinstance(entries, list) or any(
                        not isinstance(entry, dict) or not isinstance(entry.get('name'), str)
                        or not entry.get('name') or '/' in entry['name'] or chr(0) in entry['name']
                        for entry in entries):
                    raise ValueError('incomplete listing')
                cache[path] = {entry['name']: entry for entry in entries}
                for name, item in cache[path].items():
                    if item.get('is_dir') and item.get('fid'):
                        fids[path + '/' + name] = item['fid']
            except Exception as exc:
                cache[path] = {} if '不存在该目录' in str(exc) else None
        return cache[path]

    result = {}
    for original in remote_paths:
        path = config.write_path(original)
        result[original] = True
        if not path.startswith(root + '/') or '..' in path.split('/'):
            continue
        parent = root
        parts = path[len(root) + 1:].split('/')
        for index, part in enumerate(parts):
            entries = listing(parent)
            if entries is None:
                break
            item = entries.get(part)
            if item is None or (index < len(parts) - 1 and not item.get('is_dir')):
                result[original] = False
                break
            parent += '/' + part
    return result


def _remote_exists(tr, remote_path):
    return _remote_exists_batch(tr, [remote_path]).get(remote_path, True)


def _pending_from_map(strm_path):
    rows = db._conn().execute(
        'SELECT cat,title,season,episode,variant FROM strm_map WHERE strm_path=?', (strm_path,)).fetchall()
    if not rows:
        return ''
    parts = os.path.relpath(strm_path, config.CINEMA2_DIR).split(os.sep)
    row = rows[0]
    cat, title = (parts[0],parts[1]) if len(parts)>=3 and '..' not in parts else (row['cat'],row['title'])
    query=urllib.parse.urlencode({'cat':cat,'t':title,'s':row['season'],'e':row['episode'],**({'variant':row['variant']} if row['variant'] else {})})
    return strm_manager.PENDING_PREFIX+'?'+query


def _invalidate_db_by_remote(remote, drive_id="quark", transfer_ids=None, service=None):
    """Invalidate only the confirmed missing objects in their owning drive."""
    identity = _service_identity(service) if service is not None else None
    paths = ((identity[1].write(remote), identity[1].play(remote)) if identity
             else (config.write_path(remote), config.play_path(remote)))
    query = ("UPDATE transfers SET status='cleaned',remote_path=NULL,"
             "error='remote file missing',updated_at=? WHERE status='done' "
             "AND remote_path IN (?,?)")
    args = [db.now(), *paths]
    if drive_id == "quark":
        query += " AND (pan_type IS NULL OR pan_type='' OR pan_type='quark')"
    else:
        query += " AND pan_type=?"
        args.append(drive_id)
    if transfer_ids is not None:
        ids = sorted({int(value) for value in transfer_ids})
        if not ids:
            return
        query += " AND id IN (" + ",".join("?" for _ in ids) + ")"
        args.extend(ids)
    with db._conn() as con:
        con.execute(query, args)


def _service_write(service, path):
    identity = _service_identity(service)
    return identity[1].write(path) if identity else config.write_path(path)


def _restore_missing(tr, remote, paths, *, rows_by_remote=None):
    return _restore_missing_batch(tr, {remote: paths}, rows_by_remote=rows_by_remote)


@protect_service
def _restore_missing_batch(tr, groups, *, rows_by_remote=None):
    """Recheck a bounded group under the mutation lease, then reconcile locally."""
    restored = failed = 0
    drive_id = (_service_identity(tr) or ("quark", None))[0]
    rows_by_remote = rows_by_remote or {}
    with maintenance_window():
        if rows_by_remote:
            current_rows = db._conn().execute(
                "SELECT * FROM transfers WHERE status='done' AND remote_path IS NOT NULL").fetchall()
            current_services = {drive_id: tr}
            for row in current_rows:
                owner_id = _row_drive(row)
                if owner_id not in current_services:
                    try:
                        current_services[owner_id] = driver_for_row(row, capability="playback")
                    except Exception:
                        pass
            current_groups, blocked = _drive_path_index(current_rows, current_services)
        else:
            current_groups, blocked = {}, set()
        eligible = set(groups)
        if rows_by_remote:
            for remote in groups:
                planned_ids = {row["id"] for row in rows_by_remote.get(remote, [])}
                current_ids = {row["id"] for row in current_groups.get((drive_id, remote), [])}
                if ((drive_id, remote) in blocked or not current_ids
                        or planned_ids != current_ids):
                    eligible.discard(remote)
        # Reconcile only after every persisted owner has been checked. Invalid
        # ownership is not permission to enumerate the current account's cloud.
        exists = _remote_exists_batch(tr, list(eligible)) if eligible else {}
        for remote, paths in groups.items():
            if remote not in eligible:
                failed += max(1, len(paths))
                continue
            if exists.get(remote, True):
                continue
            local_failed = 0
            expected = _service_write(tr, remote)
            for path in paths:
                try:
                    current = strm_manager.read_strm(path)
                    current_remote = strm_manager.parse_live_remote_path(current)
                    if current_remote and _service_write(tr, current_remote) != expected:
                        continue
                    if strm_manager.is_live(current) and not current_remote:
                        local_failed += 1
                        continue
                    params = strm_manager.parse_pending_params(_pending_from_map(path))
                    if not params or not os.path.isfile(path):
                        local_failed += 1
                        continue
                    strm_manager.restore_pending(
                        path, params["cat"], params["title"], params["season"], params["episode"],
                        **({"variant": params["variant"]} if params.get("variant") else {}))
                    if strm_manager.is_pending(strm_manager.read_strm(path)):
                        restored += 1
                    else:
                        local_failed += 1
                except Exception:
                    local_failed += 1
            if not local_failed:
                rows = rows_by_remote.get(remote)
                ids = [row["id"] for row in rows] if rows is not None else None
                _invalidate_db_by_remote(remote, drive_id=drive_id, transfer_ids=ids, service=tr)
            failed += local_failed
    return restored, failed


def _row_drive(row):
    try:
        return str(row["pan_type"] or "quark")
    except (KeyError, IndexError, TypeError):
        return "quark"


def _row_path(service, row):
    try:
        remote = row["remote_path"] or ""
    except (KeyError, IndexError, TypeError):
        return ""
    identity = _service_identity(service)
    if not remote or identity is None:
        return ""
    from .drive_common import MountedDrive
    from .drive_owners import require as require_owner
    if isinstance(getattr(service, "drive", None), MountedDrive):
        try:
            require_owner(row, service)
        except Exception:
            return ""
    normalized = identity[1].write(remote)
    return normalized if identity[1].contains(normalized) else ""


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
        drive_id = _row_drive(row)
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
        service = services.get(_row_drive(row))
        if service is None or not _row_path(service, row):
            unknown.update(_unverified_aliases(row, service))
    candidate_aliases = {raw}
    for service in services.values():
        candidate_aliases.add(_service_write(service, raw).rstrip("/"))
    if candidate_aliases & unknown:
        return None
    matches = []
    for row in rows:
        drive_id = _row_drive(row)
        service = services.get(drive_id)
        if service is None:
            continue
        normalized = _row_path(service, row)
        if not normalized:
            continue
        aliases = {str(row["remote_path"]).rstrip("/"), normalized,
                   service.paths.play(normalized).rstrip("/")}
        candidate_aliases = {raw, _service_write(service, raw).rstrip("/")}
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
    services = {}
    usable_rows = []
    skipped = 0
    for row in all_done:
        drive_id = _row_drive(row)
        try:
            if drive_id not in services:
                services[drive_id] = driver_for_row(row, capability="playback")
            if not _row_path(services[drive_id], row):
                skipped += 1
                continue
            usable_rows.append(row)
        except Exception:
            skipped += 1

    grouped_rows, blocked = _drive_path_index(all_done, services)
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
    services = {}
    usable = []
    for row in rows:
        drive_id = _row_drive(row)
        try:
            if drive_id not in services:
                services[drive_id] = driver_for_row(row, capability="playback")
            if _row_path(services[drive_id], row):
                usable.append(row)
        except Exception:
            continue
    owner = _unique_row_scope(remote, rows, services)
    if owner is None:
        return 0
    drive_id, normalized, matched, service = owner
    _grouped, blocked = _drive_path_index(rows, services)
    if (drive_id, normalized) in blocked:
        return 0
    paths = [path for path, target in _iter_live_strms()
             if _service_write(service, target).rstrip("/") == normalized]
    try:
        return _restore_missing(service, normalized, paths,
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
                from .subtitles import schedule_pending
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
