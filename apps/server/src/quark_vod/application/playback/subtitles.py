"""Optional same-directory Chinese sidecar saves with a durable no-blind-retry journal."""

import os
import stat
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_state import persisted_drive_id
from quark_vod.engine.drives import drive_protocol, drive_owners
from quark_vod.infrastructure.drives.runtime import protect_service
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.transfer.companions import matching_subtitles, subtitle_language
from quark_vod.engine.transfer.transfer_confirmation import verified_target
from quark_vod.domain.transfer_errors import SaveRejected
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import file_lock, playback_lease
from quark_vod.infrastructure.http import download_http
from quark_vod.infrastructure.storage import private, subtitle_intents
from quark_vod.integrations.strm import strm_manager


def _atomic_subtitle(target, data):
    previous = os.stat(target, follow_symlinks=False) if target.exists() else None
    if previous and not stat.S_ISREG(previous.st_mode):
        raise RuntimeError("字幕不是普通文件")
    attrs = (
        {
            name: os.getxattr(target, name, follow_symlinks=False)
            for name in os.listxattr(target, follow_symlinks=False)
        }
        if previous
        else {}
    )
    fd, tmp = tempfile.mkstemp(prefix=".subtitle-", dir=target.parent)
    try:
        os.fchmod(fd, stat.S_IMODE(previous.st_mode) if previous else 0o644)
        if previous:
            if os.geteuid() == 0:
                os.fchown(fd, previous.st_uid, previous.st_gid)
            elif previous.st_uid != os.geteuid() or previous.st_gid not in os.getgroups() + [os.getegid()]:
                raise PermissionError("无法保留字幕属主或组")
            else:
                os.fchown(fd, -1, previous.st_gid)
            os.fchmod(fd, stat.S_IMODE(previous.st_mode))
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for name, value in attrs.items():
            os.setxattr(tmp, name, value, follow_symlinks=False)
        if previous:
            now = os.stat(target, follow_symlinks=False)
            if (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) != (
                previous.st_dev,
                previous.st_ino,
                previous.st_size,
                previous.st_mtime_ns,
            ) or {
                name: os.getxattr(target, name, follow_symlinks=False)
                for name in os.listxattr(target, follow_symlinks=False)
            } != attrs:
                raise RuntimeError("字幕并发改变，停止覆盖")
        elif target.exists():
            raise RuntimeError("字幕路径并发创建，停止覆盖")
        os.replace(tmp, target)
    finally:
        if fd is not None:
            os.close(fd)
        if os.path.exists(tmp):
            os.unlink(tmp)


