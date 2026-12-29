"""Discovery, exact episode publication and the bounded staging queue."""

import datetime as dt
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from quark_vod.application.automation.dependencies import AutomationDeps
from quark_vod.application.automation.source_evidence import source_evidence
from quark_vod.application.automation.diagnostics import _failure_kind, _record_issue
from quark_vod.domain.identity import aliases_from_detail, protection_key
from quark_vod.engine.matching import source_selection, variety
import quark_vod.domain.season_coverage as programme_labels
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import playback_lease, work_lock_name
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.infrastructure.library import protection
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.integrations.strm import strm_manager


STAGING_RETRY_MAX = 2**31 - 1


def retry_delay(release_date, retries=0, today=None):
    """Recheck by release age, capped at seven days for all retry counts."""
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
    try:
        if db.has_scoped_watch_interest(cat, title, tmdb_id):
            return True
        if not config.VOD_JELLYFIN_ENABLED or not Path(config.JELLYFIN2_DB).is_file():
            return False
        core, _ = protection_key(title)
        titles = set()
        for item_type, name, series_name in protection.jellyfin_viewing_items(config.JELLYFIN2_DB, series_only=True):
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
               scans=None, update_schedule=True, deps=None):
    """Return only proven episode identities, after persisting the incubation row."""
    deps = deps or AutomationDeps()
    inspect = deps.source_evidence or partial(source_evidence, deps=deps)
    staged = (deps.stage or stage)(item, detail, cat, title, kind, preserve_progress=True)
    # Daily discovery enters here directly. Calendar and repair callers own
    # their schedules and must not be deferred by the discovery policy.
    if update_schedule and staged["status"] == "pending" and _defer_unreleased(staged, deps=deps):
        return {}, True
    aliases = aliases_from_detail(detail)
    found = {}
    complete = True
    for season, episodes in targets.items():
        deadline = getattr(_request_context, 'deadline', None)
        if deadline is not None and deps.clock.monotonic() >= deadline:
            complete = False
            break
        if not episodes:
            found[season] = set()
            continue
        table = source_selection.episode_table((episode_maps or {}).get(season, {}).values(), season)
        scan = scans.get(season) if scans is not None else None
        evidence = inspect(
            cat, title, season, episodes, aliases, table=table, tmdb_id=item['id'],
            scan=scan or source_selection.ScanPosition(),
        )
        if scans is not None and 'next_scan' in evidence:
            scans[season] = evidence['next_scan']
        if issues is not None and not set(episodes).issubset(evidence['found']):
            issues.update(evidence.get('reasons') or ['source_incomplete'])
        found[season] = set(evidence['found'])
        complete = complete and (evidence['complete'] or set(episodes).issubset(found[season]))
    deps.remaining_budget()
    if update_schedule:
        db.update_staging_media(item['id'], 'movie' if kind == 'movie' else 'tv',
                                next_check_at=int(deps.clock.time()) + retry_delay(staged["release_date"]))
    if kind != 'movie' and any(found.values()):
        (deps.seed_calendar or seed_calendar)(item, detail, cat, title)
    return found, complete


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


def _defer_unreleased(row, *, deps=None, **learned):
    deps = deps or AutomationDeps()
    now = int(deps.clock.time())
    until = _future_release_defer_until({**row, **learned}, now)
    if until is None:
        return None
    # Repeated discovery must not push an already scheduled recheck into the future.
    if row.get("next_check_at", 0) > now:
        until = min(row["next_check_at"], until)
    deps.remaining_budget()
    db.update_staging_media(row["tmdb_id"], row["media_type"], next_check_at=until, **learned)
    return {
        "published": 0, "partial": False, "deferred_unreleased": True,
        "season_complete": False, "reasons": [],
    }


@dataclass(frozen=True)
class _Work:
    row: dict
    season: int | None
    metadata: dict
    directory: Path
    kind: str
    deps: AutomationDeps

    @property
    def item(self):
        return self.metadata['item']

    @property
    def detail(self):
        return self.metadata['detail']

    @property
    def calendar(self):
        return bool(self.row.get('calendar'))

    @property
    def repairing(self):
        return 'partial_season' in self.row

    @property
    def full_pass(self):
        return not self.calendar and self.season is None and not self.repairing

    def episode_path(self, number, ep):
        season_dir = self.directory / f'Season {number:02d}'
        if season_dir.is_symlink():
            raise ValueError('season directory changed')
        return Path(tm.episode_strm_path(str(season_dir), tm.sanitize(tm.fmt_title(self.item)), number, ep))


def _check_airing_attempt(row):
    if attempt := row.get('airing_attempt'):
        db.require_airing_attempt(*attempt)


