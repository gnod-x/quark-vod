"""Read-only device contract. All credentials, paths and saved records are synthetic."""
import base64
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps/server/src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
TEMP = tempfile.TemporaryDirectory(prefix="vod-device-")
os.environ.update(
    VOD_ENV_FILE="", VOD_BASE_DIR=TEMP.name, VOD_DATA_DIR=TEMP.name,
    VOD_STATE_DB=str(Path(TEMP.name) / "test.db"), VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0", SELFHEAL_ENABLED="0", VOD_CLIENT_BROWSE_TOKEN="",
    VOD_ADMIN_TOKEN="",
)
from quark_vod import main
from quark_vod.api.client import library_cursor
from quark_vod.api.client.contracts_v1 import ContractError, SavedPage
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import quality

API = "/api/client/v1/"
DEVICE = "d" * 40
ADMIN = "a" * 40
AUTH = {"Authorization": "Bearer " + DEVICE}
SELECTION = json.loads((ROOT / "contracts/fixtures/v1/selection.json").read_text(encoding="utf-8"))


class DeviceFixture(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=TEMP.name))
        self.enterContext(patch.object(config, "STATE_DB", str(Path(directory) / "library.db")))
        self.enterContext(patch.dict(os.environ, VOD_CLIENT_BROWSE_TOKEN=DEVICE, VOD_ADMIN_TOKEN=ADMIN))
        self.con = db.init_db()
        self.addCleanup(db.close)
        # Deliberately don't enter the main lifespan or start any background workers.
        self.client = self.enterContext(TestClient(main.create_app()))
        self.runtime = self.client.app.state.playback

    def insert(self, *, status="done", variant="", name="sample.mkv", size=0):
        with self.con:
            return self.con.execute(
                """INSERT INTO transfers
                   (cat,title,season,episode,variant,remote_path,file_size,status,created_at,updated_at,
                    share_url,share_pwd,save_file_fid)
                   VALUES ('剧集','示例剧',1,3,?,?,?,?,1,1,'https://private.invalid','secret-pin','private-fid')""",
                (variant, "/private/folder/" + name if name else "", size, status),
            ).lastrowid

    def seed_versions(self):
        a, b = SELECTION["page"]["choices"]
        self.insert(variant="sdr", name=b["display_name"], size=b["size_bytes"])
        self.insert(variant="hdr", name=a["display_name"], size=a["size_bytes"])


