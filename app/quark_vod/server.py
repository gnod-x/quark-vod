"""Playback coordination. HTTP routes live in main.py.

Pending requests and explicit preheating join the same bounded job. A successful
result means the saved file is readable. With Jellyfin enabled, its exact library
STRM must also be activated; standalone playback does not write a media library.
A timeout never starts a second save while the original job is still running.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from contextlib import contextmanager
from collections import OrderedDict
from dataclasses import dataclass
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import cleaner, cleanup, config, coordination, db, download_http, share_profile, strm_manager
from .auditor import is_4k_candidate
from .identity import Work, same_title, split_title
from .openlist_client import OpenListClient
from .drives import (DriveError, driver_for_row, driver_for_share,
                     parse_share as parse_drive_share, require_drive, require_drive_id)

_ol = None
_ol_err = ''
_ol_retry_at = 0.0
_transfer = None
_client_lock = threading.RLock()
_in_flight_lock = threading.Lock()
_in_flight_transfers = {}
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='vod-resolve')
_inspection_executor=ThreadPoolExecutor(max_workers=3,thread_name_prefix='vod-preview')
_inspection_slots=threading.BoundedSemaphore(6)
MAX_PENDING_JOBS = 16
_ready_results = OrderedDict()
_ready_lock = threading.Lock()
READY_TTL = 300
DEAD_SHARE_MARKERS = ('41011', '41012', '41031', '41010', '已取消了分享', '已失效', '已过期', '违规', '封禁')


def _mark_dead_source_if_unavailable(share_url, exc):
    diagnostic = getattr(exc, 'diagnostic', {})
    if (diagnostic.get('rejection') == 'share_unavailable'
            or any(marker in str(exc) for marker in DEAD_SHARE_MARKERS)):
        db.mark_dead_source(share_url, 'panshare', 'upstream share unavailable')
        return True
    return False


class PlaybackUnavailable(RuntimeError):
    def __init__(self, message, code='temporarily_unavailable'):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PlaybackResult:
    url: str
    transfer_id: int
    remote_path: str
    drive_id: str = "quark"
    drive_fingerprint: str = ""


@contextmanager
def _bounded_client_lock():
    from .transfer_runtime import _request_context
    deadline = getattr(_request_context, 'deadline', None)
    acquired = (_client_lock.acquire() if deadline is None else
                _client_lock.acquire(timeout=max(0,deadline-time.monotonic())))
    if not acquired:
        raise PlaybackUnavailable('播放后端检查预算耗尽')
    try:
        yield
    finally:
        _client_lock.release()


def get_openlist():
    global _ol, _ol_err, _ol_retry_at
    with _bounded_client_lock():
        if _ol is not None:
            return _ol
        if time.monotonic() < _ol_retry_at:
            return None
        try:
            _ol = OpenListClient()
            _ol_err = ''
        except Exception as exc:
            from .operational_events import emit
            emit('playback_backend_failed',exc)
            _ol_err = type(exc).__name__
            _ol_retry_at = time.monotonic() + 10
        return _ol


def get_transfer():
    global _transfer
    with _bounded_client_lock():
        if _transfer is None:
            ol = get_openlist()
            if ol is None:
                return None
            try:
                _transfer = driver_for_row({'pan_type': 'quark'}, ol)
            except DriveError:
                # Quark is only the optional preferred service. Other drives
                # must remain selectable when its admission has been closed.
                return None
        return _transfer


def reset_clients():
    """Drop cached OpenList/transfer clients and ready URLs after runtime settings change."""
    global _ol, _ol_err, _ol_retry_at, _transfer
    with _client_lock:
        _ol = None
        _ol_err = ''
        _ol_retry_at = 0.0
        _transfer = None
    with _ready_lock:
        _ready_results.clear()
    from .media_cache import cache
    cache.invalidate()


def _direct_url(remote_path, transfer=None):
    if transfer is not None:
        return transfer.playback_url(remote_path)
    return config.OPENLIST_PUBLIC + '/d' + urllib.parse.quote(config.play_path(remote_path))


def _supported_candidate(candidate, capability='inspect'):
    """Validate a candidate's drive before it reaches profile or cloud code."""
    try:
        ref = parse_drive_share(candidate.share_url)
        require_drive(ref, capability)
        return ref
    except (DriveError, AttributeError, TypeError):
        return None


