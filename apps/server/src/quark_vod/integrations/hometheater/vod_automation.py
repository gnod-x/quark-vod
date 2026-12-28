#!/usr/bin/env python3
"""Bounded host automation. Unknown source/protection state never removes media."""

from quark_vod.integrations.hometheater import paths
import datetime as dt
from contextlib import ExitStack
import json
from pathlib import Path
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET

from quark_vod.domain.identity import Work, aliases_from_detail, protection_key
from quark_vod.domain.playback import PlaybackUnavailable, SUBSCRIPTION_CHANGED
from quark_vod.domain.transfer_state import pending_save
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import job_store, private
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.matching import programme_labels
from quark_vod.engine.matching import source_selection
from quark_vod.application.automation import season_queue
from quark_vod.engine.matching import variety
from quark_vod.integrations.hometheater import episode_artwork, programme_updates
from quark_vod.infrastructure.database.coordination import (
    AUTOMATION_TASKS, Busy, file_lock, maintenance_window, playback_lease, work_lock_name,
)
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.infrastructure.http.request_context import request_context as _request_context

BASE = Path(paths.BASE_DIR)
STAGING_BUDGET_SECONDS = 900


def notify(event, title, message, level='P1'):
    from quark_vod.application.automation.notifier import notify as send
    return send(event, title, message, level=level)


def _remaining_budget(seconds=None):
    deadline = getattr(_request_context, 'deadline', None)
    if deadline is None:
        return seconds
    remaining = deadline - time.monotonic()
    if remaining < .05:
        raise TimeoutError('discovery budget exhausted')
    return min(seconds, remaining) if seconds is not None else remaining


def source_evidence(cat, title, season, episodes, aliases=(), *, require_matrix=False, transfer=None,
                    table=(), tmdb_id=0, scan=source_selection.ScanPosition()):
    """Verify exact files. No-source is a scoped result, never a global assertion."""
    report = search.search_report(title, aliases=aliases, season=season,
                                  episode=episodes[0] if episodes else 0, use_cache=False,
                                  deadline_seconds=_remaining_budget(search.SEARCH_DEADLINE_SECONDS),
                                  retry_round=scan.round)
    matrix = False
    if require_matrix:
        from quark_vod.engine.search.panshare_matrix import source_snapshot
        snapshot, error = source_snapshot()
        providers = {getattr(n, 'provider', '') for n in snapshot.enabled_nodes}
        matrix = not error and {'html', 'tg_web', 'pansou'}.issubset(providers)
    pool = source_selection.inspection_pool(cat, title, season, episodes, aliases, report)
    reserve_deep = (
        4
        if (scan.round >= 1
            and len(pool.candidates) >= source_selection.INSPECTION_LIMIT
            and search.deep_search_allowed(report))
        else 0
    )
    quick_limit = (
        max(len(pool.hints), source_selection.INSPECTION_LIMIT - reserve_deep)
        if reserve_deep
        else source_selection.INSPECTION_LIMIT
    )
    evidence = source_selection.inspect_candidates(
        cat, title, season, episodes, aliases, report, factory=OpenListClient,
        preferred=transfer, table=table, tmdb_id=tmdb_id, require_matrix=require_matrix,
        matrix=matrix, scan=scan, pool=pool, limit=quick_limit)
    remaining = source_selection.INSPECTION_LIMIT - evidence['inspected']
    needs_deep = (
        not search.report_has_high_score(
            report, title, aliases=aliases, season=season,
            episode=episodes[0] if episodes else 0,
        ) or not evidence['covered']
    )
    if (not needs_deep and evidence['inspected'] < evidence['candidates']
            and remaining > 0 and not evidence['covered']):
        # High-score quick report still missed coverage — needs_deep would be True,
        # so reaching here implies evidence['covered'] is True.
        pass
    if remaining > 0 and needs_deep and search.deep_search_allowed(report):
        deep_report = search.search_report_with_deep(
            title, aliases=aliases, season=season,
            episode=episodes[0] if episodes else 0, use_cache=False,
            first_report=report, force=True,
            deadline_seconds=_remaining_budget(search.SEARCH_DEEP_DEADLINE_SECONDS),
        )
        first_urls = {candidate.share_url for candidate in pool.candidates}
        pinned = evidence.get('pinned', 0)
        ordinary = evidence['candidates'] - pinned
        quick_complete = evidence['inspected'] == evidence['candidates']
        if quick_complete:
            deep_offset = max(0, scan.offset - ordinary)
            if (scan.round > 0
                    and scan == source_selection.ScanPosition.for_staging(scan.round)):
                # A retry-derived cursor has no record of the smaller deep-only window.
                deep_offset = remaining * scan.round
        else:
            deep_offset = remaining * max(0, scan.round - 1)
        deep_scan = source_selection.ScanPosition(deep_offset, scan.round)
        deep_evidence = source_selection.inspect_candidates(
            cat, title, season, episodes, aliases, deep_report, factory=OpenListClient,
            preferred=transfer, table=table, tmdb_id=tmdb_id,
            require_matrix=require_matrix, matrix=matrix, scan=deep_scan,
            include_hints=False, skip_urls=first_urls, limit=remaining,
        )
        found = dict(evidence['found'])
        for episode, row in deep_evidence['found'].items():
            if episode not in found or (row['is_4k'] and not found[episode]['is_4k']):
                found[episode] = row
        covered = bool(episodes) and set(episodes).issubset(found)
        quick_inspected = evidence['inspected']
        quick_next = evidence['next_scan']
        extra_errors = 0
        extra_reasons = set()
        leftover = source_selection.INSPECTION_LIMIT - (quick_inspected + deep_evidence['inspected'])
        unvisited_quick = evidence['candidates'] - quick_inspected
        if not covered and leftover > 0 and unvisited_quick > 0:
            backfill = source_selection.inspect_candidates(
                cat, title, season, episodes, aliases, report, factory=OpenListClient,
                preferred=transfer, table=table, tmdb_id=tmdb_id,
                require_matrix=require_matrix, matrix=matrix,
                scan=source_selection.ScanPosition(quick_next.offset, scan.round),
                include_hints=False,
                skip_urls={h.share_url for h in pool.hints},
                limit=min(leftover, unvisited_quick),
            )
            quick_inspected += backfill['inspected']
            quick_next = source_selection.ScanPosition(backfill['next_scan'].offset, quick_next.round)
            extra_errors = backfill.get('errors', 0)
            extra_reasons = set(backfill.get('reasons', ())) - {'source_candidate_limit'}
            for episode, row in backfill['found'].items():
                if episode not in found or (row['is_4k'] and not found[episode]['is_4k']):
                    found[episode] = row
            covered = bool(episodes) and set(episodes).issubset(found)
        quick_all_checked = quick_inspected == evidence['candidates']
        inspected = quick_inspected + deep_evidence['inspected']
        candidates = evidence['candidates'] + deep_evidence['candidates']
        next_scan = quick_next
        if deep_evidence['candidates']:
            if quick_complete:
                # Quick entries are revisited every round. Count them only once
                # when advancing through a longer tail of deep-only shares.
                offset = deep_evidence['next_scan'].offset
                if offset or not deep_evidence['inspected']:
                    offset += ordinary
                next_scan = source_selection.ScanPosition(offset, quick_next.round)
        quick_reasons = set(evidence.get('reasons', ())) | extra_reasons
        if quick_all_checked:
            quick_reasons.discard('source_candidate_limit')
        first_blocking_reasons = quick_reasons - {
            'source_missing', 'source_partial_coverage', 'source_search_partial',
        }
        first_inspection_clean = (
            not (evidence.get('errors', 0) + extra_errors)
            and not first_blocking_reasons
            and (
                evidence.get('complete', False)
                or quick_all_checked and source_selection.complete_search(report) and (matrix or not require_matrix)
                or 'source_search_partial' in quick_reasons
            )
        )
        complete = (
            first_inspection_clean
            and deep_evidence.get('complete', False)
            and source_selection.complete_search(deep_report)
            and not deep_evidence.get('errors')
        )
        merged_reasons = (quick_reasons | set(deep_evidence.get('reasons', ())))
        if covered:
            merged_reasons -= {'source_missing', 'source_partial_coverage'}
        evidence = {
            **deep_evidence,
            'found': found,
            'covered': covered,
            'complete': complete,
            'no_source': complete and bool(episodes) and not found,
            'errors': evidence.get('errors', 0) + extra_errors + deep_evidence.get('errors', 0),
            'inspected': inspected,
            'candidates': candidates,
            'pinned': pinned,
            'next_scan': next_scan,
            'reasons': sorted(merged_reasons),
            'deep_triggered': deep_report.get('deep_triggered', False),
        }
    found = evidence['found']
    for ep, row in found.items():
        db.save_source_audit(cat, title, season, ep, has_quark_source=1, is_4k=int(row['is_4k']),
            best_share_url=row['share_url'], best_share_title=row['share_title'],
            check_status='valid_4k' if row['is_4k'] else 'valid_hd', preserve_manual=True)
    if evidence['complete']:
        for ep in set(episodes) - found.keys():
            db.save_source_audit(cat, title, season, ep, has_quark_source=0, is_4k=0,
                                 check_status='no_source', preserve_manual=True)
    return evidence


