"""Archive confirmed source-less pending directories after local revalidation."""

from functools import partial
import json
from pathlib import Path
import urllib.parse
import xml.etree.ElementTree as ET

from quark_vod.application.automation.dependencies import AutomationDeps
from quark_vod.application.automation.source_evidence import source_evidence
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import Busy
from quark_vod.infrastructure.library import protection
from quark_vod.integrations.strm import strm_manager


def _pending_entries(root, folder):
    """Snapshot only exact pending paths. A live entry protects the entire work."""
    paths = sorted(folder.rglob('*.strm'))
    if not paths or len(paths) > 500:
        return {}, {}, 'unknown'
    targets = {}
    snapshot = {}
    for path in paths:
        if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
            return {}, {}, 'unknown'
        text = path.read_text().strip()
        parsed = urllib.parse.urlsplit(text)
        params = strm_manager.parse_pending_params(text)
        if strm_manager.is_live(text):
            return {}, {}, 'protected'
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.path != '/pending' or not params
                or any(len(v) != 1 for v in query.values())
                or not {'cat','t','s','e'} <= query.keys()
                or params['cat'] != folder.parent.name or params['title'] != folder.name
                or not 0 <= params['season'] <= 10000 or not 0 <= params['episode'] <= 10000
                or params['variant'] not in ('', *strm_manager.VARIANT_LABELS)
                or params['variant'] != strm_manager.variant_from_path(path)
                or path != Path(strm_manager.strm_path_for(params['cat'], params['title'],
                    params['season'], params['episode'], variant=params['variant']))):
            return {}, {}, 'unknown'
        snapshot[path] = text
        targets.setdefault(params['season'], []).append(params['episode'])
    return targets, snapshot, None


def _protected(folder):
    """Recheck user protection and outstanding transfers inside the maintenance window."""
    protected = protection.pruning_titles()
    if protection.title_protected(folder.name, protected, folder.parent.name):
        return True
    return db._conn().execute("""
        SELECT 1 FROM transfers WHERE cat=? AND title=? AND (
            status IN ('done','pending','searching','found') OR save_file_fid IS NOT NULL
            OR qv_pending_save(status,save_started_at,save_target,save_task_id,save_file_fid)
        ) LIMIT 1
    """, (folder.parent.name, folder.name)).fetchone() is not None


def retire_ghosts(limit=20, *, deps=None):
    """Retire only complete three-layer no-source evidence, keeping exact rollback files."""
    deps = deps or AutomationDeps()
    inspect = deps.source_evidence or partial(source_evidence, deps=deps)
    stats = {'checked': 0, 'retired': 0, 'protected': 0, 'unknown': 0}
    root = Path(config.CINEMA2_DIR).resolve(strict=True)
    cursor_file = Path(config.DATA_DIR) / 'ghost_cursor.json'
    after = ''
    if cursor_file.exists():
        after = json.loads(cursor_file.read_text()).get('after', '')
    folders = sorted(p for cat in root.iterdir() if cat.is_dir() and not cat.is_symlink()
                     for p in cat.iterdir() if p.is_dir() and not p.is_symlink())
    ordered = [p for p in folders if str(p) > after] + [p for p in folders if str(p) <= after]
    for folder in ordered[:limit]:
        stats['checked'] += 1
        cursor_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = cursor_file.with_suffix('.tmp')
        temporary.write_text(json.dumps({'after': str(folder)}))
        temporary.replace(cursor_file)
        targets, snapshot, reason = _pending_entries(root, folder)
        if reason:
            stats[reason] += 1
            continue
        nfo = folder / ('movie.nfo' if 0 in targets else 'tvshow.nfo')
        try:
            if not nfo.is_file() or nfo.is_symlink():
                raise ValueError('missing work NFO')
            nfo_snapshot = nfo.read_bytes()
            node = ET.fromstring(nfo_snapshot)
        except (OSError, ValueError, ET.ParseError):
            stats['unknown'] += 1
            continue
        tmdb_id = node.findtext('tmdbid')
        if not str(tmdb_id or '').isdigit():
            stats['unknown'] += 1
            continue
        proofs = [inspect(folder.parent.name, folder.name, s, sorted(set(eps)), require_matrix=True)
                  for s, eps in targets.items()]
        if not proofs or not all(p['no_source'] for p in proofs):
            stats['unknown'] += 1
            continue
        with deps.maintenance_window():
            if _protected(folder):
                stats['protected'] += 1
                continue
            # A writer may have changed the work identity or a parent path
            # while source evidence was being collected outside the lock.
            try:
                if (folder.resolve(strict=True) != folder
                        or nfo.is_symlink() or nfo.read_bytes() != nfo_snapshot
                        or set(folder.rglob('*.strm')) != set(snapshot)
                        or any(p.resolve(strict=True) != p or p.read_text().strip() != snapshot[p] for p in snapshot)):
                    raise Busy('media changed during source audit')
            except OSError as exc:
                raise Busy('media changed during source audit') from exc
            kind = 'movie' if 0 in targets else 'tv'
            db.upsert_staging_media(tmdb_id, folder.parent.name, folder.name, node.findtext('year') or '',
                kind, status='pending', metadata={'archive': str(folder), 'needs_tmdb_refresh': True},
                next_check_at=int(deps.clock.time()) + 86400)
            archive = Path(config.DATA_DIR) / 'staging_archive'
            archive.mkdir(exist_ok=True)
            destination = archive / (kind + '-' + str(tmdb_id) + '-' + str(deps.clock.time_ns()))
            folder.rename(destination)
            try:
                db.remove_strm_maps_below(str(folder))
            except Exception:
                destination.rename(folder)
                raise
            db.update_staging_media(tmdb_id, kind, metadata={'archive': str(destination), 'needs_tmdb_refresh': True})
            stats['retired'] += 1
    return stats
