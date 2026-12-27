"""Playback coordination. Streaming and playback HTTP routes live in media_api.py.

Pending requests and explicit preheating join the same bounded job. A successful
result means the saved file is readable. With Jellyfin enabled, its exact library
STRM must also be activated; standalone playback does not write a media library.
A timeout never starts a second save while the original job is still running.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import os
import threading
import time
import urllib.request

from quark_vod.workers.cleanup import cleaner, cleanup
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import download_http
from quark_vod.engine.quality import share_profile
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.matching.identity import Work, media_kind, same_title, split_title
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.application.playback.playback_jobs import PlaybackJobRegistry
from quark_vod.application.playback.playback_ready import PlaybackReadyCache
from quark_vod.engine.drives.drives import (DriveError, driver_for_row, driver_for_share,
                     parse_share as parse_drive_share, persisted_drive_id, require_drive, require_drive_id)

_ol = None
_ol_err = ''
_ol_retry_at = 0.0
_transfer = None
_client_lock = threading.RLock()
MAX_PENDING_JOBS = 16
_job_registry = PlaybackJobRegistry(max_pending=MAX_PENDING_JOBS, max_workers=4)
_inspection_executor=ThreadPoolExecutor(max_workers=3,thread_name_prefix='vod-preview')
_inspection_slots=threading.BoundedSemaphore(6)
READY_TTL = 300
SUBSCRIPTION_CHANGED = "subscription_changed"
_ready_cache = PlaybackReadyCache(capacity=64)
DEAD_SHARE_MARKERS = ('41011', '41012', '41031', '41010', '分享链接内没有文件', '已取消了分享', '已失效', '已过期', '违规', '封禁')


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
    media_version: str = ""


@contextmanager
def _bounded_client_lock():
    from quark_vod.engine.transfer.transfer_runtime import _request_context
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
            from quark_vod.infrastructure.logging.operational_events import emit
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
    _ready_cache.clear()
    from quark_vod.infrastructure.cache.media_cache import cache
    cache.invalidate()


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
    from quark_vod.engine.transfer.transfer_runtime import _request_context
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
    from quark_vod.application.playback import media_probe
    delays=iter((.5,1.,2.,3.5,5.))
    while time.monotonic()<deadline:
        if remote_path:
            try:
                if transfer is not None:
                    drive = transfer.drive
                    drive.refresh_playback(drive.paths.play(remote_path))
                else:
                    client = get_openlist()
                    if client is not None:
                        client.refresh_path_tree(config.play_path(remote_path))
            except PlaybackUnavailable:
                return False
            except Exception:
                # The actual range response is authoritative until the deadline.
                pass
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
    from quark_vod.infrastructure.logging.operational_events import emit
    emit('playback_backend_failed')
    return False


def _remote_still_exists(row):
    """Return None when a legacy inventory cannot confirm either presence or loss."""
    driver = playback_driver(row)
    from quark_vod.engine.drives import drive_owners
    from quark_vod.engine.transfer.transfer_confirmation import verified_target
    binding = drive_owners.require(row, driver)
    if binding and "destination" in binding:
        try:
            drive_owners.verify_parent(row, driver, binding)
            parent, name = driver.paths.write(row["remote_path"]).rsplit("/", 1)
            fid = binding.get("object", {}).get("fid")
            found = verified_target(driver.list_remote(parent), name, row["file_size"], fid)
            return found is not None
        except Exception as exc:
            raise PlaybackUnavailable("原保存目录或文件身份无法确认", "saved_not_ready") from exc
    try:
        return driver.remote_exists(row["remote_path"])
    except Exception:
        # An unavailable inventory cannot prove disappearance.
        return None


def _saved_playback(work, *, repair=False):
    """Use the fast read path. Only the season lock holder can repair a miss."""
    from quark_vod.engine.transfer.transfer_runtime import pending_save
    row = db.find_done_transfer(*work.args, **work.options)
    if not row:
        return None
    try:
        require_drive_id(persisted_drive_id(row), "playback")
    except DriveError as exc:
        raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
    if _remote_still_exists(row) is not False:
        return _finish(work, row["id"], row["remote_path"])
    if repair:
        service = playback_driver(row, local_only=True)
        refs = cleanup._unresolved_cloud_references(db._conn())
        if pending_save(row) or cleanup._has_unresolved_overlap(row["remote_path"], refs, service):
            raise PlaybackUnavailable("远端仍有未决保存引用", "transfer_unconfirmed")
        if not cleanup._restore_all(row, verbose=False):
            raise PlaybackUnavailable("远端文件已失效，但片库占位恢复失败", "restore_failed")
        from quark_vod.workers.maintenance.selfheal import _invalidate_db_by_remote, _same_parent
        if (not _same_parent(service, [row]) or not _invalidate_db_by_remote(
                row["remote_path"], persisted_drive_id(row),
                transfer_ids=[row["id"]], service=service, expected=[row])):
            raise PlaybackUnavailable("原任务发生变化，停止自动修复", "transfer_result_changed")
    return None


def _resolve_strm_row(
    cat, title, season=0, episode=0, *, variant="", season_explicit=False,
    episode_explicit=False,
):
    """A supplied zero is a coordinate. Only omitted coordinates may be inferred."""
    if episode_explicit and episode == 0 and season > 0:
        return cat, season, episode, False
    if cat and episode > 0 and (season > 0 or season_explicit):
        return cat, season, episode, True

    core = split_title(title)[0].casefold()
    filters = ["variant=?", "qv_title_core(title)=?"]
    values = [variant, core]
    if cat:
        filters.append("cat=?")
        values.append(cat)
    movie = season == episode == 0 and (
        episode_explicit
        or season_explicit
        or (cat and media_kind(cat, season) == "movie")
    )
    if movie:
        filters.append("season=0 AND episode=0")
    else:
        if season > 0 or season_explicit:
            filters.append("season=?")
            values.append(season)
        elif episode > 0:
            filters.append("season>0")
        if episode > 0:
            filters.append("episode=?")
            values.append(episode)

    rows = db._conn().execute(
        "SELECT cat,title,season,episode FROM strm_map WHERE " + " AND ".join(filters)
        + " ORDER BY season,episode",
        values,
    )
    works = {}
    for row in rows:
        mapped = db.library_title(row["cat"], row["title"], row["season"], row["episode"], variant=variant)
        if not same_title(title, mapped):
            continue
        episodic = row["season"] > 0 or row["episode"] > 0
        works.setdefault((row["cat"], core, episodic), row)
        if len(works) > 1:
            return cat, season, episode, False
    if not works:
        return cat, season, episode, False
    first = next(iter(works.values()))
    return first["cat"], first["season"], first["episode"], True


def playback_driver(row, *, local_only=False):
    """Resolve the persisted owner; cache checks must not log in to OpenList."""
    from quark_vod.engine.drives.drive_plugins import DrivePluginError
    from quark_vod.engine.transfer.transfer_runtime import TransferNotReady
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


@contextmanager
def admitted_playback(row, *, local_only=False):
    """Check persistent ownership and take the exact generation's operation lease."""
    from quark_vod.engine.drives.drive_plugins import DrivePluginError, operation
    from quark_vod.engine.transfer.transfer_runtime import TransferNotReady
    transfer = playback_driver(row, local_only=local_only)
    try:
        with operation(transfer):
            yield transfer
    except (DriveError, DrivePluginError) as exc:
        raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
    except TransferNotReady as exc:
        raise PlaybackUnavailable("播放账号或通道尚未通过核验，原任务已保留",
                                  "saved_not_ready") from exc