@protect_service
def _save_companion(transfer, work, row, intent):
    context = intent.state["context"]
    source = context["source"]
    selected = context["selected"]
    if not matching_subtitles(transfer, [source], selected, work.season, work.episode):
        return
    drive = transfer.drive
    binding = drive_owners.require(row, transfer)
    slot, original = context["slot"], source["file_name"]
    slot_fid = drive.folder_id(slot)
    if not slot_fid:
        raise RuntimeError("字幕目标目录不可确认")
    drive_protocol.verify_destination(binding, slot, slot_fid)

    def lookup():
        return verified_target(
            drive.list_folder(slot_fid), original, source.get("size"), intent.state.get("file_fid")
        )

    existing = lookup()
    if not existing:
        if intent.state.get("task_id"):
            drive.wait_task(intent.state["task_id"])
            existing = lookup()
        elif intent.state["phase"] == "queued":
            token, pwd, roots = transfer.resolve_share(context["share_url"], account="main")
            parent = str(source.get("parent_fid", "0"))
            files = roots if parent == "0" else drive.list_share_children(token, pwd, parent)
            fresh = [
                item
                for item in files
                if not item.get("dir")
                and str(item.get("fid")) == str(source["fid"])
                and item.get("file_name") == original
                and str(item.get("parent_fid", parent)) == parent
                and int(item.get("size") or 0) == int(source.get("size") or 0)
            ]
            if len(fresh) != 1:
                return
            if (
                drive.folder_id(slot) != slot_fid
                or dict(db.get_transfer_by_id(row["id"]) or {}) != row
                or drive_owners.require(row, transfer) != binding
            ):
                raise RuntimeError("字幕目标或账号已变化")
            intent = intent.submitting()
            try:
                task = drive.submit_save(token, pwd, dict(fresh[0], parent_fid=parent), slot_fid)
            except SaveRejected:
                intent.rejected()
                return
            intent = intent.accepted(task)
            if task:
                drive.wait_task(str(task))
            existing = lookup()
    if not existing:
        return
    intent = intent.saved(str(existing.get("fid", "")))
    if config.VOD_JELLYFIN_ENABLED:
        path = db.get_strm_path(*work.args, **work.options)
        if not path or not os.path.isfile(path) or os.path.islink(path):
            raise RuntimeError("字幕的媒体库入口尚未就绪")
        allowed = strm_manager.activation_paths(*work.args, **work.options)
        resolved = Path(path).resolve()
        if (
            not resolved.is_relative_to(Path(config.CINEMA2_DIR).resolve())
            or str(path) not in allowed
            or strm_manager.variant_from_path(path) != work.variant
        ):
            raise RuntimeError("字幕媒体库映射与作品版本不符")
        remote = slot + "/" + original
        drive.refresh_playback(drive.paths.play(remote))
        url = drive.direct_url(drive.paths.play(remote))
        req = urllib.request.Request(url, headers={"User-Agent": "quark-vod"})
        with download_http.urlopen(req, timeout=15) as response:
            data = response.read(15 * 1024**2 + 1)
        if len(data) > 15 * 1024**2:
            raise RuntimeError("字幕超过大小限制")
        # Keep generated sibling strictly in the validated STRM directory.
        extension = os.path.splitext(original)[1].lower()
        language = subtitle_language(original)
        target = Path(path).with_suffix("." + language + extension)
        if target.is_symlink():
            raise RuntimeError("字幕路径不能是符号链接")
        _atomic_subtitle(target, data)
    intent.complete()


def recover_pending(get_openlist, limit=4):
    """Read the current intent only after acquiring both business locks."""
    attempted = 0
    for transfer_id, fid in subtitle_intents.pending():
        if attempted >= limit:
            break
        try:
            with (
                playback_lease(),
                file_lock("subtitle:" + str(transfer_id), timeout=0),
                private.directory(subtitle_intents.root()) as directory,
            ):
                if directory is None:
                    continue
                intent = subtitle_intents.Intent.load(directory, transfer_id, fid)
                if not intent or intent.state.get("retry_after", 0) > time.time():
                    continue
                attempted += 1
                context = intent.state["context"]
                row = dict(db.get_transfer_by_id(transfer_id) or {})
                work = Work(*context["work"], variant=context.get("variant", ""))
                if (
                    not row
                    or row["status"] != "done"
                    or persisted_drive_id(row) != "quark"
                    or row["remote_path"].rsplit("/", 1)[0] != context["slot"]
                    or tuple(row[key] for key in ("cat", "title", "season", "episode")) != work.args
                    or (row["variant"] or "") != work.variant
                ):
                    continue
                service = TransferService.for_row(row, get_openlist(), capability="save")
                intent = intent.defer(time.time() + 300)
                _save_companion(service, work, row, intent)
        except Exception:
            # Each journal is isolated. Errors retain evidence for reconciliation.
            continue
    return attempted


class SubtitleRecovery:
    """Coalesce triggers, retaining a wake-up received during a recovery pass."""

    def __init__(self, get_openlist):
        self._get_openlist = get_openlist
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="subtitle-recovery")
        self._lock = threading.Lock()
        self._running = False
        self._again = False
        self._closed = False

    def schedule(self):
        with self._lock:
            if self._closed:
                return False
            if self._running:
                self._again = True
                return False
            self._executor.submit(self._run)
            self._running = True
            return True

    def _run(self):
        try:
            while True:
                with self._lock:
                    if self._closed:
                        self._running = False
                        return
                try:
                    recover_pending(self._get_openlist)
                except Exception as exc:
                    print(f"[{config.SERVICE_NAME}] 字幕恢复暂缓: {type(exc).__name__}", flush=True)
                with self._lock:
                    if not self._again:
                        self._running = False
                        return
                    self._again = False
        except BaseException:
            with self._lock:
                self._running = False
                self._again = False
            raise
        finally:
            db.close()

    def close(self):
        with self._lock:
            self._closed = True
            self._again = False
        self._executor.shutdown(wait=True)
