"""Real local integration preferences and manual recognition memory fixtures."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory(prefix="vod-workbench-preferences-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0",
                  VOD_MAINTENANCE_ENABLED="0", VOD_JELLYFIN_ENABLED="0",
                  SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0", VOD_ADMIN_TOKEN="synthetic-preferences-only")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fastapi.testclient import TestClient
from quark_vod import main
from quark_vod.infrastructure.config import config, workbench_settings as stored
from quark_vod.application.library import workbench_memory as memory, workbench_settings as settings
from quark_vod.application.library.workbench_library import WorkbenchError

AUTH = {"Authorization": "Bearer synthetic-preferences-only"}


class WorkbenchPreferences(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vod-preferences-case-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patchers = [patch.object(config, "DATA_DIR", str(self.root / "data")),
                        patch.dict(os.environ, {"AI_CACHE_DB_PATH": str(self.root / "memory.db"),
                                                "VOD_WORKBENCH_SETTINGS_SNAPSHOT": ""})]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(main.create_app())
        self.addCleanup(self.client.close)

    def document(self):
        return {k: v for k, v in settings.public().items() if k in stored.FIELDS}

    def test_reads_do_not_create_data_or_memory_database(self):
        before = sorted(self.root.iterdir())
        self.assertEqual(settings.public()["revision"], 0)
        self.assertEqual(memory.list_items()["items"], [])
        self.assertEqual(sorted(self.root.iterdir()), before)

    def test_all_preference_and_memory_routes_require_bearer(self):
        for method, route in (("get", "settings"), ("put", "settings"), ("get", "memory"),
                              ("put", "memory"), ("delete", "memory")):
            response = getattr(self.client, method)("/api/admin/workbench/" + route)
            self.assertEqual(response.status_code, 401)

    def test_revision_save_private_file_and_effective_worker_values(self):
        value = self.document()
        value.update(rss_url="https://kkpans.com/rss.xml",
                     douban_feeds=["https://www.douban.com/feed/people/fixture/interests"],
                     telegram_allowed_chat_ids=["-10012345"], wecom_corp_id="fixture-corp")
        value["integrations"]["iptv_href"] = "/apps/cinema/"
        result = settings.update(value)
        self.assertEqual(result["revision"], 1)
        self.assertEqual(result["effective"], "next_task")
        self.assertEqual((self.root / "data" / stored.FILENAME).stat().st_mode & 0o777, 0o600)
        self.assertEqual(stored.effective_value("VOD_HOST_RSS_URL"), value["rss_url"])
        self.assertEqual(json.loads(stored.effective_value("DOUBAN_WATCHLIST_RSS")), value["douban_feeds"])
        with self.assertRaises(WorkbenchError) as conflict:
            settings.update(value)
        self.assertEqual(conflict.exception.status, 409)

    def test_running_snapshot_is_immutable_after_web_save(self):
        snapshot = stored.execution_snapshot()
        changed = self.document()
        changed["rss_url"] = "https://kkpans.com/rss.xml"
        settings.update(changed)
        with patch.dict(os.environ, VOD_WORKBENCH_SETTINGS_SNAPSHOT=json.dumps(snapshot)):
            self.assertEqual(stored.effective_value("VOD_HOST_RSS_URL"), snapshot["rss_url"])
        self.assertEqual(stored.effective_value("VOD_HOST_RSS_URL"), changed["rss_url"])

    def test_rejects_unapproved_feed_urls_and_unsafe_links_without_writing(self):
        for url in ("http://kkpans.com/rss", "https://127.0.0.1/rss",
                    "https://kkpans.com@evil.invalid/rss", "https://kkpans.com/rss?token=secret",
                    "https://unapproved.invalid/rss"):
            value = self.document()
            value["rss_url"] = url
            with self.assertRaises(WorkbenchError):
                settings.update(value)
        for href in ("//evil.invalid", "/../secret", "/%2e%2e", "/path?token=secret", "javascript:alert(1)", "/a\\b"):
            value = self.document()
            value["integrations"]["iptv_href"] = href
            with self.assertRaises(WorkbenchError):
                settings.update(value)
        self.assertFalse((self.root / "data" / stored.FILENAME).exists())

    def test_settings_reject_secrets_unknown_fields_and_bad_types(self):
        for extra in ({"api_key": "synthetic-secret"}, {"revision": True}, {"telegram_allowed_chat_ids": ["a"]},
                      {"douban_feeds": ["https://example.invalid/feed"]}, {"douban_feeds": [{}]}):
            value = self.document()
            value.update(extra)
            with self.assertRaises(WorkbenchError):
                settings.update(value)

    def test_public_secret_state_never_returns_secret_values(self):
        with patch.dict(os.environ, AI_PARSE_API_KEY="fixture-ai-private", JELLYFIN2_KEY="fixture-jf-private",
                        TELEGRAM_BOT_TOKEN="fixture-tg-private", WECHAT_CALLBACK_TOKEN="fixture-callback",
                        WECHAT_ENCODING_AES_KEY="fixture-wecom-private"):
            text = json.dumps(settings.public())
            self.assertNotIn("fixture-", text)
            self.assertIn("telegram_configured", text)

    def test_existing_environment_feed_credentials_are_not_exposed(self):
        with patch.dict(os.environ, VOD_HOST_RSS_URL="https://user:fixture-secret@kkpans.com/feed?key=secret"):
            result = settings.public()
            self.assertEqual(result["rss_url"], "")
            self.assertNotIn("fixture-secret", json.dumps(result))

    def item(self):
        return {"raw_name": "Fixture.Name.S01E02.1080p", "clean_title": "夹具作品", "year": 2026,
                "media_type": "tv", "season": 1, "episode": 2, "tags": ["手动"], "is_ad": False}

    def test_memory_real_sqlite_round_trip_and_concurrent_revision_conflict(self):
        original = memory.list_items()
        saved = memory.mutate({"revision": original["revision"], "item": self.item()})
        self.assertTrue(saved["saved"])
        self.assertFalse(saved["scrape_triggered"])
        self.assertEqual((self.root / "memory.db").stat().st_mode & 0o777, 0o600)
        listing = memory.list_items(query="夹具")
        self.assertEqual(listing["total"], 1)
        self.assertTrue(listing["items"][0]["manual_override"])
        con = sqlite3.connect(self.root / "memory.db")
        try:
            self.assertEqual(con.execute("SELECT media_type FROM media_ai_cache").fetchone()[0], "series")
            con.execute("UPDATE media_ai_cache SET clean_title='concurrent'")
            con.commit()
        finally:
            con.close()
        with self.assertRaises(WorkbenchError) as conflict:
            memory.mutate({"revision": listing["revision"], "item": self.item()})
        self.assertEqual(conflict.exception.status, 409)
        current = memory.list_items()
        deleted = memory.mutate({"revision": current["revision"], "raw_name": self.item()["raw_name"]}, True)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(memory.list_items()["items"], [])

    def test_memory_invalid_item_does_not_create_database(self):
        for extra in ({"year": True}, {"raw_name": ""}, {"season": -1}, {"media_type": "unknown"}, {"tags": "bad"}, {"is_ad": 1}):
            item = self.item()
            item.update(extra)
            with self.assertRaises(WorkbenchError):
                memory.mutate({"revision": memory.list_items()["revision"], "item": item})
        self.assertFalse((self.root / "memory.db").exists())

    def test_memory_rejects_fifo_and_hardlinks(self):
        path = self.root / "memory.db"
        os.mkfifo(path)
        with self.assertRaises(WorkbenchError):
            memory.list_items()
        path.unlink()
        memory.mutate({"revision": memory.list_items()["revision"], "item": self.item()})
        os.link(path, self.root / "memory-link.db")
        with self.assertRaises(WorkbenchError):
            memory.list_items()

    def test_memory_does_not_follow_symlinks(self):
        external = self.root / "external"
        external.write_text("unchanged")
        (self.root / "memory.db").symlink_to(external)
        with self.assertRaises(WorkbenchError):
            memory.list_items()
        self.assertEqual(external.read_text(), "unchanged")

    def test_duplicate_json_and_unknown_fields_rejected_before_memory_write(self):
        r = self.client.put("/api/admin/workbench/memory", headers={**AUTH, "Content-Type": "application/json"},
                            content='{"revision":"x","revision":"y"}')
        self.assertEqual(r.status_code, 400)
        self.assertFalse((self.root / "memory.db").exists())

    def test_prefix_auth_and_assets_use_same_boundary(self):
        from quark_vod.api.admin import admin_assets
        with TestClient(main.create_app(), root_path="/services/vod") as client:
            self.assertEqual(client.get("/services/vod/api/admin/workbench/settings").status_code, 401)
            self.assertEqual(client.get("/services/vod/api/admin/overview").status_code, 401)
            self.assertEqual(client.get("/services/vod/api/admin/workbench/settings", headers=AUTH).status_code, 200)
            page = client.get("/services/vod/admin")
            self.assertEqual(page.status_code, 200)
            self.assertIn("admin-assets/", page.text)
            for name in admin_assets.manifest()["assets"]:
                r = client.get("/services/vod/admin-assets/" + name)
                self.assertEqual(r.status_code, 200)
                self.assertIn("immutable", r.headers["cache-control"])
            self.assertEqual(client.get("/services/vod/admin-assets/admin-manifest.json").status_code, 404)


if __name__ == "__main__":
    unittest.main()