def _share_drive_id(share_url, default=''):
    try:
        return parse_drive_share(share_url).drive_id
    except (DriveError, TypeError, ValueError):
        return default


def _wait_direct_url_ready(direct_url, remote_path=None, max_wait=13, transfer=None, expected_size=None):
    from .transfer_runtime import _request_context
    prior = getattr(_request_context, 'deadline', None)
    deadline = time.monotonic()+max_wait
    if prior is not None:
        deadline = min(deadline, prior)
    _request_context.deadline = deadline
    try:
        return _probe_direct_url_ready(direct_url, remote_path, deadline, transfer, expected_size)
    finally:
        _request_context.deadline = prior


def _probe_direct_url_ready(direct_url, remote_path, deadline, transfer, expected_size):
    from . import media_probe
    delays=iter((.5,1.,2.,3.5,5.))
    while time.monotonic()<deadline:
        if remote_path:
            if transfer is not None:
                try:transfer.drive.refresh_playback(transfer.drive.paths.play(remote_path))
                except Exception:pass
            else:
                try:ol=get_openlist()
                except PlaybackUnavailable:ol=None
                if ol:
                    try:ol.refresh_path_tree(config.play_path(remote_path))
                    except Exception:pass
        try:
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                break
            req=urllib.request.Request(direct_url,headers=media_probe.HEADERS)
            with download_http.urlopen(req,timeout=min(4,remaining)) as response:
                head=media_probe.read_response(response,expected_size)
                if head and time.monotonic() < deadline:
                    cleaner.remember_probe(direct_url,head)
                    return True
        except Exception:pass
        delay=next(delays,5)
        if time.monotonic()+delay>=deadline:break
        time.sleep(delay)
    from .operational_events import emit
    emit('playback_backend_failed')
    return False


def _remote_still_exists(row, transfer=None):
    # Read errors are not evidence of deletion. Readiness still gates playback.
    try:
        remote_path = row['remote_path'] if row is not None else ''
        driver = driver_for_row(row, get_openlist(), capability='playback', preferred=transfer)
        result = driver.remote_exists(remote_path)
        return result if isinstance(result, bool) else True
    except DriveError:
        raise
    except Exception:
        return True


def _resolve_strm_row(cat, title, season=0, episode=0):
    """Only fill omitted season/episode from an exact, unambiguous library work."""
    rows = db._conn().execute(
        'SELECT cat,title,season,episode FROM strm_map WHERE season>0 ORDER BY season,episode').fetchall()
    matches = [r for r in rows if (not cat or r['cat'] == cat)
               and split_title(r['title'])[0].casefold() == split_title(title)[0].casefold()
               and same_title(title, db.library_title(r['cat'], r['title'], r['season'], r['episode']))
               and (not season or r['season'] == season) and (not episode or r['episode'] == episode)]
    if not matches or len({(r['cat'], split_title(r['title'])[0]) for r in matches}) != 1:
        return cat, season, episode, False
    first = matches[0]
    return cat or first['cat'], season or first['season'], episode or first['episode'], True


def playback_driver(row, *, local_only=False):
    """Resolve the persisted owner; cache checks must not log in to OpenList."""
    from .drive_plugins import DrivePluginError
    from .transfer_runtime import TransferNotReady
    if row is None:
        raise PlaybackUnavailable("转存记录不存在", "transfer_missing")
    try:
        client = None if local_only else get_openlist()
        return driver_for_row(row, client, capability="playback")
    except (DriveError, DrivePluginError) as exc:
        raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
    except TransferNotReady as exc:
        raise PlaybackUnavailable("原任务账号或目录绑定无法确认，已保留原记录",
                                  "transfer_owner_unavailable") from exc


def saved_url(row):
    from .drive_plugins import DrivePluginError, operation
    from .transfer_runtime import TransferNotReady
    transfer = playback_driver(row)
    try:
        with operation(transfer):
            return _direct_url(row["remote_path"], transfer)
    except (DriveError, DrivePluginError) as exc:
        raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
    except TransferNotReady as exc:
        raise PlaybackUnavailable("播放账号或通道尚未通过核验，原任务已保留",
                                  "saved_not_ready") from exc


