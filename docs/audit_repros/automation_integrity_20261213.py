"""Offline regression probes originally collected on the 3.7.0 inventory release.

Run in a dedicated interpreter with --work-dir pointing at a registered
/tmp/ai-work task. The default imports an installed package. --source uses
the adjacent checkout. Only synthetic inventories and a temporary DB are used.
The JSON describes the observed behaviour, including expected safe controls.
"""
import argparse
import atexit
from contextlib import ExitStack, nullcontext, redirect_stdout
import email.message
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from unittest.mock import Mock, patch
import urllib.error
from urllib.parse import urlencode


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--work-dir", required=True, type=Path)
parser.add_argument("--source", action="store_true")
args = parser.parse_args()
task = args.work_dir.resolve(strict=True)
if not task.is_dir() or task.parent != Path("/tmp/ai-work"):
    parser.error("Select an existing task directory immediately under /tmp/ai-work")
scratch = tempfile.TemporaryDirectory(prefix="vod-audit-", dir=task)
atexit.register(scratch.cleanup)
root = Path(scratch.name)
for key in list(os.environ):
    if key.startswith(("VOD_", "QUARK_", "AI_", "OPENLIST", "TMDB_", "JELLYFIN",
                       "NOTIFY_", "HOMETHEATER_", "SELFHEAL_", "OPENAI_")):
        del os.environ[key]
os.environ.update(
    VOD_ENV_FILE="",
    VOD_BASE_DIR=str(root),
    VOD_DATA_DIR=str(root / "data"),
    VOD_STATE_DB=str(root / "data/state.db"),
    VOD_CINEMA2_DIR=str(root / "cinema"),
    VOD_JELLYFIN_ENABLED="1",
    VOD_MAINTENANCE_ENABLED="1",
    AI_PARSE_ENABLED="0",
    SELFHEAL_ENABLED="0",
)
if args.source:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/src"))


def forbid_network(*args, **kwargs):
    raise AssertionError("Network forbidden in audit fixture")


socket.create_connection = forbid_network
socket.socket.connect = forbid_network
socket.socket.connect_ex = forbid_network
from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.http import api_http
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/tests"))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.drives import drive_owners
from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.engine.drives.providers import quark_drive
from quark_vod.engine.search import search
from quark_vod.engine.matching import source_identity
from quark_vod.integrations.strm import strm_manager
from quark_vod.domain.identity import Work
from quark_vod.engine.drives.providers.quark_official import OfficialQuarkApi
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import SaveRejected, TransferNotReady
from quark_vod.integrations.hometheater import daily_update_and_prune as daily
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.integrations.hometheater import vod_automation as automation
from quark_vod.application.cinema import jobs as portal
from quark_vod.api.admin import transfer_admin_api


if not args.source and "site-packages" not in Path(config.__file__).resolve().parts:
    raise RuntimeError("Use an installed package or choose --source")
if not all(Path(p).resolve().is_relative_to(root) for p in (
        config.CINEMA2_DIR, config.STATE_DB, config.DATA_DIR)):
    raise RuntimeError("Fixture paths must be isolated")
config.ensure_dirs()
db.init_db()
atexit.register(db.close)


def candidate(title="Fixture", index=0):
    return search.SearchResult(
        "panshare", "fixture", title, "", "", [],
        share_url=f"https://pan.quark.cn/s/offlinefixture{index}",
    )


