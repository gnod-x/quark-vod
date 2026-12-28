"""Tests for first-boot admin token bootstrap, WebUI runtime settings, PanSou seed, and user resolution."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BOOT = tempfile.TemporaryDirectory(prefix="vod-runtime-boot-")
SEARCH_CFG = Path(BOOT.name) / "search.json"
SEARCH_CFG.write_text(json.dumps({"version": 1, "nodes": []}), encoding="utf-8")

for key in tuple(os.environ):
    if key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN", "AI_PARSE_", "SELFHEAL_", "TMDB_")):
        os.environ.pop(key, None)

os.environ.update(
    VOD_BASE_DIR=BOOT.name,
    VOD_DATA_DIR=BOOT.name + "/data",
    VOD_SEARCH_CONFIG=str(SEARCH_CFG),
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    SELFHEAL_ENABLED="0",
    VOD_MAINTENANCE_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
    AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient  # noqa: E402
from quark_vod.application.playback import coordinator
from quark_vod import main  # noqa: E402
from quark_vod.application import connections
from quark_vod.infrastructure.config import config, runtime_settings
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search_plugins
from quark_vod.integrations.strm import strm_manager# noqa: E402
from quark_vod.integrations.hometheater import people_manager, tmdb_populate  # noqa: E402


class RuntimeSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vod-runtime-case-")
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(config, "DATA_DIR", str(self.data_dir)))
        self.stack.enter_context(patch.object(config, "STATE_DB", str(self.data_dir / "state.db")))
        self.stack.enter_context(patch.object(config, "COOKIE_OVERRIDE_FILE", str(self.data_dir / "quark_cookie.txt")))
        self.stack.enter_context(patch.object(config, "_ENV_FILE_VALUES", {}))
        self.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "VOD_BASE_DIR": str(self.root),
                    "VOD_DATA_DIR": str(self.data_dir),
                    "VOD_STARTUP_SCAN": "0",
                    "VOD_STARTUP_WRITE_PROBE": "0",
                    "SELFHEAL_ENABLED": "0",
                    "VOD_JELLYFIN_ENABLED": "0",
                    "AI_PARSE_ENABLED": "0",
                },
                clear=True,
            )
        )
        config.apply_runtime_settings()
        # Exercise only the route. Starting the DB would itself create DATA_DIR.
        app = main.create_app()
        self.runtime = self.enterContext(coordinator.Playback())
        app.state.playback = self.runtime
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        db.close()
        config.apply_runtime_settings()
        self.stack.close()
        self.temp.cleanup()

    def test_first_boot_admin_token_bootstrap_locks_permanently(self):
        self.assertEqual(self.client.get("/api/setup/status").json(), {"needs_setup": True})
        self.assertTrue(self.client.get("/health").json()["needs_setup"])
        self.assertFalse(self.data_dir.exists())

        bad = self.client.post("/api/setup/admin-token", json={"token": "short"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["code"], "invalid_admin_token")

        good_token = "synthetic-first-boot-token-1234"
        ok = self.client.post("/api/setup/admin-token", json={"token": good_token})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json(), {"ok": True})
        self.assertEqual((self.data_dir / "admin-token").stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.client.get("/health").json()["needs_setup"])
        self.assertEqual(self.client.get("/api/setup/status").json(), {"needs_setup": False})

        auth = {"Authorization": f"Bearer {good_token}"}
        self.assertEqual(self.client.get("/api/admin/runtime-settings", headers=auth).status_code, 200)

        again = self.client.post("/api/setup/admin-token", json={"token": "another-long-token-5678"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["code"], "admin_already_configured")

    def test_first_boot_rejects_non_ascii_token_before_locking_setup(self):
        response = self.client.post("/api/setup/admin-token", json={"token": "管理令牌" * 6})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_admin_token")
        self.assertEqual(self.client.get("/api/setup/status").json(), {"needs_setup": True})
        self.assertFalse((self.data_dir / "admin-token").exists())

    def test_env_admin_token_disables_setup_endpoint(self):
        with patch.dict(os.environ, {"VOD_ADMIN_TOKEN": "env-configured-token-value"}):
            self.assertEqual(self.client.get("/api/setup/status").json(), {"needs_setup": False})
            resp = self.client.post("/api/setup/admin-token", json={"token": "override-attempt-token"})
            self.assertEqual(resp.status_code, 409)
            self.assertEqual(resp.json()["code"], "admin_already_configured")
            self.assertFalse((self.data_dir / "admin-token").exists())

    def test_runtime_settings_write_only_secrets_cas_and_hot_reload(self):
        self.client.post("/api/setup/admin-token", json={"token": "runtime-admin-token-9999"})
        auth = {"Authorization": "Bearer runtime-admin-token-9999"}

        # Setup signs the browser in. Exercise the anonymous request with no session.
        self.assertEqual(self.client.get("/api/admin/runtime-settings").status_code, 200)
        self.client.cookies.clear()
        unauth = self.client.get("/api/admin/runtime-settings")
        self.assertEqual(unauth.status_code, 401)

        initial = self.client.get("/api/admin/runtime-settings", headers=auth).json()
        self.assertEqual(initial["revision"], 0)
        self.assertEqual(initial["source"], "environment")
        self.assertFalse(initial["secrets"]["openlist_pass_configured"])
        self.assertFalse(initial["readiness"]["core_ready"])

        payload = {
            "revision": 0,
            "openlist_api": "http://127.0.0.1:15244",
            "openlist_public": "http://192.0.2.10:5244",
            "openlist_admin_user": "mediaadmin",
            "openlist_admin_pass": "synthetic-openlist-pass",
            "quark_mount": "/云盘",
            "quark_play_mount": "/云盘播放",
            "quark_vod_root": "",
            "quark_play_root": "",
            "pending_base_url": "http://192.0.2.10:8099",
            "tmdb_api_key": "synthetic-tmdb-key",
            "jellyfin_enabled": True,
            "jellyfin_api_base": "http://127.0.0.1:18096",
            "jellyfin_public_url": "http://192.0.2.10:8096",
            "jellyfin_api_key": "synthetic-jf-key",
        }
        saved = self.client.put("/api/admin/runtime-settings", json=payload, headers=auth)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn("synthetic-openlist-pass", saved.text)
        self.assertNotIn("synthetic-tmdb-key", saved.text)
        self.assertNotIn("synthetic-jf-key", saved.text)
        body = saved.json()
        self.assertEqual(body["revision"], 1)
        self.assertEqual(body["source"], "server")
        self.assertTrue(body["secrets"]["openlist_pass_configured"])
        self.assertTrue(body["secrets"]["tmdb_key_configured"])
        self.assertTrue(body["secrets"]["jellyfin_key_configured"])
        self.assertEqual((self.data_dir / "runtime-settings.json").stat().st_mode & 0o777, 0o600)

        self.assertEqual(config.OPENLIST_API, "http://127.0.0.1:15244")
        self.assertEqual(config.OPENLIST_PUBLIC, "http://192.0.2.10:5244")
        self.assertEqual(config.PENDING_BASE_URL, "http://192.0.2.10:8099")
        self.assertEqual(strm_manager.pending_prefix(), "http://192.0.2.10:8099/pending")
        self.assertEqual(config.QUARK_VOD_ROOT, "/云盘/点播")
        self.assertTrue(config.VOD_JELLYFIN_ENABLED)
        self.assertEqual(config.get_jellyfin2_key(), "synthetic-jf-key")
        self.assertEqual(config.get_tmdb_api_key(), "synthetic-tmdb-key")
        self.assertEqual(config.get_jellyfin_public_url(), "http://192.0.2.10:8096")

        # Stale revision returns 409 and preserves existing file
        conflict = self.client.put("/api/admin/runtime-settings", json=payload, headers=auth)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "runtime_settings_conflict")

        # Blank secret preserves prior secret; clear_* wipes it
        update2 = {
            **payload,
            "revision": 1,
            "openlist_admin_pass": "",
            "tmdb_api_key": "",
            "clear_tmdb_api_key": True,
            "jellyfin_api_key": "",
        }
        res2 = self.client.put("/api/admin/runtime-settings", json=update2, headers=auth)
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()["secrets"]["openlist_pass_configured"])
        self.assertFalse(res2.json()["secrets"]["tmdb_key_configured"])
        self.assertEqual(config.get_tmdb_api_key(), "")
        self.assertEqual(config.OPENLIST_ADMIN_PASS, "synthetic-openlist-pass")

    def test_successful_put_projects_its_commit_when_another_writer_races_the_response(self):
        def after_commit():
            runtime_settings.save_settings({"revision": 1, "openlist_admin_user": "newer"})

        result = connections.update_settings({
            "revision": 0, "openlist_admin_user": "first", "openlist_admin_pass": "synthetic-private",
        }, reset_clients=after_commit)
        self.assertEqual(result["revision"], 1)
        self.assertEqual(result["openlist_admin_user"], "first")
        self.assertNotIn("synthetic-private", json.dumps(result))
        latest = connections.public_view()
        self.assertEqual(latest["revision"], 2)
        self.assertEqual(latest["openlist_admin_user"], "newer")
        self.assertTrue(latest["secrets"]["openlist_pass_configured"])
        self.assertNotIn("synthetic-private", json.dumps(latest))

    def test_tmdb_status_detects_host_xml_key_when_runtime_setting_is_blank(self):
        registry = search_plugins.get_registry()
        key = "synthetic-host-tmdb-key"
        tmdb_xml = self.root / "tmdb.xml"
        tmdb_xml.write_text(f"<Config><TmdbApiKey>{key}</TmdbApiKey></Config>", encoding="utf-8")
        with patch.object(tmdb_populate, "TMDB_XML", str(tmdb_xml)), \
             patch.object(registry, "status", return_value={"enabled_count": 0}):
            defaults = runtime_settings.snapshot()
            defaults["tmdb_api_key"] = ""
            response = connections._project_public({**defaults, "source": "server"})

        self.assertTrue(response["secrets"]["tmdb_key_configured"])
        self.assertTrue(response["readiness"]["tmdb_configured"])
        self.assertNotIn(key, json.dumps(response))

    def test_official_oauth_credentials_are_write_only_and_private(self):
        self.client.post("/api/setup/admin-token", json={"token": "oauth-admin-token-9999"})
        auth = {"Authorization": "Bearer oauth-admin-token-9999"}
        saved = runtime_settings.save_official_oauth(
            access_token="synthetic-access-token",
            refresh_token="synthetic-refresh-token",
            expires_at="2030-01-01T00:00:00Z",
            device_id="synthetic-device-id",
        )
        response_text = json.dumps(saved)
        self.assertNotIn("synthetic-access-token", response_text)
        self.assertNotIn("synthetic-refresh-token", response_text)
        self.assertNotIn("synthetic-device-id", response_text)
        raw = (self.data_dir / "runtime-settings.json").read_text(encoding="utf-8")
        self.assertEqual((self.data_dir / "runtime-settings.json").stat().st_mode & 0o777, 0o600)
        self.assertIn("synthetic-access-token", raw)
        self.assertIn("synthetic-refresh-token", raw)
        self.assertEqual(config.QUARK_OFFICIAL_TOKEN_SOURCE, "server")
        status = self.client.get("/api/admin/quark-official/oauth", headers=auth)
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["configured"])
        self.assertNotIn("synthetic-access-token", status.text)

    def test_connection_probe_returns_sanitized_status(self):
        self.client.post("/api/setup/admin-token", json={"token": "probe-admin-token-1234"})
        auth = {"Authorization": "Bearer probe-admin-token-1234"}

        with patch("quark_vod.integrations.openlist.openlist_client.OpenListClient") as ol_cls, \
             patch("quark_vod.engine.drives.providers.quark_drive.QuarkDrive.check_cookie_alive", return_value=(True, "ok")), \
             patch.object(config, "get_quark_cookie", return_value="synthetic-cookie"), \
             patch.object(config, "OPENLIST_ADMIN_PASS", "synthetic-secret-pass"):
            ol_cls.return_value.list.return_value = [{"name": "电影"}]
            resp = self.client.post("/api/admin/runtime-settings/test", headers=auth)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["openlist"]["ok"])
        self.assertTrue(data["quark"]["ok"])
        self.assertNotIn("synthetic-secret-pass", resp.text)
        self.assertNotIn("synthetic-cookie", resp.text)

    def test_stale_official_rotation_cannot_replace_new_login_or_restore_cleared_login(self):
        from quark_vod.engine.drives.providers.quark_official import OfficialQuarkApi, OfficialQuarkError

        for clear, forced in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(cleared=clear, forced=forced):
                runtime_settings.save_official_oauth(
                    access_token="old-access", refresh_token="old-refresh", device_id="old-device",
                    expires_at="2000-01-01T00:00:00Z",
                )

                def delayed_rotation(*_):
                    runtime_settings.save_official_oauth(
                        access_token="new-access", refresh_token="new-refresh", device_id="new-device",
                        expires_at="2030-01-01T00:00:00Z",
                    )
                    if clear:
                        runtime_settings.clear_official_oauth()
                    self.expected_oauth_bytes = (self.data_dir / "runtime-settings.json").read_bytes()
                    return {"access_token": "stale-access", "refresh_token": "stale-refresh",
                            "device_id": "old-device", "expires_at": "2030-01-01T00:00:00Z"}

                with patch.object(OfficialQuarkApi, "rotate_access_token", side_effect=delayed_rotation):
                    try:
                        api = OfficialQuarkApi("old-access")
                        if forced:
                            api._force_refresh_after_11001("old-access")
                        else:
                            api._refresh_if_needed()
                    except OfficialQuarkError:
                        self.assertTrue(clear)
                self.assertEqual((self.data_dir / "runtime-settings.json").read_bytes(),
                                 self.expected_oauth_bytes)

    def test_current_official_rotation_persists_without_changing_other_settings(self):
        from quark_vod.engine.drives.providers.quark_official import OfficialQuarkApi

        runtime_settings.save_official_oauth(
            access_token="old-access", refresh_token="old-refresh", device_id="device",
            expires_at="2000-01-01T00:00:00Z",
        )
        before = runtime_settings.snapshot()
        rotated = {"access_token": "rotated-access", "refresh_token": "rotated-refresh",
                   "device_id": "device", "expires_at": "2030-01-01T00:00:00Z"}
        with patch.object(OfficialQuarkApi, "rotate_access_token", return_value=rotated):
            OfficialQuarkApi("old-access")._refresh_if_needed()
        after = runtime_settings.snapshot()
        self.assertEqual(after["quark_official_access_token"], rotated["access_token"])
        self.assertEqual(after["revision"], before["revision"] + 1)
        oauth_fields = {"revision", "quark_official_access_token", "quark_official_refresh_token",
                        "quark_official_access_token_expires_at", "quark_official_device_id"}
        self.assertEqual({k: v for k, v in before.items() if k not in oauth_fields},
                         {k: v for k, v in after.items() if k not in oauth_fields})

    def test_connection_probe_blocks_redirects_and_checks_success_payloads(self):
        from contextlib import nullcontext
        from types import SimpleNamespace

        class Response:
            status = 200

            def __init__(self, body):
                self.body = body

            def read(self, size=-1):
                return self.body if size < 0 else self.body[:size]

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        requests = []

        def open_probe(request, timeout=4):
            requests.append(request)
            if request.full_url.endswith("/System/Info"):
                return Response(b'{"Id":"fixture-id","Version":"1.0"}')
            return Response(b'{"data":[{"id":"fixture-model"}]}')

        with patch.object(config, "VOD_JELLYFIN_ENABLED", True), \
             patch.object(config, "JELLYFIN2_API", "https://jellyfin.example.test"), \
             patch.object(config, "get_jellyfin2_key", return_value="synthetic-jellyfin-key"), \
             patch.object(config, "AI_PARSE_ENABLED", True), \
             patch.object(config, "AI_PARSE_BASE_URL", "https://ai.example.test/v1"), \
             patch.object(config, "AI_PARSE_MODEL", "fixture-model"), \
             patch.object(config, "load_cliproxy_token", return_value="synthetic-ai-token"), \
             patch.object(connections.api_http, "urlopen", side_effect=open_probe), \
             patch("quark_vod.engine.drives.sessions.DriveSession.for_row", return_value=object()), \
             patch("quark_vod.infrastructure.drives.runtime.operation", return_value=nullcontext()), \
             patch.object(connections, "_test_quark_connections", return_value=(
                 {"ok": True, "detail": "fixture"}, {"ok": True, "detail": "fixture"}
             )), \
             patch.object(search_plugins, "get_registry", return_value=SimpleNamespace(
                 status=lambda **_kwargs: {"enabled_count": 1}
             )):
            result = connections.test_connections()
            with patch.object(config, "AI_PARSE_MODEL", "missing-model"):
                unavailable = connections.test_connections()
                self.assertTrue(unavailable["ai"]["ok"])
                self.assertFalse(unavailable["ai"]["model_listed"])
                self.assertEqual(unavailable["ai"]["detail"], "AI 接口可达；配置模型未列出，调用能力待验证")
            for body in (b'<html>proxy error</html>', b'{"error":"denied"}',
                         b'{"data":[]}', b'{"data":[{}]}',
                         b'{"Id":123,"Version":"1","data":[{"id":""}]}',
                         b'{"Id":"fixture","Version":"","data":[{"id":42}]}'):
                with self.subTest(invalid_schema=body), \
                     patch.object(connections.api_http, "urlopen", return_value=Response(body)):
                    invalid = connections.test_connections()
                    self.assertFalse(invalid["jellyfin"]["ok"])
                    self.assertFalse(invalid["ai"]["ok"])

        self.assertTrue(result["jellyfin"]["ok"])
        self.assertTrue(result["ai"]["ok"])
        self.assertTrue(result["ai"]["model_listed"])
        self.assertEqual(len(requests), 4)
        self.assertEqual(requests[0].get_header("Authorization"),
                         'MediaBrowser Token="synthetic-jellyfin-key"')
        self.assertEqual(requests[1].get_header("Authorization"), "Bearer synthetic-ai-token")
        for body in (b"not json", b"[]", b"null", b" " * 65537):
            with self.subTest(body_size=len(body)):
                self.assertIsNone(connections._probe_json(Response(body)))

    def test_default_pansou_seed_only_when_missing(self):
        target = self.root / "seeded" / "search.json"
        with patch.dict(os.environ, {"VOD_SEARCH_CONFIG": str(target), "VOD_DEFAULT_PANSOU_URL": "http://pansou:8888"}):
            self.assertTrue(search_plugins.seed_default_pansou_if_missing())
            self.assertTrue(target.is_file())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            doc = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(doc["nodes"][0]["provider"], "pansou")
            self.assertEqual(doc["nodes"][0]["base"], "http://pansou:8888")
            self.assertEqual(doc["nodes"][0]["id"], "pansou_local")
            self.assertEqual(doc["nodes"][0]["timeout"], 5.5)
            self.assertEqual(search_plugins.get_registry().snapshot().enabled_nodes[0].timeout, 5.5)

            target.write_text(json.dumps({"version": 1, "nodes": []}), encoding="utf-8")
            self.assertFalse(search_plugins.seed_default_pansou_if_missing())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["nodes"], [])

    def test_people_manager_resolves_user_without_hardcoded_owner(self):
        users = [
            {"Id": "u1", "Name": "viewer", "Policy": {"IsAdministrator": False}},
            {"Id": "u2", "Name": "operator", "Policy": {"IsAdministrator": True}},
        ]
        with patch.object(people_manager, "_api", return_value=(200, users)):
            self.assertEqual(people_manager._resolve_user_id(), "u2")
            with patch.dict(os.environ, {"VOD_JELLYFIN_USER": "viewer"}):
                self.assertEqual(people_manager._resolve_user_id(), "u1")


if __name__ == "__main__":
    unittest.main()