def _finish(work, tid, remote):
    from .drive_plugins import DrivePluginError, operation
    from .transfer_runtime import TransferNotReady
    row = db.get_transfer_by_id(tid)
    if row is None:
        raise PlaybackUnavailable("转存记录不存在", "transfer_missing")
    mapped_title = db.library_title(
        row["cat"], row["title"], row["season"], row["episode"],
        variant=row["variant"] or "",
    )
    saved_work = Work(row["cat"], mapped_title, row["season"], row["episode"],
                      row["variant"] or "")
    if saved_work != work or row["remote_path"] != remote:
        raise PlaybackUnavailable("转存结果与当前任务不一致，已保留原记录",
                                  "transfer_result_changed")
    transfer = playback_driver(row)
    try:
        with operation(transfer):
            return _finish_owned(work, tid, remote, row, transfer)
    except (DriveError, DrivePluginError) as exc:
        raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
    except TransferNotReady as exc:
        raise PlaybackUnavailable("播放账号或通道尚未通过核验，原任务已保留",
                                  "saved_not_ready") from exc


def _finish_owned(work, tid, remote, row, transfer):
    from . import media_cache
    url = _direct_url(remote, transfer)
    if not _wait_direct_url_ready(url, remote_path=remote, transfer=transfer, expected_size=row['file_size']):
        raise PlaybackUnavailable('文件已转存，播放通道暂未就绪，请稍后重试', 'saved_not_ready')
    url = media_cache.bind_clean_url(row, cleaner.clean_url_if_obfuscated(url))
    # Standalone installs have no pre-generated Jellyfin STRM library. Returning
    # the verified media URL needs no filesystem mutation. Keep the strict
    # activation gate for integrated deployments (including mapping failures).
    if config.VOD_JELLYFIN_ENABLED:
        try:
            strm_manager.activate(*work.args, url, **work.options)
        except Exception as exc:
            raise PlaybackUnavailable('文件可读，但片库映射更新失败', 'activation_failed') from exc
    # This is a successful resolution/access, not proof of actual watch progress.
    # No automatic permanent pin; real watch/favourite protection comes from Jellyfin.
    db.record_access(tid)
    try:
        from .subtitles import schedule_pending
        schedule_pending()
    except Exception:pass
    if remote.lower().endswith(('.mp4','.m4v','.mov','.mp41')):
        skip=int((urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('skip') or ['0'])[0]) if '/clean?' in url else 0
        url=media_cache.playback_url(db.get_transfer_by_id(tid),skip)
    if os.environ.get('VOD_PREFETCH_ENABLED','0').lower() in ('1','true','yes'):
        try:
            from .prefetch import prefetcher
            prefetcher.schedule(work)
        except Exception:pass
    from .drive_plugins import fingerprint
    drive_id = str(dict(row).get("pan_type") or "quark")
    return PlaybackResult(url, tid, remote, drive_id, fingerprint(drive_id))


