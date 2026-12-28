"""Check the fixed behaviours of the December 12 counterexamples.

By default verify an installed package. Use --source for the adjacent checkout.
All persistent fixtures are placed in an existing, registered /tmp/ai-work task.
Socket connections are forbidden; upstream protocols and external session guards
are simulated. The script never reads production state or authentic credentials.
"""

import argparse
import atexit
from contextlib import ExitStack
import email.message
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
import urllib.parse
import urllib.request
from urllib.response import addinfourl
from unittest.mock import Mock, patch


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--work-dir", required=True, type=Path)
parser.add_argument("--source", action="store_true")
args = parser.parse_args()
task_dir = args.work_dir.resolve(strict=True)
if not task_dir.is_dir() or not task_dir.is_relative_to(Path("/tmp/ai-work")):
    parser.error("--work-dir must be a registered task directory below /tmp/ai-work")

scratch = tempfile.TemporaryDirectory(prefix="post-fix-counterexamples-", dir=task_dir)
atexit.register(scratch.cleanup)
root = Path(scratch.name)
for key in list(os.environ):
    if key.startswith((
        "VOD_", "HOMETHEATER_", "QUARK_", "JELLYFIN", "AI_", "TMDB_",
        "OPENLIST", "OPENAI", "SELFHEAL_",
    )):
        os.environ.pop(key, None)
os.environ.update(
    VOD_BASE_DIR=str(root),
    VOD_DATA_DIR=str(root / "data"),
    VOD_STATE_DB=str(root / "data/state.db"),
    VOD_CINEMA2_DIR=str(root / "cinema"),
    VOD_ENV_FILE="",
    AI_PARSE_ENABLED="0",
    SELFHEAL_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
    VOD_MAINTENANCE_ENABLED="1",
)


def forbid_network(*args, **kwargs):
    raise AssertionError("network access is forbidden in offline counterexamples")


network_guard = ExitStack()
atexit.register(network_guard.close)
network_guard.enter_context(patch.object(socket, "create_connection", forbid_network))
network_guard.enter_context(patch.object(socket.socket, "connect", forbid_network))
network_guard.enter_context(patch.object(socket.socket, "connect_ex", forbid_network))

if args.source:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/src"))

from quark_vod.application.playback import coordinator
from quark_vod.application.playback import backend as playback_backend
from quark_vod.application.playback import media as media_links
from quark_vod.workers.cleanup import cleanup
import atexit
runtime = coordinator.Playback()
atexit.register(runtime.close)
from quark_vod.engine.drives import drive_owners
from quark_vod.integrations.strm import strm_manager
from quark_vod.api.admin import transfer_admin_api
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/tests"))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.cache import media_cache
from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.engine.drives.providers import quark_drive
from quark_vod.engine.transfer import replacement
from quark_vod.workers.maintenance import selfheal
from quark_vod.domain.identity import Work
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.integrations.hometheater import vod_automation as va
from quark_vod.integrations.openlist.openlist_client import OpenListClient
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.application.library import workbench_calendar as calendar

if not args.source and "site-packages" not in Path(config.__file__).resolve().parts:
    raise RuntimeError("run with the installed release Python, without repository PYTHONPATH")
atexit.register(db.close)
config.ensure_dirs()
db.init_db()
network_guard.enter_context(patch.object(cleanup, "get_protected_titles", return_value=set()))
network_guard.enter_context(patch.object(va, "notify"))
completed = []


def report(case, expected, **observed):
    for key, value in expected.items():
        if observed.get(key) != value:
            raise AssertionError(f"{case}: unexpected {key}; inspect the implementation")
    completed.append(case)
    print(json.dumps({"case": case, **observed}, ensure_ascii=False), flush=True)


def pending_entry(work):
    path = Path(strm_manager.strm_path_for(*work.args))
    path.parent.mkdir(parents=True, exist_ok=True)
    params = {"cat": work.cat, "t": work.title, "s": work.season, "e": work.episode}
    path.write_text(
        strm_manager.pending_prefix() + "?" + urllib.parse.urlencode(params) + "\n",
        encoding="utf-8",
    )
    db.save_strm_map(*work.args, str(path))
    return path


