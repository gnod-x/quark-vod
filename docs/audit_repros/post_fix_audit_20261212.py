"""Offline counterexamples for the installed remaining-audit release.

Assertions describe the observed defects, not the desired future behavior. After a
fix, its counterexample should fail and become a normal regression test instead.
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
import tempfile
import time
from types import SimpleNamespace
import urllib.parse
import urllib.request
from urllib.response import addinfourl
from unittest.mock import Mock, patch


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--work-dir", required=True, type=Path)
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

from quark_vod import cleaner, config, coordination, db, media_cache
from quark_vod import quark_accounts, quark_drive, replacement, selfheal, server
from quark_vod.identity import Work
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.integrations.hometheater import vod_automation as va
from quark_vod.openlist_client import OpenListClient
from quark_vod.quark_drive import QuarkDrive
from quark_vod.transfer import QuarkTransfer
from quark_vod import workbench_calendar as calendar
import main

if "site-packages" not in Path(config.__file__).resolve().parts:
    raise RuntimeError("run with the installed release Python, without repository PYTHONPATH")
atexit.register(db.close)
config.ensure_dirs()
completed = []


def report(case, expected, **observed):
    for key, value in expected.items():
        if observed.get(key) != value:
            raise AssertionError(f"{case}: unexpected {key}; inspect the implementation")
    completed.append(case)
    print(json.dumps({"case": case, **observed}, ensure_ascii=False), flush=True)


def pending_entry(work):
    path = Path(main.strm_manager.strm_path_for(*work.args))
    path.parent.mkdir(parents=True, exist_ok=True)
    params = {"cat": work.cat, "t": work.title, "s": work.season, "e": work.episode}
    path.write_text(
        main.strm_manager.PENDING_PREFIX + "?" + urllib.parse.urlencode(params) + "\n",
        encoding="utf-8",
    )
    db.save_strm_map(*work.args, str(path))
    return path


# Explicit Cookie replacement and clearing leave the rolled account active.
with patch.object(config, "QUARK_COOKIE_STATE_FILE", ""):
    account = quark_accounts.AccountPool()
    with patch.object(quark_accounts, "pool", account):
        config.set_quark_cookie("__uid=fixture-old; session=old")
        drive = QuarkDrive()
        account.rolling(drive.get_cookie(), ["session=rolled"], drive.get_cookie())
        config.set_quark_cookie("__uid=fixture-new; session=new")
        report(
            "cookie_override",
            {"source_is_new": True, "drive_is_new": False},
            source_is_new="fixture-new" in config.get_quark_cookie(),
            drive_is_new="fixture-new" in drive.get_cookie(),
        )
        config.set_quark_cookie("")
        report(
            "cookie_clear",
            {"source_empty": True, "drive_empty": False},
            source_empty=not config.get_quark_cookie(),
            drive_empty=not drive.get_cookie(),
        )

# Native inventories accept missing structures and duplicate pagination.
service = QuarkTransfer(storage=Mock())
service.drive._get_quark_fid = Mock(return_value="fixture-parent")
for label, data in (
    ("missing_data", None),
    ("missing_list", {}),
    ("invalid_total", {"list": [], "_total": -1}),
):
    with patch.object(service.drive, "_request", return_value={"code": 0, "data": data}):
        remote = config.QUARK_VOD_ROOT + "/vod_fixture/known.mkv"
        report(
            "native_inventory_" + label,
            {"existence": False, "heal": False},
            existence=service.remote_exists(remote),
            heal=selfheal._remote_exists_batch(service, [remote])[remote],
        )
page = [
    {"fid": str(i), "file_name": f"{i}.mkv", "size": 100, "dir": False}
    for i in range(100)
]
with patch.object(
    service.drive, "_request", return_value={"code": 0, "data": {"list": page, "_total": 200}},
):
    listed = service.drive._quark_list_fid("fixture-parent", 100)
    shared = service.drive._share_page_all("synthetic-token", "synthetic-share", "0")
    report(
        "native_duplicate_pages",
        {"listed": 200, "unique": 100, "shared": 200, "shared_unique": 100},
        listed=len(listed),
        unique=len({row["fid"] for row in listed}),
        shared=len(shared),
        shared_unique=len({row["fid"] for row in shared}),
    )

# Force reset uses the saved name without enumerating the current target.
remote = config.QUARK_VOD_ROOT + "/vod_reset/known.mkv"
tid = db.complete_transfer("movie", "ResetFixture (2026)", 0, 0, remote, 100, db.now() + 86400)
service.delete_remote = Mock(return_value=True)
service.list_remote = Mock(side_effect=AssertionError("inspect the displaced directory first"))
with (
    patch.object(coordination, "ensure_idle"),
    patch.object(main, "driver_for_row", return_value=service),
    patch.object(main.legacy_srv, "get_openlist", return_value=None),
    patch.object(main.legacy_srv, "get_transfer", return_value=service),
):
    result = main.admin_reset_transfer(tid, force=1)
report(
    "force_reset_identity",
    {"accepted": True, "deletes": 1, "listings": 0, "status": "cleaned"},
    accepted=isinstance(result, dict) and result.get("ok"),
    deletes=service.delete_remote.call_count,
    listings=service.list_remote.call_count,
    status=db.get_transfer_by_id(tid)["status"],
)

# Replacement retirement accepts a same-named object whose size has changed.
old_remote = config.QUARK_VOD_ROOT + "/vod_old/known.mkv"
new_remote = config.QUARK_VOD_ROOT + "/vod_new/new.mkv"
old = db.complete_transfer(
    "movie", "ReplaceFixture (2026)", 0, 0, old_remote, 100, db.now() + 86400,
)
new = db.create_transfer("movie", "ReplaceFixture (2026)", 0, 0)
db.complete_transfer(
    "movie", "ReplaceFixture (2026)", 0, 0, new_remote, 200, db.now() + 86400,
    _transfer_id=new,
)
service.list_remote = Mock(return_value=[{
    "name": "known.mkv", "is_dir": False, "size": 999, "fid": "replacement-object",
}])
service.delete_remote.reset_mock()
with patch.object(replacement, "_service_for_row", return_value=service):
    retired = replacement._retire_old({"old_id": old, "candidate_id": new, "strm": []}, service)
report(
    "retire_changed_identity",
    {"retired": True, "deletes": 1, "old_status": "cleaned"},
    retired=retired,
    deletes=service.delete_remote.call_count,
    old_status=db.get_transfer_by_id(old)["status"],
)

# Historical rows, including cleaned rows, can reset a newer live entry/audit.
for old_status in ("done", "cleaned"):
    with patch.object(config, "VOD_JELLYFIN_ENABLED", True), patch.object(coordination, "ensure_idle"):
        work = Work("movie", "MultiSourceFixture " + old_status + " (2026)", 0, 0)
        old_remote = config.QUARK_VOD_ROOT + "/vod_mold_" + old_status + "/old.mkv"
        new_remote = config.QUARK_VOD_ROOT + "/vod_mnew_" + old_status + "/new.mkv"
        old = db.complete_transfer(*work.args, old_remote, 100, db.now() + 86400)
        if old_status == "cleaned":
            with db._conn() as con:
                con.execute("UPDATE transfers SET status='cleaned',remote_path=NULL WHERE id=?", (old,))
        new = db.create_transfer(*work.args)
        db.complete_transfer(*work.args, new_remote, 200, db.now() + 86400, _transfer_id=new)
        path = pending_entry(work)
        params = {"cat": work.cat, "t": work.title, "s": 0, "e": 0, "r": new_remote}
        main.strm_manager.write_live(
            str(path), config.PENDING_BASE_URL + "/play?" + urllib.parse.urlencode(params), force=True,
        )
        db.save_source_audit(*work.args, True, True)
        before = path.read_text(encoding="utf-8")
        result = main.admin_reset_transfer(old)
        report(
            "reset_old_shared_entry_" + old_status,
            {"accepted": True, "was_live": True, "now_pending": True,
             "newer_status": "done", "audit_missing": True},
            accepted=isinstance(result, dict) and result.get("ok"),
            was_live=main.strm_manager.is_live(before.strip()),
            now_pending=main.strm_manager.is_pending(path.read_text(encoding="utf-8").strip()),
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


with (
    patch.object(quark_accounts, "pool", quark_accounts.AccountPool()),
    patch.object(config, "get_quark_cookie", return_value="session=synthetic-cookie"),
    patch.object(urllib.request, "_opener", urllib.request.build_opener(
        urllib.request.ProxyHandler({}), SyntheticHTTP(),
    )),
):
    QuarkDrive()._request(
        quark_drive.QUARK_SHARE_TOKEN, payload={"pwd_id": "synthetic-share"}, method="POST",
    )
report(
    "cookie_redirect",
    {"hops": [
        {"host": "drive.quark.cn", "cookie_present": True, "method": "POST"},
        {"host": "synthetic-sink.invalid", "cookie_present": True, "method": "GET"},
    ]},
    hops=seen,
)

# Real local self-heal state mutation, with only the cloud protocol simulated.
work = Work("movie", "HealFixture (2026)", 0, 0)
remote = config.QUARK_VOD_ROOT + "/vod_heal/video.mkv"
tid = db.complete_transfer(*work.args, remote, 100, db.now() + 86400)
path = pending_entry(work)
main.strm_manager.write_live(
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
    {"restored": 1, "failed": 0, "status": "cleaned", "pending": True},
    restored=healed[0],
    failed=healed[1],
    status=db.get_transfer_by_id(tid)["status"],
    pending=main.strm_manager.is_pending(path.read_text(encoding="utf-8").strip()),
)

# An explicit pin and recent access do not stop force-reset deletion.
work = Work("movie", "ProtectedFixture (2026)", 0, 0)
remote = config.QUARK_VOD_ROOT + "/vod_protected/video.mkv"
tid = db.complete_transfer(*work.args, remote, 100, db.now() + 86400)
db.pin_item(work.cat, work.title, reason="manual")
db.record_access(tid)
service.delete_remote.reset_mock()
with (
    patch.object(coordination, "ensure_idle"),
    patch.object(main, "driver_for_row", return_value=service),
    patch.object(main.legacy_srv, "get_openlist", return_value=None),
    patch.object(main.legacy_srv, "get_transfer", return_value=service),
):
    result = main.admin_reset_transfer(tid, force=1)
report(
    "force_reset_ignores_pin_and_access",
    {"pinned": True, "recent": True, "accepted": True, "deleted": 1},
    pinned=db.is_pinned(work.title),
    recent=db.recently_accessed(tid),
    accepted=isinstance(result, dict) and result.get("ok"),
    deleted=service.delete_remote.call_count,
)

# Ended status and a merely announced season both retire current-season chasing.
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
    with (
        patch.object(tm, "read_tmdb_key", return_value="synthetic"),
        patch.object(tm, "tmdb_object", return_value=detail),
        patch.object(va, "publish_staged", return_value={"published": 1, "partial": False}) as publish,
        patch.object(va, "seed_calendar"),
    ):
        stats = va.airing_chase()
    saved = next(row for row in db.list_airing_calendar() if row["tmdb_id"] == ident)
    report(
        "chase_" + label,
        {"publish_calls": 0, "retired": True, "errors": 0},
        publish_calls=publish.call_count,
        retired=saved["next_air_date"] == "9999-12-31",
        errors=stats["errors"],
    )

# Existing entries consume the fixed first-500 budget on every backfill run.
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
    patch.object(calendar, "work_groups", return_value=iter(rows)),
    patch.object(calendar, "work_key", side_effect=lambda row: row["key"]),
    patch.object(calendar, "resolve", side_effect=resolve_synthetic),
    patch.object(calendar, "_identity", side_effect=lambda found, season: (int(found[0]["title"]), found, {})),
    patch.object(calendar, "_existing", side_effect=lambda con, tmdb, season: tmdb in known),
    patch.object(calendar, "_api") as api,
):
    prepared = calendar.prepare("calendar_backfill", {"kind": "global"}, {"limit": 10}, [])
report(
    "calendar_500_starvation",
    {"checked": 500, "missing_501_seen": False, "api_calls": 0, "executable": False},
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
real_service = QuarkTransfer(openlist_client=client)
tid = db.complete_transfer(
    "movie", "DirectoryDisplacement (2026)", 0, 0, remote, 100, db.now() + 86400,
)
with (
    patch.object(coordination, "ensure_idle"),
    patch.object(main, "driver_for_row", return_value=real_service),
    patch.object(main.legacy_srv, "get_openlist", return_value=client),
    patch.object(main.legacy_srv, "get_transfer", return_value=real_service),
):
    result = main.admin_reset_transfer(tid, force=1)
report(
    "force_directory_actual_adapter",
    {"accepted": True, "unknown_children_deleted": 1, "status": "cleaned"},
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
    server.download_http, "urlopen", return_value=ProbeResponse(b"\x1a\x45\xdf\xa3" + b"\0" * 60),
):
    ready = server._wait_direct_url_ready(
        "https://synthetic.invalid/d/media", remote_path="/vod/media",
        max_wait=0.02, transfer=transfer, expected_size=1024,
    )
elapsed = time.monotonic() - started
report(
    "readiness_budget",
    {"ready": True, "budget_exceeded": True},
    budget_ms=20,
    elapsed_ms=round(elapsed * 1000),
    ready=ready,
    budget_exceeded=elapsed >= 0.15,
)

# Resetting clients on backend change does not version cached media bytes.
row = {
    "id": 99, "pan_type": "quark", "remote_path": config.QUARK_VOD_ROOT + "/vod_cache/same.mp4",
    "file_size": 32,
}
cache = media_cache.RangeCache(block_size=16, max_bytes=64, prefetch_blocks=0)
atexit.register(cache.close)
fetched = []


def source_bytes(url, skip, rng, *, opener=None):
    fetched.append(urllib.parse.urlsplit(url).hostname)
    start, end = map(int, rng[6:].split("-"))
    body = (b"A" if "old.invalid" in url else b"B") * 32
    data = body[start:end + 1]
    return cleaner.CleanStream(
        io.BytesIO(data), 206, {"Content-Range": f"bytes {start}-{end}/32"}, 0, len(data),
    )


with patch.object(cleaner, "open_clean_stream", side_effect=source_bytes):
    with patch.object(config, "OPENLIST_PUBLIC", "https://old.invalid"):
        first_version = media_cache.version(row)
        _, _, chunks = cache.open(first_version, "https://old.invalid/d/same.mp4", 0, "bytes=0-3")
        first = b"".join(chunks)
    with patch.object(config, "OPENLIST_PUBLIC", "https://new.invalid"):
        server.reset_clients()
        next_version = media_cache.version(row)
        _, _, chunks = cache.open(next_version, "https://new.invalid/d/same.mp4", 0, "bytes=0-3")
        stale = b"".join(chunks)
        _, _, chunks = cache.open(next_version, "https://new.invalid/d/same.mp4", 0, "bytes=16-19")
        fresh = b"".join(chunks)
report(
    "cache_backend_change",
    {"unchanged_version": True, "old_bytes_reused": True, "cold_block_is_new": True,
     "fetch_hosts": ["old.invalid", "new.invalid"]},
    unchanged_version=first_version == next_version,
    old_bytes_reused=stale == first,
    cold_block_is_new=fresh == b"BBBB",
    fetch_hosts=fetched,
)
cache.close()
db.close()
scratch.cleanup()
print(json.dumps({"counterexamples_passed": len(completed), "fixture_removed": not root.exists()}))