def _resolve_once(work):
    from . import search
    from . import season_preferences
    from .panshare_matrix import canonical_share
    from .quality import video_quality_hint, video_rank
    # Saved playback never waits behind a slow save of another episode.
    with coordination.playback_lease():
        row=db.find_done_transfer(*work.args, **work.options)
        if row:
            try:
                require_drive_id(row['pan_type'] or 'quark', 'playback')
            except DriveError as exc:
                raise PlaybackUnavailable('该记录所属网盘当前不支持播放', 'unsupported_drive') from exc
            if _remote_still_exists(row):
                return _finish(work,row['id'],row['remote_path'])
    # Serialize saves within a season. Episode requests remain separately
    # coalesced above, but concurrent files for one season share mount and
    # registration work that must not overlap.
    lock_name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    with coordination.playback_lease(), coordination.file_lock(lock_name, timeout=config.TRANSFER_TIMEOUT):
        row = db.find_done_transfer(*work.args, **work.options)
        if row:
            try:
                require_drive_id(row['pan_type'] or 'quark', 'playback')
            except DriveError as exc:
                raise PlaybackUnavailable('该记录所属网盘当前不支持播放', 'unsupported_drive') from exc
        if row and not _remote_still_exists(row):
            if not cleanup._restore_all(row, verbose=False):
                raise PlaybackUnavailable('远端文件已失效，但片库占位恢复失败', 'restore_failed')
            con = db._conn()
            with con:
                con.execute("UPDATE transfers SET status='cleaned',remote_path=NULL,error='remote missing',updated_at=? "
                            "WHERE id=? AND remote_path=?", (db.now(), row['id'], row['remote_path']))
            row = None
        if row:
            return _finish(work, row['id'], row['remote_path'])

        tr = get_transfer()
        tried = set()
        last_error = None
        pref = None
        if work.season > 0:
            try:
                pref = season_preferences.get_season_preference(*work.args[:3], variant=work.variant)
            except Exception:
                pref = None
        try:
            title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
        except Exception:
            title, aliases = work.title, ()
        episode_metadata = (strm_manager.episode_metadata(*work.args) if work.episode else {})
        source_context = strm_manager.library_work_context(*work.args, variant=work.variant)

        def attempt(candidate, *, preferred_dir='', preferred_tier=''):
            nonlocal last_error
            from contextlib import ExitStack
            from .drive_plugins import operation, DrivePluginError
            with ExitStack() as runtime:
                ref = _supported_candidate(candidate, 'save')
                if ref is None:
                    return None
                try:
                    if candidate.source == 'resume':
                        if ref.drive_id != (unfinished['pan_type'] or 'quark'):
                            raise DriveError('分享所属网盘与持久任务不一致')
                        candidate_transfer = driver_for_row(unfinished, get_openlist(),
                                                            capability='resume', preferred=tr)
                    else:
                        candidate_transfer = driver_for_share(candidate.share_url, get_openlist(),
                                                              capability='save', preferred=tr)
                    runtime.enter_context(operation(candidate_transfer))
                    if not candidate_transfer.is_ready():
                        last_error = PlaybackUnavailable('该网盘尚未配置或授权', 'not_configured')
                        if candidate.source == 'resume':
                            raise last_error
                        return None
                except (DriveError, DrivePluginError) as exc:
                    if candidate.source == 'resume':
                        raise PlaybackUnavailable('原转存所属网盘不可用，已保留原任务', 'unsupported_drive') from exc
                    return None
                share_key = ref.scope_key
                if share_key in tried or (candidate.source != 'resume' and db.is_dead_source(candidate.share_url)):
                    return None
                tried.add(share_key)
                try:
                    # transfer validates the target file before saving it.
                    kwargs = dict(work.options)
                    if preferred_dir or preferred_tier:
                        import inspect
                        try:
                            transfer_callable = getattr(candidate_transfer.transfer, 'side_effect', None) or candidate_transfer.transfer
                            parameters = inspect.signature(transfer_callable).parameters.values()
                            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters):
                                supports = True
                            else:
                                names = {p.name for p in parameters}
                                supports = {'preferred_dir', 'preferred_tier'} <= names
                        except (TypeError, ValueError):
                            supports = False
                        if supports:
                            kwargs.update(preferred_dir=preferred_dir, preferred_tier=preferred_tier)
                    try:
                        from .transfer import _request_context
                        _request_context.last_selected_video = None
                    except Exception:
                        pass
                    tid, remote = candidate_transfer.transfer(*work.args, candidate.share_url, **kwargs)
                except Exception as exc:
                    from .transfer import TransferNotReady, TransferNeedsReview
                    if isinstance(exc, TransferNeedsReview):
                        raise PlaybackUnavailable(str(exc), 'transfer_manual_review') from exc
                    if isinstance(exc, TransferNotReady):
                        raise PlaybackUnavailable(str(exc), 'transfer_unconfirmed') from exc
                    state = db.get_transfer(*work.args, **work.options)
                    if state and state['save_started_at']:
                        raise PlaybackUnavailable('上次转存结果尚未确认，请稍后重试', 'transfer_unconfirmed') from exc
                    last_error = exc
                    _mark_dead_source_if_unavailable(candidate.share_url, exc)
                    # Persist only structured, credential-free metadata. The
                    # source URL and upstream body never enter logs.
                    print(f'[{config.SERVICE_NAME}] 候选转存失败 {work.title}: {type(exc).__name__}', flush=True)
                    return None
                if not remote:
                    last_error = PlaybackUnavailable('转存未返回文件')
                    return None
                # Once saved, failure of the reading side must NOT save another copy.
                result = _finish(work, tid, remote)
                from .transfer import _request_context
                selected_video = getattr(_request_context, 'last_selected_video', None)
                source_path = (selected_video or {}).get('path') or ''
                actual_hint = video_quality_hint((selected_video or {}).get('share') or selected_video
                        or os.path.basename(remote), relative_path=source_path or remote,
                        share_title=candidate.name)
                actual = actual_hint.get('tier', 'unknown')
                if pref and pref.get('preferred_tier') not in ('', 'unknown'):
                    preferred = pref['preferred_tier']
                    tier_order = ('4k', '2k', '1080p', '720p', 'sd', 'unknown')
                    if actual in tier_order and preferred in tier_order and tier_order.index(actual) > tier_order.index(preferred):
                        print(f'[{config.SERVICE_NAME}] 同季画质降级 S{work.season:02d}E{work.episode:02d}: preferred={preferred} actual={actual}', flush=True)
                if work.season > 0 and candidate.source != 'resume':
                    # A durable hint from the exact saved path prevents arbitrary
                    # metadata from being treated as verified playback quality.
                    tier = actual
                    directory = season_preferences.extract_dir_prefix(source_path) if source_path else ''
                    if not source_path:
                        try:
                            profile = share_profile.get_cached_profile(candidate.share_url)
                            summary = share_profile.summarize_profile(profile, title=title, season=work.season,
                                episode=work.episode, aliases=aliases, variant=work.variant,
                                share_title=candidate.name, work_context=source_context,
                                share_url=candidate.share_url, **episode_metadata) if profile else None
                            matched = (summary or {}).get('matched_files') or []
                            if matched:
                                source_file = representative(matched, candidate)
                                hint = video_quality_hint(source_file.get('share') or source_file,
                                    relative_path=source_file.get('path') or source_file.get('relative_path', ''),
                                    share_title=candidate.name)
                                tier = hint.get('tier') or tier
                                directory = season_preferences.extract_dir_prefix(
                                    source_file.get('path') or source_file.get('relative_path', ''))
                        except Exception:
                            pass
                    try:
                        season_preferences.save_season_preference(cat=work.cat, title=work.title,
                            season=work.season, variant=work.variant, share_url=candidate.share_url,
                            share_title=candidate.name, dir_prefix=directory,
                            preferred_tier=tier, quality_label=actual_hint.get('label', ''),
                            source='auto', locked_episodes=[work.episode])
                    except Exception:
                        pass
                return result

        def representative(matched, candidate):
            if not pref or pref.get('preferred_tier') in ('', 'unknown', None):
                return matched[0]
            from .season_preferences import tier_preference_key
            def preference(video):
                path = video.get('path') or video.get('relative_path', '')
                tier = video_quality_hint(video.get('share') or video,
                    relative_path=path, share_title=candidate.name).get('tier', 'unknown')
                return (tier_preference_key(tier, pref['preferred_tier']),
                        season_preferences.dir_affinity(path, pref.get('dir_prefix', '')), video_rank(video))
            return max(matched, key=preference)

        # Resume a durable save before consulting public search or switching source.
        unfinished = db.get_transfer(*work.args, **work.options)
        if unfinished and unfinished['save_started_at'] and unfinished['share_url']:
            pending = search.SearchResult(engine='panshare',source='resume',name=work.title,year='',
                                          poster='',episodes=[],share_url=unfinished['share_url'],
                                          pan_type=unfinished['pan_type'] or 'quark')
            result = attempt(pending)
            if result:
                return result
            raise PlaybackUnavailable('原转存结果尚未确认，已保留原任务', 'transfer_unconfirmed')

        # Locked shares remain useful even when public search nodes are down.
        locked, _, locked_title = db.get_locked_4k_share(*work.args, **work.options)
        if locked:
            candidate = search.SearchResult(engine='panshare', source='locked', name=locked_title or work.title,
                                           year='', poster='', episodes=[], share_url=locked, pan_type=_share_drive_id(locked))
            # This audit row is already keyed by the exact category/title/season/episode
            # and the auditor checked the target file. Re-scoring its display title can
            # discard valid sources with release labels such as "(德国版)".
            same_share = bool(pref and canonical_share(locked) == pref.get('share_url'))
            result = attempt(candidate,
                preferred_dir=(pref.get('dir_prefix', '') if same_share else ''),
                preferred_tier=(pref.get('preferred_tier', '') if pref else ''))
            if result:
                return result

        if work.season > 0:
            sticky = []
            if pref and pref.get('share_url') and not db.is_dead_source(pref['share_url']):
                sticky.append(search.SearchResult(engine='panshare', source='season_lock',
                    name=pref.get('share_title') or work.title, year='', poster='', episodes=[],
                    share_url=pref['share_url'], pan_type=_share_drive_id(pref['share_url'])))
            try:
                for row in db.get_season_sticky_shares(*work.args[:3], variant=work.variant, limit=2):
                    sticky.append(search.SearchResult(engine='panshare', source='season_audit',
                        name=row.get('share_title') or work.title, year='', poster='', episodes=[],
                        share_url=row['share_url'], pan_type=_share_drive_id(row['share_url'])))
            except Exception:
                pass
            unique = []
            seen = set()
            for candidate in sticky:
                key = canonical_share(candidate.share_url)
                if key and key not in seen:
                    seen.add(key)
                    unique.append(candidate)
                if len(unique) >= 2:
                    break
            for candidate in unique:
                key = canonical_share(candidate.share_url)
                if key in tried or db.is_dead_source(candidate.share_url):
                    continue
                try:
                    cached = share_profile.get_cached_profile(candidate.share_url)
                    summary = share_profile.summarize_profile(cached, title=title,
                        season=work.season, episode=work.episode, aliases=aliases,
                        variant=work.variant, share_title=candidate.name, work_context=source_context,
                        share_url=candidate.share_url, **episode_metadata) if cached else None
                    if (cached and cached.get('status') not in ('error',)
                            and not cached.get('truncated') and summary
                            and summary.get('resolution_state', 'missing') == 'missing'):
                        continue
                except Exception:
                    pass
                same_share = bool(pref and key == pref.get('share_url'))
                result = attempt(candidate,
                    preferred_dir=(pref.get('dir_prefix', '') if same_share else ''),
                    preferred_tier=(pref.get('preferred_tier', '') if pref else ''))
                if result:
                    if not locked:
                        try:
                            from .transfer import _request_context
                            actual_video = getattr(_request_context, 'last_selected_video', None)
                            actual = video_quality_hint((actual_video or {}).get('share') or actual_video
                                or os.path.basename(result.remote_path),
                                relative_path=(actual_video or {}).get('path') or result.remote_path,
                                share_title=candidate.name)
                            db.save_source_audit(*work.args, has_quark_source=1,
                                is_4k=int(actual.get('level') == '4k'), best_share_url=candidate.share_url,
                                best_share_title=candidate.name,
                                check_status='selected_file', **work.options)
                        except Exception:
                            pass
                    return result
        try:
            title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
            report = search.search_report(title, aliases=aliases, season=work.season, episode=work.episode)
            candidates = search.rank_candidates(report['results'], title, work.season, work.episode,
                                                work.cat, aliases=aliases)
            candidates = [candidate for candidate in candidates
                          if _supported_candidate(candidate, 'inspect')]
        except Exception as exc:
            raise PlaybackUnavailable('片源搜索暂不可用，请稍后重试', 'search_unavailable') from exc
        if candidates:
            from .quality import video_rank
            ranked=[]
            previews={}
            unchecked=[]
            usable=[]
            for candidate in candidates:
                try:
                    profile=share_profile.get_cached_profile(candidate.share_url)
                    summary=share_profile.summarize_profile(profile, title=title, season=work.season,
                        episode=work.episode, aliases=aliases, variant=work.variant,
                        share_title=candidate.name, work_context=source_context,
                        share_url=candidate.share_url, **episode_metadata) if profile else None
                except (ValueError, OSError, sqlite3.DatabaseError):
                    profile=summary=None
                if profile and profile['status'] != 'error' and (profile['status'] in ('dead','zip_only','empty_media')
                        or not profile.get('truncated') and summary.get('resolution_state', 'missing') == 'missing'):
                    continue
                usable.append(candidate)
                if summary and summary['matched_files']:
                    match = representative(summary['matched_files'], candidate)
                    tier = video_quality_hint(match.get('share') or match,
                        relative_path=match.get('path') or match.get('relative_path', ''),
                        share_title=candidate.name).get('tier', 'unknown')
                    ranked.append((tier, video_rank(match), candidate))
                else:
                    unchecked.append(candidate)
            candidates=usable
            def preview(candidate):
                try:
                    candidate_transfer = driver_for_share(candidate.share_url, get_openlist(),
                                                          capability='inspect', preferred=tr)
                    if callable(getattr(type(candidate_transfer), 'walk_share_tree', None)):
                        profile=share_profile.inspect_share_profile(candidate_transfer, candidate.share_url, title=title,
                            season=work.season, aliases=aliases, share_title=candidate.name, timeout=8)
                        summary=share_profile.summarize_profile(profile, transfer=candidate_transfer, title=title,
                            season=work.season, episode=work.episode, aliases=aliases,
                            variant=work.variant, share_title=candidate.name, work_context=source_context,
                            share_url=candidate.share_url, **episode_metadata)
                        return representative(summary['matched_files'], candidate) if summary['matched_files'] else None
                    return candidate_transfer.inspect_share_video(candidate.share_url,title,work.season,work.episode,
                                                  timeout=8,aliases=aliases,**work.options,**episode_metadata)
                finally:db.close()
            for candidate in unchecked[:3]:
                if not _inspection_slots.acquire(blocking=False):break
                try:
                    future=_inspection_executor.submit(preview,candidate)
                    future.add_done_callback(lambda _: _inspection_slots.release())
                    previews[future]=candidate
                except Exception:
                    _inspection_slots.release()
            try:
                for future in as_completed(previews,timeout=9):
                    try:
                        checked=future.result()
                        if isinstance(checked,dict):
                            tier = video_quality_hint(checked.get('share') or checked,
                                relative_path=checked.get('path') or checked.get('relative_path', ''),
                                share_title=previews[future].name).get('tier', 'unknown')
                            ranked.append((tier, video_rank(checked), previews[future]))
                    except Exception:pass
            except FutureTimeout:pass
            finally:
                for future in previews:
                    if not future.done():future.cancel()
            if ranked:
                if pref and pref.get('preferred_tier') not in ('', 'unknown'):
                    from .season_preferences import tier_preference_key
                    order=[candidate for tier,_,candidate in sorted(ranked,
                        key=lambda row:(tier_preference_key(row[0],pref['preferred_tier']),row[1]),reverse=True)]
                else:
                    order=[candidate for _,_,candidate in sorted(ranked,key=lambda row:row[1],reverse=True)]
                candidates=order+[candidate for candidate in candidates if candidate not in order]
        search_deadline = time.monotonic() + config.TRANSFER_TIMEOUT
        for candidate in candidates[:8]:
            if time.monotonic() > search_deadline:
                break
            result = attempt(candidate, preferred_tier=(pref.get('preferred_tier', '') if pref else ''))
            if result:
                return result
        if last_error is not None:
            if isinstance(last_error, PlaybackUnavailable) and last_error.code == 'not_configured':
                raise last_error
            message = '找到片源候选，但未能确认或转存目标视频，可在门户检查或换源'
            if report['partial']:
                message += '；本轮搜索未完成'
            raise PlaybackUnavailable(message, 'transfer_failed')
        if report.get('configured') is False:
            raise PlaybackUnavailable('尚未配置搜索源，请在管理台配置并加载插件', 'search_not_configured')
        if report['partial']:
            raise PlaybackUnavailable('片源搜索未完成，请稍后重试', 'search_incomplete')
        raise PlaybackUnavailable('本轮未找到可尝试的匹配片源，可在门户重新查找', 'source_unavailable')