def _load_work(row, only_season, deps):
    repairing = 'partial_season' in row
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
    return _Work(row, only_season, metadata, directory, kind, deps)


@dataclass
class _Targets:
    maps: dict
    episodes: dict
    finished: set
    filtered: set

    def entries_present(self, work):
        season = work.season
        return all(work.deps.present_entry(work.episode_path(season, ep), work.row['cat'],
                                           work.row['title'], season, ep)
                   for ep in self.episodes[season])


def _season_targets(work, max_episodes):
    row, only_season = work.row, work.season
    item, detail, kind = work.item, work.detail, work.kind
    cat, title = row['cat'], row['title']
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
    if work.calendar and only_season in maps:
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
    return _Targets(maps, targets, finished_seasons, filtered_gaps)


@dataclass
class _Gaps:
    strm: dict
    nfo: dict
    missing: dict
    ready: bool


def _find_gaps(work, targets):
    if work.repairing and work.season not in targets.finished:
        raise ValueError('finished season is not fully confirmed as aired')
    cat, title = work.row['cat'], work.row['title']
    strm = {}
    nfo = {}
    for season, episodes in targets.episodes.items():
        strm[season] = [ep for ep in episodes if not season or not work.deps.present_strm(
            work.episode_path(season, ep), cat, title, season, ep)]
        nfo[season] = [ep for ep in episodes if season and work.deps.present_strm(
            work.episode_path(season, ep), cat, title, season, ep)
            and not work.deps.episode_nfo_present(work.episode_path(season, ep).with_suffix('.nfo'), season, ep)]
    missing = {n: sorted(set(strm[n]) | set(nfo[n])) for n in targets.episodes}
    ready = any(targets.episodes.values()) and not any(missing.values())
    return _Gaps(strm, nfo, missing, ready)


@dataclass
class _Progress:
    stored: dict
    scans: dict
    retries: int
    rotate_filtered: bool

    @classmethod
    def resume(cls, work, gaps, targets):
        if work.calendar:
            return cls({}, {work.season: work.row['scan']}, 0, False)
        stored = work.metadata.get('source_scans')
        if not isinstance(stored, dict):
            stored = {}
        retries = max(0, int(work.row.get('retry_count') or 0))
        rotate = work.repairing and gaps.ready and work.season in targets.filtered
        scans = {}
        for season in gaps.strm:
            position = source_selection.ScanPosition.from_metadata(stored.get(str(season)))
            if not position:
                position = (source_selection.ScanPosition() if rotate
                            else source_selection.ScanPosition.for_staging(retries))
            scans[season] = position
        return cls(stored, scans, retries, rotate)

    def save(self, work, *, ready, retry):
        work.deps.remaining_budget()
        # Only a full pass owns work status. A gap repair owns one cursor.
        if work.calendar:
            return
        row, metadata = work.row, work.metadata
        if ready:
            next_check_at = db.now() + 86400
        else:
            next_check_at = int(work.deps.clock.time()) + retry_delay(row.get('release_date', ''))
        fields = {
            'retry_count': min(self.retries + 1, STAGING_RETRY_MAX) if retry else 0,
            'next_check_at': next_check_at,
        }
        if work.full_pass:
            fields['status'] = 'pending' if retry else 'live'
        positions = {} if work.full_pass else dict(self.stored)
        for season, pos in self.scans.items():
            if retry:
                positions[str(season)] = [pos.offset, pos.round]
            elif self.rotate_filtered:
                # The SQL gap includes excluded extras, so yield to other seasons.
                positions[str(season)] = [0, (pos.round + 1) % 2**31]
            else:
                positions.pop(str(season), None)
        if positions or 'source_scans' in metadata:
            if positions:
                metadata['source_scans'] = positions
            else:
                metadata.pop('source_scans')
            fields['metadata'] = metadata
        db.update_staging_media(row['tmdb_id'], row['media_type'], **fields)


