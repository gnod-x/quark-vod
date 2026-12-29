"""The playback resources of one API lifespan or one automation run."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial

from quark_vod.application.playback import media, resolution
from quark_vod.application.playback.backend import (
    PlaybackBackend,
    validate_saved_identity,
)
from quark_vod.application.playback.media import MediaStreams
from quark_vod.application.playback.playback_jobs import PlaybackJobRegistry
from quark_vod.application.playback.playback_ready import PlaybackReadyCache
from quark_vod.application.playback.prefetch import SmartPrefetcher
from quark_vod.application.playback.subtitles import SubtitleRecovery
from quark_vod.domain.identity import Work, media_kind, same_title, split_title
from quark_vod.domain.playback import (
    SUBSCRIPTION_CHANGED,
    PlaybackResult,
    PlaybackUnavailable,
)
from quark_vod.domain.transfer_state import persisted_drive_id
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import cleaner
from quark_vod.engine.transfer import strm_activation

READY_TTL = 300


def _resolve_strm_row(
    cat,
    title,
    season=0,
    episode=0,
    *,
    variant="",
    season_explicit=False,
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
        episode_explicit or season_explicit or (cat and media_kind(cat, season) == "movie")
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
        "SELECT cat,title,season,episode FROM strm_map WHERE "
        + " AND ".join(filters)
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


@dataclass(frozen=True, slots=True)
class PlaybackGeneration:
    number: int
    settings: config.PlaybackSettings


class Playback:
    """Own all playback resources until accepted jobs and their children drain."""

    def __init__(self, *, heal_remote=None):
        self._lock = threading.RLock()
        self._closed = False
        self._epoch = 0
        self._settings = None
        self._capability = {}
        self._drained = threading.Event()
        self.backend = PlaybackBackend()
        self.ready = PlaybackReadyCache(capacity=64)
        self.jobs = PlaybackJobRegistry(max_pending=16, max_workers=4)
        self.inspections = ThreadPoolExecutor(max_workers=3, thread_name_prefix="vod-preview")
        self.inspection_slots = threading.BoundedSemaphore(6)
        self.media = MediaStreams(heal_remote)
        self.subtitles = SubtitleRecovery(self.backend.get_openlist)
        self.prefetch = SmartPrefetcher(self.trigger_preheat_task)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self._lock:
            already_closing = self._closed
            self._closed = True
            if not already_closing:
                self.media.stop()
                self.prefetch.stop()
        if already_closing:
            self._drained.wait()
            return
        # Stop producers first. Accepted saves must finish with all their
        # dependencies still available. Never join threads under the state lock.
        with ExitStack() as cleanup:
            cleanup.callback(self._release)
            cleanup.callback(self.backend.close)
            cleanup.callback(self.ready.clear)
            cleanup.callback(self.media.close)
            cleanup.callback(self.subtitles.close)
            cleanup.callback(self.inspections.shutdown, wait=True, cancel_futures=True)
            cleanup.callback(self.jobs.close)
            cleanup.callback(self.prefetch.close)

    def _release(self):
        with self._lock:
            self._settings = None
            self._capability.clear()
            self._drained.set()

    def reset_clients(self):
        with self._lock:
            if self._closed:
                return
            self.backend.reset()
            self._invalidate()

    def _invalidate(self):
        self._epoch += 1
        self.ready.clear()
        self._capability.clear()
        self.media.reset()
        self.prefetch.reset()

    def latest_capability(self):
        with self._lock:
            self._stamp()
            return self._capability.copy()

    def probe_capability(self, probe):
        with self._lock:
            self._require_open()
            stamp = self._stamp()
        result = probe(self.backend)
        with self._lock:
            self._require_open()
            self._check_generation(stamp)
            self._capability = result.copy()
            return result

    def invalidate_transfer_cache(self, transfer_id):
        with self._lock:
            self.ready.invalidate_transfer(transfer_id)

    def _stamp(self):
        # Include effective settings even if another application in this
        # process reloaded them. The local epoch also covers same-value resets.
        with self._lock:
            if self._drained.is_set():
                raise PlaybackUnavailable("播放服务已关闭", "busy")
            current = config.playback_settings()
            if self._settings is not None and current != self._settings:
                if self._closed:
                    raise PlaybackUnavailable("播放服务正在关闭", "busy")
                self._invalidate()
            self._settings = current
            return PlaybackGeneration(self._epoch, current)

    def _check_generation(self, stamp):
        if stamp != self._stamp():
            raise PlaybackUnavailable("播放配置已变化，请重试", "transfer_result_changed")

    def _require_open(self):
        if self._closed:
            raise PlaybackUnavailable("播放服务正在关闭", "busy")

    def finish(self, work, tid, remote, *, stamp=None, before_activate=None):
        if stamp is None:
            stamp = self._stamp()
        else:
            self._check_generation(stamp)
        row = validate_saved_identity(work, db.get_transfer_by_id(tid), remote)
        try:
            title = db.library_title(
                row["cat"],
                row["title"],
                row["season"],
                row["episode"],
                variant=row["variant"] or "",
            )
            canonical = Work(row["cat"], title, row["season"], row["episode"], row["variant"] or "")
            with self.backend.admitted_playback(row) as transfer:
                self._check_generation(stamp)
                result = self._finish_owned(
                    canonical, tid, remote, row, transfer, stamp, before_activate=before_activate
                )
        finally:
            # The transfer may already own durable sidecar intents even when
            # the media probe fails. A wake-up never authorizes a cloud write.
            try:
                self.subtitles.schedule()
            except RuntimeError:
                # Recovery remains possible from disk after executor failure.
                print(f"[{config.SERVICE_NAME}] 字幕恢复队列暂不可用", flush=True)
        with self._lock:
            self._check_generation(stamp)
            if not self._closed and self.prefetch.thread is not None:
                self.prefetch.schedule(canonical, generation=stamp)
        return result

    def _finish_owned(self, work, tid, remote, row, transfer, stamp, *, before_activate=None):
        url = transfer.playback_url(remote)
        if not self.backend.wait_direct_url_ready(
            url, remote_path=remote, transfer=transfer, expected_size=row["file_size"]
        ):
            raise PlaybackUnavailable("文件已转存，播放通道暂未就绪，请稍后重试", "saved_not_ready")
        self._check_generation(stamp)
        url = media.bind_clean_url(row, self.backend.probes.clean_url_if_obfuscated(url))
        # Standalone installs have no pre-generated Jellyfin STRM library. Returning
        # the verified media URL needs no filesystem mutation. Keep the strict
        # activation gate for integrated deployments (including mapping failures).
        self._check_generation(stamp)
        if before_activate is not None:
            before_activate()
            self._check_generation(stamp)
        if stamp.settings.jellyfin_enabled:
            try:
                strm_activation.activate(*work.args, url, **work.options)
            except TransferNotReady:
                raise  # admitted_playback maps retryable conflicts to saved_not_ready.
            except Exception as exc:
                raise PlaybackUnavailable("文件可读，但片库映射更新失败", "activation_failed") from exc
        # This is a successful resolution/access, not proof of actual watch progress.
        # No automatic permanent pin; real watch/favourite protection comes from Jellyfin.
        self._check_generation(stamp)
        db.record_access(tid)
        url = media.player_url(row, url)
        drive_id = persisted_drive_id(row)
        result = PlaybackResult(
            url, tid, remote, drive_id, drive_runtime.fingerprint(drive_id), media.version(row)
        )
        self._check_generation(stamp)
        return result

    def _current_result(self, work, result, leases):
        """A completed Future can be just as stale as a cache hit."""
        row = db.find_done_transfer(*work.args, **work.options)
        if (
            not row
            or row["id"] != result.transfer_id
            or row["remote_path"] != result.remote_path
            or persisted_drive_id(row) != result.drive_id
        ):
            return False
        leases.enter_context(self.backend.admitted_playback(row, local_only=True))
        return result.media_version == media.version(row)

    def _deliver(self, work, result, stamp, cached=None):
        """Keep maintenance and unload excluded through the publication decision."""
        try:
            with coordination.playback_lease(), ExitStack() as leases:
                if not self._current_result(work, result, leases):
                    return False
                with self._lock:
                    self._require_open()
                    self._check_generation(stamp)
                    if result.drive_fingerprint != drive_runtime.fingerprint(result.drive_id):
                        return False
                    if cached is not None:
                        return self.ready.get(work.key, time.monotonic()) is cached
                    self.ready.put(work.key, time.monotonic() + READY_TTL, result)
                    return True
        except (coordination.Busy, cleaner.CleanStreamError) as exc:
            raise PlaybackUnavailable("播放状态暂时无法核对", "saved_not_ready") from exc

    def _plan(self, stamp=None):
        stamp = stamp or self._stamp()
        return resolution.Resolution(
            self.backend,
            self.inspections,
            self.inspection_slots,
            partial(self.finish, stamp=stamp),
            partial(self._check_generation, stamp),
        )

    def _run(self, work, *, stamp, authorize=None):
        try:
            self._check_generation(stamp)
            return resolution.resolve_once(self._plan(stamp), work, authorize=authorize)
        except PlaybackUnavailable:
            raise
        except coordination.Busy as exc:
            raise PlaybackUnavailable(str(exc), "busy") from exc
        except Exception as exc:
            print(f"[{config.SERVICE_NAME}] 点播失败 {work.title}: {type(exc).__name__}", flush=True)
            raise PlaybackUnavailable("点播暂时失败，请稍后重试") from exc
        finally:
            db.close()

    def _submit(self, work, *, stamp=None, authorize=None):
        # Only a newly admitted job runs this caller's authorization predicate.
        with self._lock:
            self._require_open()
            if stamp is None:
                stamp = self._stamp()
            self._check_generation(stamp)
            runner = partial(self._run, stamp=stamp, authorize=authorize)
            return self.jobs.submit(work.key, work, runner, PlaybackUnavailable, generation=stamp)

    def resolve_playback(self, work, *, authorize=None):
        # Undated aliases and the canonical work share one reservation.
        work = Work(
            work.cat, db.library_title(*work.args, **work.options), work.season, work.episode, work.variant
        )
        with self._lock:
            self._require_open()
            stamp = self._stamp()
            cached = self.ready.get(work.key, time.monotonic())
        if cached:
            try:
                if self._deliver(work, cached[1], stamp, cached):
                    return cached[1]
            except Exception:
                self.ready.discard_if_same(work.key, cached)
                raise
            self.ready.discard_if_same(work.key, cached)
        resolution.check_authorization(authorize)
        future, _ = self._submit(work, stamp=stamp, authorize=authorize)
        try:
            result = future.result(timeout=config.TRANSFER_TIMEOUT)
        except PlaybackUnavailable as exc:
            # A manual waiter can have joined a cancelled automatic preheat.
            if authorize is None and exc.code == SUBSCRIPTION_CHANGED:
                raise PlaybackUnavailable("预热已取消，请重试播放") from exc
            raise
        except FutureTimeout as exc:
            raise PlaybackUnavailable("转存仍在后台执行，请稍后重试", "in_progress") from exc
        if not self._deliver(work, result, stamp):
            raise PlaybackUnavailable("播放记录或驱动版本已变化，请重试", "transfer_result_changed")
        return result

    def trigger_preheat_task(
        self,
        cat,
        title,
        season=0,
        episode=0,
        *,
        variant="",
        season_explicit=False,
        episode_explicit=False,
        stamp=None,
    ):
        cat, season, episode, resolved = _resolve_strm_row(
            cat,
            title,
            season,
            episode,
            variant=db.validate_variant(variant),
            season_explicit=season_explicit,
            episode_explicit=episode_explicit,
        )
        if not resolved:
            raise ValueError("未找到唯一匹配的片库作品，请核对分类、季集和版本")
        title = db.library_title(cat, title, season, episode, variant=variant)
        work = Work(cat, title, season, episode, variant)
        _, started = self._submit(work, stamp=stamp)
        if started:
            db.pin_item(work.cat, work.title, reason="preheated")
        return True, "started" if started else "in_progress"
