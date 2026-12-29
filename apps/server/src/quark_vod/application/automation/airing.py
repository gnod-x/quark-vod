"""Claim a due calendar attempt, publish local entries and deliver refresh/preheat."""

import datetime as dt
from functools import partial

from quark_vod.application.automation import episode_artwork, programme_updates, staging
from quark_vod.application.automation.dependencies import AutomationDeps
from quark_vod.application.automation.diagnostics import _failure_kind, _record_issue
from quark_vod.domain.identity import Work
from quark_vod.domain.playback import PlaybackUnavailable, SUBSCRIPTION_CHANGED
from quark_vod.engine.matching import source_selection, variety
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.season_queue_queries import defer_source


def _mark_refresh_pending(row):
    db.mark_airing_refresh_pending(row['tmdb_id'], row['season'])
    row['refresh_pending'] = 1


def _set_delivery(row, attempted_at, **fields):
    """Advance the local snapshot only after the calendar accepts this attempt."""
    db.update_airing_delivery(
        row['tmdb_id'], row['season'], attempted_at=attempted_at, revision=row['revision'], **fields,
    )
    row.update(fields)


def _refresh_airing(row, attempted_at, *, deps=None):
    db.require_airing_attempt(row['tmdb_id'], row['season'], row['revision'], attempted_at)
    (deps or AutomationDeps()).refresh_series(row['tmdb_id'], row['title'], row['cat'])
    _set_delivery(row, attempted_at, refresh_pending=None)


def _deliver_airing(row, attempted_at, *, resolve_playback=None, deps=None):
    """Notify the published directory, then check live consent just before preheating."""
    deps = deps or AutomationDeps()
    if row.get('refresh_pending'):
        refresh = deps.refresh_airing or partial(_refresh_airing, deps=deps)
        refresh(row, attempted_at)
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
            if resolve_playback is None:
                from quark_vod.application.playback.coordinator import Playback
                with Playback() as playback:
                    playback.resolve_playback(work, authorize=authorize)
            else:
                resolve_playback(work, authorize=authorize)
        except PlaybackUnavailable as exc:
            if exc.code != SUBSCRIPTION_CHANGED:
                raise
            if current_attempt() is None:
                raise db.AiringAttemptChanged("airing calendar changed") from exc
            return
    _set_delivery(row, attempted_at, preheat_episode=None)


def chase_incomplete(result):
    """Artwork has an independent counter domain but contributes to the run status."""
    art = result.get("artwork")
    if result.get("partial") or result.get("errors"):
        return True
    if art is None:
        return False
    return art.get("errors", 0) > 0 or art.get("status") not in ("complete", "skipped")


def _advance_schedule(row, attempted_at, date, metadata):
    advanced = db.update_airing_calendar(
        row['tmdb_id'], row['season'], next_air_date=date, attempted_at=attempted_at,
        revision=row['revision'], metadata=metadata,
    )
    if not advanced:
        # A newer revision owns its schedule. A still-current attempt with
        # pending delivery must remain visible as an incomplete run.
        db.require_airing_attempt(row['tmdb_id'], row['season'], row['revision'], attempted_at)
        raise RuntimeError('airing delivery not complete')


def _publish_airing(row, attempted_at, deps):
    from quark_vod.integrations.hometheater import tmdb_populate as tm
    from quark_vod.application.cinema.library import LibraryMediaMissing

    refresh = deps.refresh_airing or partial(_refresh_airing, deps=deps)
    metadata = row.get('metadata') or {}
    if row.get('refresh_pending'):
        try:
            refresh(row, attempted_at)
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
    (deps.stage or staging.stage)(item, detail, row['cat'], row['title'], 'series', preserve_progress=True)
    staged = {'tmdb_id': row['tmdb_id'], 'cat': row['cat'], 'title': row['title'],
              'media_type': 'tv', 'calendar': True, 'metadata': {'item': item, 'detail': detail},
              'airing_attempt': (row['tmdb_id'], row['season'], row['revision'], attempted_at),
              'scan': source_selection.ScanPosition.resume(row)}
    watched = (row.get('is_user_watching') and latest == row['season']
               and variety.is_variety(detail, row['cat']))
    staged.update(watch_programme=watched,
                  variety_follow=metadata.get('variety_follow', 'main'))
    publish = deps.publish_staged or partial(staging.publish_staged, deps=deps)
    result = publish(staged, only_season=row['season'])
    return staged, result, latest