def saved_url(row):
    with admitted_playback(row) as transfer:
        return transfer.playback_url(row["remote_path"])


def validate_saved_identity(work, row, remote):
    """Apply the same canonical work check to saved GET and HEAD paths."""
    if row is None:
        raise PlaybackUnavailable("转存记录不存在", "transfer_missing")
    mapped_title = db.library_title(
        row["cat"], row["title"], row["season"], row["episode"],
        variant=row["variant"] or "",
    )
    saved_work = Work(row["cat"], mapped_title, row["season"], row["episode"],
                      row["variant"] or "")
    if (saved_work.cat != work.cat or saved_work.season != work.season
            or saved_work.episode != work.episode or saved_work.variant != work.variant
            or not same_title(saved_work.title, work.title) or row["remote_path"] != remote):
        raise PlaybackUnavailable("转存结果与当前任务不一致，已保留原记录",
                                  "transfer_result_changed")
    return row


def _finish(work, tid, remote):
    row = validate_saved_identity(work, db.get_transfer_by_id(tid), remote)
    mapped_title = db.library_title(
        row["cat"], row["title"], row["season"], row["episode"],
        variant=row["variant"] or "",
    )
    canonical_work = Work(row["cat"], mapped_title, row["season"], row["episode"],
                          row["variant"] or "")
    with admitted_playback(row) as transfer:
        return _finish_owned(canonical_work, tid, remote, row, transfer)