def retry_delay(release_date, retries=0, today=None):
    today = today or dt.date.today()
    try:
        age = (today - dt.date.fromisoformat(str(release_date)[:10])).days
    except ValueError:
        age = 91
    return (1 if age <= 30 else 3 if age <= 90 else 7) * 86400


def _release_date(item, detail, kind):
    field = "release_date" if kind == "movie" else "first_air_date"
    return item.get(field) or detail.get(field) or ""


def stage(item, detail, cat, title, kind, *, status='pending', preserve_progress=False):
    media_type = 'movie' if kind == 'movie' else 'tv'
    release = _release_date(item, detail, kind)
    year = release[:4]
    return db.upsert_staging_media(item['id'], cat, title, year, media_type,
        popularity=float(item.get('popularity') or 0), release_date=release, status=status,
        metadata={'item': item, 'detail': detail, 'aliases': aliases_from_detail(detail)},
        preserve_progress=preserve_progress)


def _auto_watch_authorized(cat, title, tmdb_id):
    """Only explicit interest in a series may authorize a future cloud save."""
    from quark_vod.workers.cleanup.cleanup import jellyfin_viewing_items

    try:
        if db.has_scoped_watch_interest(cat, title, tmdb_id):
            return True
        if not config.VOD_JELLYFIN_ENABLED or not Path(config.JELLYFIN2_DB).is_file():
            return False
        core, _ = protection_key(title)
        titles = set()
        for item_type, name, series_name in jellyfin_viewing_items(config.JELLYFIN2_DB, series_only=True):
            kind = item_type.rsplit('.', 1)[-1].casefold()
            if kind not in {'series', 'season', 'episode'}:
                continue
            # An episode or season name alone does not identify the parent show.
            show = series_name or (name if kind == 'series' else None)
            # Restrict the title set before applying year compatibility so
            # retention's main-title fallback cannot subscribe a spin-off.
            if show and core and protection_key(show)[0] == core:
                titles.add(show.strip())
        return db.ProtectedTitles(titles).matches(title, cat)
    except Exception:
        return False


def seed_calendar(item, detail, cat, title, *, series_id=''):
    seasons = [season for season in detail.get('seasons', [])
               if type(season.get('season_number')) is int and season['season_number'] > 0
               and type(season.get('episode_count')) is int and season['episode_count'] > 0]
    if not seasons:
        return
    if detail.get('status') in {'Ended', 'Canceled'}:
        # Completed titles use the bounded staging repair queue. Do not subscribe
        # them or authorize background cloud saves just because they have gaps.
        return
    season = max(seasons, key=lambda s: s['season_number'])
    watching = _auto_watch_authorized(cat, title, item['id'])
    number = season['season_number']
    upcoming = detail.get('next_episode_to_air') or {}
    last = detail.get('last_episode_to_air') or {}
    if upcoming.get('season_number') == number:
        date = upcoming.get('air_date')
    else:
        date = None
    if not date:
        date = (last.get('air_date') if last.get('season_number') == number else None)
    date = date or season.get('air_date') or dt.date.today().isoformat()
    db.upsert_airing_calendar(item['id'], cat, title, number, date, is_user_watching=watching,
        metadata={'item': item, 'detail': detail, 'series_id': series_id}, insert_only=True)


def gate_media(item, detail, cat, title, kind, targets, *, episode_maps=None, issues=None,
               scans=None, update_schedule=True):
    """Return only proven episode identities, after persisting the incubation row."""
    staged = stage(item, detail, cat, title, kind, preserve_progress=True)
    # Daily discovery enters here directly. Calendar and repair callers own
    # their schedules and must not be deferred by the discovery policy.
    if update_schedule and staged["status"] == "pending" and _defer_unreleased(staged):
        return {}, True
    aliases = aliases_from_detail(detail)
    found = {}
    complete = True
    for season, episodes in targets.items():
        deadline = getattr(_request_context, 'deadline', None)
        if deadline is not None and time.monotonic() >= deadline:
            complete = False
            break
        if not episodes:
            found[season] = set()
            continue
        table = source_selection.episode_table((episode_maps or {}).get(season, {}).values(), season)
        scan = scans.get(season) if scans is not None else None
        evidence = source_evidence(
            cat, title, season, episodes, aliases, table=table, tmdb_id=item['id'],
            scan=scan or source_selection.ScanPosition(),
        )
        if scans is not None and 'next_scan' in evidence:
            scans[season] = evidence['next_scan']
        if issues is not None and not set(episodes).issubset(evidence['found']):
            issues.update(evidence.get('reasons') or ['source_incomplete'])
        found[season] = set(evidence['found'])
        complete = complete and (evidence['complete'] or set(episodes).issubset(found[season]))
    _remaining_budget()
    if update_schedule:
        db.update_staging_media(item['id'], 'movie' if kind == 'movie' else 'tv',
                                next_check_at=int(time.time()) + retry_delay(staged["release_date"]))
    if kind != 'movie' and any(found.values()):
        seed_calendar(item, detail, cat, title)
    return found, complete


