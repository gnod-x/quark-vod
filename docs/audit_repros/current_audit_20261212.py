"""Replay isolated audit fixtures against the installed package or --source checkout."""

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import argparse
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from unittest.mock import Mock, patch

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--work-dir", required=True, type=Path)
parser.add_argument("--source", action="store_true")
args = parser.parse_args()
task_dir = args.work_dir.resolve(strict=True)
if not task_dir.is_relative_to(Path("/tmp/ai-work")):
    parser.error("--work-dir must be a registered task directory below /tmp/ai-work")
scratch = tempfile.TemporaryDirectory(prefix="counterexamples-", dir=task_dir)
ROOT = Path(scratch.name)
for key in list(os.environ):
    if key.startswith(("VOD_", "HOMETHEATER_", "QUARK_", "JELLYFIN", "AI_", "TMDB_", "OPENLIST", "OPENAI")):
        os.environ.pop(key, None)
os.environ.update(
    VOD_BASE_DIR=str(ROOT),
    VOD_DATA_DIR=str(ROOT / "data"),
    VOD_STATE_DB=str(ROOT / "data/state.db"),
    VOD_CINEMA2_DIR=str(ROOT / "cinema"),
    AI_PARSE_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
    VOD_MAINTENANCE_ENABLED="0",
)

def forbid_network(*args, **kwargs):
    raise AssertionError("network access is forbidden in offline fixtures")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = forbid_network
if args.source:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/src"))

from quark_vod.application.playback import coordinator
from quark_vod.workers.scheduler import automation_runner as runner
from quark_vod.infrastructure.config import automation_settings as settings
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/tests"))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.integrations.strm import strm_manager
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.integrations.hometheater import vod_automation as va
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.domain.identity import Work


def report(name, value):
    print(json.dumps({"case": name, **value}, ensure_ascii=False), flush=True)


def manual_disabled():
    before = settings.get_settings()
    job = runner.enqueue("digest", before["revision"], dry_run=False, manual_run=True)
    result = runner.run_next(run_id=job["run_id"])
    detail = runner.run_detail(job["run_id"])
    report("paused_task_real_manual_run", {
        "enabled": before["tasks"]["digest"]["enabled"],
        "accepted": job["status"],
        "actual_status": result["status"],
        "exit_code": result["exit_code"],
        "events": detail["events"],
        "plan_unchanged": settings.get_settings() == before,
    })


def lock_names():
    work = Work("series", "Fixture (2026)", 1, 1)
    name = coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
    entered = threading.Event()

    def other_writer():
        with coordination.file_lock(name, timeout=4):
            entered.set()

    with coordination.file_lock(name, timeout=4):
        thread = threading.Thread(target=other_writer)
        thread.start()
        simultaneous = entered.wait(1)
    thread.join(2)
    if simultaneous or not entered.is_set():
        raise AssertionError("same-season writers must take turns on the work lock")
    report("same_season_lock_names", {"overlap": simultaneous, "completed": entered.is_set()})


def publisher_activation_race():
    work = Work("series", "RaceFixture (2026)", 1, 1)
    path = Path(config.CINEMA2_DIR) / work.cat / work.title / "Season 01" / "RaceFixture - S01E01.strm"
    path.parent.mkdir(parents=True, exist_ok=True)
    initial = config.PENDING_BASE_URL + "/pending?cat=series&t=RaceFixture+%282026%29&s=1&e=1"
    path.write_text(initial + "\n")
    db.save_strm_map(*work.args, str(path))
    checked_pending = threading.Event()
    release_write = threading.Event()
    errors = []
    real_atomic = strm_manager._atomic_write

    def delayed_atomic(target, content):
        if threading.current_thread().name == "publisher-fixture":
            checked_pending.set()
            if not release_write.wait(3):
                raise TimeoutError("fixture not released")
        return real_atomic(target, content)

    def publisher():
        try:
            tm.add_pending_strm(str(path), *work.args)
        except Exception as exc:
            errors.append(type(exc).__name__)

    with patch.object(strm_manager, "_atomic_write", side_effect=delayed_atomic):
        with coordination.playback_lease(), coordination.file_lock(
            coordination.work_lock_name(work.cat, work.title, work.season, work.variant)
        ):
            thread = threading.Thread(target=publisher, name="publisher-fixture")
            thread.start()
            reached = checked_pending.wait(1)
            active_url = config.PENDING_BASE_URL + "/play?cat=series&t=RaceFixture+%282026%29&s=1&e=1&r=synthetic"
            strm_manager.write_live(str(path), active_url)
            activated = path.read_text().strip() == active_url
            release_write.set()
        thread.join(3)
        if thread.is_alive() or errors:
            raise AssertionError("publisher failed to complete")
    report("publisher_overwrites_new_activation", {
        "publisher_checked_while_resolver_holds_locks": reached,
        "activation_written": activated,
        "final_state_pending": strm_manager.is_pending(path.read_text().strip()),
        "errors": errors,
    })