def probe_write_retry():
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.headers = email.message.Message()
    response.read.return_value = b'{"code":0,"data":{"task_id":"synthetic-task"}}'
    limited = urllib.error.HTTPError(
        quark_drive.QUARK_SHARE_SAVE, 429, "rate limited", {}, io.BytesIO(b"{}"),
    )
    requests = []

    def send(request, **kwargs):
        requests.append((request.method, request.data))
        if len(requests) == 1:
            raise limited
        return response

    with patch.object(config, "get_quark_cookie", return_value="fixture=synthetic"), \
            patch.object(quark_accounts.bucket, "acquire", return_value=True), \
            patch.object(api_http, "urlopen", side_effect=send), \
            patch.object(quark_drive.time, "sleep"):
        drive = quark_drive.QuarkDrive()
        with patch.object(drive, "_official_writer", return_value=None):
            try:
                drive.submit_save("synthetic-token", "offline-fixture", {
                    "fid": "synthetic-file", "share_fid_token": "synthetic-file-token",
                }, "synthetic-destination")
            except quark_drive.TransferFailed:
                if len(requests) != 1:
                    raise
    return {"post_calls": len(requests), "same_payload_replayed": len(requests) > 1 and requests[0] == requests[-1]}


def probe_cleanup(mode, with_entry=True, size=100, switch=True):
    """Use real locks, SQLite, entry restoration and transfer dispatch."""
    label = f"{mode}_{with_entry}_{size}_{switch}"
    work = Work("movie", "Fixture " + label, 0, 0)
    target = f"{config.QUARK_VOD_ROOT}/vod_{label}/video.mkv"
    storage = Mock()
    storage.remove.return_value = True
    service = TransferService(QuarkDrive(storage))
    with patch.object(config, "get_quark_cookie", return_value="__uid=synthetic-a"):
        tid = history.saved(*work.args, target, 100, db.now() - 10)
        drive_owners.bind(tid, service)
        drive_owners.remember_file(tid, service, target, {'fid':'other-file', 'size':100})
        original_scope = service.drive.account_scope()
    path = Path(strm_manager.strm_path_for(*work.args))
    if with_entry:
        path.parent.mkdir(parents=True, exist_ok=True)
        query = urlencode({"cat": work.cat, "t": work.title, "s": 0, "e": 0, "r": target})
        path.write_text(config.PENDING_BASE_URL + "/play?" + query)
        db.save_strm_map(*work.args, str(path))
    new_leaf = {"name": "video.mkv", "size": size, "is_dir": False, "fid": "other-file"}
    with ExitStack() as stack:
        runtime = stack.enter_context(coordinator.Playback())
        for obj, key, value in (
            (config, "get_quark_cookie", "__uid=synthetic-b" if switch else "__uid=synthetic-a"),
            (coordination, "ensure_idle", None),
            (cleanup, "get_protected_titles", set()),
            (cleanup, "OpenListClient", storage),
            (runtime.backend, "get_openlist", storage),
            (runtime.backend, "get_transfer", service),
            (quark_drive.QuarkDrive, "list_path", [new_leaf]),
        ):
            stack.enter_context(patch.object(obj, key, return_value=value))
        changed = original_scope != service.drive.account_scope()
        if mode == "force":
            result = transfer_admin_api.admin_reset_transfer(tid, force=1, playback=runtime)
            outcome = 200 if isinstance(result, dict) and result.get("ok") else result.status_code
        else:
            outcome = cleanup.run_cleanup(verbose=False)
    row = db.get_transfer_by_id(tid)
    # Isolate subsequent expiry runs from this case, including protected controls.
    with db._conn() as con:
        con.execute("UPDATE cleanup_queue SET due_at=? WHERE transfer_id=?", (db.now() + 86400, tid))
    return {"scope_changed": changed, "result": outcome, "status": row["status"],
            "deletes": storage.remove.call_count, "entry_exists": path.exists(),
            "pending": path.exists() and strm_manager.is_pending(path.read_text())}


