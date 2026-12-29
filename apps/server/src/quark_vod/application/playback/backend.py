"""Clients and verified access to the persisted playback drive."""

import threading
import time
import urllib.request
from contextlib import contextmanager

from quark_vod.engine.transfer import media_probe
from quark_vod.domain.identity import Work, same_title
from quark_vod.domain.playback import PlaybackUnavailable
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.engine.drives import drive_owners
from quark_vod.infrastructure.drives.runtime import DrivePluginError
from quark_vod.domain.shares import DriveError
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.transfer.transfer_confirmation import verified_target
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import cleaner, download_http
from quark_vod.infrastructure.logging import operational_events
from quark_vod.integrations.openlist.openlist_client import OpenListClient


def validate_saved_identity(work, row, remote):
    """Apply the same canonical work check to saved GET and HEAD paths."""
    if row is None:
        raise PlaybackUnavailable("转存记录不存在", "transfer_missing")
    mapped_title = db.library_title(
        row["cat"],
        row["title"],
        row["season"],
        row["episode"],
        variant=row["variant"] or "",
    )
    saved_work = Work(row["cat"], mapped_title, row["season"], row["episode"], row["variant"] or "")
    if (
        saved_work.cat != work.cat
        or saved_work.season != work.season
        or saved_work.episode != work.episode
        or saved_work.variant != work.variant
        or not same_title(saved_work.title, work.title)
        or row["remote_path"] != remote
    ):
        raise PlaybackUnavailable("转存结果与当前任务不一致，已保留原记录", "transfer_result_changed")
    return row