def repeated_publish():
    item = {"id": 123, "title": "Fixture", "release_date": "2026-01-01"}
    row = {"tmdb_id": 123, "cat": "movie", "title": "Fixture (2026)",
           "media_type": "movie", "metadata": {"item": item, "detail": {}}}
    with ExitStack() as stack:
        stack.enter_context(patch.object(va, "gate_media", return_value=({0: {0}}, True)))
        stack.enter_context(patch.object(tm, "gen_movie_nfo"))
        stack.enter_context(patch.object(tm, "download_poster"))
        stack.enter_context(patch.object(tm, "download_fanart"))
        stack.enter_context(patch.object(va, "notify"))
        first = va.publish_staged(row)
        second = va.publish_staged(row)
    movie_path = Path(config.CINEMA2_DIR) / row["cat"] / row["title"] / (row["title"] + ".strm")
    report("repeat_publish_existing_pending", {
        "first_published": first["published"], "second_published": second["published"],
        "actual_files_for_movie": int(movie_path.is_file()),
    })


def ghost_pending_roundtrip():
    import urllib.parse
    folder = Path(config.CINEMA2_DIR) / "movie" / "Fixture (2026)"
    path = folder / "Fixture (2026).strm"
    (folder / "movie.nfo").write_text("<movie><tmdbid>123</tmdbid><year>2026</year></movie>")
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(path.read_text().strip()).query)
    from quark_vod.integrations.hometheater import daily_update_and_prune as daily
    with patch.object(coordination, "ensure_idle"), patch.object(daily, "get_protected_titles", return_value=set()), patch.object(
        va, "source_evidence", return_value={"no_source": True, "complete": True}
    ) as inspect:
        result = va.retire_ghosts(limit=10)
    report("generated_pending_ghost_roundtrip", {
        "generated_query_keys": sorted(params), "protected": result["protected"],
        "retired": result["retired"], "source_checks": inspect.call_count,
    })


def incomplete_openlist():
    client = object.__new__(OpenListClient)
    for label, data in (
        ("missing_data", None),
        ("missing_content_positive_total", {"total": 3}),
        ("truncated_content", {"total": 2, "content": [
            {"name": "known.mkv", "size": 100, "is_dir": False}]}),
    ):
        with patch.object(client, "_request", return_value={"code": 200, "data": data}):
            try:
                result = client.list("/drive/vod")
                report("openlist_" + label, {"accepted": True, "items_returned": len(result)})
            except Exception as exc:
                report("openlist_" + label, {"accepted": False, "error": type(exc).__name__})