def _finish_owned(work, tid, remote, row, transfer):
    from quark_vod.infrastructure.cache import media_cache
    url = transfer.playback_url(remote)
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
        from quark_vod.application.playback.subtitles import schedule_pending
        schedule_pending()
    except Exception:pass
    url = media_cache.player_url(row, url)
    if os.environ.get('VOD_PREFETCH_ENABLED','0').lower() in ('1','true','yes'):
        try:
            from quark_vod.application.playback.prefetch import prefetcher
            prefetcher.schedule(work)
        except Exception:pass
    from quark_vod.engine.drives.drive_plugins import fingerprint
    drive_id = persisted_drive_id(row)
    return PlaybackResult(url, tid, remote, drive_id, fingerprint(drive_id), media_cache.version(row))


def _check_authorization(authorize):
    if authorize is not None and not authorize():
        raise PlaybackUnavailable("追更订阅已变更，已取消自动预热", SUBSCRIPTION_CHANGED)


def _resolve_once(work, *, authorize=None):
    from quark_vod.engine.search import search
    from quark_vod.engine.matching import source_selection
    from quark_vod.application.playback import playback_candidates
    from quark_vod.engine.search.panshare_matrix import canonical_share
    from quark_vod.engine.quality.quality import video_quality_hint
    # Saved playback never waits behind a slow save of another episode.
    with coordination.playback_lease():
        result = _saved_playback(work)
        if result:
            return result
    lock_name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    with coordination.playback_lease(), coordination.file_lock(lock_name, timeout=config.TRANSFER_TIMEOUT):
        _check_authorization(authorize)
        result = _saved_playback(work, repair=True)
        if result:
            return result

        tr = get_transfer()
        tried = set()
        last_error = None
        pref = source_selection.preference(*work.args[:3], variant=work.variant)
        try:
            title, aliases = strm_manager.library_search_identity(work.cat, work.title, work.season)
        except Exception:
            title, aliases = work.title, ()
        episode_metadata = (strm_manager.episode_metadata(*work.args) if work.episode else {})
        source_context = strm_manager.library_work_context(*work.args, variant=work.variant)

        non_viable_keys = set()

        def attempt(candidate, *, preferred_dir='', preferred_tier=''):
            nonlocal last_error
            from contextlib import ExitStack
            from quark_vod.engine.drives.drive_plugins import operation, DrivePluginError
            from quark_vod.engine.transfer.transfer_runtime import ConfirmedNonVideo, TransferNotReady, _request_context
            _check_authorization(authorize)
            with ExitStack() as runtime:
                ref = _supported_candidate(candidate, 'save')
                if ref is None:
                    non_viable_keys.add(candidate.share_url)
                    return None
                try:
                    if candidate.source == 'resume':
                        if ref.drive_id != persisted_drive_id(unfinished):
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
                    non_viable_keys.add(candidate.share_url)
                    return None
                except TransferNotReady as exc:
                    raise PlaybackUnavailable('转存账号或挂载不匹配，已保留原任务',
                                              'transfer_owner_unavailable') from exc
                share_key = ref.scope_key
                if share_key in tried or (candidate.source != 'resume' and db.is_dead_source(candidate.share_url)):
                    non_viable_keys.add(candidate.share_url)
                    return None
                tried.add(share_key)
                # Drive admission may have blocked. Cancellation must also bypass
                # the candidate failure handler and stop the entire search.
                _check_authorization(authorize)
                try:
                    # transfer validates the target file before saving it.
                    kwargs = dict(work.options)
                    kwargs['share_title'] = candidate.name
                    if preferred_dir or preferred_tier:
                        kwargs.update(preferred_dir=preferred_dir, preferred_tier=preferred_tier)
                    _request_context.last_selected_video = None
                    _request_context.last_match_resolution = None
                    tid, remote = candidate_transfer.transfer(*work.args, candidate.share_url, **kwargs)
                except Exception as exc:
                    from quark_vod.engine.transfer.transfer_runtime import TransferNeedsReview
                    if isinstance(exc, TransferNeedsReview):
                        raise PlaybackUnavailable(str(exc), 'transfer_manual_review') from exc
                    if isinstance(exc, TransferNotReady):
                        raise PlaybackUnavailable(str(exc), 'transfer_unconfirmed') from exc
                    state = db.get_transfer(*work.args, **work.options)
                    from quark_vod.engine.transfer.transfer_runtime import pending_save
                    if pending_save(state):
                        raise PlaybackUnavailable('上次转存结果尚未确认，请稍后重试', 'transfer_unconfirmed') from exc
                    last_error = exc
                    is_dead = _mark_dead_source_if_unavailable(candidate.share_url, exc)
                    match_res = getattr(_request_context, 'last_match_resolution', None)
                    empty_media = isinstance(exc, ConfirmedNonVideo) or (
                        match_res is not None and not getattr(match_res, 'matches', None)
                    )
                    if is_dead or empty_media:
                        non_viable_keys.add(candidate.share_url)
                    # Persist only structured, credential-free metadata. The
                    # source URL and upstream body never enter logs.
                    print(f'[{config.SERVICE_NAME}] 候选转存失败 {work.title}: {type(exc).__name__}', flush=True)
                    return None
                if not remote:
                    last_error = PlaybackUnavailable('转存未返回文件')
                    return None
                saved = db.get_transfer_by_id(tid)
                if saved and saved["status"] != "done":
                    raise PlaybackUnavailable("候选尚未发布，请接续原恢复任务", "transfer_unconfirmed")
                # Once saved, failure of the reading side must NOT save another copy.
                result = _finish(work, tid, remote)
                playback_candidates.remember_selection(
                    work, candidate, remote, pref, title, aliases, source_context, episode_metadata)
                return result

        # Resume a durable save before consulting public search or switching source.
        unfinished = db.get_transfer(*work.args, **work.options)
        from quark_vod.engine.transfer.transfer_runtime import incomplete_save
        if incomplete_save(unfinished) or (unfinished and unfinished['save_started_at'] and not unfinished['share_url']):
            raise PlaybackUnavailable('历史保存记录不完整，请先人工核验网盘结果', 'transfer_manual_review')
        if unfinished and unfinished['save_started_at']:
            pending = search.SearchResult(engine='panshare',source='resume',name=work.title,year='',
                                          poster='',episodes=[],share_url=unfinished['share_url'],
                                          pan_type=persisted_drive_id(unfinished))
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
            sticky = source_selection.season_candidates(*work.args[:3], work.variant, pref)
            for candidate in sticky[:4]:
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
                            from quark_vod.engine.transfer.transfer_runtime import _request_context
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
        search_deadline = time.monotonic() + config.TRANSFER_TIMEOUT
        try:
            report, candidates = playback_candidates.plan_candidates(
                work, title, aliases, pref, source_context, episode_metadata, tr,
                get_openlist=get_openlist, driver_for_share=driver_for_share,
                candidate_supported=_supported_candidate,
                inspection_executor=_inspection_executor,
                inspection_slots=_inspection_slots,
                close_database=db.close,
            )
        except Exception as exc:
            raise PlaybackUnavailable('片源搜索暂不可用，请稍后重试', 'search_unavailable') from exc
        viable_attempts = 0
        for candidate in candidates[:20]:
            if viable_attempts >= 8 or time.monotonic() > search_deadline:
                break
            result = attempt(candidate, preferred_tier=(pref.get('preferred_tier', '') if pref else ''))
            if result:
                return result
            if candidate.share_url not in non_viable_keys:
                viable_attempts += 1
        remaining = search_deadline - time.monotonic()
        if remaining >= 15 and search.deep_search_allowed(report):
            try:
                report = search.search_report_with_deep(
                    title, aliases=aliases, season=work.season, episode=work.episode,
                    first_report=report, force=True, use_cache=False,
                    deadline_seconds=remaining,
                )
                report, candidates = playback_candidates.plan_candidates(
                    work, title, aliases, pref, source_context, episode_metadata, tr,
                    get_openlist=get_openlist, driver_for_share=driver_for_share,
                    candidate_supported=_supported_candidate,
                    inspection_executor=_inspection_executor,
                    inspection_slots=_inspection_slots, close_database=db.close,
                    precomputed_report=report, skip_scope_keys=tried,
                    deadline=search_deadline,
                )
            except Exception:
                report = {**report, 'partial': True}
                candidates = []
            viable_attempts = 0
            for candidate in candidates[:12]:
                if viable_attempts >= 6 or time.monotonic() >= search_deadline:
                    break
                result = attempt(candidate, preferred_tier=(pref.get('preferred_tier', '') if pref else ''))
                if result:
                    return result
                if candidate.share_url not in non_viable_keys:
                    viable_attempts += 1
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