def _run(work):
    try:
        return _resolve_once(work)
    except PlaybackUnavailable:
        raise
    except coordination.Busy as exc:
        raise PlaybackUnavailable(str(exc), 'busy') from exc
    except Exception as exc:
        print(f'[{config.SERVICE_NAME}] 点播失败 {work.title}: {type(exc).__name__}', flush=True)
        raise PlaybackUnavailable('点播暂时失败，请稍后重试') from exc
    finally:
        db.close()


def _submit(work):
    with _in_flight_lock:
        future = _in_flight_transfers.get(work.key)
        if future is not None:
            return future, False
        if len(_in_flight_transfers) >= MAX_PENDING_JOBS:
            raise PlaybackUnavailable('点播队列已满，请稍后重试', 'busy')
        future = _executor.submit(_run, work)
        _in_flight_transfers[work.key] = future
    def finished(done):
        with _in_flight_lock:
            if _in_flight_transfers.get(work.key) is done:
                _in_flight_transfers.pop(work.key, None)
    future.add_done_callback(finished)
    return future, True


def invalidate_transfer_cache(transfer_id):
    """Drop ready aliases for a reset transfer without touching other work."""
    with _ready_lock:
        for key, (_, result) in list(_ready_results.items()):
            if result.transfer_id == transfer_id:
                _ready_results.pop(key, None)