def _reconcile_airing(row, staged, result, stats, artwork):
    metadata = row.get('metadata') or {}
    detail = staged['metadata']['detail']
    attempted_at = staged['airing_attempt'][-1]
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
    return metadata


def _chase(limit=20, resolve_playback=None, *, deps=None):
    deps = deps or AutomationDeps()
    if resolve_playback is None:
        from quark_vod.application.playback.coordinator import Playback
        with Playback() as playback:
            return _chase(limit, playback.resolve_playback, deps=deps)

    stats = {'checked': 0, 'added': 0, 'errors': 0, 'error_counts': {}}
    artwork = {}
    today = dt.date.today().isoformat()
    for row in db.list_airing_calendar(due_before=today, limit=limit, fair=True):
        stats['checked'] += 1
        attempted_at = None
        try:
            attempted_at = db.record_airing_attempt(row)
            staged, result, latest = _publish_airing(row, attempted_at, deps)
            item, detail = staged['metadata']['item'], staged['metadata']['detail']
            metadata = _reconcile_airing(row, staged, result, stats, artwork)
            if row.get('refresh_pending') or row.get('preheat_episode'):
                deliver = deps.deliver_airing or partial(_deliver_airing, deps=deps)
                deliver(row, attempted_at, resolve_playback=resolve_playback)
            if result.get('partial'):
                reason = _record_issue(stats, result)
                defer_source(db._conn(), row, reason, attempted_at, db.now(),
                             scan=result.get('next_scan'))
                continue
            terminal = detail.get('status') in {'Ended','Canceled'} or latest > row['season']
            if terminal:
                if result.get('season_complete') is not True:
                    stats['errors'] += 1
                    stats['error_counts']['season_incomplete'] = stats['error_counts'].get('season_incomplete',0)+1
                    continue
                if latest > row['season']:
                    db.require_airing_attempt(*staged['airing_attempt'])
                    (deps.seed_calendar or staging.seed_calendar)(item, detail, row['cat'], row['title'])
                _advance_schedule(row, attempted_at, '9999-12-31', dict(metadata, item=item, detail=detail))
                continue
            next_ep = detail.get('next_episode_to_air') or {}
            next_date = (next_ep.get('air_date') if next_ep.get('season_number', row['season']) == row['season']
                         else None)
            if staged['watch_programme']:
                # Stay eligible for the other scheduled runs today, including after midnight.
                next_date = today
            _advance_schedule(row, attempted_at, next_date or (dt.date.today() + dt.timedelta(days=1)).isoformat(),
                              dict(metadata, item=item, detail=detail))
        except db.AiringAttemptChanged:
            # The new subscription/attempt retains its own delivery and schedule.
            continue
        except Exception as exc:
            reason = _record_issue(stats, {'reasons': [_failure_kind(exc)]})
            # A shared upstream outage should rotate normally on the next run.
            # Backoff is reserved for a scoped source or identity result that
            # can be retried without re-probing every calendar row at once.
            if attempted_at is not None and reason not in {'upstream_unavailable', 'resource_busy'}:
                defer_source(db._conn(), row, reason, attempted_at, db.now())
    if artwork and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED:
        stats['artwork'] = episode_artwork.run(cached=artwork, max_images=12, seconds=40)
    stats['partial'] = chase_incomplete(stats)
    if stats['partial']:
        deps.notify('airing_partial', '追更有未确认条目', '本轮追更或补图未完成，请查看任务中心的阶段诊断。')
    return stats
