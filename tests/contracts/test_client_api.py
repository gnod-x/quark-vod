"""Read-only device contract. All credentials, paths and saved records are synthetic."""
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps/server/src"))
TEMP = tempfile.TemporaryDirectory(prefix="vod-device-")
os.environ.update(
    VOD_ENV_FILE="", VOD_BASE_DIR=TEMP.name, VOD_DATA_DIR=TEMP.name,
    VOD_STATE_DB=str(Path(TEMP.name) / "test.db"), VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0", SELFHEAL_ENABLED="0", VOD_CLIENT_BROWSE_TOKEN="",
    VOD_ADMIN_TOKEN="",
)
from quark_vod import main
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import quality

API = "/api/client/v1/"
DEVICE = "d" * 40
ADMIN = "a" * 40
AUTH = {"Authorization": "Bearer " + DEVICE}
SELECTION = json.loads((ROOT / "contracts/fixtures/v1/selection.json").read_text(encoding="utf-8"))


class DeviceAPI(unittest.TestCase):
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
        self.assertEqual(page["scope"], caps["scope"])
        self.assertIsNone(page["next_offset"])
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
        last = self.client.get(API + "library?offset=50", headers=AUTH).json()
        self.assertEqual(len(last["items"]), 1)
        self.assertIsNone(last["items"][0]["size_bytes"])
        self.assertIsNone(last["items"][0]["spec"]["dynamic_range"])
        self.assertIsNone(last["next_offset"])
        for query in ("offset=-1", "offset=true", "offset=1&offset=2", "offset=2147483648", "path=/tmp"):
            self.assertEqual(self.client.get(API + "library?" + query, headers=AUTH).status_code, 400)
        with patch.object(db, "saved_library_rows", side_effect=sqlite3.Error("private path")):
            response = self.client.get(API + "library", headers=AUTH)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private", response.text)

    def test_invalid_metadata_cannot_expose_paths_in_labels_or_error_details(self):
        self.insert()
        with self.con:
            self.con.execute("UPDATE transfers SET title='/private/folder/sample.mkv'")
        response = self.client.get(API + "library", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)

    @unittest.skipUnless(os.getenv("VOD_TEST_CLIENT_SDK") == "1", "run make client-integration with Node")
    def test_sdk_consumes_actual_fastapi_responses(self):
        self.seed_versions()
        responses = {}
        for path in (API + "capabilities", API + "library?offset=0"):
            result = self.client.get(path, headers=AUTH)
            self.assertEqual(result.status_code, 200)
            responses[path] = {"status": result.status_code, "body": result.json()}
        # Send only the public wire responses. No real socket or live drive required.
        subprocess.run(
            ["node", "--experimental-strip-types", str(ROOT / "packages/sdk/tests/verify-wire.mjs")],
            input=json.dumps(responses), text=True, check=True, timeout=15,
        )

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