def quota_unknown_sibling():
    from quark_vod.workers.cleanup import cleanup
    from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
    from quark_vod.engine.transfer.transfer import TransferService

    gib = 1024**3
    slot = config.QUARK_VOD_ROOT + "/vod_synthetic"
    tid = history.seed("movie", "QuotaFixture (2026)", 0, 0, status="done",
                             remote_path=slot + "/known.mkv", file_size=80 * gib)
    local_path = Path(config.CINEMA2_DIR) / "movie" / "QuotaFixture (2026)" / "QuotaFixture (2026).strm"
    local_path.parent.mkdir(parents=True, exist_ok=True)
    import urllib.parse
    local_path.write_text(config.PENDING_BASE_URL + "/play?" + urllib.parse.urlencode({
        "cat": "movie", "t": "QuotaFixture (2026)", "s": 0, "e": 0, "r": slot + "/known.mkv"}))
    db.save_strm_map("movie", "QuotaFixture (2026)", 0, 0, str(local_path))
    ol = Mock()
    inventories = {
        config.QUARK_VOD_ROOT: [
            {"name": "vod_synthetic", "is_dir": True, "size": 0},
            {"name": "other", "is_dir": True, "size": 0},
        ],
        slot: [
            {"name": "known.mkv", "is_dir": False, "size": 80 * gib},
            {"name": "unregistered-personal.mkv", "is_dir": False, "size": 20 * gib},
        ],
        config.QUARK_VOD_ROOT + "/other": [
            {"name": "unmanaged.mkv", "is_dir": False, "size": 300 * gib},
        ],
    }
    ol.list.side_effect = inventories.__getitem__
    ol.remove.return_value = True
    service = TransferService(QuarkDrive(ol))
    service.drive.list_path = Mock(side_effect=inventories.__getitem__)
    with ExitStack() as stack:
        stack.enter_context(patch.object(coordination, "ensure_idle"))
        stack.enter_context(patch.object(cleanup, "resolve_quotas", return_value=(
            1700 * gib, 1400 * gib, 2000 * gib, 1900 * gib)))
        stack.enter_context(patch.object(cleanup, "get_protected_titles", return_value=set()))
        stack.enter_context(patch.object(cleanup.DriveSession, "for_row", return_value=service))
        stack.enter_context(patch("quark_vod.infrastructure.logging.operational_events.emit"))
        stack.enter_context(redirect_stdout(StringIO()))
        result = cleanup.enforce_vod_quota(ol=ol, verbose=False)
    report("quota_directory_with_unregistered_sibling", {
        "removed_entire_slot": any(call.args[0] == slot for call in ol.remove.call_args_list),
        "remove_calls": ol.remove.call_count,
        "files_in_slot": len(inventories[slot]),
        "registered_files_in_slot": 1,
        "local_entry_restored_pending": strm_manager.is_pending(local_path.read_text().strip()),
        "transfer_status": db.get_transfer_by_id(tid)["status"],
        "reported_freed_gib": result[1] // gib,
    })


def cleanup_failed_summary():
    from quark_vod.workers.cleanup import cleanup
    from quark_vod.integrations.hometheater import daily_update_and_prune as daily
    with (
        patch.object(cleanup, "clean_mismatched_short_dramas", return_value=0) as mismatch,
        patch.object(cleanup, "enforce_vod_quota", return_value=(0, 0, 0)) as quota,
        patch.object(cleanup, "run_cleanup", return_value=(0, 2, 0)) as expiry,
        patch("quark_vod.integrations.openlist.openlist_client.OpenListClient"),
    ):
        try:
            daily.run_inline_cleanup()
        except coordination.Busy:
            mismatch.assert_not_called()
            quota.assert_not_called()
            expiry.assert_not_called()
        else:
            raise AssertionError("Disabled maintenance must stop before cleanup")

        # Model an idle fixture after testing the real disabled-maintenance gate.
        with patch.object(coordination, "ensure_idle"), patch.object(daily, "get_protected_titles", return_value=set()):
            result = daily.run_inline_cleanup()
        expiry.assert_called_once_with()
        if result["complete"] or result["status"] != "partial" or result["errors"] != 2:
            raise AssertionError("Both failed deletions must reach the daily result")
    report("daily_cleanup_two_failed_deletions", result)


def error_page_readiness():
    from quark_vod.infrastructure.http import download_http
    from quark_vod.integrations.hometheater import daily_update_and_prune as daily

    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.status = 200
    response.headers = {"Content-Type": "text/plain"}
    response.read.return_value = b"<html>upstream unavailable</html>"
    with patch.object(download_http, "urlopen", return_value=response):
        with coordinator.Playback() as runtime:
            ready = runtime.backend.wait_direct_url_ready("https://fixture.invalid/d/video", max_wait=0.1)

    service = Mock()
    service.remote_exists.return_value = True
    service.playback_url.return_value = "https://fixture.invalid/d/video"
    con = Mock()
    con.execute.return_value.fetchall.return_value = [{"remote_path": "/synthetic/video.mkv"}]
    response.headers = {"Content-Type": "text/html"}
    with patch.object(daily.vod_db, "_conn", return_value=con), \
         patch("quark_vod.engine.drives.sessions.DriveSession.for_row", return_value=service), \
         patch.object(download_http, "urlopen", return_value=response), \
         redirect_stdout(StringIO()):
        canary = daily.run_vod_canary_test(1)
    report("error_page_counted_readable", {
        "plain_text_html_accepted_ready": ready,
        "text_html_canary_readable": canary["readable"],
        "canary_sampled": canary["sampled"],
    })


if __name__ == "__main__":
    try:
        db.init_db()
        manual_disabled()
        lock_names()
        publisher_activation_race()
        repeated_publish()
        ghost_pending_roundtrip()
        incomplete_openlist()
        quota_unknown_sibling()
        cleanup_failed_summary()
        error_page_readiness()
    finally:
        db.close()
        scratch.cleanup()