def _run(work, *, authorize=None):
    try:
        return _resolve_once(work, authorize=authorize)
    except PlaybackUnavailable:
        raise
    except coordination.Busy as exc:
        raise PlaybackUnavailable(str(exc), 'busy') from exc
    except Exception as exc:
        print(f'[{config.SERVICE_NAME}] 点播失败 {work.title}: {type(exc).__name__}', flush=True)
        raise PlaybackUnavailable('点播暂时失败，请稍后重试') from exc
    finally:
        db.close()


def _submit(work, *, authorize=None):
    # Only a newly admitted job runs this caller's authorization predicate.
    runner = _run if authorize is None else partial(_run, authorize=authorize)
    return _job_registry.submit(work.key, work, runner, PlaybackUnavailable)


def invalidate_transfer_cache(transfer_id):
    """Drop ready aliases for a reset transfer without touching other work."""
    _ready_cache.invalidate_transfer(transfer_id)


def _current_result(work, result):
    """A completed Future can be just as stale as a cache hit."""
    from quark_vod.engine.drives.drive_plugins import fingerprint
    from quark_vod.infrastructure.cache import media_cache
    try:
        with coordination.playback_lease():
            row = db.find_done_transfer(*work.args, **work.options)
            if (not row or row["id"] != result.transfer_id or row["remote_path"] != result.remote_path
                    or persisted_drive_id(row) != result.drive_id):
                return False
            with admitted_playback(row, local_only=True):
                return (result.drive_fingerprint == fingerprint(result.drive_id)
                        and result.media_version == media_cache.version(row))
    except (coordination.Busy, cleaner.CleanStreamError) as exc:
        raise PlaybackUnavailable("播放状态暂时无法核对", "saved_not_ready") from exc


