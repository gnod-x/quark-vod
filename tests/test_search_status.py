"""Unit and API tests for search sidecar/freshness reporting and host freshness sync."""
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TMP_BOOT = tempfile.TemporaryDirectory(prefix="vod-status-boot-")
SEARCH_CFG = Path(TMP_BOOT.name) / "search.json"
SEARCH_CFG.write_text(json.dumps({"version": 1, "nodes": []}), encoding="utf-8")
os.environ.update(
    VOD_BASE_DIR=TMP_BOOT.name,
    VOD_DATA_DIR=TMP_BOOT.name + "/data",
    VOD_SEARCH_CONFIG=str(SEARCH_CFG),
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    SELFHEAL_ENABLED="0",
    VOD_MAINTENANCE_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
    AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "app"))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from quark_vod import config, search_plugins, search_status  # noqa: E402


class _MockHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/health":
            payload = {
                "status": "ok",
                "plugin_count": 3,
                "plugins": ["wanou", "xiaokupan", "badplugin"],
                "channels_count": 2,
                "channels": ["leoziyuan", "Q_dongman"],
                "liveness": {
                    "plugin_total": 3,
                    "failing_plugin_count": 1,
                    "zero_yield_plugin_count": 1,
                    "degraded_plugin_count": 0,
                    "failing_plugins": [
                        {"name": "badplugin", "last_error": "https://secret-upstream.invalid/boom"}
                    ],
                    "channel_total": 2,
                    "failing_channel_count": 0,
                    "zero_yield_channel_count": 1,
                },
                "tg": {"reachable": True},
            }
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if self.path.startswith("/redirect/"):
            target = f"http://127.0.0.1:{self.server.server_port}/target/index.php/vod/search.html"
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return

        if self.path.startswith("/target/index.php/vod/search.html") or self.path.startswith("/index.php/vod/search.html"):
            if self.path.startswith("/target/") and "index.php/vod/search.html" in self.path:
                # Redirect target root serves direct search only on root /index.php/... in this fixture
                pass
            html_body = (
                '<html><title>搜索结果</title>'
                '<a href="/index.php/vod/detail/id/101.html">流浪地球</a>'
                '</html>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_body)))
            self.end_headers()
            self.wfile.write(html_body)
            return

        if self.path == "/index.php/vod/detail/id/101.html":
            html_body = b'<div>https://pan.quark.cn/s/abc123456789?pwd=xy12</div>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html_body)))
            self.end_headers()
            self.wfile.write(html_body)
            return

        if self.path.startswith("/cf/"):
            body = b"Just a moment... cf-browser-verification"
            self.send_response(403)
            self.send_header("Server", "cloudflare")
            self.send_header("cf-mitigated", "challenge")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


class _CfHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"Just a moment... cf-browser-verification"
        self.send_response(403)
        self.send_header("Server", "cloudflare")
        self.send_header("cf-mitigated", "challenge")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class SearchStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.cf_server = ThreadingHTTPServer(("127.0.0.1", 0), _CfHandler)
        cls.cf_thread = threading.Thread(target=cls.cf_server.serve_forever, daemon=True)
        cls.cf_thread.start()
        cls.cf_base = f"http://127.0.0.1:{cls.cf_server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(3)
        cls.cf_server.shutdown()
        cls.cf_server.server_close()
        cls.cf_thread.join(3)

    def test_no_pansou_nodes_makes_zero_network_calls(self):
        snapshot = search_plugins.snapshot_from_nodes(
            [{"id": "tg", "provider": "tg_web", "base": "https://t.me", "enabled": True}]
        )
        with patch.object(search_status.httpx, "Client", side_effect=AssertionError("unexpected http call")):
            self.assertEqual(search_status.sidecar_health(snapshot), [])

    def test_sidecar_health_sanitizes_and_handles_unreachable(self):
        snapshot = search_plugins.snapshot_from_nodes(
            [
                {"id": "pansou_ok", "name": "PanSou 主站", "provider": "pansou", "base": self.base, "enabled": True},
                {"id": "pansou_down", "name": "PanSou 备站", "provider": "pansou", "base": "http://127.0.0.1:9", "enabled": True},
            ]
        )
        rows = search_status.sidecar_health(snapshot, timeout=1.0)
        self.assertEqual(len(rows), 2)
        ok = rows[0]
        self.assertTrue(ok["reachable"])
        self.assertEqual(ok["status"], "degraded")
        self.assertEqual(ok["plugin_total"], 3)
        self.assertEqual(ok["active_plugins"], 2)
        self.assertEqual(ok["failing_names"], ["badplugin"])
        self.assertEqual(ok["ok_channels"], 1)
        self.assertTrue(ok["tg_reachable"])
        serialized = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn(self.base, serialized)
        self.assertNotIn("secret-upstream.invalid", serialized)
        down = rows[1]
        self.assertFalse(down["reachable"])
        self.assertEqual(down["status"], "unreachable")

    def test_freshness_status_sanitizes_and_rejects_symlinks_or_urls(self):
        with tempfile.TemporaryDirectory(prefix="vod-fresh-") as td:
            data_dir = Path(td)
            status_file = data_dir / search_status.FRESHNESS_STATUS_FILE
            payload = {
                "version": 1,
                "updated_at": "2026-11-29T01:00:00+08:00",
                "updated_ts": 1795885200,
                "source_file": "/secret/path/xiaosa.json",
                "status": "ok",
                "config_error": "invalid_json",
                "config_updated": True,
                "summary": {"probed_sites": 2, "alive_html_nodes": 1, "failed_sites": 1, "preserved_on_failure": False},
                "sites": [
                    {
                        "id": "kuaiying",
                        "name": "https://leak.invalid/name",
                        "status": "alive",
                        "latency_ms": 210,
                        "redirected": True,
                        "detail_count": 4,
                        "quark_links": 2,
                        "reason": "ok",
                    },
                    {"id": "../bad", "name": "bad", "status": "dead", "reason": "bad"},
                ],
            }
            status_file.write_text(json.dumps(payload), encoding="utf-8")
            with patch.object(config, "DATA_DIR", str(data_dir)):
                parsed = search_status.freshness_status()
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["source_file"], "")
            self.assertEqual(parsed["config_error"], "invalid_json")
            self.assertEqual(len(parsed["sites"]), 1)
            self.assertEqual(parsed["sites"][0]["name"], "kuaiying")
            self.assertNotIn("leak.invalid", json.dumps(parsed))
            self.assertNotIn("/secret/", json.dumps(parsed))

            link_path = data_dir / "link-target.json"
            link_path.write_text(json.dumps(payload), encoding="utf-8")
            status_file.unlink()
            status_file.symlink_to(link_path)
            with patch.object(config, "DATA_DIR", str(data_dir)):
                self.assertIsNone(search_status.freshness_status())

    def test_admin_plugins_endpoint_includes_sidecars_and_freshness(self):
        with tempfile.TemporaryDirectory(prefix="vod-plugins-api-") as td:
            root = Path(td)
            cfg_path = root / "search.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "nodes": [
                            {"id": "pansou_local", "name": "PanSou", "provider": "pansou", "base": self.base, "enabled": True}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            data_dir = root / "data"
            data_dir.mkdir()
            (data_dir / search_status.FRESHNESS_STATUS_FILE).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "updated_at": "2026-11-29T01:00:00+08:00",
                        "updated_ts": 1795885200,
                        "source_file": "xiaosa.json",
                        "status": "unchanged",
                        "config_error": "invalid_json",
                        "summary": {"probed_sites": 1, "alive_html_nodes": 1, "failed_sites": 0, "preserved_on_failure": False},
                        "sites": [{"id": "labi", "name": "蜡笔•4K", "status": "alive", "latency_ms": 300, "redirected": False, "detail_count": 3, "quark_links": 1, "reason": "ok"}],
                    }
                ),
                encoding="utf-8",
            )
            reg = search_plugins.SearchRegistry(cfg_path)
            client = TestClient(main.app)
            self.addCleanup(client.close)
            with patch.object(main.config, "get_admin_token", return_value="synthetic-token"), \
                    patch.object(main.search_plugins, "get_registry", return_value=reg), \
                    patch.object(search_status.config, "DATA_DIR", str(data_dir)):
                resp = client.get("/api/admin/plugins", headers={"Authorization": "Bearer synthetic-token"})
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(len(body["sidecars"]), 1)
            self.assertEqual(body["sidecars"][0]["active_plugins"], 2)
            self.assertEqual(body["freshness"]["status"], "unchanged")
            self.assertEqual(body["freshness"]["config_error"], "invalid_json")
            self.assertEqual(body["freshness"]["sites"][0]["id"], "labi")
            self.assertNotIn(self.base, resp.text)

    def test_host_freshness_sync_script_preserves_and_updates_atomically(self):
        script_path = Path(
            os.environ.get("VOD_HOST_FRESHNESS_SYNC_SCRIPT")
            or (ROOT.parent / "hometheater" / "scripts" / "sync_quark_search_sources.py")
        )
        if not script_path.is_file():
            self.skipTest("host sync script absent in portable package test")
        spec = importlib.util.spec_from_file_location("sync_quark_search_sources", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory(prefix="vod-sync-host-") as td:
            root = Path(td)
            xiaosa = root / "xiaosa.json"
            search_cfg = root / "search.json"
            status_file = root / "status.json"
            xiaosa.write_text(
                json.dumps(
                    {
                        "sites": [
                            {"name": "快映 • 4K", "api": "csp_PanWebShare", "ext": {"site": [f"{self.base}/redirect"]}},
                            {"name": "蜡笔 • 4K", "api": "csp_PanWebShare", "ext": {"site": [self.base]}},
                            {"name": "花卷 • 4K", "api": "csp_PanWebShareHJ", "ext": {"site": [self.cf_base]}},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            search_cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "nodes": [
                            {"id": "pansou_local", "provider": "pansou", "base": self.base, "enabled": True},
                            {"id": "huban_ip", "provider": "html", "base": "https://old.invalid", "enabled": False},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            args = mod.parse_args(
                [
                    "--xiaosa", str(xiaosa),
                    "--search-config", str(search_cfg),
                    "--status-file", str(status_file),
                    "--pansou-health", f"{self.base}/api/health",
                    "--no-notify",
                    "--allow-private-probes",
                ]
            )
            self.assertEqual(mod.run_sync(args), 0)
            self.assertEqual(search_cfg.stat().st_mode & 0o777, 0o600)
            updated = json.loads(search_cfg.read_text(encoding="utf-8"))
            ids = [n["id"] for n in updated["nodes"]]
            self.assertIn("pansou_local", ids)
            self.assertNotIn("huban_ip", ids)
            self.assertIn("labi", ids)
            self.assertIn("kuaiying", ids)
            self.assertNotIn("huanjuan", ids)
            status_doc = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(status_doc["status"], "ok")
            self.assertNotIn(self.base, status_file.read_text(encoding="utf-8"))

            # All-fail fallback preserves existing search.json
            before_bytes = search_cfg.read_bytes()
            xiaosa.write_text(
                json.dumps({"sites": [{"name": "花卷 • 4K", "api": "csp_PanWebShareHJ", "ext": {"site": [self.cf_base]}}]}),
                encoding="utf-8",
            )
            self.assertEqual(mod.run_sync(args), 0)
            self.assertEqual(search_cfg.read_bytes(), before_bytes)
            degraded = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(degraded["status"], "degraded")
            self.assertTrue(degraded["summary"]["preserved_on_failure"])

            # A malformed or unsupported config must remain byte-for-byte intact.
            xiaosa.write_text(
                json.dumps({"sites": [{"name": "蜡笔 • 4K", "api": "csp_PanWebShare", "ext": {"site": [self.base]}}]}),
                encoding="utf-8",
            )
            healthy = {
                "reachable": True,
                "plugin_total": 10,
                "active_plugins": 10,
                "failing_plugins": 0,
                "zero_yield_plugins": 0,
                "failing_names": [],
                "channel_total": 10,
                "ok_channels": 10,
                "zero_yield_channels": 0,
                "tg_reachable": True,
            }
            probe = {
                "alive": True,
                "origin": "https://search.example.test",
                "redirected": False,
                "latency_ms": 10,
                "detail_count": 1,
                "quark_links": 1,
                "reason": "ok",
            }
            for bad_config, expected_error in (
                (b"{broken json", "invalid_json"),
                (b'{"version":2,"nodes":[]}', "unsupported_version"),
                (b'{"version":1,"nodes":[null]}', "invalid_schema"),
            ):
                with self.subTest(config_error=expected_error):
                    search_cfg.write_bytes(bad_config)
                    search_cfg.chmod(0o640)
                    with patch.object(mod, "probe_candidate_url", return_value=probe), \
                            patch.object(mod, "collect_pansou_health", return_value=healthy):
                        self.assertEqual(mod.run_sync(args), 0)
                    self.assertEqual(search_cfg.read_bytes(), bad_config)
                    self.assertEqual(search_cfg.stat().st_mode & 0o777, 0o640)
                    status_doc = json.loads(status_file.read_text(encoding="utf-8"))
                    self.assertEqual(status_doc["status"], "degraded")
                    self.assertEqual(status_doc["config_error"], expected_error)
                    self.assertFalse(status_doc["summary"]["preserved_on_failure"])

    def test_host_probe_rejects_non_global_targets_and_pins_dns(self):
        script_path = ROOT.parent / "hometheater" / "scripts" / "sync_quark_search_sources.py"
        if not script_path.is_file():
            self.skipTest("host sync script absent in portable package test")
        spec = importlib.util.spec_from_file_location("sync_quark_search_security", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        for target in (
            "http://127.0.0.1/",
            "http://100.64.0.1/",
            "http://192.0.2.1/",
            "http://[::1]/",
            "http://[fd00::1]/",
            "http://[fe80::1]/",
            "http://[::ffff:192.168.1.1]/",
        ):
            with self.subTest(target=target), self.assertRaises(mod.UnsafeTargetError):
                mod._resolve_target(target)

        mixed_answers = [
            (mod.socket.AF_INET, mod.socket.SOCK_STREAM, mod.socket.IPPROTO_TCP, "", ("93.184.216.34", 80)),
            (mod.socket.AF_INET, mod.socket.SOCK_STREAM, mod.socket.IPPROTO_TCP, "", ("127.0.0.1", 80)),
        ]
        with patch.object(mod.socket, "getaddrinfo", return_value=mixed_answers):
            with self.assertRaises(mod.UnsafeTargetError):
                mod._resolve_target("http://search.example.test/")

        first_answer = [
            (
                mod.socket.AF_INET,
                mod.socket.SOCK_STREAM,
                mod.socket.IPPROTO_TCP,
                "",
                ("127.0.0.1", self.server.server_port),
            )
        ]
        changed_answer = [
            (
                mod.socket.AF_INET,
                mod.socket.SOCK_STREAM,
                mod.socket.IPPROTO_TCP,
                "",
                ("127.0.0.2", self.server.server_port),
            )
        ]
        with patch.object(mod.socket, "getaddrinfo", side_effect=[first_answer, changed_answer]) as resolver:
            status, _, _, body = mod._http_get_once(
                f"http://search.example.test:{self.server.server_port}/index.php/vod/search.html?wd=test",
                timeout=2.0,
                max_bytes=4096,
                ssl_ctx=None,
                allow_private=True,
            )
        self.assertEqual(status, 200)
        self.assertIn("搜索结果", body)
        self.assertEqual(resolver.call_count, 1)

    def test_host_health_and_notification_helpers_fail_safely(self):
        script_path = ROOT.parent / "hometheater" / "scripts" / "sync_quark_search_sources.py"
        if not script_path.is_file():
            self.skipTest("host sync script absent in portable package test")
        spec = importlib.util.spec_from_file_location("sync_quark_search_helpers", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        for payload in (b"[]",):
            with patch.object(mod.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
                result = mod.collect_pansou_health("http://127.0.0.1:8888/api/health")
            self.assertFalse(result["reachable"])
        malformed_count = {
            "status": "ok",
            "plugins": ["alpha"],
            "plugin_count": "invalid",
            "liveness": {"plugin_total": "broken", "failing_plugin_count": True},
        }
        with patch.object(
            mod.urllib.request,
            "urlopen",
            return_value=io.BytesIO(json.dumps(malformed_count).encode()),
        ):
            result = mod.collect_pansou_health("http://127.0.0.1:8888/api/health")
        self.assertTrue(result["reachable"])
        self.assertEqual(result["plugin_total"], 1)
        self.assertEqual(result["failing_plugins"], 0)

        with patch.object(mod.subprocess, "run", return_value=type("Result", (), {"returncode": 0})()) as run:
            mod._send_alert(
                "synthetic health summary",
                runtime_env=Path("/nonexistent/test-runtime-env"),
                service_file=Path("/nonexistent/test-service-unit"),
            )
        child_code = run.call_args.args[0][3]
        compile(child_code, "<notification-helper>", "exec")
        self.assertIn("finally:", child_code)


if __name__ == "__main__":
    unittest.main()