def resolve_playback(work):
    # Recover the unique dated library identity for legacy undated URLs before
    # reserving a task; otherwise aliases could save the same film concurrently.
    work = Work(work.cat, db.library_title(*work.args, **work.options), work.season, work.episode, work.variant)
    # A player can reopen hundreds of byte ranges for one MP4 seek. Repeating
    # cloud existence/readiness checks for each one adds a network round trip
    # per packet. Reuse only successful resolutions for a fixed short interval,
    # and check local source/state on every hit so cleanup or a new source wins.
    with _ready_lock:
        cached=_ready_results.get(work.key)
    if cached and cached[0]>time.monotonic():
        with coordination.playback_lease():
            row=db.find_done_transfer(*work.args, **work.options)
            if row and row['id']==cached[1].transfer_id and row['remote_path']==cached[1].remote_path:
                from .drive_plugins import DrivePluginError, fingerprint, operation
                try:
                    # Rebuild only the local settings/owner view. Range reopens
                    # must not repeat cloud checks or OpenList authentication.
                    transfer = playback_driver(row, local_only=True)
                    with operation(transfer):
                        drive_id = str(dict(row).get("pan_type") or "quark")
                        if (cached[1].drive_id == drive_id
                                and cached[1].drive_fingerprint == fingerprint(drive_id)):
                            return cached[1]
                except (DriveError, DrivePluginError, PlaybackUnavailable) as exc:
                    with _ready_lock:
                        if _ready_results.get(work.key) is cached:
                            _ready_results.pop(work.key, None)
                    if isinstance(exc, PlaybackUnavailable):
                        raise
                    raise PlaybackUnavailable("该记录所属网盘当前不支持播放",
                                              "unsupported_drive") from exc
                with _ready_lock:
                    if _ready_results.get(work.key) is cached:
                        _ready_results.pop(work.key, None)
    future, _ = _submit(work)
    try:
        result=future.result(timeout=config.TRANSFER_TIMEOUT)
        with _ready_lock:
            _ready_results[work.key]=(time.monotonic()+READY_TTL,result)
            _ready_results.move_to_end(work.key)
            while len(_ready_results)>64:_ready_results.popitem(last=False)
        return result
    except FutureTimeout as exc:
        raise PlaybackUnavailable('转存仍在后台执行，请稍后重试', 'in_progress') from exc