def probe_official_response(label, body):
    """Repeat a normal transfer after a synthetic, ambiguous HTTP 200 response."""
    work = Work("movie", "Example " + label, 0, 0)
    service = TransferService(QuarkDrive(Mock()))
    item = {"file_name": work.title + ".mkv", "size": 1024**3, "fid": "sample"}
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(body).encode()
    opener = Mock(return_value=response)
    writer = OfficialQuarkApi("synthetic", opener=opener)
    for name, value in (
        ("ensure_ready", None), ("ensure_root", None), ("mkdir", True), ("folder_id", "folder"),
        ("list_folder", []), ("check_write_ready", None), ("check_capacity", (True, 10**12)),
        ("resolve_share", ("synthetic", "offlinefixture", [item])),
        ("list_share_children", [item]), ("_official_writer", writer),
    ):
        setattr(service.drive, name, Mock(return_value=value))
    service.share_files = Mock(return_value=[item])
    service.select_share_video = Mock(return_value={"share": item, "size": item["size"]})
    attempts = []
    for _ in range(2):
        try:
            service.transfer(*work.args, "https://pan.quark.cn/s/offlinefixture")
        except (SaveRejected, TransferNotReady) as exc:
            row = db.get_transfer(*work.args)
            attempts.append({"error": type(exc).__name__, "intent": bool(row["save_started_at"]),
                             "task_saved": bool(row["save_task_id"])})
    return {"save_calls": opener.call_count, "attempts": attempts}


def probe_quality_starvation():
    for n in range(51):
        db.save_source_audit(
            "movie", f"Fixture-{n:02}", 0, 0, 1, 0,
            best_share_url="https://pan.quark.cn/s/offlinefixture", check_status="valid_hd",
        )
    with db._conn() as con:
        con.execute("UPDATE source_audits SET checked_at=id")
    work = Work("movie", "Fixture-50", 0, 0)
    history.seed(*work.args, status="done",
                       remote_path=config.QUARK_VOD_ROOT + "/vod_hd/Fixture.1080p.mkv",
                       file_size=2 * 1024**3, share_url="https://pan.quark.cn/s/offlinefixture")
    audit = db.get_source_audit(*work.args)
    hd_proven = bool(automation._old_upgrade_quality(audit))
    if not hd_proven:
        raise AssertionError("HD control must qualify before testing the search window")
    seen = []
    with patch.object(automation, "maintenance_window", return_value=nullcontext()), \
            patch.object(daily, "get_protected_titles", return_value={"Fixture-50"}), \
            patch.object(automation, "_old_upgrade_quality", side_effect=lambda row: seen.append(row["title"])):
        first = automation.quality_upgrade()
        second = automation.quality_upgrade()
    return {"eligible_position": 51, "old_hd_proven": hd_proven,
            "rounds_checked": [first["checked"], second["checked"]],
            "eligible_visited": "Fixture-50" in seen}


def probe_positive_coverage():
    selected = {"name": "Fixture.S01E01.2160p.mkv", "size": 1024**3,
                "share": {"fid": "exact", "file_name": "Fixture.S01E01.2160p.mkv", "size": 1024**3}}
    service = Mock()
    service.resolve_share.return_value = ("synthetic", "offline-fixture", [])
    service.share_files.return_value = []
    service.select_share_video.return_value = selected
    report = {"configured": True, "partial": False, "results": [candidate(index=i) for i in range(13)]}
    db.save_source_audit("tv", "Fixture", 1, 1, 1, 0,
                         best_share_url="https://pan.quark.cn/s/manualfixture",
                         check_status="selected_file")
    with patch.object(search, "search_report", return_value=report), \
            patch.object(search, "rank_candidates", return_value=report["results"]), \
            patch.object(automation, "OpenListClient", return_value=None), \
            patch("quark_vod.engine.transfer.transfer.TransferService.for_share", return_value=service), \
            patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *args: nullcontext()), \
            patch.object(strm_manager, "library_work_context", return_value=source_identity.WorkContext("Fixture", 1, 1)):
        result = automation.source_evidence("tv", "Fixture", 1, [1])
    saved = db.get_source_audit("tv", "Fixture", 1, 1)
    return {"target_episodes_found": list(result["found"]), "inspection_errors": result["errors"],
            "complete": result["complete"], "covered": result.get("covered"), "inspected_shares": service.resolve_share.call_count,
            "manual_status_after_automation": saved["check_status"]}


