"""Credential HTTP regressions using urllib's real redirect handling, no sockets."""
from contextlib import ExitStack
import email.message
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import urllib.response

TMP = tempfile.TemporaryDirectory(prefix="vod-api-http-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_DATA_DIR=TMP.name + "/data",
                  AI_PARSE_ENABLED="0", VOD_JELLYFIN_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config
from quark_vod.engine.matching import name_parser
from quark_vod.engine.search import search_ai
from quark_vod.integrations.hometheater import ai, ai_night_worker as night
from quark_vod.application.cinema import gateway as portal, library


class ApiHttpTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.requests = []
        self.status = 200
        self.location = "http://other.example.test/collect"
        self.payload = b'{"fixture":true}'
        self.reason = "OK"
        requests = self.requests
        owner = self

        class Transport(urllib.request.BaseHandler):
            handler_order = 100

            def open_response(self, request):
                requests.append(request)
                headers = email.message.Message()
                if owner.status in (301, 302, 303, 307, 308):
                    headers["Location"] = owner.location
                response = urllib.response.addinfourl(
                    io.BytesIO(owner.payload), headers, request.full_url, owner.status)
                response.msg = owner.reason
                return response

            http_open = open_response
            https_open = open_response

        build = urllib.request.build_opener
        self.build = self.stack.enter_context(patch.object(
            api_http.urllib.request, "build_opener",
            side_effect=lambda *handlers: build(
                urllib.request.ProxyHandler({}), Transport(), *handlers)))

    def test_success_preserves_request_body_headers_and_response(self):
        request = urllib.request.Request(
            "https://configured.example.test/endpoint", data=b'{"input":1}', method="POST",
            headers={"Authorization": "Bearer synthetic-key"})
        with api_http.urlopen(request, timeout=1.25) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), self.payload)
        self.assertEqual(self.requests, [request])
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b'{"input":1}')
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-key")
        self.assertEqual(request.timeout, 1.25)

    def test_redirects_never_open_a_second_request(self):
        for status in (301, 302, 303, 307, 308):
            for destination in (
                "https://other.example.test/collect",
                "https://configured.example.test:8443/collect",
                "http://configured.example.test/collect",
                "https://configured.example.test/other-path",
            ):
                with self.subTest(status=status, destination=destination):
                    self.requests.clear()
                    self.status = status
                    self.location = destination
                    request = urllib.request.Request(
                        "https://configured.example.test/endpoint", data=b'{}', method="POST",
                        headers={"Authorization": "Bearer synthetic-key"})
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        api_http.urlopen(request, timeout=2)
                    self.assertEqual(caught.exception.code, status)
                    caught.exception.close()
                    self.assertEqual(self.requests, [request])

    def test_http_error_status_and_body_remain_available_to_caller(self):
        self.status = 401
        self.payload = b'{"error":"synthetic_rejection"}'
        with self.assertRaises(urllib.error.HTTPError) as caught:
            api_http.urlopen("https://configured.example.test/endpoint", timeout=2)
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(caught.exception.read(), self.payload)
        caught.exception.close()

    def configure_clients(self):
        for name, value in (
            ("AI_PARSE_BASE_URL", "https://configured.example.test/v1"),
            ("AI_PARSE_MODEL", "fixture-model"),
            ("VOD_JELLYFIN_ENABLED", True),
            ("JELLYFIN2_API", "https://configured.example.test"),
        ):
            self.stack.enter_context(patch.object(config, name, value))
        self.stack.enter_context(patch.object(config, "load_cliproxy_token", return_value="synthetic-key"))
        self.stack.enter_context(patch.object(config, "get_jellyfin2_key", return_value="synthetic-key"))
        self.stack.enter_context(patch.object(ai, "models", return_value=["fixture-model"]))
        self.stack.enter_context(patch.dict(ai.SNAPSHOT, {"base_url": "https://configured.example.test/v1"}))
        self.stack.enter_context(patch.object(night, "models", return_value=["fixture-model"]))
        self.stack.enter_context(patch.object(night, "AI_BASE_URL", "https://configured.example.test/v1"))

    def test_real_ai_clients_do_not_forward_credentials(self):
        self.configure_clients()
        self.status = 302
        clients = (
            lambda: search_ai._chat_completion([], max_tokens=16, timeout=2),
            lambda: name_parser._ask_model(["S01E01.mkv"], 1),
            lambda: ai.request_chat([], task="plot", timeout=2, max_tokens=16),
            lambda: night._request_chat("fixture-model", "fixture", "fixture", max_tokens=16),
        )
        for client in clients:
            self.requests.clear()
            try:
                client()
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                exc.close()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(self.requests[0].host, "configured.example.test")
            self.assertEqual(self.requests[0].get_header("Authorization"), "Bearer synthetic-key")

    def test_real_jellyfin_and_internal_admin_clients_do_not_redirect(self):
        self.configure_clients()
        self.status = 302
        self.stack.enter_context(patch.object(config, "get_admin_token", return_value="synthetic-key"))
        self.stack.enter_context(patch.object(portal, "VOD_API", "https://configured.example.test"))
        clients = (
            lambda: library._jf_request("/Sessions"),
            lambda: library._jf_request("/Library/Refresh", "POST", {}),
            lambda: portal._queue_preheat("电影", "Fixture (2026)", 0, 0),
        )
        for client in clients:
            self.requests.clear()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                client()
            self.assertEqual(caught.exception.code, 302)
            caught.exception.close()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(self.requests[0].host, "configured.example.test")


if __name__ == "__main__":
    unittest.main(verbosity=2)