# Explicit Cookie replacement and clearing invalidate the rolled account.
with patch.object(config, "QUARK_COOKIE_STATE_FILE", ""):
    account = quark_accounts.AccountPool()
    with patch.object(quark_accounts, "pool", account):
        config.set_quark_cookie("__uid=fixture-old; session=old")
        drive = QuarkDrive()
        account.rolling(drive.get_cookie(), ["session=rolled"], drive.get_cookie())
        config.set_quark_cookie("__uid=fixture-new; session=new")
        report(
            "cookie_override",
            {"source_is_new": True, "drive_is_new": True},
            source_is_new="fixture-new" in config.get_quark_cookie(),
            drive_is_new="fixture-new" in drive.get_cookie(),
        )
        config.set_quark_cookie("")
        report(
            "cookie_clear",
            {"source_empty": True, "drive_empty": True},
            source_empty=not config.get_quark_cookie(),
            drive_empty=not drive.get_cookie(),
        )

# Native inventories must reject missing structures and duplicate pagination.
def rejected(operation, *args):
    try:
        operation(*args)
    except TransferFailed:
        return True
    return False


service = TransferService(QuarkDrive(Mock()))
service.drive.folder_id = Mock(return_value="fixture-parent")
for label, data in (
    ("missing_data", None),
    ("missing_list", {}),
    ("invalid_total", {"list": [], "_total": -1}),
):
    with patch.object(service.drive, "_request", return_value={"code": 0, "data": data}):
        remote = config.QUARK_VOD_ROOT + "/vod_fixture/known.mkv"
        report(
            "native_inventory_" + label,
            {"rejected": True, "preserved": True},
            rejected=rejected(service.remote_exists, remote),
            preserved=selfheal._remote_exists_batch(service, [remote])[remote],
        )
page = [
    {"fid": str(i), "file_name": f"{i}.mkv", "size": 100, "dir": False}
    for i in range(100)
]
with patch.object(
    service.drive, "_request", return_value={"code": 0, "data": {"list": page, "_total": 200}},
):
    report(
        "native_duplicate_pages",
        {"owned_rejected": True, "shared_rejected": True},
        owned_rejected=rejected(service.drive.list_folder, "fixture-parent", 100),
        shared_rejected=rejected(
            service.drive.list_share_children, "synthetic-token", "synthetic-share", "0"
        ),
    )


def bind_file(service, tid, remote):
    drive_owners.bind(tid, service)
    drive_owners.remember_file(tid, service, remote, {"fid": "original", "size": 100})


# Force reset must fail closed if the current inventory cannot be read.
config.set_quark_cookie("__uid=fixture-owner")
remote = config.QUARK_VOD_ROOT + "/vod_reset/known.mkv"
tid = history.saved("movie", "ResetFixture (2026)", 0, 0, remote, 100, db.now() + 86400)
bind_file(service, tid, remote)
service.delete_remote = Mock(return_value=True)
service.list_remote = Mock(side_effect=AssertionError("inspect the displaced directory first"))
with (
    patch.object(coordination, "ensure_idle"),
    patch.object(transfer_admin_api.TransferService, "for_row", return_value=service),
    patch.object(runtime.backend, "get_openlist", return_value=None),
    patch.object(runtime.backend, "get_transfer", return_value=service),
):
    result = transfer_admin_api.admin_reset_transfer(tid, force=1, playback=runtime)
report(
    "force_reset_identity",
    {"accepted": False, "deletes": 0, "listings": 1, "status": "done"},
    accepted=isinstance(result, dict) and result.get("ok"),
    deletes=service.delete_remote.call_count,
    listings=service.list_remote.call_count,
    status=db.get_transfer_by_id(tid)["status"],
)