def trigger_preheat_task(cat, title, season=0, episode=0, *, variant=""):
    cat, season, episode, _ = _resolve_strm_row(cat, title, season, episode)
    work = Work(cat, db.library_title(cat,title,season,episode, **({"variant":variant} if variant else {})), season, episode, variant)
    _, started = _submit(work)  # reservation precedes background execution
    if started:
        db.pin_item(work.cat, work.title, reason='preheated')
    return True, 'started' if started else 'in_progress'


class Handler:
    """Compatibility shim for older Python callers; production uses FastAPI."""
    def _handle_pending(self, q):
        try:
            work = Work(q.get('cat', [''])[0], q.get('t', [''])[0],
                        int(q.get('s', ['0'])[0]), int(q.get('e', ['0'])[0]), q.get('variant',[''])[0])
            if not work.cat:
                raise ValueError('missing cat')
            result = resolve_playback(work)
            return self._send(302, b'', ctype='text/plain', headers={'Location': result.url, 'Cache-Control':'no-store'})
        except ValueError as exc:
            return self._json(400, {'error':str(exc)})
        except PlaybackUnavailable as exc:
            return self._json(503, {'error':str(exc), 'code':exc.code}, headers={'Retry-After':'5','Cache-Control':'no-store'})

    def _handle_preheat(self, q):
        try:
            ok, status = trigger_preheat_task(q.get('cat',[''])[0], q.get('t',[''])[0],
                                             int(q.get('s',['0'])[0]), int(q.get('e',['0'])[0]),
                                             variant=q.get('variant',[''])[0])
            return self._json(202, {'ok':ok,'status':status})
        except ValueError as exc:
            return self._json(400, {'error':str(exc)})
        except PlaybackUnavailable as exc:
            return self._json(503, {'error':str(exc), 'code':exc.code}, headers={'Retry-After':'5'})


def _cleanup_stale_transfers(max_age=3600):
    con = db._conn()
    with con:
        con.execute("UPDATE transfers SET status='failed',error='transfer interrupted',updated_at=? "
                    "WHERE status IN ('searching','saving') AND updated_at<?", (db.now(), db.now()-max_age))


def main():
    import uvicorn
    uvicorn.run('main:app', host=config.HOST, port=config.PORT, access_log=False)


if __name__ == '__main__':
    main()
