"""Coordinate publication of a verified playback URL and repair a failed save."""

import os

from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.domain.transfer_state import TransferConflict, pending_save, persisted_drive_id
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.transfer import replacement_journal
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.integrations.strm import strm_manager


def activate(cat, title, season, episode, direct_url, background_batch=False, *, variant=""):
    """Publish matching variants first. Repair only after the primary mapping is durable."""
    paths = sorted(strm_manager.activation_paths(cat, title, season, episode, variant=variant))
    if not paths:
        raise FileNotFoundError("没有可激活的同作品 STRM")
    remote = strm_manager.parse_live_remote_path(direct_url)
    changed = False
    for path in paths:
        url = (strm_manager.play_url(path, season, episode, remote, variant=variant)
               if remote else direct_url)
        if strm_manager.write_live(path, url):
            changed = True
            strm_manager.trigger_jellyfin_refresh_item(path, throttled=background_batch)

    primary = next((path for path in paths
                    if os.path.relpath(path, config.CINEMA2_DIR).split(os.sep)[0] == cat), paths[0])
    mapped = os.path.relpath(primary, config.CINEMA2_DIR).split(os.sep)
    storage_title = mapped[1] if mapped[0] == cat else title
    options = {"variant": variant} if variant else {}
    db.save_strm_map(cat, storage_title, season, episode, primary, **options)
    if remote:
        _repair_activation(cat, title, season, episode, remote, variant)
    return changed


def _repair_activation(cat, title, season, episode, remote, variant):
    """Repair an already saved, exact failed entry. Only replacement publishes staged rows."""
    row = db.get_transfer(cat, title, season, episode, variant=variant)
    if not row or row["status"] != "failed" or not row["remote_path"] or pending_save(row):
        return
    work = Work(cat, title, season, episode, variant)
    state = replacement_journal.read(work)
    if state and state["candidate_id"] == row["id"]:
        return
    service = DriveSession.for_row(row, capability="playback")
    if (persisted_drive_id(row) == service.drive_id and service.paths.contains(remote)
            and service.paths.write(row["remote_path"]) == service.paths.write(remote)):
        try:
            db.transfers().repair_activation(work, row)
        except TransferConflict as exc:
            raise TransferNotReady(str(exc)) from exc