# Replacement retirement rejects a same-named object whose size has changed.
old_remote = config.QUARK_VOD_ROOT + "/vod_old/known.mkv"
new_remote = config.QUARK_VOD_ROOT + "/vod_new/new.mkv"
old = history.saved(
    "movie", "ReplaceFixture (2026)", 0, 0, old_remote, 100, db.now() + 86400,
)
new = history.insert("movie", "ReplaceFixture (2026)", 0, 0)
history.saved(
    "movie", "ReplaceFixture (2026)", 0, 0, new_remote, 200, db.now() + 86400,
    row_id=new,
)
bind_file(service, old, old_remote)
service.list_remote = Mock(return_value=[{
    "name": "known.mkv", "is_dir": False, "size": 999, "fid": "replacement-object",
}])
service.delete_remote.reset_mock()
with db._conn() as con:
    con.execute("INSERT INTO replacement_commits VALUES (?, ?, ?)", (new, old, db.now()))
with patch.object(replacement, "_service_for_row", return_value=service):
    retired = replacement._retire_old(
        {"old_id": old, "candidate_id": new, "strm": [], "phase": "committed"}, service)
service.list_remote.assert_called_once_with(old_remote.rsplit("/", 1)[0])
report(
    "retire_changed_identity",
    {"retired": False, "deletes": 0, "old_status": "done"},
    retired=retired,
    deletes=service.delete_remote.call_count,
    old_status=db.get_transfer_by_id(old)["status"],
)

# Historical rows, including cleaned rows, must preserve a newer live entry and audit.
for old_status in ("done", "cleaned"):
    with patch.object(config, "VOD_JELLYFIN_ENABLED", True), patch.object(coordination, "ensure_idle"):
        work = Work("movie", "MultiSourceFixture " + old_status + " (2026)", 0, 0)
        old_remote = config.QUARK_VOD_ROOT + "/vod_mold_" + old_status + "/old.mkv"
        new_remote = config.QUARK_VOD_ROOT + "/vod_mnew_" + old_status + "/new.mkv"
        old = history.saved(*work.args, old_remote, 100, db.now() + 86400)
        if old_status == "cleaned":
            with db._conn() as con:
                con.execute("UPDATE transfers SET status='cleaned',remote_path=NULL WHERE id=?", (old,))
        new = history.insert(*work.args)
        history.saved(*work.args, new_remote, 200, db.now() + 86400, row_id=new)
        path = pending_entry(work)
        params = {"cat": work.cat, "t": work.title, "s": 0, "e": 0, "r": new_remote}
        strm_manager.write_live(
            str(path), config.PENDING_BASE_URL + "/play?" + urllib.parse.urlencode(params), force=True,
        )
        db.save_source_audit(*work.args, True, True)
        before = path.read_text(encoding="utf-8")
        result = transfer_admin_api.admin_reset_transfer(old, playback=runtime)
        report(
            "reset_old_shared_entry_" + old_status,
            {"accepted": True, "was_live": True, "now_pending": False, "unchanged": True,
             "newer_status": "done", "audit_missing": False},
            accepted=isinstance(result, dict) and result.get("ok"),
            unchanged=path.read_text(encoding="utf-8") == before,
            was_live=strm_manager.is_live(before.strip()),
            now_pending=strm_manager.is_pending(path.read_text(encoding="utf-8").strip()),
            newer_status=db.get_transfer_by_id(new)["status"],
            audit_missing=db.get_source_audit(*work.args) is None,
        )

# Standard urllib redirect processing, with synthetic in-memory HTTP responses.
seen = []