class PlaybackBackend:
    """Lazy login, failure backoff and optional preferred Quark service."""

    def __init__(self):
        self._lock = threading.RLock()
        self._login_lock = threading.RLock()
        self._closed = False
        self._reset()

    def _reset(self):
        self._revision = object()
        self._settings = None
        self._openlist = None
        self._transfer = None
        self._generation = None
        self.login_error = ""
        self._retry_at = 0.0
        self.probes = cleaner.StreamProbes()

    def reset(self):
        with self._lock:
            if not self._closed:
                self._reset()

    def close(self):
        with self._lock:
            self._closed = True
            self._reset()

    @contextmanager
    def _client_lock(self, lock):
        deadline = getattr(_request_context, "deadline", None)
        timeout = -1 if deadline is None else max(0, deadline - time.monotonic())
        if not lock.acquire(timeout=timeout):
            raise PlaybackUnavailable("播放后端检查预算耗尽")
        try:
            yield
        finally:
            lock.release()

    def _require_current(self, revision=None):
        if self._closed:
            raise PlaybackUnavailable("播放服务已关闭", "busy")
        if revision is not None and revision is not self._revision:
            raise PlaybackUnavailable("播放配置已变化", "transfer_result_changed")

    def get_openlist(self):
        with self._client_lock(self._login_lock):
            # A slow login serializes other logins, never reset or shutdown.
            with self._client_lock(self._lock):
                self._require_current()
                settings = config.playback_settings()
                if self._settings != settings:
                    if self._settings is not None:
                        self._reset()
                    self._settings = settings
                if self._openlist is not None:
                    return self._openlist
                if time.monotonic() < self._retry_at:
                    return None
                revision = self._revision
            try:
                client = OpenListClient(settings.api, settings.user, settings.password)
            except Exception as exc:
                operational_events.emit("playback_backend_failed", exc)
                with self._client_lock(self._lock):
                    self._require_current(revision)
                    self.login_error = type(exc).__name__
                    self._retry_at = time.monotonic() + 10
                return None
            with self._client_lock(self._lock):
                self._require_current(revision)
                if settings != config.playback_settings():
                    raise PlaybackUnavailable("播放配置已变化", "transfer_result_changed")
                self._openlist = client
                self.login_error = ""
                return client

    def get_transfer(self):
        with self._client_lock(self._login_lock):
            with self._client_lock(self._lock):
                self._require_current()
                before_login = self._revision
            client = self.get_openlist()
            if client is None:
                return None
            with self._client_lock(self._lock):
                revision = self._revision
                self._require_current(revision)
                if before_login is not revision and client is not self._openlist:
                    raise PlaybackUnavailable("播放配置已变化", "transfer_result_changed")
            try:
                drive_runtime.require_active("quark")
                generation = drive_runtime.token("quark")
                with self._client_lock(self._lock):
                    self._require_current(revision)
                    if self._transfer is not None and self._generation == generation:
                        return self._transfer
                transfer = TransferService.for_row({"pan_type": "quark"}, client)
                with self._client_lock(self._lock):
                    self._require_current(revision)
                    self._transfer = transfer
                    self._generation = generation
                    return transfer
            except (DriveError, DrivePluginError):
                # A stopped Quark drive must not block other drives.
                return None

    def wait_direct_url_ready(
        self, direct_url, remote_path=None, max_wait=13, transfer=None, expected_size=None
    ):
        prior = getattr(_request_context, "deadline", None)
        deadline = time.monotonic() + max_wait
        if prior is not None:
            deadline = min(deadline, prior)
        _request_context.deadline = deadline
        try:
            return self._probe_direct_url_ready(direct_url, remote_path, deadline, transfer, expected_size)
        finally:
            _request_context.deadline = prior

    def _probe_direct_url_ready(self, direct_url, remote_path, deadline, transfer, expected_size):
        probes = self.probes
        delays = iter((0.5, 1.0, 2.0, 3.5, 5.0))
        while time.monotonic() < deadline:
            if remote_path:
                try:
                    if transfer is not None:
                        drive = transfer.drive
                        drive.refresh_playback(drive.paths.play(remote_path))
                    else:
                        client = self.get_openlist()
                        if client is not None:
                            client.refresh_path_tree(config.play_path(remote_path))
                except PlaybackUnavailable:
                    return False
                except Exception:
                    # The actual range response is authoritative until the deadline.
                    pass
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                req = urllib.request.Request(direct_url, headers=media_probe.HEADERS)
                with download_http.urlopen(req, timeout=min(4, remaining)) as response:
                    head = media_probe.read_response(response, expected_size)
                    if head and time.monotonic() < deadline:
                        probes.remember_probe(direct_url, head)
                        return True
            except Exception:
                pass
            delay = next(delays, 5)
            if time.monotonic() + delay >= deadline:
                break
            time.sleep(delay)
        operational_events.emit("playback_backend_failed")
        return False

    def remote_still_exists(self, row):
        """Return None when a legacy inventory cannot confirm either presence or loss."""
        with coordination.playback_lease(), self.admitted_playback(row) as driver:
            return self._remote_exists(row, driver)

    @staticmethod
    def _remote_exists(row, driver):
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

    def playback_driver(self, row, *, local_only=False):
        """Resolve the persisted owner; cache checks must not log in to OpenList."""
        if row is None:
            raise PlaybackUnavailable("转存记录不存在", "transfer_missing")
        try:
            client = None if local_only else self.get_openlist()
            return TransferService.for_row(row, client, capability="playback")
        except (DriveError, DrivePluginError) as exc:
            raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
        except TransferNotReady as exc:
            raise PlaybackUnavailable(
                "原任务账号或目录绑定无法确认，已保留原记录", "transfer_owner_unavailable"
            ) from exc

    @contextmanager
    def admitted_playback(self, row, *, local_only=False):
        """Check persistent ownership and take the exact generation's operation lease."""
        transfer = self.playback_driver(row, local_only=local_only)
        try:
            with drive_runtime.operation(transfer):
                yield transfer
        except (DriveError, DrivePluginError) as exc:
            raise PlaybackUnavailable("该记录所属网盘当前不支持播放", "unsupported_drive") from exc
        except TransferNotReady as exc:
            raise PlaybackUnavailable("播放账号或通道尚未通过核验，原任务已保留", "saved_not_ready") from exc

    @contextmanager
    def admitted_url(self, row):
        """Keep the lease until HEAD has finished formatting the player link."""
        with self.admitted_playback(row) as transfer:
            yield transfer.playback_url(row["remote_path"])
