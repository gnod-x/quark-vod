"""Exercise FastAPI and the optional sibling Hub handler in memory, without listening on ports."""
from contextlib import contextmanager, nullcontext
from http.client import HTTPMessage
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.testclient import TestClient
import httpx

ROOT = Path(__file__).resolve().parents[2]
HUB = ROOT.parent / "hometheater/web/server.py"
TMP = tempfile.TemporaryDirectory()
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_ENV_FILE="", SELFHEAL_ENABLED="0",
                  VOD_JELLYFIN_ENABLED="0", VOD_STARTUP_SCAN="0", VOD_MAINTENANCE_ENABLED="0")
sys.path.insert(0, str(ROOT / "apps/server/src"))
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import media as media_links
from quark_vod import main
from quark_vod.infrastructure.security import admin_auth
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.http import download_http
from quark_vod.infrastructure.cache import media_cache
from quark_vod.api.admin.cinema_api import _link_result
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.application.cinema import library
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService


class WebMediaTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.enterContext(patch.object(config, "PENDING_BASE_URL", "http://vod.invalid:8099"))
        self.enterContext(patch.object(config, "OPENLIST_PUBLIC", "http://vod.invalid:5244"))
        self.app = main.create_app()
        self.app.state.playback = self.runtime
        self.client = TestClient(self.app, base_url=config.PENDING_BASE_URL, follow_redirects=False)
        self.addCleanup(self.client.close)
        self.service = TransferService(QuarkDrive())
        self.enterContext(patch.object(self.runtime.backend, "admitted_playback", side_effect=lambda *a, **kw: nullcontext(self.service)))
        self.enterContext(patch.object(main.media_api, "validate_saved_identity"))
        self.enterContext(patch.object(self.runtime.media, "record_access"))
        self.enterContext(patch.object(library, "_jellyfin_id", return_value=None))
        self.enterContext(patch.object(self.runtime.media, "cache", media_cache.RangeCache(prefetch_blocks=0)))
        self.opened = self.enterContext(patch.object(download_http, "urlopen", side_effect=self.upstream))

    def upstream(self, request, **kwargs):
        self.assertEqual(request.full_url, self.direct)
        start, end = cleaner.parse_range_header(request.get_header("Range"))
        total = len(self.raw)
        if start is None:
            start, end = max(0, total - end), None
        end = min(total - 1, end if end is not None else total - 1)
        response = io.BytesIO(self.raw[start:end + 1])
        response.status = 206
        response.headers = {"Content-Range": f"bytes {start}-{end}/{total}",
                            "Content-Length": str(end - start + 1), "Content-Type": self.mime}
        return response

    def load_hub(self):
        spec = importlib.util.spec_from_file_location("fixture_hub", HUB)
        self.hub = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.hub)

    def proxy(self, method, path, headers=None, body=b""):
        handler = self.hub.Handler.__new__(self.hub.Handler)
        handler.command, handler.path = method, path
        handler.headers = HTTPMessage()
        handler.headers["Host"] = "vod.invalid:8091"
        handler.headers["Content-Length"] = str(len(body))
        for key, value in (headers or {}).items():
            handler.headers[key] = value
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        handler.send_response = Mock()
        output = []
        handler.send_header = lambda key, value: output.append((key, value))
        handler.end_headers = Mock()

        def dispatch(method, suffix, body, headers):
            result = self.client.request(method, suffix, headers=headers, content=body)
            response = io.BytesIO(result.content)
            response.status = result.status_code
            response.getheaders = result.headers.multi_items
            response.getheader = result.headers.get
            return response

        connection = Mock()
        def forward(*args, **kwargs):
            connection.response = dispatch(*args, **kwargs)

        connection.request.side_effect = forward
        connection.getresponse.side_effect = lambda: connection.response
        with patch.object(self.hub.http.client, "HTTPConnection", return_value=connection):
            self.assertTrue(handler._service_proxy(head=method == "HEAD"))
        self.sent_headers = httpx.Headers(output)
        return httpx.Response(handler.send_response.call_args.args[0], headers=output,
                              content=handler.wfile.getvalue())

    @unittest.skipUnless(HUB.is_file(), "optional Hub checkout unavailable")
    def test_hub_cookie_preheat_checks_origin_before_forwarding(self):
        self.load_hub()
        with patch.object(config, "get_admin_token", return_value="synthetic-fixture"), \
                patch.object(self.runtime, "trigger_preheat_task", return_value=(True, "started")) as trigger:
            session, _ = admin_auth.issue_session(config.get_admin_token())
            headers = {"Cookie": "qv_hub_session=" + session, "Content-Type": "application/json"}
            for origin, status in ((None, 403), ("http://other.invalid", 403), ("http://vod.invalid:8091", 202)):
                if origin:
                    headers["Origin"] = origin
                result = self.proxy("POST", "/services/vod/preheat", headers, b'{"title":"Fixture"}')
                self.assertEqual(result.status_code, status)
            trigger.assert_called_once_with(
                "", "Fixture", 0, 0,
                variant="", season_explicit=False, episode_explicit=False,
            )
            headers.pop("Origin")
            denied = self.proxy("GET", "/services/vod/preheat?t=Fixture", headers)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["code"], "csrf_rejected")

    @contextmanager
    def sample(self, payload, extension, skip=0):
        remote = f"{config.QUARK_VOD_ROOT}/中文 目录/片集+1/第01集.{extension}"
        row = {"id": 7, "remote_path": remote, "file_size": len(payload) + skip, "status": "done"}
        self.direct = self.service.playback_url(remote)
        self.raw = b"12345678"[:skip] + payload
        self.mime = "video/mp4" if extension == "mp4" else "video/x-matroska"
        cleaned = (config.PENDING_BASE_URL + "/clean?" + urlencode({"url": self.direct, "skip": skip})
                   if skip else self.direct)
        external = media_links.player_url(row, media_links.bind_clean_url(row, cleaned))
        resolved = playback_outcome.PlaybackResult(external, row["id"], remote, media_version=media_links.version(row))
        with patch.object(db, "find_done_transfer", return_value=row), \
                patch.object(db, "get_transfer_by_id", return_value=row), \
                patch.object(self.runtime.backend.probes, "clean_url_if_obfuscated", return_value=cleaned), \
                patch.object(self.runtime, "resolve_playback", return_value=resolved):
            yield external, resolved.media_version

    def exercise_routes(self, request, prefix):
        key = ("电影", "试播 (2026)", 0, 0)
        link = _link_result(library.playback_links(key, variant="hdr"), prefix)["play_url"]
        self.assertTrue(link.startswith(prefix + "/play?"))
        self.assertEqual(parse_qs(urlsplit(link).query)["web"], ["1"])
        payload = bytes(range(256)) * 16
        for extension, skip in (("mp4", 0), ("mkv", 8), ("mkv", 0)):
            with self.sample(payload, extension, skip) as (external, version):
                for method in ("HEAD", "GET"):
                    original = link.removesuffix("&web=1")
                    for default in (original, link.replace("web=1", "web=0"), original.replace("/play?", "/pending?")):
                        self.assertEqual(request(method, default).headers["location"], external)
                    for byte_range, expected, start in (("", payload, 0), ("bytes=0-1023", payload[:1024], 0),
                                                        ("bytes=-512", payload[-512:], len(payload) - 512)):
                        with self.subTest(method=method, extension=extension, skip=skip, byte_range=byte_range):
                            headers = {"Range": byte_range} if byte_range else {}
                            redirect = request(method, link, headers=headers)
                            self.assertEqual(redirect.status_code, 302)
                            target = redirect.headers["location"]
                            parts = urlsplit(target)
                            self.assertFalse(parts.netloc or parts.scheme)
                            self.assertEqual(parts.path, prefix + ("/media/7" if extension == "mp4" else "/clean"))
                            query = parse_qs(parts.query)
                            self.assertEqual(query["v"], [version])
                            self.assertEqual(query["skip"], [str(skip)])
                            if extension == "mkv":
                                self.assertEqual(query["transfer_id"], ["7"])
                                self.assertEqual(query["url"], [self.direct])
                            result = request(method, target, headers=headers)
                            self.assertEqual(result.status_code, 206 if byte_range else 200)
                            self.assertEqual(result.headers["content-type"], self.mime)
                            self.assertEqual(result.headers["accept-ranges"], "bytes")
                            self.assertEqual(result.headers["content-length"], str(len(expected)))
                            self.assertEqual(result.headers.get("content-range"),
                                             f"bytes {start}-{start + len(expected) - 1}/{len(payload)}"
                                             if byte_range else None)
                            self.assertEqual(result.content, b"" if method == "HEAD" else expected)

    def test_direct_and_mounted_root(self):
        self.exercise_routes(self.client.request, "")
        mounted = TestClient(self.app, root_path="/services/vod", follow_redirects=False)
        self.addCleanup(mounted.close)
        self.exercise_routes(mounted.request, "/services/vod")

    def test_plain_mounted_url_binds_exact_encoded_path_and_version(self):
        drive = MountedDrive({"write_mount": "/写挂载", "play_mount": "/读挂载"})
        drive.drive_id = "p115"
        drive.check_write_ready = Mock()
        self.service = TransferService(drive)
        remote = "/写挂载/点播/子目录/片名 ?#%.mkv"
        self.direct = self.service.playback_url(remote)
        self.raw, self.mime = b"fixture", "video/x-matroska"
        row = {"id": 8, "status": "done", "remote_path": remote, "file_size": len(self.raw), "pan_type": "p115"}
        params = {"transfer_id": 8, "skip": 0, "url": self.direct, "v": media_links.version(row)}
        with patch.object(db, "get_transfer_by_id", return_value=row):
            for override in ({"url": self.direct + "x"}, {"v": "stale"}):
                result = self.client.get("/clean", params={**params, **override})
                self.assertEqual(result.status_code, 409)
            self.opened.assert_not_called()
            result = self.client.get("/clean", params=params)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.content, self.raw)
            drive.check_write_ready.assert_called_once()

    def test_cached_matroska_routes_share_one_tail_block_without_losing_skip(self):
        payload = bytes(range(256)) * 10000
        for skip in (0, 8):
            with self.subTest(skip=skip), patch.object(config, "VOD_MKV_RANGE_CACHE", True), \
                    self.sample(payload, "mkv", skip) as (external, version):
                self.opened.reset_mock()
                self.assertEqual(urlsplit(external).path, "/media/7")
                for method in ("HEAD", "GET"):
                    for web in (0, 1):
                        response = self.client.request(method, f"/play?cat=电影&t=样本&web={web}")
                        self.assertEqual(response.status_code, 302)
                        target = urlsplit(response.headers["location"])
                        self.assertEqual(target.path, "/media/7")
                        self.assertEqual(parse_qs(target.query), {"v": [version], "skip": [str(skip)]})
                        part = self.client.request(method, target.path + "?" + target.query,
                                                   headers={"Range": "bytes=-65536"})
                        self.assertEqual(part.status_code, 206)
                        self.assertEqual(part.headers["content-type"], "video/x-matroska")
                        self.assertEqual(part.headers["content-length"], "65536")
                        self.assertEqual(part.content, payload[-65536:] if method == "GET" else b"")
                legacy = "/clean?" + urlencode({
                    "url": self.direct, "transfer_id": 7, "skip": skip, "v": version,
                })
                old = self.client.get(legacy, headers={"Range": "bytes=-65536"})
                self.assertEqual(old.status_code, 206)
                self.assertEqual(old.content, payload[-65536:])
                self.opened.assert_called_once()
                upstream = self.opened.call_args.args[0].get_header("Range")
                self.assertEqual(cleaner.parse_range_header(upstream)[0], media_cache.BLOCK_SIZE + skip)

    def test_web_redirect_does_not_expose_an_unrecognized_origin(self):
        result = playback_outcome.PlaybackResult("https://other.invalid/d/movie.mkv", 7, "/fixture", media_version="v1")
        with patch.object(self.runtime, "resolve_playback", return_value=result):
            reply = self.client.get("/play?cat=movie&t=Fixture&web=1")
        self.assertEqual(reply.status_code, 503)
        self.assertNotIn("location", reply.headers)

    @unittest.skipUnless(HUB.is_file(), "optional Hub checkout unavailable")
    def test_hub_drops_length_for_transfer_encoded_media(self):
        self.load_hub()
        for path in ("/media/7", "/clean"):
            upstream = httpx.Response(200, headers={"Transfer-Encoding": "chunked", "Content-Length": "99"})
            with patch.object(self.client, "request", return_value=upstream):
                self.proxy("HEAD", "/services/vod" + path)
            self.assertNotIn("content-length", self.sent_headers)
            self.assertNotIn("transfer-encoding", self.sent_headers)

    @unittest.skipUnless(HUB.is_file(), "optional Hub checkout unavailable")
    def test_hub_media(self):
        self.load_hub()
        self.exercise_routes(self.proxy, "/services/vod")


if __name__ == "__main__":
    unittest.main()