class SyntheticHTTP(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def http_open(self, request):
        seen.append({
            "host": urllib.parse.urlsplit(request.full_url).hostname,
            "cookie_present": bool(request.get_header("Cookie")),
            "method": request.get_method(),
        })
        headers = email.message.Message()
        if len(seen) == 1:
            headers["Location"] = "http://synthetic-sink.invalid/redirected"
            response = addinfourl(io.BytesIO(b""), headers, request.full_url, 302)
            response.msg = "Found"
        else:
            response = addinfourl(io.BytesIO(b'{"code":0,"data":{}}'), headers, request.full_url, 200)
            response.msg = "OK"
        return response

    https_open = http_open


build_opener = urllib.request.build_opener


with (
    patch.object(quark_accounts, "pool", quark_accounts.AccountPool()),
    patch.object(_request_context, "read_cookie", None, create=True),
    patch.object(_request_context, "read_generation", None, create=True),
    patch.object(config, "get_quark_cookie", return_value="session=synthetic-cookie"),
    patch.object(urllib.request, "build_opener", side_effect=lambda *handlers: build_opener(
        urllib.request.ProxyHandler({}), SyntheticHTTP(), *handlers,
    )),
):
    if not rejected(QuarkDrive()._request, quark_drive.QUARK_SHARE_TOKEN,
                    {"pwd_id": "synthetic-share"}, "POST"):
        raise AssertionError("redirect should be rejected")
report(
    "cookie_redirect",
    {"hops": [
        {"host": "drive.quark.cn", "cookie_present": True, "method": "POST"},
    ]},
    hops=seen,
)

# Real local self-heal state mutation, with only the cloud protocol simulated.
work = Work("movie", "HealFixture (2026)", 0, 0)
remote = config.QUARK_VOD_ROOT + "/vod_heal/video.mkv"
tid = history.saved(*work.args, remote, 100, db.now() + 86400)
path = pending_entry(work)
strm_manager.write_live(
    str(path), config.OPENLIST_PUBLIC + "/d" + urllib.parse.quote(config.play_path(remote)), force=True,
)
with (
    patch.object(service.drive, "_request", return_value={"code": 0, "data": None}),
    patch.object(config, "VOD_JELLYFIN_ENABLED", True),
    patch.object(coordination, "ensure_idle"),
):
    healed = selfheal._restore_missing_batch(
        service, {remote: [str(path)]}, rows_by_remote={remote: [db.get_transfer_by_id(tid)]},
    )
report(
    "malformed_inventory_heals_existing",
    {"restored": 0, "failed": 0, "status": "done", "pending": False},
    restored=healed[0],
    failed=healed[1],
    status=db.get_transfer_by_id(tid)["status"],
    pending=strm_manager.is_pending(path.read_text(encoding="utf-8").strip()),
)

# An explicit pin and recent access must stop force-reset deletion.
work = Work("movie", "ProtectedFixture (2026)", 0, 0)
remote = config.QUARK_VOD_ROOT + "/vod_protected/video.mkv"
tid = history.saved(*work.args, remote, 100, db.now() + 86400)
db.pin_item(work.cat, work.title, reason="manual")
db.record_access(tid)
service.delete_remote.reset_mock()
with (
    patch.object(coordination, "ensure_idle"),
    patch.object(transfer_admin_api.TransferService, "for_row", return_value=service),
    patch.object(runtime.backend, "get_openlist", return_value=None),
    patch.object(runtime.backend, "get_transfer", return_value=service),
):
    result = transfer_admin_api.admin_reset_transfer(tid, force=1, playback=runtime)
report(
    "force_reset_ignores_pin_and_access",
    {"pinned": True, "recent": True, "accepted": False, "deleted": 0},
    pinned=db.is_pinned(work.title),
    recent=db.recently_accessed(tid),
    accepted=isinstance(result, dict) and result.get("ok"),
    deleted=service.delete_remote.call_count,
)

# Ended status and a merely announced season require a completion receipt before retiring.
for label, detail in (
    ("ended", {
        "id": 1001, "status": "Ended", "seasons": [{"season_number": 1}],
        "last_episode_to_air": {"season_number": 1, "episode_number": 10},
    }),
    ("future_season", {
        "id": 1002, "status": "Returning Series",
        "seasons": [{"season_number": 1}, {"season_number": 2, "air_date": "2099-01-01"}],
        "next_episode_to_air": {
            "season_number": 1, "episode_number": 10, "air_date": "2026-12-12",
        },
    }),
):
    ident = detail["id"]
    title = "Chase " + label + " (2026)"
    db.upsert_airing_calendar(
        ident, "series", title, 1, "2026-01-01",
        metadata={"item": {"id": ident, "name": "Chase", "first_air_date": "2026-01-01"}},
    )
    current = next(row for row in db.list_airing_calendar() if row["tmdb_id"] == ident)
    with (
        patch.object(db, "list_airing_calendar", return_value=[current]),
        patch.object(tm, "read_tmdb_key", return_value="synthetic"),
        patch.object(tm, "tmdb_object", return_value=detail),
        patch.object(va, "publish_staged", return_value={"published": 0, "partial": False, "season_complete": False}) as publish,
        patch.object(va, "seed_calendar"),
    ):
        stats = va.airing_chase()
    saved = next(row for row in db.list_airing_calendar() if row["tmdb_id"] == ident)
    report(
        "chase_" + label,
        {"publish_calls": 1, "retired": False, "errors": 1, "incomplete": 1},
        publish_calls=publish.call_count,
        retired=saved["next_air_date"] == "9999-12-31",
        errors=stats["errors"],
        incomplete=stats["error_counts"].get("season_incomplete"),
    )

# An explicit cursor must reach the first missing season beyond the initial 500.
keys = [format(i, "032x") for i in range(501)]
known = set(range(500))
rows = [
    {"cat": "series", "title": str(i), "season": 1, "variant": "", "key": keys[i]}
    for i in range(501)
]
checked = []


def resolve_synthetic(key):
    index = int(key, 16)
    checked.append(index)
    return [{"cat": "series", "title": str(index), "season": 1, "episode": 1, "variant": ""}]


with (
    patch.object(calendar, "_key", return_value="synthetic"),
    patch.object(calendar, "work_groups", side_effect=lambda **kwargs: iter(rows)),
    patch.object(calendar, "work_key", side_effect=lambda row: row["key"]),
    patch.object(calendar, "resolve", side_effect=resolve_synthetic),
    patch.object(calendar, "_identity", side_effect=lambda found, season: (int(found[0]["title"]), found, {})),
    patch.object(calendar, "_existing", side_effect=lambda con, tmdb, season: tmdb in known),
    patch.object(calendar, "_api", return_value={}) as api,
    patch.object(calendar, "_calendar_row", return_value={
        "title": "500", "tmdb_id": 500, "season": 1, "next_air_date": "2099-01-01",
    }),
):
    prepared = calendar.prepare("calendar_backfill", {"kind": "global"}, {"limit": 10}, [])
    if prepared["executable"] or len(checked) != 500 or api.called or "500" not in prepared["warnings"][0]:
        raise AssertionError("first page must offer a continuation")
    prepared = calendar.prepare(
        "calendar_backfill", {"kind": "global"}, {"limit": 10, "start_index": 500}, []
    )
report(
    "calendar_500_starvation",
    {"checked": 502, "missing_501_seen": True, "api_calls": 2, "executable": True},
    checked=len(checked),
    missing_501_seen=500 in checked,
    api_calls=api.call_count,
    executable=prepared["executable"],
    warnings=prepared["warnings"],
)

# Real adapter path down to /api/fs/remove; only the backend protocol is fake.
client = object.__new__(OpenListClient)
remote = config.QUARK_VOD_ROOT + "/vod_directory/displaced.mkv"
cloud = {remote: {"is_dir": True, "children": ["unregistered-private.bin"]}}
removed = []


def remove_protocol(endpoint, payload, **kwargs):
    if endpoint != "/api/fs/remove":
        raise AssertionError("unexpected cloud endpoint")
    target = payload["dir"] + "/" + payload["names"][0]
    removed.extend(cloud.pop(target)["children"])
    return {"code": 200, "data": None}


client._request = Mock(side_effect=remove_protocol)
real_service = TransferService(QuarkDrive(client))
tid = history.saved(
    "movie", "DirectoryDisplacement (2026)", 0, 0, remote, 100, db.now() + 86400,
)
bind_file(real_service, tid, remote)
real_service.drive.list_path = Mock(return_value=[{
    "name": "displaced.mkv", "is_dir": True, "size": 100, "fid": "original",
}])
with (
    patch.object(coordination, "ensure_idle"),
    patch.object(transfer_admin_api.TransferService, "for_row", return_value=real_service),
    patch.object(runtime.backend, "get_openlist", return_value=client),
    patch.object(runtime.backend, "get_transfer", return_value=real_service),
):
    result = transfer_admin_api.admin_reset_transfer(tid, force=1, playback=runtime)
report(
    "force_directory_actual_adapter",
    {"accepted": False, "unknown_children_deleted": 0, "status": "done"},
    accepted=isinstance(result, dict) and result.get("ok"),
    unknown_children_deleted=len(removed),
    status=db.get_transfer_by_id(tid)["status"],
)

# A slow refresh exceeds the overall budget before the probe begins.
transfer = SimpleNamespace(drive=SimpleNamespace(
    paths=SimpleNamespace(play=lambda path: path), refresh_playback=lambda path: time.sleep(0.15),
))


class ProbeResponse(io.BytesIO):
    status = 206
    headers = {"Content-Range": "bytes 0-63/1024", "Content-Length": "64"}


started = time.monotonic()
with patch.object(
    playback_backend.download_http, "urlopen", return_value=ProbeResponse(b"\x1a\x45\xdf\xa3" + b"\0" * 60),
):
    ready = runtime.backend.wait_direct_url_ready(
        "https://synthetic.invalid/d/media", remote_path="/vod/media",
        max_wait=0.02, transfer=transfer, expected_size=1024,
    )
elapsed = time.monotonic() - started
report(
    "readiness_budget",
    {"ready": False, "budget_exceeded": True},
    budget_ms=20,
    elapsed_ms=round(elapsed * 1000),
    ready=ready,
    budget_exceeded=elapsed >= 0.15,
)

# Resetting clients on backend change must invalidate cached media bytes.
row = {
    "id": 99, "pan_type": "quark", "remote_path": config.QUARK_VOD_ROOT + "/vod_cache/same.mp4",
    "file_size": 32,
}
cache = media_cache.RangeCache(block_size=16, max_bytes=64, prefetch_blocks=0)
atexit.register(cache.close)
fetched = []


def source_bytes(url, skip, rng, *, opener=None, on_unavailable=None):
    fetched.append(urllib.parse.urlsplit(url).hostname)
    start, end = map(int, rng[6:].split("-"))
    body = (b"A" if "old.invalid" in url else b"B") * 32
    data = body[start:end + 1]
    return cleaner.CleanStream(
        io.BytesIO(data), 206, {"Content-Range": f"bytes {start}-{end}/32"}, 0, len(data),
    )


with patch.object(cleaner, "open_clean_stream", side_effect=source_bytes):
    with patch.object(config, "OPENLIST_PUBLIC", "https://old.invalid"):
        first_version = media_links.version(row)
        _, _, chunks = cache.open(first_version, "https://old.invalid/d/same.mp4", 0, "bytes=0-3")
        first = b"".join(chunks)
    with patch.object(config, "OPENLIST_PUBLIC", "https://new.invalid"):
        runtime.reset_clients()
        next_version = media_links.version(row)
        _, _, chunks = cache.open(next_version, "https://new.invalid/d/same.mp4", 0, "bytes=0-3")
        stale = b"".join(chunks)
        _, _, chunks = cache.open(next_version, "https://new.invalid/d/same.mp4", 0, "bytes=16-19")
        fresh = b"".join(chunks)
report(
    "cache_backend_change",
    {"unchanged_version": False, "old_bytes_reused": False, "cold_block_is_new": True,
     "fetch_hosts": ["old.invalid", "new.invalid", "new.invalid"]},
    unchanged_version=first_version == next_version,
    old_bytes_reused=stale == first,
    cold_block_is_new=fresh == b"BBBB",
    fetch_hosts=fetched,
)
cache.close()
db.close()
scratch.cleanup()
print(json.dumps({"regressions_passed": len(completed), "fixture_removed": not root.exists()}))