@dataclass
class _Publication:
    work: _Work
    targets: _Targets
    gaps: _Gaps
    issues: set = field(default_factory=set)
    proven: dict = field(default_factory=dict)
    complete: bool = True
    added: int = 0
    created: list = field(default_factory=list)
    repaired: list = field(default_factory=list)
    pending_repaired: list = field(default_factory=list)

    def verify_sources(self, scans):
        work = self.work
        if any(self.gaps.strm.values()):
            gate = work.deps.gate_media or partial(gate_media, deps=work.deps)
            self.proven, self.complete = gate(
                work.item, work.detail, work.row['cat'], work.row['title'], work.kind, self.gaps.strm,
                episode_maps=self.targets.maps, issues=self.issues, scans=scans, update_schedule=False,
            )
        for season, episodes in self.gaps.nfo.items():
            if episodes:
                self.proven[season] = set(self.proven.get(season, ())) | set(episodes)

    def conflict(self, reason):
        self.complete = False
        self.issues.add(reason)

    def write_movie(self):
        work = self.work
        cat, title = work.row['cat'], work.row['title']
        tm.gen_movie_nfo(str(work.directory), work.item, work.detail)
        path = work.directory / (title + '.strm')
        outcome = tm.add_pending_strm(str(path), cat, title, 0, 0)
        if outcome is tm.PendingWrite.REJECTED:
            raise ValueError('movie entry is already owned')
        self.added += int(outcome)
        db.save_strm_map(cat, title, 0, 0, str(path))

    def write_episode(self, season_dir, season, ep):
        work = self.work
        cat, title = work.row['cat'], work.row['title']
        work.deps.remaining_budget()
        path = tm.episode_strm_path(str(season_dir), tm.sanitize(tm.fmt_title(work.item)), season, ep)
        if ep not in self.gaps.missing[season]:
            raise ValueError('unrequested episode')
        mapped_path = db.get_strm_path(cat, title, season, ep)
        if mapped_path and Path(mapped_path) != Path(path):
            return self.conflict('entry_conflict')
        if work.deps.present_strm(Path(path), cat, title, season, ep):
            pending = strm_manager.is_pending(strm_manager.read_strm(path))
        else:
            outcome = tm.add_pending_strm(path, cat, title, season, ep)
            if outcome is tm.PendingWrite.REJECTED:
                return self.conflict('entry_conflict')
            self.added += int(outcome)
            if outcome is tm.PendingWrite.CREATED:
                self.created.append(ep)
            db.save_strm_map(cat, title, season, ep, path)
            pending = True
        info = self.targets.maps[season][ep]
        nfo = Path(path).with_suffix('.nfo')
        present = work.deps.episode_nfo_present
        if not present(nfo, season, ep):
            tm.gen_episode_nfo(str(nfo), info.get('name'), season, ep, info)
            if present(nfo, season, ep):
                self.repaired.append(ep)
                if pending and ep not in self.created:
                    self.pending_repaired.append(ep)
        if not present(nfo, season, ep):
            self.conflict('episode_nfo_incomplete')
        if info.get('still_path'):
            thumb = str(Path(path).with_suffix('')) + '-thumb.jpg'
            tm.download_image(tm.IMG_BASE + '/w500' + info['still_path'], thumb)

    def write_series(self, existing_nfo):
        work = self.work
        if not existing_nfo:
            tm.gen_tv_nfo(str(work.directory), work.item, work.detail)
        for season, episodes in self.proven.items():
            if not episodes:
                continue
            directory = work.directory / f'Season {season:02d}'
            if directory.is_symlink():
                raise ValueError('season directory changed')
            directory.mkdir(exist_ok=True)
            detail = next(s for s in work.detail['seasons'] if s.get('season_number') == season)
            if not (directory / 'season.nfo').exists():
                tm.gen_season_nfo(str(directory), work.item, work.detail, detail)
            for ep in sorted(episodes):
                self.write_episode(directory, season, ep)

    def write_locked(self, restore_show):
        from quark_vod.application.cinema.catalog import has_work_nfo

        work = self.work
        row, directory, deps = work.row, work.directory, work.deps
        seasons = {number for number, episodes in self.proven.items() if episodes}
        if restore_show:
            seasons.add(work.season)
        with playback_lease(), ExitStack() as locks:
            for season in sorted(seasons):
                deps.remaining_budget()
                name = work_lock_name(row['cat'], row['title'], season)
                locks.enter_context(deps.file_lock(name, timeout=2))
            deps.remaining_budget()
            _check_airing_attempt(row)
            identity_matches = deps.partial_identity or _partial_series_identity_matches
            if directory.resolve() != directory or (work.repairing and not identity_matches(row, work.season)):
                raise ValueError('staging target changed')
            if restore_show and not self.targets.entries_present(work):
                raise ValueError('season entries changed')
            existing_nfo = has_work_nfo(directory, row['media_type'], row['tmdb_id'])
            directory.mkdir(parents=True, exist_ok=True)
            if work.kind == 'movie':
                self.write_movie()
            else:
                self.write_series(existing_nfo)
            if not restore_show:
                tm.download_poster(str(directory), work.item, work.kind)
                tm.download_fanart(str(directory), work.item)