class DeviceAPI(DeviceFixture):
    def test_no_implicit_admin_cookie_query_or_missing_device_access(self):
        with patch.object(db, "saved_library_rows") as read:
            for route in ("capabilities", "library"):
                for headers in ({}, {"Authorization": "Bearer " + ADMIN},
                                {"Cookie": "qv_admin_session=" + DEVICE},
                                [("Authorization", "Bearer " + DEVICE)] * 2):
                    result = self.client.get(API + route + "?token=" + DEVICE, headers=headers)
                    self.assertEqual(result.status_code, 401)
                    self.assertNotIn(DEVICE, result.text)
                for invalid in ("", "short", ADMIN):
                    with patch.dict(os.environ, VOD_CLIENT_BROWSE_TOKEN=invalid):
                        result = self.client.get(API + route, headers={"Authorization": "Bearer " + invalid})
                        self.assertEqual(result.status_code, 401)
            read.assert_not_called()
        self.assertEqual(self.client.get("/api/admin/overview", headers=AUTH).status_code, 401)
        self.assertEqual(self.client.post(API + "library", headers=AUTH).status_code, 405)
        self.assertEqual(self.client.post(API + "playback-jobs", headers=AUTH).status_code, 404)

    def test_grant_file_rotation_revokes_old_binding_and_isolates_new_scope(self):
        path = Path(config.STATE_DB).with_suffix(".grant")
        path.write_text(DEVICE, encoding="ascii")
        with patch.dict(os.environ, VOD_CLIENT_BROWSE_TOKEN_FILE=str(path)):
            del os.environ["VOD_CLIENT_BROWSE_TOKEN"]
            before = self.client.get(API + "capabilities", headers=AUTH).json()
            path.write_text("b" * 40, encoding="ascii")
            self.assertEqual(self.client.get(API + "library", headers=AUTH).status_code, 401)
            new_auth = {"Authorization": "Bearer " + "b" * 40}
            after = self.client.get(API + "capabilities", headers=new_auth).json()
            self.assertNotEqual(before["scope"], after["scope"])
            path.unlink()
            self.assertEqual(self.client.get(API + "library", headers=new_auth).status_code, 401)

    def test_only_live_saved_rows_with_no_raw_identifiers_or_drive_requests(self):
        for status in ("saving", "found", "failed", "cleaned", "pending"):
            self.insert(status=status)
        self.insert(name="")
        old = self.insert()
        with self.con:
            self.con.execute("INSERT INTO replacement_commits(candidate_id,old_transfer_id,committed_at) "
                             "VALUES(1000,?,1)", (old,))
        self.seed_versions()
        before = list(self.con.iterdump())
        with patch.object(self.runtime.backend, "get_openlist", side_effect=AssertionError("drive call")), \
                patch.object(db, "init_db", side_effect=AssertionError("writable DB")):
            caps = self.client.get(API + "capabilities", headers=AUTH).json()
            result = self.client.get(API + "library", headers=AUTH)
        self.assertEqual(caps, dict(contract_version=1, scope=caps["scope"], browse_saved=True,
                                    exact_choice=False))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["cache-control"], "no-store")
        page = result.json()
        self.assertEqual(set(page), {"contract_version", "scope", "offset", "next_offset", "next_cursor", "items"})
        self.assertEqual(page["scope"], caps["scope"])
        self.assertEqual(page["offset"], 0)
        self.assertIsNone(page["next_offset"])
        self.assertIsNone(page["next_cursor"])
        self.assertEqual([row["variant"] for row in page["items"]], ["hdr", "sdr"])
        self.assertEqual(len({row["entry_ref"] for row in page["items"]}), 2)
        for entry, choice in zip(page["items"], SELECTION["page"]["choices"], strict=True):
            self.assertEqual(entry, dict(entry_ref=entry["entry_ref"], category="剧集", title="示例剧",
                                         season=1, episode=3, variant=entry["variant"],
                                         size_bytes=choice["size_bytes"], spec=choice["spec"]))
        for private in (DEVICE, ADMIN, "private", "secret-pin", ".mkv", "choice_ref", "media_revision"):
            self.assertNotIn(private, result.text)
        self.assertEqual(before, list(self.con.iterdump()))

    def test_bounded_pages_and_redacted_failures(self):
        for index in range(51):
            self.insert(size=index)
        first = self.client.get(API + "library?offset=0", headers=AUTH).json()
        self.assertEqual(len(first["items"]), 50)
        self.assertEqual(first["next_offset"], 50)
        self.assertRegex(first["next_cursor"], r"^[A-Za-z0-9_-]{76}$")
        last = self.client.get(API + "library?offset=50", headers=AUTH).json()
        self.assertEqual(last["offset"], 50)
        self.assertEqual(len(last["items"]), 1)
        self.assertIsNone(last["items"][0]["size_bytes"])
        self.assertIsNone(last["items"][0]["spec"]["dynamic_range"])
        self.assertIsNone(last["next_offset"])
        self.assertIsNone(last["next_cursor"])
        after = self.client.get(API + "library?cursor=" + first["next_cursor"], headers=AUTH).json()
        self.assertEqual(after, {**last, "offset": None})
        exact = self.client.get(API + "library?offset=1", headers=AUTH).json()
        self.assertEqual(len(exact["items"]), 50)
        self.assertIsNone(exact["next_offset"])
        self.assertIsNone(exact["next_cursor"])
        for query in ("offset=-1", "offset=true", "offset=1&offset=2", "offset=2147483648", "path=/tmp"):
            self.assertEqual(self.client.get(API + "library?" + query, headers=AUTH).status_code, 400)
        with patch.object(db, "saved_library_rows", side_effect=sqlite3.Error("private path")):
            response = self.client.get(API + "library", headers=AUTH)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private", response.text)

    def test_cursor_position_requires_a_positive_signed_64_bit_int(self):
        for value in (True, False, 1.0, "1", None, 0, -1, 2**63):
            with self.subTest(value=value), self.assertRaises(ValueError):
                library_cursor.encode("example", value)
        for value in (1, 2**63 - 1):
            cursor = library_cursor.encode("example", value)
            self.assertEqual(library_cursor.decode("example", cursor), value)

    def test_cursor_uses_last_visible_row_and_skips_concurrent_insert_without_repeating_items(self):
        for size in range(1, 102):
            self.insert(size=size)
        first = self.client.get(API + "library", headers=AUTH).json()
        self.insert(size=102)
        second = self.client.get(API + "library?cursor=" + first["next_cursor"], headers=AUTH).json()
        self.assertIsNone(second["offset"])
        self.assertIsNone(second["next_offset"])
        self.assertIsInstance(second["next_cursor"], str)
        last = self.client.get(API + "library?cursor=" + second["next_cursor"], headers=AUTH).json()
        self.assertIsNone(last["next_cursor"])
        rows = first["items"] + second["items"] + last["items"]
        self.assertEqual([row["size_bytes"] for row in rows], list(range(101, 0, -1)))
        self.assertEqual(len({row["entry_ref"] for row in rows}), 101)
        refreshed = self.client.get(API + "library", headers=AUTH).json()
        self.assertEqual(refreshed["items"][0]["size_bytes"], 102)

    def test_cursor_hides_64_bit_id_and_rejects_tampering_mixed_positions_and_grant_rotation(self):
        base = 2**60
        with self.con:
            self.con.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('transfers',?)", (base,))
        for size in range(1, 52):
            self.insert(size=size)
        page = self.client.get(API + "library", headers=AUTH).json()
        cursor = page["next_cursor"]
        raw = base64.urlsafe_b64decode(cursor)
        self.assertEqual(len(raw), 57)
        self.assertNotIn(str(base + 2).encode(), raw)
        self.assertNotIn((base + 2).to_bytes(8, "big"), raw)
        self.assertEqual(library_cursor.decode(page["scope"], cursor), base + 2)
        self.assertNotEqual(self.client.get(API + "library", headers=AUTH).json()["next_cursor"], cursor)
        last = self.client.get(API + "library?cursor=" + cursor, headers=AUTH).json()
        self.assertEqual([r["size_bytes"] for r in last["items"]], [1])

        def rejected(query, headers=AUTH):
            result = self.client.get(API + "library?" + query, headers=headers)
            self.assertEqual(result.status_code, 400)
            self.assertEqual(result.json(), {"detail": "invalid_cursor"})
            self.assertEqual(result.headers["cache-control"], "no-store")

        with patch.object(db, "saved_library_rows") as read:
            for index in (0, 1, 17, 24, 25, 56):
                tampered = bytearray(raw)
                tampered[index] ^= 1
                rejected("cursor=" + base64.urlsafe_b64encode(tampered).decode("ascii"))
            for value in ("", "123", cursor[:-1], cursor + "=", cursor + "a", "a" * 1000,
                          cursor[:-1] + "%2F", cursor + "&cursor=" + cursor, cursor + "&offset=0",
                          cursor + "&path=private"):
                rejected("cursor=" + value)
            with patch.object(library_cursor, "_PROCESS_KEY", bytes(32)):
                rejected("cursor=" + cursor)
            with patch.dict(os.environ, VOD_CLIENT_BROWSE_TOKEN="b" * 40):
                rejected("cursor=" + cursor, {"Authorization": "Bearer " + "b" * 40})
            read.assert_not_called()

    def test_saved_page_model_rejects_overfull_and_inconsistent_continuations(self):
        for size in range(1, 52):
            self.insert(size=size)
        page = self.client.get(API + "library", headers=AUTH).json()
        for change in (
            {"items": page["items"] + [page["items"][0]]}, {"items": page["items"][:-1]},
            {"next_cursor": "invalid"}, {"next_cursor": None}, {"offset": None}, {"offset": False},
            {"next_offset": 49}, {"next_offset": None}, {"next_offset": 2**31},
            {"items": [page["items"][0]] * 50}, {"scope": "/private"},
        ):
            with self.assertRaises(ValidationError):
                SavedPage.model_validate({**page, **change})

    def test_read_only_endpoint_never_migrates_legacy_storage(self):
        with self.con:
            self.con.execute("DROP INDEX idx_transfers_saved_library")
            self.con.execute("DROP INDEX idx_replacement_commits_old_transfer_id")
            self.con.execute("PRAGMA user_version=4")
        before = list(self.con.iterdump())
        response = self.client.get(API + "library", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "library_unavailable"})
        self.assertEqual(self.con.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertEqual(list(self.con.iterdump()), before)

    def test_invalid_metadata_cannot_expose_paths_in_labels_or_error_details(self):
        self.insert()
        with self.con:
            self.con.execute("UPDATE transfers SET title='/private/folder/sample.mkv'")
        response = self.client.get(API + "library", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)

    @unittest.skipUnless(os.getenv("VOD_TEST_CLIENT_SDK") == "1", "run make client-integration with Node")
    def test_sdk_consumes_actual_fastapi_responses(self):
        from v1_cases import cases, verdict

        for size in range(1, 101):
            self.insert(size=size)
        self.seed_versions()
        responses = {}

        def capture(path):
            result = self.client.get(path, headers=AUTH)
            self.assertEqual(result.status_code, 200)
            body = result.json()
            self.assertTrue(verdict("DeviceCapabilities" if path.endswith("/capabilities") else "LibraryPage", body))
            responses[path] = {"status": result.status_code, "body": body}
            return body

        capture(API + "capabilities")
        first = capture(API + "library?offset=0")
        self.assertEqual(first["next_offset"], 50)
        legacy = capture(API + "library?offset=50")
        second = capture(API + "library?cursor=" + first["next_cursor"])
        self.assertEqual(second["items"], legacy["items"])
        last = capture(API + "library?cursor=" + second["next_cursor"])
        self.assertIsNone(last["next_cursor"])
        errors = []
        with self.con:
            self.con.execute("UPDATE transfers SET title='   '")
        for path, auth, status in (
            ("capabilities", {}, 401),
            ("library?cursor=" + "a" * 76, AUTH, 400),
            ("library?offset=-1", AUTH, 400),
            ("library?offset=0", AUTH, 503),
        ):
            result = self.client.get(API + path, headers=auth)
            self.assertEqual(result.status_code, status)
            body = result.json()
            self.assertTrue(verdict("DeviceErrorResponse", body))
            error = ContractError.from_code(body["detail"]).model_dump()
            self.assertTrue(verdict("ContractError", error))
            errors.append({"path": API + path, "status": status, "body": body, "error": error})
        decisions = {key: verdict(name, data) for key, name, data, _ in cases()}
        # Send only the public wire responses. No real socket or live drive required.
        sdk = subprocess.run(
            ["node", "--experimental-strip-types", str(ROOT / "packages/sdk/tests/verify-wire.mjs")],
            input=json.dumps(dict(responses=responses, errors=errors, decisions=decisions)),
            stdout=subprocess.PIPE, text=True, check=True, timeout=15,
        )
        returned = json.loads(sdk.stdout)
        outgoing = returned["outgoing"]
        self.assertEqual(set(outgoing), {
            "EngineCapabilities", "LibraryPage", "PlaybackIntent", "PlaybackTarget", "PlaybackSession",
        })
        for name, value in outgoing.items():
            self.assertTrue(verdict(name, value))
        self.assertEqual(outgoing["LibraryPage"], legacy)
        self.assertEqual(outgoing["PlaybackIntent"], SELECTION["intent"])
        self.assertEqual(outgoing["PlaybackTarget"], {
            key: SELECTION["ready"][key] for key in ("job_id", "media_revision")
        })
        self.assertEqual(outgoing["PlaybackSession"], SELECTION["session"])
        self.assertEqual(returned["classified"], [item["error"] for item in errors])
        for error in returned["classified"]:
            self.assertTrue(verdict("ContractError", error))

    def test_filename_resolution_ignores_episode_numbers(self):
        for name, expected in (
            ("S01E720.2160p.HDR.mkv", "2160p"),
            ("S01E480.1080p.mkv", "1080p"),
            ("S01E720.4K.mkv", "2160p"),
            ("S01E480.FHD.mkv", "1080p"),
        ):
            with self.subTest(name=name):
                self.assertEqual(quality.filename_spec(name)["resolution"],
                                 {"value": expected, "evidence": "filename"})
        self.assertIsNone(quality.filename_spec("S01E2160.mkv")["resolution"])

    def test_filename_hints_are_not_variant_filters_or_probe_results(self):
        for name, value in (("DV", "dv"), ("DoVi.HDR", "dv_hdr"), ("HLG", "hlg"),
                            ("HDR10", "hdr10"), ("1080p.HDR10+", "hdr10+")):
            self.assertEqual(quality.filename_spec(name)["dynamic_range"],
                             {"value": value, "evidence": "filename"})
        self.assertIsNone(quality.filename_spec("unknown")["dynamic_range"])
        self.assertIsNone(quality.filename_spec("HDR.SDR")["dynamic_range"])
        self.assertFalse(quality.matches_variant(quality.parse_media_tags("1080p.HDR10+"), "hdr"))


if __name__ == "__main__":
    unittest.main()
