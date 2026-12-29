"""Standalone API regressions; synthetic credentials and temporary state only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

TMP = tempfile.TemporaryDirectory(prefix="vod-api-")
SEARCH = Path(TMP.name) / "search.json"
SEARCH.write_text(json.dumps({"version": 1, "nodes": []}))
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_SEARCH_CONFIG=str(SEARCH),
                  VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0", SELFHEAL_ENABLED="0",
                  VOD_MAINTENANCE_ENABLED="0", VOD_JELLYFIN_ENABLED="0", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fastapi.testclient import TestClient
from quark_vod.application.playback import coordinator
from quark_vod.application.playback import backend as playback_backend
from quark_vod import main
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive

AUTH = {"Authorization": "Bearer synthetic-api-test-only"}


class PublicAPI(unittest.TestCase):
    def setUp(self):
        self.auth = patch.object(main.config, "get_admin_token", return_value="synthetic-api-test-only")
        self.auth.start()
        self.addCleanup(self.auth.stop)
        self.client = self.enterContext(TestClient(main.create_app()))
        self.runtime = self.client.app.state.playback

    def test_cold_start_and_status_do_not_probe_external_services(self):
        with patch.object(playback_backend.PlaybackBackend, "get_openlist", side_effect=AssertionError("external probe")), \
             patch.object(QuarkDrive, "check_cookie_alive", side_effect=AssertionError("cloud request")):
            with TestClient(main.create_app()) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.get("/admin").status_code, 200)
                self.assertEqual(client.get("/capability", headers=AUTH).status_code, 200)
                self.assertEqual(client.get("/api/admin/overview", headers=AUTH).status_code, 200)

    def test_bearer_requests_do_not_create_browser_sessions(self):
        response = self.client.get("/api/admin/overview", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.headers.get("set-cookie"))

    def test_preheat_bearer_get_and_bounded_post(self):
        with patch.object(self.runtime, "trigger_preheat_task", return_value=(True, "started")) as trigger:
            result = self.client.get("/preheat?t=Fixture", headers=AUTH)
            self.assertEqual(result.status_code, 202)
            trigger.assert_called_once_with(
                "", "Fixture", 0, 0,
                variant="", season_explicit=False, episode_explicit=False,
            )
            trigger.reset_mock()
            for body in ([], {"s": True}, {"s": -1}, {"episode": 2**31}, {"title": []},
                         {"variant": "invalid"}, {"e": "2"}, {"cat": None}):
                with self.subTest(body=body):
                    result = self.client.post("/preheat?t=Fixture", headers=AUTH, json=body)
                    self.assertEqual(result.status_code, 400)
            for raw, status in ((b'{"t":', 400), (b" " * 8193, 413)):
                result = self.client.post("/preheat", headers=AUTH, content=raw)
                self.assertEqual(result.status_code, status)
            trigger.assert_not_called()

    def test_preheat_distinguishes_specials_from_omitted_seasons(self):
        title = "特别篇测试 (2026)"
        for season in (0, 1):
            coordinator.db.save_strm_map("日本动漫", title, season, 2, f"/test/{season}/2.strm")
        with patch.object(self.runtime, "_submit", return_value=(None, False)) as submit:
            for params, body, expected in (
                ({}, {"cat": "日本动漫", "s": 0, "e": 2}, ("日本动漫", 0)),
                ({}, {"season": 0, "episode": 2}, ("日本动漫", 0)),
                ({"s": 0}, {"cat": "国产剧集", "season": 1, "e": 2}, ("国产剧集", 0)),
                ({"s": 0}, {"cat": "日本动漫", "e": 2}, ("日本动漫", 0)),
                ({}, {"cat": "日本动漫", "e": 2}, ("日本动漫", 1)),
            ):
                with self.subTest(params=params, body=body):
                    submit.reset_mock()
                    response = self.client.post("/preheat", params=params, json=dict(body, t=title), headers=AUTH)
                    self.assertEqual(response.status_code, 202)
                    submit.assert_called_once()
                    work = submit.call_args.args[0]
                    self.assertEqual(work.args, (expected[0], title, expected[1], 2))
            submit.reset_mock()
            coordinator.db.save_strm_map("国产剧集", title, 0, 2, "/test/other/2.strm")
            for cat in ("", "国产电影"):
                response = self.client.post("/preheat", json={"cat": cat, "t": title, "s": 0, "e": 2},
                                            headers=AUTH)
                self.assertEqual(response.status_code, 400)
            submit.assert_not_called()

    def test_browser_session_login_restore_logout_and_csrf_boundary(self):
        rejected = self.client.post("/api/session/login", json={"token": "wrong-synthetic-token"})
        self.assertEqual(rejected.status_code, 401)
        self.assertIsNone(rejected.headers.get("set-cookie"))

        login = self.client.post(
            "/api/session/login", json={"token": "synthetic-api-test-only"}
        )
        self.assertEqual(login.status_code, 200)
        cookie_header = login.headers.get("set-cookie", "")
        self.assertIn("HttpOnly", cookie_header)
        self.assertIn("SameSite=strict", cookie_header)
        self.assertIn("Path=/", cookie_header)
        self.assertNotIn("synthetic-api-test-only", cookie_header)
        self.assertTrue(login.json()["ok"])

        status = self.client.get("/api/session/status")
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["authenticated"])
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 200)

        without_origin = self.client.put("/api/admin/runtime-settings", json={})
        self.assertEqual(without_origin.status_code, 403)
        self.assertEqual(without_origin.json()["code"], "csrf_rejected")
        foreign_origin = self.client.put(
            "/api/admin/runtime-settings", json={}, headers={"Origin": "https://attacker.invalid"}
        )
        self.assertEqual(foreign_origin.status_code, 403)
        same_origin = self.client.put(
            "/api/admin/runtime-settings", json={}, headers={"Origin": "http://testserver"}
        )
        self.assertNotEqual(same_origin.status_code, 403)

        with patch.object(self.runtime, "trigger_preheat_task", return_value=(True, "started")) as preheat:
            denied_preheat = self.client.get("/preheat", params={"t": "synthetic-title"})
            self.assertEqual(denied_preheat.status_code, 403)
            self.assertEqual(denied_preheat.json()["code"], "csrf_rejected")
            allowed_preheat = self.client.get(
                "/preheat",
                params={"t": "synthetic-title"},
                headers={"Origin": "http://testserver"},
            )
            self.assertEqual(allowed_preheat.status_code, 202)
            preheat.assert_called_once()
            for headers in ({}, {"Origin": "https://foreign.invalid"}):
                denied = self.client.post("/preheat?t=Fixture", headers=headers)
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(denied.json()["code"], "csrf_rejected")
            for params, body in (
                ({"cat": "剧集", "t": "Fixture", "s": 1, "e": 2, "variant": "hdr"}, None),
                ({}, {"cat": "剧集", "title": "Fixture", "season": 1, "episode": 2, "variant": "hdr"}),
                ({"cat": "剧集", "t": "", "s": 1}, {"t": "Fixture", "s": 3, "e": 2, "variant": "hdr"}),
            ):
                preheat.reset_mock()
                result = self.client.post("/preheat", params=params, json=body,
                                          headers={"Origin": "http://testserver"})
                self.assertEqual(result.status_code, 202)
            preheat.assert_called_once_with(
                "剧集", "Fixture", 1, 2,
                variant="hdr", season_explicit=True, episode_explicit=True,
            )

        logout = self.client.post("/api/session/logout", headers={"Origin": "http://testserver"})
        self.assertEqual(logout.status_code, 200)
        self.assertFalse(self.client.get("/api/session/status").json()["authenticated"])

    def test_browser_session_becomes_invalid_after_admin_token_rotation(self):
        with patch.object(main.config, "get_admin_token", return_value="synthetic-api-test-only"):
            self.assertEqual(self.client.post(
                "/api/session/login", json={"token": "synthetic-api-test-only"}
            ).status_code, 200)
        with patch.object(main.config, "get_admin_token", return_value="synthetic-rotated-token"):
            self.assertFalse(self.client.get("/api/session/status").json()["authenticated"])
            self.assertEqual(self.client.get("/api/admin/overview").status_code, 401)

    def test_admin_methods_require_auth_before_side_effects(self):
        with patch.object(main.config, "set_quark_cookie") as write:
            for method, path, extra in [
                ("get", "/stats", {}), ("head", "/stats", {}),
                ("get", "/capability", {}), ("get", "/preheat", {}),
                ("get", "/api/admin/overview", {}),
                ("post", "/api/admin/cookie", {"json": {"cookie": "synthetic"}}),
                ("post", "/api/admin/plugins/reload", {}),
                ("post", "/api/admin/selfheal", {}),
                ("delete", "/api/admin/transfer/1", {}),
            ]:
                with self.subTest(path=path, method=method):
                    response = getattr(self.client, method)(path, **extra)
                    self.assertEqual(response.status_code, 401)
            write.assert_not_called()

    def test_missing_admin_configuration_disables_management(self):
        with patch.object(main.config, "get_admin_token", return_value=""):
            self.assertEqual(self.client.get("/api/admin/plugins", headers=AUTH).status_code, 503)
            self.assertEqual(self.client.get("/health").status_code, 200)

    def test_token_rotation_applies_to_next_request(self):
        with patch.object(main.config, "get_admin_token", side_effect=["first", "second", "second"]):
            self.assertEqual(self.client.get("/api/admin/plugins", headers={"Authorization": "Bearer first"}).status_code, 200)
            self.assertEqual(self.client.get("/api/admin/plugins", headers={"Authorization": "Bearer first"}).status_code, 401)
            self.assertEqual(self.client.get("/api/admin/plugins", headers={"Authorization": "Bearer second"}).status_code, 200)

    def test_bad_reload_retains_active_configuration(self):
        good = {"version": 1, "nodes": []}
        SEARCH.write_text(json.dumps(good))
        before = self.client.post("/api/admin/plugins/reload", headers=AUTH).json()
        SEARCH.write_text("{")
        try:
            response = self.client.post("/api/admin/plugins/reload", headers=AUTH)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["active"]["fingerprint"], before["fingerprint"])
            self.assertNotIn(str(SEARCH), response.text)
        finally:
            SEARCH.write_text(json.dumps(good))
            self.client.post("/api/admin/plugins/reload", headers=AUTH)

    def test_probe_is_explicit_and_authenticated(self):
        with patch.object(main.operations_api, "probe_capability", return_value={"ready": True}) as probe:
            self.assertEqual(self.client.get("/capability", headers=AUTH).status_code, 200)
            probe.assert_not_called()
            self.assertEqual(self.client.post("/api/admin/capability/probe").status_code, 401)
            probe.assert_not_called()
            self.assertEqual(self.client.post("/api/admin/capability/probe", headers=AUTH).status_code, 200)
            probe.assert_called_once()

    def test_probe_does_not_report_search_ready_without_enabled_nodes(self):
        store = Mock()
        store.check_write_capable.return_value = (True, "synthetic ready")
        transfer = Mock()
        transfer.drive.check_cookie_alive.return_value = (True, "synthetic ready")
        with patch.object(self.runtime.backend, "get_openlist", return_value=store), \
             patch.object(self.runtime.backend, "get_transfer", return_value=transfer):
            response = self.client.post("/api/admin/capability/probe", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["panshare_ready"])
        self.assertFalse(response.json()["ready"])
        self.assertFalse(self.client.get("/capability", headers=AUTH).json()["ready"])

    def test_preheat_pin_uses_the_resolved_library_title(self):
        with patch.object(coordinator, "_resolve_strm_row", return_value=("电影", 0, 0, True)), \
             patch.object(coordinator.db, "library_title", return_value="Fixture (2026)"), \
             patch.object(self.runtime, "_submit", return_value=(Mock(), True)), \
             patch.object(coordinator.db, "pin_item") as pin:
            self.assertEqual(self.runtime.trigger_preheat_task("电影", "Fixture"), (True, "started"))
        pin.assert_called_once_with("电影", "Fixture (2026)", reason="preheated")

    def test_typed_admin_json_errors_never_echo_submitted_values(self):
        with patch.object(main.config, "set_quark_cookie") as save:
            for body in ({"cookie": "fixture-private" * 3000}, {"cookie": {"key": "fixture-private"}}):
                result = self.client.post("/api/admin/cookie", headers=AUTH, json=body)
                self.assertEqual(result.status_code, 422)
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertNotIn("fixture-private", result.text)
            result = self.client.post("/api/admin/cookie", headers=AUTH,
                                      content=iter([b" " * 131072, b" " * 131073]))
            self.assertEqual(result.status_code, 413)
            self.assertEqual(result.headers["cache-control"], "no-store")
            save.assert_not_called()

    def test_media_rejects_duplicate_ranges_before_admission(self):
        headers = [("Range", "bytes=0-4"), ("Range", "bytes=10-15")]
        with patch.object(main.media_api, "_open_registered") as owned, \
                patch.object(main.media_api, "_clean_stream_open") as direct:
            for url in ("/media/1", "/clean?url=http://fixture.invalid/d/video"):
                self.assertEqual(self.client.get(url, headers=headers).status_code, 416)
            self.assertEqual(self.client.get("/media/9223372036854775808").status_code, 400)
            owned.assert_not_called()
            direct.assert_not_called()

    def test_rejected_cookie_does_not_disclose_value_or_probe_account(self):
        with patch.object(QuarkDrive, "check_cookie_alive") as probe:
            for cookie in ["synthetic-private-value\nHeader: value", "synthetic-private-value\x00"]:
                response = self.client.post("/api/admin/cookie", headers=AUTH, json={"cookie": cookie})
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("synthetic-private-value", response.text)
            with patch.object(main.config, "set_quark_cookie", side_effect=OSError("synthetic-private-path")):
                response = self.client.post("/api/admin/cookie", headers=AUTH, json={"cookie": "synthetic-private-value"})
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("synthetic-private", response.text)
            probe.assert_not_called()

    def test_disabled_maintenance_cannot_modify_library(self):
        with patch.object(main.config, "VOD_MAINTENANCE_ENABLED", False), \
             patch.object(main.selfheal, "scan_and_heal") as heal:
            self.assertEqual(self.client.post("/api/admin/selfheal", headers=AUTH).status_code, 409)
            heal.assert_not_called()
            self.assertEqual(self.client.delete("/api/admin/transfer/1", headers=AUTH).status_code, 409)

    def test_public_clean_proxy_rejects_unconfigured_origins(self):
        with patch.object(main.media_api.cleaner, "open_clean_stream") as opened:
            for url in ["http://127.0.0.1:8123/api/", "file:///etc/passwd",
                        "http://example.invalid/d/video", "http://user:pass@localhost:5244/d/video"]:
                response = self.client.get("/clean", params={"url": url})
                self.assertEqual(response.status_code, 403)
            opened.assert_not_called()

    def test_media_origin_is_configurable_and_download_scoped(self):
        with patch.object(main.config, "OPENLIST_PUBLIC", "https://media.example.invalid/list"), \
             patch.object(main.config, "OPENLIST_API", "http://localhost:5244"):
            self.assertTrue(main.media_api.media_url_allowed("https://media.example.invalid/list/d/video.mkv"))
            self.assertTrue(main.media_api.media_url_allowed("http://localhost:5244/d/%E7%94%B2.mkv"))
            for bad in ["https://media.example.invalid/list/api/admin", "https://media.example.invalid/list/d/../api",
                        "https://media.example.invalid/list/d/%2e%2e/api", "https://media.example.invalid:444/list/d/video"]:
                self.assertFalse(main.media_api.media_url_allowed(bad))


if __name__ == "__main__":
    unittest.main()