def refresh_series(tmdb_id, title, cat):
    from quark_vod.application.cinema.library import notify_library
    return notify_library(cat, title, tmdb_id, series_only=True)


def _episode_nfo_present(path, season, episode):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
            return False
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError, ValueError):
        return False
    return (root.tag == 'episodedetails'
            and (root.findtext('season') or '').strip() == str(season)
            and (root.findtext('episode') or '').strip() == str(episode))


def _present_strm(path, cat, title, season, episode):
    """Accept only a local STRM for this exact work, episode and default variant."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        return False
    current = strm_manager.read_strm(str(path))
    if strm_manager.is_pending(current):
        parsed = urllib.parse.urlsplit(current)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        base = urllib.parse.urlsplit(str(config.PENDING_BASE_URL).rstrip('/'))
        pending_path = (base.path.rstrip('/') or '') + '/pending'
        return (db.get_strm_path(cat, title, season, episode) == str(path)
                and (parsed.scheme, parsed.netloc, parsed.path) ==
                    (base.scheme, base.netloc, pending_path)
                and not set(query) - {'cat', 't', 's', 'e', 'variant'}
                and {'cat', 't', 's', 'e'} <= query.keys()
                and all(len(values) == 1 for values in query.values())
                and strm_manager.parse_pending_params(current) == {
                    'cat': cat, 'title': title, 'season': season, 'episode': episode, 'variant': ''})
    if not strm_manager.is_live(current) or db.get_strm_path(cat, title, season, episode) != str(path):
        return False
    saved = db.find_done_transfer(cat, title, season, episode)
    remote = strm_manager.parse_live_remote_path(current)
    return bool(saved and remote and remote == saved['remote_path'])


def _present_entry(path, cat, title, season, episode):
    """Accept only a local entry for this exact work, episode and default variant."""
    return (_present_strm(path, cat, title, season, episode)
            and _episode_nfo_present(path.with_suffix('.nfo'), season, episode))


def _future_release_defer_until(row, now_ts, today=None):
    """Wake a pending discovery a week before release, checking dates at least fortnightly."""
    today = today or dt.date.today()
    raw = db.staging_release_date(row.get("release_date"), row.get("year"))
    if not raw:
        return None
    release = dt.date.fromisoformat(raw)
    if (release - today).days <= db.RELEASE_LEAD_DAYS:
        return None
    tv_id = row.get("tmdb_id") if row.get("media_type") == "tv" else None
    if db.is_pinned(row["title"], row["cat"], watching_tmdb_id=tv_id):
        return None
    check_date = release - dt.timedelta(days=db.RELEASE_LEAD_DAYS)
    release_check = int(dt.datetime.combine(check_date, dt.time.min).timestamp())
    return min(max(now_ts + 86400, release_check), now_ts + 14 * 86400)


def _defer_unreleased(row, **learned):
    now = int(time.time())
    until = _future_release_defer_until({**row, **learned}, now)
    if until is None:
        return None
    # Repeated discovery must not push an already scheduled recheck into the future.
    if row.get("next_check_at", 0) > now:
        until = min(row["next_check_at"], until)
    _remaining_budget()
    db.update_staging_media(row["tmdb_id"], row["media_type"], next_check_at=until, **learned)
    return {
        "published": 0, "partial": False, "deferred_unreleased": True,
        "season_complete": False, "reasons": [],
    }


def publish_staged(row, *, max_episodes=500, only_season=None):
    from quark_vod.integrations.hometheater import tmdb_populate as tm
    from quark_vod.application.cinema.catalog import has_work_nfo

    repairing = 'partial_season' in row
    calendar = bool(row.get('calendar'))
    full_pass = not calendar and only_season is None and not repairing
    discovery = full_pass and row.get('status', 'pending') == 'pending'
    if discovery and (deferred := _defer_unreleased(row)):
        return deferred
    metadata = row.get('metadata') or json.loads(row.get('metadata_json') or '{}')
    if metadata.get('needs_tmdb_refresh') or repairing:
        media = row['media_type']
        key = tm.read_tmdb_key()
        detail = tm.tmdb_object(f"https://api.themoviedb.org/3/{media}/{row['tmdb_id']}?api_key={key}&language=zh-CN&append_to_response=alternative_titles,translations",
                                'seasons' if media == 'tv' else None)
        if type(detail.get('id')) is not int or detail['id'] != row['tmdb_id']:
            raise ValueError('staging metadata identity changed')
        if repairing and detail.get('status') not in ('Ended', 'Canceled'):
            raise ValueError('series status changed since gap selection')
        item = {k: detail[k] for k in ('id', 'title', 'name', 'release_date', 'first_air_date', 'poster_path', 'backdrop_path', 'popularity') if k in detail}
        metadata.update(item=item, detail=detail, needs_tmdb_refresh=False)
    else:
        item, detail = metadata['item'], metadata['detail']
    kind = 'movie' if row['media_type'] == 'movie' else 'series'
    title, cat = row['title'], row['cat']
    directory = Path(config.CINEMA2_DIR) / cat / title
    if Path(cat).name != cat or Path(title).name != title or cat in {'.', '..'} or title in {'.', '..'}:
        raise ValueError('unsafe media identity')
    if (not cat or not title or directory.resolve() != directory
            or item.get('id') != row['tmdb_id'] or detail.get('id', row['tmdb_id']) != row['tmdb_id']):
        raise ValueError('staging identity mismatch')
    # A TMDB refresh can provide the first reliable date before any season or pan query.
    release = _release_date(item, detail, kind)
    if discovery and release and release != row.get("release_date"):
        if deferred := _defer_unreleased(row, release_date=release):
            return deferred
    key = tm.read_tmdb_key() if kind != 'movie' else None
    maps = {}
    finished_seasons = set()
    filtered_gaps = set()
    programme = kind == 'series' and variety.is_variety(detail, cat)
    scope = row.get('variety_follow', 'main')
    targets = {0: [0]} if kind == 'movie' else {}
    for season in detail.get('seasons', []) if kind != 'movie' else []:
        number = int(season.get('season_number') or 0)
        if number < 1 or (only_season is not None and number != only_season):
            continue
        body = tm.tmdb_object(f"https://api.themoviedb.org/3/tv/{item['id']}/season/{number}?api_key={key}&language=zh-CN", 'episodes')
        if number in maps or body.get('season_number', number) != number:
            raise ValueError('mismatched or duplicate season')
        episodes = body['episodes']
        numbers = [ep.get('episode_number') for ep in episodes]
        declared = season.get('episode_count')
        if (any(type(n) is not int or not 0 < n <= 10000 for n in numbers)
                or len(set(numbers)) != len(numbers)
                or any(ep.get('season_number', number) != number for ep in episodes)
                or (declared is not None and (type(declared) is not int or len(numbers) != declared))):
            raise ValueError('incomplete or inconsistent episode list')
        maps[number] = {ep['episode_number']: ep for ep in episodes
                        if tm.is_episode_aired(ep, number, ep['episode_number'], detail)}
        targets[number] = sorted(maps[number])
        if programme:
            targets[number] = [n for n in targets[number] if variety.follows(
                programme_labels.segment(maps[number][n].get('name'), number)['kind'], scope)]
        if declared and len(targets[number]) < declared:
            filtered_gaps.add(number)
        if numbers and declared == len(maps[number]):
            finished_seasons.add(number)
    if only_season is not None and only_season not in maps:
        raise ValueError('missing season')
    if sum(len(x) for x in targets.values()) > max_episodes:
        raise ValueError('episode budget exceeded')
    if calendar and only_season in maps:
        # Keep only the verified fields needed to repair previously indexed episodes.
        row['artwork'] = {
            n: {k: info[k] for k in ('id', 'show_id', 'season_number', 'episode_number',
                                     'air_date', 'still_path') if k in info}
            for n, info in maps[only_season].items()
        }
    if programme and row.get('watch_programme') and only_season in maps:
        # A discovery is display-only. Never append it to the list of official targets.
        table = source_selection.episode_table(maps[only_season].values(), only_season)
        row['observed'] = variety.scan(
            cat, title, only_season, '', item['id'], table, aliases_from_detail(detail), refresh=True)

    def episode_path(number, ep):
        season_dir = directory / f'Season {number:02d}'
        if season_dir.is_symlink():
            raise ValueError('season directory changed')
        return Path(tm.episode_strm_path(str(season_dir), tm.sanitize(tm.fmt_title(item)), number, ep))

    def season_complete():
        return (only_season in finished_seasons and all(
            _present_entry(episode_path(only_season, ep), cat, title, only_season, ep)
            for ep in targets[only_season]))

    if repairing and only_season not in finished_seasons:
        raise ValueError('finished season is not fully confirmed as aired')
    missing_strm = {n: [e for e in eps if not n or not _present_strm(
        episode_path(n, e), cat, title, n, e)] for n, eps in targets.items()}
    missing_nfo_only = {
        n: [e for e in eps if n and _present_strm(episode_path(n, e), cat, title, n, e)
            and not _episode_nfo_present(episode_path(n, e).with_suffix('.nfo'), n, e)]
        for n, eps in targets.items()
    }
    missing = {n: sorted(set(missing_strm[n]) | set(missing_nfo_only[n])) for n in targets}
    ready = any(targets.values()) and not any(missing.values())
    rotate_filtered = repairing and ready and only_season in filtered_gaps
    issues = set()
    scans = {}
    stored = metadata.get('source_scans')
    if not isinstance(stored, dict):
        stored = {}
    if calendar:
        scans[only_season] = row['scan']
    else:
        retries = max(0, int(row.get('retry_count') or 0))
        for season in missing_strm:
            position = source_selection.ScanPosition.from_metadata(stored.get(str(season)))
            if rotate_filtered:
                scans[season] = position or source_selection.ScanPosition()
            else:
                scans[season] = position or source_selection.ScanPosition.for_staging(retries)

    def save_progress(*, retry):
        _remaining_budget()
        # Only a full pass owns the work's status. A calendar pass owns no
        # staging fields, and a gap repair advances only its own season cursor.
        if calendar:
            return
        if ready:
            next_check_at = db.now() + 86400
        else:
            next_check_at = int(time.time()) + retry_delay(row.get('release_date', ''))
        fields = {
            'retry_count': retries + 1 if retry else 0,
            'next_check_at': next_check_at,
        }
        if full_pass:
            fields['status'] = 'pending' if retry else 'live'
        positions = {} if full_pass else dict(stored)
        for season, pos in scans.items():
            if retry:
                positions[str(season)] = [pos.offset, pos.round]
            elif rotate_filtered:
                # The SQL gap includes excluded extras, so yield to other seasons.
                positions[str(season)] = [0, pos.round + 1]
            else:
                positions.pop(str(season), None)
        if positions or 'source_scans' in metadata:
            if positions:
                metadata['source_scans'] = positions
            else:
                metadata.pop('source_scans')
            fields['metadata'] = metadata
        db.update_staging_media(row['tmdb_id'], row['media_type'], **fields)

    if any(missing_strm.values()):
        proven, complete = gate_media(item, detail, cat, title, kind, missing_strm,
                                      episode_maps=maps, issues=issues, scans=scans, update_schedule=False)
    else:
        proven, complete = {}, True
    for season, nfo_eps in missing_nfo_only.items():
        if nfo_eps:
            proven[season] = set(proven.get(season, ())) | set(nfo_eps)
    # A pending refresh can also outlive just tvshow.nfo. Even with every
    # episode present, restore the missing file under the same publication lock.
    restore_show = calendar and ready and not has_work_nfo(directory, 'tv', row['tmdb_id'])
    if not any(proven.values()) and not restore_show:
        finished = season_complete()
        if (repairing or calendar) and any(missing.values()):
            complete = False
        save_progress(retry=not ready)
        return {'published': 0, 'partial': not complete, 'season_complete': finished,
                'reasons': sorted(issues), 'next_scan': scans.get(only_season)}
    created = []
    nfo_repaired = []
    pending_nfo_repaired = []
    added = 0
    write_seasons = {number for number, episodes in proven.items() if episodes}
    if restore_show:
        write_seasons.add(only_season)
    with playback_lease(), ExitStack() as locks:
        for season in sorted(write_seasons):
            _remaining_budget()
            locks.enter_context(file_lock(work_lock_name(cat, title, season), timeout=2))
        _remaining_budget()
        if directory.resolve() != directory or (repairing and not _partial_series_identity_matches(row, only_season)):
            raise ValueError('staging target changed')
        if restore_show and not all(
            _present_entry(episode_path(only_season, ep), cat, title, only_season, ep)
            for ep in targets[only_season]
        ):
            raise ValueError('season entries changed')
        existing_nfo = has_work_nfo(directory, row['media_type'], row['tmdb_id'])
        directory.mkdir(parents=True, exist_ok=True)
        if kind == 'movie':
            tm.gen_movie_nfo(str(directory), item, detail)
            path = directory / (title + '.strm')
            outcome = tm.add_pending_strm(str(path), cat, title, 0, 0)
            if outcome is tm.PendingWrite.REJECTED:
                raise ValueError('movie entry is already owned')
            added += int(outcome)
            db.save_strm_map(cat, title, 0, 0, str(path))
        else:
            if not existing_nfo:
                tm.gen_tv_nfo(str(directory), item, detail)
            for season, episodes in proven.items():
                if not episodes:
                    continue
                season_dir = directory / f'Season {season:02d}'
                if season_dir.is_symlink():
                    raise ValueError('season directory changed')
                season_dir.mkdir(exist_ok=True)
                season_detail = next(s for s in detail['seasons'] if s.get('season_number') == season)
                if not (season_dir / 'season.nfo').exists():
                    tm.gen_season_nfo(str(season_dir), item, detail, season_detail)
                for ep in sorted(episodes):
                    _remaining_budget()
                    path = tm.episode_strm_path(str(season_dir), tm.sanitize(tm.fmt_title(item)), season, ep)
                    if ep not in missing[season]:
                        raise ValueError('unrequested episode')
                    mapped_path = db.get_strm_path(cat, title, season, ep)
                    if mapped_path and Path(mapped_path) != Path(path):
                        complete = False
                        issues.add('entry_conflict')
                        continue
                    strm_already_valid = _present_strm(Path(path), cat, title, season, ep)
                    is_pending_entry = False
                    if strm_already_valid:
                        is_pending_entry = strm_manager.is_pending(strm_manager.read_strm(path))
                    else:
                        outcome = tm.add_pending_strm(path, cat, title, season, ep)
                        if outcome is tm.PendingWrite.REJECTED:
                            complete = False
                            issues.add('entry_conflict')
                            continue
                        added += int(outcome)
                        if outcome is tm.PendingWrite.CREATED:
                            created.append(ep)
                        db.save_strm_map(cat, title, season, ep, path)
                        is_pending_entry = True
                    info = maps[season][ep]
                    nfo_path = Path(path).with_suffix('.nfo')
                    if not _episode_nfo_present(nfo_path, season, ep):
                        tm.gen_episode_nfo(str(nfo_path), info.get('name'), season, ep, info)
                        if _episode_nfo_present(nfo_path, season, ep):
                            nfo_repaired.append(ep)
                            if is_pending_entry and ep not in created:
                                pending_nfo_repaired.append(ep)
                    if not _episode_nfo_present(nfo_path, season, ep):
                        complete = False
                        issues.add('episode_nfo_incomplete')
                    if info.get('still_path'):
                        tm.download_image(tm.IMG_BASE + '/w500' + info['still_path'], str(Path(path).with_suffix('')) + '-thumb.jpg')
        if not restore_show:
            tm.download_poster(str(directory), item, kind)
            tm.download_fanart(str(directory), item)
    covered = all(set(eps).issubset(proven.get(n, ())) for n, eps in missing.items())
    retry = not covered or not complete
    finished = season_complete()
    save_progress(retry=retry)
    if added:
        notify('media_published', '新片已入库', title, 'P2')
    return {'published': added, 'partial': retry, 'season_complete': finished,
            'created_episodes': created, 'nfo_repaired': nfo_repaired,
            'pending_nfo_repaired': pending_nfo_repaired,
            'reasons': sorted(issues), 'next_scan': scans.get(only_season)}


def _partial_series_identity_matches(row, season):
    """Verify the local work identity and at least one mapped season entry before backfill."""
    from quark_vod.application.cinema.catalog import has_work_nfo

    cat, title = row.get('cat'), row.get('title')
    if (not isinstance(cat, str) or not isinstance(title, str)
            or not cat or not title or Path(cat).name != cat or Path(title).name != title
            or cat in ('.', '..') or title in ('.', '..')):
        return False
    root = Path(config.CINEMA2_DIR).resolve()
    directory = root / cat / title
    season_dir = directory / f'Season {season:02d}'
    try:
        if (directory.resolve(strict=True) != directory or season_dir.is_symlink()
                or season_dir.resolve(strict=True) != season_dir or not season_dir.is_dir()):
            return False
        if not has_work_nfo(directory, 'tv', row['tmdb_id'], max_bytes=128 * 1024):
            return False
        season_nfo = season_dir / 'season.nfo'
        info = season_nfo.lstat()
        if (season_nfo.is_symlink() or not season_nfo.is_file() or info.st_size > 128 * 1024
                or ET.parse(season_nfo).getroot().findtext('seasonnumber') != str(season)):
            return False
    except (OSError, ValueError, ET.ParseError, RuntimeError, KeyError):
        return False

    mapped = db._conn().execute(
        "SELECT episode,strm_path FROM strm_map WHERE cat=? AND title=? AND season=? "
        "AND variant='' AND episode>0 ORDER BY episode",
        (cat, title, season)).fetchall()
    for entry in mapped:
        path = Path(entry['strm_path'])
        try:
            if (path.is_symlink() or path.resolve(strict=True) != path
                    or path.parent != season_dir or not path.is_file() or path.stat().st_size > 16384):
                continue
            content = strm_manager.read_strm(path)
            if strm_manager.is_pending(content):
                params = strm_manager.parse_pending_params(content)
                if (params and params.get('cat') == cat and params.get('title') == title
                        and params.get('season') == season and params.get('episode') == entry['episode']
                        and params.get('variant', '') == ''):
                    return True
            elif strm_manager.is_live(content):
                done = db.find_done_transfer(cat, title, season, entry['episode'])
                remote = strm_manager.parse_live_remote_path(content)
                if done and remote and config.write_path(remote) == config.write_path(done['remote_path']):
                    return True
        except (OSError, ValueError, RuntimeError):
            continue
    return False


def run_staging(limit=None, *, job_deadline=None):
    """Share a monotonic budget across selection, TMDB, searches and exact-file probes."""
    previous = getattr(_request_context, 'deadline', None)
    started = time.monotonic()
    remaining = (job_deadline - started if job_deadline is not None else
                 config._number('VOD_AUTOMATION_TIMEOUT_SECONDS', 10800, 1, 86400))
    cutoff = started + min(STAGING_BUDGET_SECONDS, remaining / 6)
    if previous is not None:
        cutoff = min(cutoff, previous)
    _request_context.deadline = cutoff
    try:
        return _run_staging(limit, cutoff)
    finally:
        _request_context.deadline = previous


def _run_staging(limit, deadline):
    stats = {'checked': 0, 'published': 0, 'errors': 0, 'error_counts': {},
             'backfill_checked': 0, 'backfill_published': 0, 'discovery_checked': 0,
             'deferred_unreleased': 0}
    if limit is not None and limit <= 0:
        return stats
    if deadline - time.monotonic() < .05:
        return dict(stats, partial=True, budget_exhausted=True)
    now = int(time.time())
    if limit is None:
        due = db.count_due_staging_media(now)
        limit = min(60, 20 + (due - 20) // 8) if due > 40 else 20
        stats.update(due_count=due, limit=limit)
    partial = db.partial_finished_series(now, min(5, limit))
    pending = db.list_due_staging_media(now, limit - len(partial))
    queue = [(row, row['partial_season']) for row in partial]
    queue.extend((row, None) for row in pending)
    for index, (row, only_season) in enumerate(queue):
        try:
            _remaining_budget()
            stats['checked'] += 1
            stats['backfill_checked' if only_season is not None else 'discovery_checked'] += 1
            if only_season is not None and not _partial_series_identity_matches(row, only_season):
                raise ValueError('local backfill identity unconfirmed')
            _remaining_budget()
            result = publish_staged(row, only_season=only_season)
            if result.get('deferred_unreleased'):
                stats['deferred_unreleased'] += 1
                continue
            stats['published'] += result['published']
            if only_season is not None:
                stats['backfill_published'] += result['published']
            if result['partial']:
                _remaining_budget()
                _record_issue(stats, result)
        except Exception as exc:
            if deadline - time.monotonic() < .05:
                stats.update(partial=True, budget_exhausted=True, remaining=len(queue) - index)
                break
            _record_issue(stats, {'reasons': [_failure_kind(exc)]})
            db.defer_failed_staging(row, int(time.time()) + 86400)
    return stats


def retire_ghosts(limit=20):
    """Retire only complete three-layer no-source evidence, keeping exact rollback files."""
    from quark_vod.integrations.hometheater import daily_update_and_prune as daily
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
        paths = sorted(folder.rglob('*.strm'))
        if not paths or len(paths) > 500:
            stats['unknown'] += 1
            continue
        targets = {}
        safe = True
        live = False
        snapshot = {}
        for path in paths:
            if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
                safe = False
                break
            text = path.read_text().strip()
            parsed = urllib.parse.urlsplit(text)
            params = strm_manager.parse_pending_params(text)
            if strm_manager.is_live(text):
                live = True
                safe = False
                break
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
                safe = False
                break
            snapshot[path] = text
            targets.setdefault(params['season'], []).append(params['episode'])
        if not safe:
            stats['protected' if live else 'unknown'] += 1
            continue
        nfo = folder / ('movie.nfo' if 0 in targets else 'tvshow.nfo')
        if not nfo.is_file() or nfo.is_symlink():
            stats['unknown'] += 1
            continue
        node = ET.parse(nfo).getroot()
        tmdb_id = node.findtext('tmdbid')
        if not str(tmdb_id or '').isdigit():
            stats['unknown'] += 1
            continue
        proofs = [source_evidence(folder.parent.name, folder.name, s, sorted(set(eps)), require_matrix=True)
                  for s, eps in targets.items()]
        if not proofs or not all(p['no_source'] for p in proofs):
            stats['unknown'] += 1
            continue
        with maintenance_window():
            protected = daily.get_protected_titles()
            if daily.title_protected(folder.name, protected, folder.parent.name):
                stats['protected'] += 1
                continue
            con = db._conn()
            if con.execute("""
                SELECT 1 FROM transfers WHERE cat=? AND title=? AND (
                    status IN ('done','pending','searching','found') OR save_file_fid IS NOT NULL
                    OR qv_pending_save(status,save_started_at,save_target,save_task_id,save_file_fid)
                ) LIMIT 1
            """, (folder.parent.name, folder.name)).fetchone():
                stats['protected'] += 1
                continue
            # Recheck STRM contents while no playback/add writer can change the directory.
            if (set(folder.rglob('*.strm')) != set(paths)
                    or any(p.is_symlink() or p.read_text().strip() != snapshot[p] for p in paths)):
                raise Busy('media changed during source audit')
            kind = 'movie' if 0 in targets else 'tv'
            db.upsert_staging_media(tmdb_id, folder.parent.name, folder.name, node.findtext('year') or '',
                kind, status='pending', metadata={'archive': str(folder), 'needs_tmdb_refresh': True},
                next_check_at=int(time.time()) + 86400)
            archive = Path(config.DATA_DIR) / 'staging_archive'
            archive.mkdir(exist_ok=True)
            destination = archive / (kind + '-' + str(tmdb_id) + '-' + str(time.time_ns()))
            folder.rename(destination)
            try:
                db.remove_strm_maps_below(str(folder))
            except Exception:
                destination.rename(folder)
                raise
            db.update_staging_media(tmdb_id, kind, metadata={'archive': str(destination), 'needs_tmdb_refresh': True})
            stats['retired'] += 1
        cursor_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = cursor_file.with_suffix('.tmp')
        temporary.write_text(json.dumps({'after': str(folder)}))
        temporary.replace(cursor_file)
    return stats


def _mark_refresh_pending(row):
    db.mark_airing_refresh_pending(row['tmdb_id'], row['season'])
    row['refresh_pending'] = 1


def _set_delivery(row, attempted_at, **fields):
    """Advance the local snapshot only after the calendar accepts this attempt."""
    db.update_airing_delivery(
        row['tmdb_id'], row['season'], attempted_at=attempted_at, revision=row['revision'], **fields,
    )
    row.update(fields)


def _refresh_airing(row, attempted_at):
    refresh_series(row['tmdb_id'], row['title'], row['cat'])
    _set_delivery(row, attempted_at, refresh_pending=None)


def _deliver_airing(row, attempted_at, *, resolve_playback):
    """Notify the published directory, then check live consent just before preheating."""
    if row.get('refresh_pending'):
        _refresh_airing(row, attempted_at)
    episode = row.get('preheat_episode')
    if episode is None:
        return

    # A queued worker may outlive the caller. Capture immutable coordinates
    # and always query through the executing thread's own connection.
    attempt = (row['tmdb_id'], row['season'], row['revision'], attempted_at)

    def current_attempt():
        return db._conn().execute("""
            SELECT is_user_watching, next_air_date, preheat_episode, refresh_pending
            FROM airing_calendar
            WHERE tmdb_id=? AND season=? AND revision=? AND last_attempt_at=?
        """, attempt).fetchone()

    def pending(live):
        return (live is not None and live['preheat_episode'] == episode
                and not live['refresh_pending'] and live['next_air_date'] != '9999-12-31')

    def authorize():
        live = current_attempt()
        return pending(live) and live['is_user_watching'] == 1

    live = current_attempt()
    if not pending(live):
        return
    if live['is_user_watching'] == 1:
        if type(episode) is not int or not 0 < episode <= 10000:
            raise ValueError('invalid preheat episode')
        work = Work(row['cat'], row['title'], row['season'], episode)
        try:
            resolve_playback(work, authorize=authorize)
        except PlaybackUnavailable as exc:
            if exc.code != SUBSCRIPTION_CHANGED:
                raise
            if current_attempt() is None:
                raise db.AiringAttemptChanged("airing calendar changed") from exc
            return
    _set_delivery(row, attempted_at, preheat_episode=None)


def _record_issue(stats, result):
    stats['errors'] += 1
    reasons = sorted(set(result.get('reasons') or ['source_incomplete']))
    for reason in reasons:
        counts = stats['error_counts']
        counts[reason] = counts.get(reason, 0) + 1
    return reasons[0]


def _failure_kind(exc):
    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
        return 'upstream_unavailable'
    if isinstance(exc, Busy):
        return 'resource_busy'
    if isinstance(exc, (KeyError, TypeError, ValueError)):
        return 'metadata_invalid'
    return 'operation_failed'


def chase_incomplete(result):
    """Artwork has an independent counter domain but contributes to the run status."""
    art = result.get("artwork")
    if result.get("partial") or result.get("errors"):
        return True
    if art is None:
        return False
    return art.get("errors", 0) > 0 or art.get("status") not in ("complete", "skipped")


def airing_chase(limit=20):
    from quark_vod.application.playback.coordinator import Playback

    with Playback() as playback:
        return _chase(limit, playback.resolve_playback)


def _chase(limit, resolve_playback):
    from quark_vod.integrations.hometheater import tmdb_populate as tm
    from quark_vod.application.cinema.library import LibraryMediaMissing

    stats = {'checked': 0, 'added': 0, 'errors': 0, 'error_counts': {}}
    artwork = {}
    today = dt.date.today().isoformat()
    for row in db.list_airing_calendar(due_before=today, limit=limit, fair=True):
        stats['checked'] += 1
        attempted_at = None
        try:
            attempted_at = db.record_airing_attempt(row)
            metadata = row.get('metadata') or {}
            if row.get('refresh_pending'):
                try:
                    _refresh_airing(row, attempted_at)
                except LibraryMediaMissing:
                    # Keep the pending flag. Only publication can restore local entries.
                    pass
            key = tm.read_tmdb_key()
            detail = tm.tmdb_object(f"https://api.themoviedb.org/3/tv/{row['tmdb_id']}?api_key={key}&language=zh-CN&append_to_response=alternative_titles,translations", 'seasons')
            latest = max(int(s.get('season_number') or 0) for s in detail['seasons'])
            if not any(s.get('season_number') == row['season'] for s in detail['seasons']):
                raise ValueError('current season missing from metadata')
            item = metadata['item']
            if item.get('id') != row['tmdb_id'] or detail.get('id', row['tmdb_id']) != row['tmdb_id']:
                raise ValueError('mismatched airing identity')
            stage(item, detail, row['cat'], row['title'], 'series', preserve_progress=True)
            staged = {'tmdb_id': row['tmdb_id'], 'cat': row['cat'], 'title': row['title'],
                      'media_type': 'tv', 'calendar': True, 'metadata': {'item': item, 'detail': detail},
                      'scan': source_selection.ScanPosition.resume(row)}
            watched = (row.get('is_user_watching') and latest == row['season']
                       and variety.is_variety(detail, row['cat']))
            staged.update(watch_programme=watched,
                          variety_follow=metadata.get('variety_follow', 'main'))
            result = publish_staged(staged, only_season=row['season'])
            # Reconciliation can itself lose the subscription or fail. Record
            # successful disk writes before starting that independent phase.
            if result['published'] or result.get('nfo_repaired'):
                _mark_refresh_pending(row)
            if staged.get('artwork'):
                artwork[f"{row['tmdb_id']}:{row['season']}"] = staged['artwork']
            if variety.is_variety(detail, row['cat']) and row.get('is_user_watching'):
                reconciliation = programme_updates.reconcile(row, attempted_at, detail)
                stats['added'] += reconciliation['added']
                if reconciliation.get('delivery'):
                    _mark_refresh_pending(row)
                result['programme_reconciled'] = reconciliation
            if 'observed' in staged:
                observed = staged['observed']
                metadata = dict(metadata, programme_status=observed['status'])
                if observed['status'] in {'ok', 'partial'}:
                    metadata.update(
                        programme_checked_at=db.now(),
                        programme_tracked=[v for v in observed['pending']
                                           if variety.follows(v['kind'], staged['variety_follow'])],
                    )
            stats['added'] += result['published']
            preheat_targets = result.get('created_episodes') or result.get('pending_nfo_repaired')
            if preheat_targets and row.get('is_user_watching'):
                episode = max(row.get('preheat_episode') or 0, max(preheat_targets))
                _set_delivery(row, attempted_at, preheat_episode=episode)
            if row.get('refresh_pending') or row.get('preheat_episode'):
                _deliver_airing(row, attempted_at, resolve_playback=resolve_playback)
            if result.get('partial'):
                reason = _record_issue(stats, result)
                season_queue.defer_source(db._conn(), row, reason, attempted_at, db.now(),
                                          scan=result.get('next_scan'))
                continue
            terminal = detail.get('status') in {'Ended','Canceled'} or latest > row['season']
            if terminal:
                if result.get('season_complete') is not True:
                    stats['errors'] += 1
                    stats['error_counts']['season_incomplete'] = stats['error_counts'].get('season_incomplete',0)+1
                    continue
                if latest > row['season']:
                    seed_calendar(item, detail, row['cat'], row['title'])
                db.update_airing_calendar(row['tmdb_id'],row['season'],next_air_date='9999-12-31',
                    attempted_at=attempted_at, revision=row['revision'], metadata=dict(metadata, item=item, detail=detail))
                continue
            next_ep = detail.get('next_episode_to_air') or {}
            next_date = (next_ep.get('air_date') if next_ep.get('season_number', row['season']) == row['season']
                         else None)
            if watched:
                # Stay eligible for the other scheduled runs today, including after midnight.
                next_date = today
            db.update_airing_calendar(row['tmdb_id'], row['season'],
                next_air_date=next_date or (dt.date.today() + dt.timedelta(days=1)).isoformat(),
                attempted_at=attempted_at, revision=row['revision'], metadata=dict(metadata, item=item, detail=detail))
        except db.AiringAttemptChanged:
            # The new subscription/attempt retains its own delivery and schedule.
            continue
        except Exception as exc:
            reason = _record_issue(stats, {'reasons': [_failure_kind(exc)]})
            # A shared upstream outage should rotate normally on the next run.
            # Backoff is reserved for a scoped source or identity result that
            # can be retried without re-probing every calendar row at once.
            if attempted_at is not None and reason not in {'upstream_unavailable', 'resource_busy'}:
                season_queue.defer_source(db._conn(), row, reason, attempted_at, db.now())
    if artwork and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED:
        stats['artwork'] = episode_artwork.run(cached=artwork, max_images=12, seconds=40)
    stats['partial'] = chase_incomplete(stats)
    if stats['partial']:
        notify('airing_partial', '追更有未确认条目', '本轮追更或补图未完成，请查看任务中心的阶段诊断。')
    return stats


def _upgrade_file_quality(name, size, media_type, *, meta=None):
    """Score exact file labels and size; never promote a share-title hint."""
    import re
    from quark_vod.engine.quality.quality import parse_media_tags, quality_hint
    if not name or not size or int(size) <= 0:
        return None
    tags = parse_media_tags(name, size, media_type, meta=meta)
    if meta:
        from quark_vod.engine.quality.quality import video_quality_hint
        tags["level"] = video_quality_hint(meta)["level"]
    else:
        tags["level"] = quality_hint(name)["level"]
    # Core V2 already rewards dual audio/effects; distinguish explicit HDR10+.
    tags['score'] += 8 if re.search(r'(?i)HDR[ ._-]*10\+', name) else 0
    return tags


def _old_upgrade_quality(row):
    """Only the completed exact file, tied to this audit source, proves old HD."""
    from quark_vod.infrastructure.drives.catalogue import canonical_share
    if row['check_status'] not in ('valid_hd', 'selected_file'):
        return None
    variant = dict(row).get('variant', '')
    current = db.find_done_transfer(row['cat'], row['title'], row['season'], row['episode'], variant=variant)
    if not current or pending_save(current):
        return None
    source = canonical_share(current['share_url'] or '')
    if not source or source != canonical_share(row['best_share_url'] or ''):
        return None
    name = Path(current['remote_path'] or '').name
    tags = _upgrade_file_quality(name, current['file_size'], 'tv' if row['episode'] else 'movie')
    return tags if tags and tags['level'] == 'hd' and 0 < tags['resolution'] < 2160 else None


def quality_upgrade(limit=10):
    """Replace protected, proven HD only with a higher-scored compatible 4K file."""
    from quark_vod.engine.transfer.transfer import TransferService
    from quark_vod.infrastructure.drives.runtime import operation
    from quark_vod.integrations.hometheater import daily_update_and_prune as daily
    from quark_vod.application.cinema.gateway import replace_source
    from quark_vod.engine.quality.quality import matches_variant
    stats = {'checked': 0, 'upgraded': 0, 'deferred': 0}
    with maintenance_window():
        protected = daily.get_protected_titles()
    if limit <= 0:
        return stats
    try:
        with job_store.locked() as directory:
            state = job_store.read_json(directory, 'quality-upgrade-cursor.json') or {}
            cursor = state.get('after_id', 0)
            if type(cursor) is not int or not 0 <= cursor < 2**63:
                raise ValueError('invalid upgrade cursor')
    except (job_store.AutomationError, AttributeError, ValueError):
        return {**stats, 'errors': 1, 'partial': True}
    rows = db.upgrade_candidates(cursor, max(500, limit))
    for row in rows:
        if stats['checked'] >= limit:
            break
        cursor = row['saved_id']
        if not daily.title_protected(row['title'], protected, row['cat']):
            continue
        stats['checked'] += 1
        try:
            if row['season'] > 0:
                from quark_vod.application.automation import season_preferences
                pref = season_preferences.get_season_preference(
                    row['cat'], row['title'], row['season'], variant=dict(row).get('variant', ''))
                if (pref and pref.get('source') in ('manual', 'replace')
                        and pref.get('preferred_tier') not in ('', 'unknown', '4k')):
                    stats['deferred'] += 1
                    continue
            old_quality = _old_upgrade_quality(row)
            if not old_quality:
                stats['deferred'] += 1
                continue
            search_title, aliases = strm_manager.library_search_identity(
                row['cat'], row['title'], row['season'])
            report = search.search_report(
                search_title, aliases=aliases, season=row['season'],
                episode=row['episode'], use_cache=False)
            if not search.report_has_high_score(
                    report, search_title, aliases=aliases, season=row['season'],
                    episode=row['episode']):
                report = search.search_report_with_deep(
                    search_title, aliases=aliases, season=row['season'],
                    episode=row['episode'], use_cache=False, first_report=report)
            if report['partial']:
                stats['deferred'] += 1
                continue
            candidates = search.rank_candidates(
                report['results'], search_title, row['season'], row['episode'], row['cat'],
                aliases=aliases)
            variant = dict(row).get('variant', '')
            best = None
            attempted = set()

            def inspect_upgrade_candidates(proposals):
                nonlocal best
                for proposed in proposals[:8]:
                    if proposed.share_url == row['best_share_url'] or proposed.share_url in attempted:
                        continue
                    attempted.add(proposed.share_url)
                    try:
                        service = TransferService.for_share(proposed.share_url, OpenListClient(),
                                                   capability='inspect')
                        with operation(service):
                            token, pwd, roots = service.resolve_share(proposed.share_url)
                            files = service.share_files(
                                token, pwd, roots,
                                season=row['season'] if row['episode'] else None)
                            context = strm_manager.library_work_context(
                                row['cat'], row['title'], row['season'], row['episode'],
                                variant=variant)
                            selected = service.select_share_video(
                                files, search_title, row['season'], row['episode'],
                                aliases=aliases, variant=variant, work_context=context,
                                share_title=proposed.name, share_url=proposed.share_url)
                            if not selected:
                                continue
                            exact = selected.get('share') or {}
                            name = exact.get('file_name') or selected.get('name', '')
                            size = exact.get('size') or selected.get('size') or 0
                            fid = str(exact.get('fid') or '')
                            quality = _upgrade_file_quality(
                                name, size, 'tv' if row['episode'] else 'movie', meta=exact)
                            if (not fid or not quality or quality['level'] != '4k'
                                    or not matches_variant(quality, variant)
                                    or quality['dv_requires_support'] and variant in ('', 'sdr')
                                    or quality['score'] <= old_quality['score']):
                                continue
                            if best is None or quality['score'] > best[0]:
                                from quark_vod.engine.matching.selection_snapshot import capture
                                work = {"item": {"cat": row["cat"]}, "folder": row["title"],
                                        "season": row["season"], "episode": row["episode"],
                                        "variant": variant}
                                preview = capture(work, context, proposed, exact)
                                best = (quality['score'], proposed, fid, preview)
                    except Exception:
                        continue

            inspect_upgrade_candidates(candidates)
            if best is None and not report.get('deep_triggered') and search.deep_search_allowed(report):
                deep_report = search.search_report_with_deep(
                    search_title, aliases=aliases, season=row['season'],
                    episode=row['episode'], use_cache=False, first_report=report, force=True)
                deep_candidates = search.rank_candidates(
                    deep_report['results'], search_title, row['season'], row['episode'],
                    row['cat'], aliases=aliases)
                inspect_upgrade_candidates(deep_candidates)
            if best:
                _, candidate, selected_fid, preview = best
                result = replace_source(row['cat'], row['title'], row['season'], row['episode'],
                                        candidate, reason='quality_upgrade', variant=variant,
                                        selected_fid=selected_fid, selection=preview)
                if result.get('ok') and result.get('state') == 'ready':
                    stats['upgraded'] += 1
                    notify('quality_upgraded', '画质已升级', row['title'] + ' 已换用更高综合分的 4K 片源。', 'P2')
                else:
                    stats['deferred'] += 1
        except Exception:
            stats['deferred'] += 1
    if rows:
        try:
            with job_store.locked() as directory:
                job_store.write_json(directory, 'quality-upgrade-cursor.json',
                                    {'after_id': cursor})
        except job_store.AutomationError:
            stats.update(errors=1, partial=True)
    return stats


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('task', choices=AUTOMATION_TASKS)
    args = parser.parse_args()
    try:
        with file_lock('automation:' + args.task):
            if args.task == 'digest':
                with private.directory(config.DATA_DIR) as directory:
                    report = job_store.read_daily_report(directory) if directory is not None else {}
                text = json.dumps(report or {"status": "no_report"}, ensure_ascii=False)
                result = notify('daily_digest', '影院调度日报', text[:1500])
            else:
                result = {'staging': run_staging, 'ghosts': retire_ghosts,
                          'airing': airing_chase, 'upgrade': quality_upgrade}[args.task]()
            if args.task == 'upgrade':
                from quark_vod.application.automation.automation_events import emit
                emit({'stage': 'result', 'result': {
                    'status': 'partial' if result.get('partial') else 'complete',
                    'count': result['checked'], 'changed': result['upgraded'],
                    'skipped': result['deferred'], 'failed': result.get('errors', 0)}})
            if result.get('errors') or result.get('partial'):
                notify('automation_partial', '影院调度未完成', args.task + ' 有条目未确认，将在下一轮重试。')
            print(json.dumps(result, ensure_ascii=False))
            return int(bool(result.get('errors') or result.get('partial')))
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