def probe_alias_context():
    service = TransferService(QuarkDrive())
    files = [{"fid": "alias-file", "file_name": "Alternate.Title.2026.1080p.mkv",
              "relative_path": "Alternate.Title.2026.1080p.mkv", "size": 1024**3,
              "is_dir": False}]
    context = source_identity.WorkContext("原始片名 (2026)", media_type="movie")
    kwargs = dict(aliases=("Alternate Title",))
    without_context = service.select_share_video(files, context.title, 0, 0, **kwargs)
    with_context = service.select_share_video(files, context.title, 0, 0, work_context=context, **kwargs)
    report = {"configured": True, "partial": False, "results": [candidate(context.title)]}
    service.drive.resolve_share = Mock(return_value=("synthetic", "offline-fixture", []))
    service.share_files = Mock(return_value=files)
    with patch.object(search, "search_report", return_value=report), \
            patch.object(search, "rank_candidates", return_value=report["results"]), \
            patch.object(automation, "OpenListClient", return_value=None), \
            patch("quark_vod.engine.transfer.transfer.TransferService.for_share", return_value=service), \
            patch("quark_vod.infrastructure.drives.runtime.operation", side_effect=lambda *args: nullcontext()):
        automated = automation.source_evidence("movie", context.title, 0, [0], **kwargs)
    return {"trusted_alias_matches_without_work_context": bool(without_context),
            "same_alias_matches_with_work_context": bool(with_context),
            "automation_found": bool(automated["found"]),
            "automation_complete": automated["complete"],
            "automation_reports_no_source": automated["no_source"],
            "automation_inspection_errors": automated["errors"]}


def probe_partial_staging():
    db.init_db()
    item = {"id": 999, "name": "Partial fixture", "first_air_date": "2026-01-01"}
    detail = {"status": "Ended", "seasons": [{"season_number": 1, "episode_count": 2}]}
    db.upsert_staging_media(999, "tv", item["name"], "2026", "tv", metadata={"item": item, "detail": detail})
    row = {"tmdb_id": 999, "cat": "tv", "title": item["name"], "media_type": "tv",
           "metadata": {"item": item, "detail": detail}}
    with ExitStack() as stack:
        stack.enter_context(patch.object(tm, "read_tmdb_key", return_value="synthetic"))
        stack.enter_context(patch.object(tm, "tmdb_object", return_value={"episodes": [{"episode_number": 1}, {"episode_number": 2}]}))
        stack.enter_context(patch.object(tm, "is_episode_aired", return_value=True))
        stack.enter_context(patch.object(automation, "source_evidence", return_value={
            "found": {1: {}}, "complete": False, "errors": 0,
        }))
        for name in ("gen_tv_nfo", "gen_season_nfo", "gen_episode_nfo", "download_poster", "download_fanart"):
            stack.enter_context(patch.object(tm, name))
        stack.enter_context(patch.object(automation, "notify"))
        result = automation.publish_staged(row)
    saved = db._conn().execute("SELECT status FROM staging_media WHERE tmdb_id=999").fetchone()[0]
    pending = [row["tmdb_id"] for row in db.list_staging_media(due_before=2**31)]
    calendar = db._conn().execute("SELECT COUNT(*) FROM airing_calendar WHERE tmdb_id=999").fetchone()[0]
    return {"calendar_rows": calendar, "published": result["published"], "partial": result["partial"],
            "persisted_status": saved, "selected_for_next_staging": 999 in pending}