def publish_staged(row, *, max_episodes=500, only_season=None, deps=None):
    """Validate identity and evidence before taking the publication locks."""
    from quark_vod.application.cinema.catalog import has_work_nfo

    deps = deps or AutomationDeps()
    _check_airing_attempt(row)
    discovery = (not row.get('calendar') and only_season is None and 'partial_season' not in row
                 and row.get('status', 'pending') == 'pending')
    if discovery and (deferred := _defer_unreleased(row, deps=deps)):
        return deferred
    work = _load_work(row, only_season, deps)
    release = _release_date(work.item, work.detail, work.kind)
    if discovery and release and release != row.get("release_date"):
        if deferred := _defer_unreleased(row, release_date=release, deps=deps):
            return deferred

    targets = _season_targets(work, max_episodes)
    gaps = _find_gaps(work, targets)
    progress = _Progress.resume(work, gaps, targets)
    publication = _Publication(work, targets, gaps)
    publication.verify_sources(progress.scans)

    # A pending refresh may outlive just tvshow.nfo.
    restore_show = work.calendar and gaps.ready and not has_work_nfo(work.directory, 'tv', row['tmdb_id'])
    writing = any(publication.proven.values()) or restore_show
    if writing:
        publication.write_locked(restore_show)
        covered = all(set(eps).issubset(publication.proven.get(n, ())) for n, eps in gaps.missing.items())
        retry = partial_result = not covered or not publication.complete
    else:
        retry = not gaps.ready
        partial_result = not publication.complete or (
            (work.repairing or work.calendar) and any(gaps.missing.values()))
    finished = only_season in targets.finished and targets.entries_present(work)
    progress.save(work, ready=gaps.ready, retry=retry)
    if publication.added:
        deps.notify('media_published', '新片已入库', row['title'], 'P2')
    result = dict(published=publication.added, partial=partial_result, season_complete=finished,
                  reasons=sorted(publication.issues), next_scan=progress.scans.get(only_season))
    if writing:
        result.update(created_episodes=publication.created, nfo_repaired=publication.repaired,
                      pending_nfo_repaired=publication.pending_repaired)
    return result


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


def run_staging(limit=None, *, job_deadline=None, deps=None):
    """Share a monotonic budget across selection, TMDB, searches and exact-file probes."""
    deps = deps or AutomationDeps()
    previous = getattr(_request_context, 'deadline', None)
    started = deps.clock.monotonic()
    remaining = (job_deadline - started if job_deadline is not None else
                 config._number('VOD_AUTOMATION_TIMEOUT_SECONDS', 10800, 1, 86400))
    cutoff = started + min(deps.budget_seconds, remaining / 6)
    if previous is not None:
        cutoff = min(cutoff, previous)
    _request_context.deadline = cutoff
    try:
        return _run_staging(limit, cutoff, deps=deps)
    finally:
        _request_context.deadline = previous


def _run_staging(limit, deadline, *, deps=None):
    deps = deps or AutomationDeps()
    publish = deps.publish_staged or partial(publish_staged, deps=deps)
    matches = deps.partial_identity or _partial_series_identity_matches
    stats = {'checked': 0, 'published': 0, 'errors': 0, 'error_counts': {},
             'backfill_checked': 0, 'backfill_published': 0, 'discovery_checked': 0,
             'deferred_unreleased': 0}
    if limit is not None and limit <= 0:
        return stats
    if deadline - deps.clock.monotonic() < .05:
        return dict(stats, partial=True, budget_exhausted=True)
    now = int(deps.clock.time())
    if limit is None:
        due = db.count_due_staging_media(now)
        limit = min(60, 20 + (due - 20) // 8) if due > 40 else 20
        stats.update(due_count=due, limit=limit)
    partial_series = db.partial_finished_series(now, min(5, limit))
    remaining = limit - len(partial_series)
    pending = db.list_due_staging_media(now, remaining) if remaining > 0 else []
    queue = [(row, row['partial_season']) for row in partial_series]
    queue.extend((row, None) for row in pending)
    for index, (row, only_season) in enumerate(queue):
        try:
            deps.remaining_budget()
            stats['checked'] += 1
            stats['backfill_checked' if only_season is not None else 'discovery_checked'] += 1
            if only_season is not None and not matches(row, only_season):
                raise ValueError('local backfill identity unconfirmed')
            deps.remaining_budget()
            result = publish(row, only_season=only_season)
            if result.get('deferred_unreleased'):
                stats['deferred_unreleased'] += 1
                continue
            stats['published'] += result['published']
            if only_season is not None:
                stats['backfill_published'] += result['published']
            if result['partial']:
                deps.remaining_budget()
                _record_issue(stats, result)
        except Exception as exc:
            if deadline - deps.clock.monotonic() < .05:
                stats.update(partial=True, budget_exhausted=True, remaining=len(queue) - index)
                break
            _record_issue(stats, {'reasons': [_failure_kind(exc)]})
            db.defer_failed_staging(row, int(deps.clock.time()) + 86400)
    return stats