def resolve_playback(work, *, authorize=None):
    # Resolve undated aliases before admission so they share one work key.
    work = Work(work.cat, db.library_title(*work.args, **work.options), work.season,
                work.episode, work.variant)
    cached = _ready_cache.get(work.key, time.monotonic())
    if cached:
        try:
            if _current_result(work, cached[1]):
                return cached[1]
        except Exception:
            _ready_cache.discard_if_same(work.key, cached)
            raise
        _ready_cache.discard_if_same(work.key, cached)
    if authorize is None:
        future, _ = _submit(work)
    else:
        _check_authorization(authorize)
        future, _ = _submit(work, authorize=authorize)
    try:
        result = future.result(timeout=config.TRANSFER_TIMEOUT)
    except PlaybackUnavailable as exc:
        # A manual waiter can have joined a cancelled automatic preheat.
        if authorize is None and exc.code == SUBSCRIPTION_CHANGED:
            raise PlaybackUnavailable("预热已取消，请重试播放") from exc
        raise
    except FutureTimeout as exc:
        raise PlaybackUnavailable("转存仍在后台执行，请稍后重试", "in_progress") from exc
    if not _current_result(work, result):
        raise PlaybackUnavailable("播放记录或驱动版本已变化，请重试", "transfer_result_changed")
    _ready_cache.put(work.key, time.monotonic() + READY_TTL, result)
    return result


def trigger_preheat_task(
    cat, title, season=0, episode=0, *, variant="", season_explicit=False,
    episode_explicit=False,
):
    cat, season, episode, resolved = _resolve_strm_row(
        cat, title, season, episode, variant=db.validate_variant(variant),
        season_explicit=season_explicit, episode_explicit=episode_explicit,
    )
    if not resolved:
        raise ValueError("未找到唯一匹配的片库作品，请核对分类、季集和版本")
    title = db.library_title(cat, title, season, episode, variant=variant)
    work = Work(cat, title, season, episode, variant)
    _, started = _submit(work)  # reservation precedes background execution
    if started:
        db.pin_item(work.cat, work.title, reason='preheated')
    return True, 'started' if started else 'in_progress'


def _cleanup_stale_transfers(max_age=3600):
    con = db._conn()
    with con:
        con.execute("UPDATE transfers SET status='failed',error='transfer interrupted',updated_at=? "
                    "WHERE status='searching' AND save_started_at IS NULL AND save_task_id IS NULL "
                    "AND save_target IS NULL AND save_file_fid IS NULL AND updated_at<?", (db.now(), db.now()-max_age))


def main():
    """Run the supported module entrypoint with the CLI's safe server settings."""
    from quark_vod.cli import main as run_cli

    return run_cli(["serve"])


if __name__ == "__main__":
    main()