def probe_cinema_job_restart():
    job_id = "syntheticJobIdentifier123"
    job = {"key": ("movie", "Already saved", 0, 0), "stage": "ready", "refresh_ok": True}
    target = config.QUARK_VOD_ROOT + '/vod_receipt/video.mkv'
    history.saved(*job['key'], target, 100, db.now() + 86400)
    entry = Path(strm_manager.strm_path_for(*job['key']))
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(config.PENDING_BASE_URL + '/play?' + urlencode({'r': target}))
    db.save_strm_map(*job['key'], str(entry))
    if hasattr(portal, '_job_receipt'):
        portal._job_receipt(job_id, job)
    portal._remember(portal._jobs, job_id, job)
    portal._jobs.clear()
    try:
        with patch.object(portal, "playback_links", return_value={}):
            status = portal.job_status(job_id)
        return {"status_after_process_cache_loss": status["state"], "durable_job_lookup": status["state"] == "ready"}
    except ValueError:
        return {"status_after_process_cache_loss": "expired", "durable_job_lookup": False}


def probe_daily_summary():
    from quark_vod.application.automation.automation_events import compact
    stage = daily._stage_summary({
        "name": "episodes", "status": "unconfirmed",
        "result": {"checked": 20, "errors": 20,
                   "error_counts": {"resource_busy": 2, "source_incomplete": 18}},
    })
    summary = compact({"stage": "result", "result": {"items": [stage]}})
    return {"stage_counts": stage["items"], "nested_counts": summary["result"]["items"][0]["items"]}


def probe_refresh_retry():
    """An existing local entry should not hide unfinished downstream work."""
    title = "Watched fixture"
    item = {"id": 1001, "name": title}
    detail = {"status": "Returning Series", "seasons": [{"season_number": 1}]}
    db.upsert_airing_calendar(1001, "tv", title, 1, "2025-01-01",
                              is_user_watching=True, metadata={"item": item, "detail": detail})
    db.save_source_audit("tv", title, 1, 1, 1, 1, check_status="valid_4k")
    with ExitStack() as mocks:
        mocks.enter_context(patch.object(tm, "read_tmdb_key", return_value="synthetic"))
        mocks.enter_context(patch.object(tm, "tmdb_object", return_value=detail))
        mocks.enter_context(patch.object(automation, "notify"))
        mocks.enter_context(patch.object(automation, "publish_staged", side_effect=[
            {"published": 1, "partial": False, "created_episodes": [1]},
            {"published": 0, "partial": False},
        ]))
        refresh = mocks.enter_context(patch.object(
            automation, "refresh_series", side_effect=[coordination.Busy("indexing"), "ready"]))
        resolve = mocks.enter_context(patch.object(coordinator.Playback, "resolve_playback"))
        first = automation.airing_chase()
        second = automation.airing_chase()
    return {"first": first, "second": second,
            "refresh_calls": refresh.call_count, "resolve_calls": resolve.call_count}


def run():
    return {
        "quality_upgrade": probe_quality_starvation(),
        "legacy_rate_limit": probe_write_retry(),
        "official_empty_object": probe_official_response("empty", {}),
        "official_missing_status_with_task": probe_official_response("missing", {"data": {"task_id": "example"}}),
        "official_success_without_task": probe_official_response("unknown", {"status": 0, "data": {}}),
        "manual_changed_account": probe_cleanup("force"),
        "manual_missing_entry": probe_cleanup("force", with_entry=False, switch=False),
        "expiry_changed_account": probe_cleanup("expiry"),
        "expiry_changed_size": probe_cleanup("expiry", size=200, switch=False),
        "expiry_missing_entry": probe_cleanup("expiry", with_entry=False, switch=False),
        "positive_coverage": probe_positive_coverage(),
        "alias_context": probe_alias_context(),
        "partial_staging": probe_partial_staging(),
        "refresh_retry": probe_refresh_retry(),
        "job_restart": probe_cinema_job_restart(),
        "daily_summary": probe_daily_summary(),
    }


try:
    with redirect_stdout(io.StringIO()):
        observations = run()
    print(json.dumps(observations, ensure_ascii=False, indent=2))
finally:
    db.close()
    scratch.cleanup()
