"""Offline contract tests for the official Quark Open API adapter."""

import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
import urllib.parse
import urllib.error
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.providers.quark_official import (
    CLIENT_ID,
    SIGN_KEY,
    OfficialQuarkApi,
    OfficialQuarkError,
)
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady


class _Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, _size=-1):
        return json.dumps(self.value).encode("utf-8")


class OfficialQuarkTests(unittest.TestCase):
    def test_production_opener_is_the_direct_no_redirect_transport(self):
        from quark_vod.infrastructure.http import api_http

        self.assertIs(OfficialQuarkApi("fixture").opener, api_http.urlopen)
        with self.assertRaises(OfficialQuarkError):
            OfficialQuarkApi("fixture", base_url="https://other.invalid")

    def test_http_200_without_clear_save_acceptance_is_uncertain(self):
        for body in ({}, {"data": {"task_id": "task-without-status"}},
                     {"status": 0, "data": {}},
                     {"status": False, "data": {"task_id": True}},
                     {"status": 0, "task_id": "different", "data": {"task_id": "saved"}},
                     {"status": -1, "errno": 41020, "data": {"task_id": "saved"}},
                     {"status": 1, "errno": 99999}):
            with self.subTest(body=body):
                api = OfficialQuarkApi(
                    "synthetic-oauth", opener=lambda *_args, **_kwargs: _Response(body))
                with self.assertRaises(OfficialQuarkError) as caught:
                    api.save_as(pwd_id="p", stoken="synthetic-stoken", fid="source-fid")
                self.assertTrue(caught.exception.uncertain)

    def test_structured_11001_refreshes_once_persists_and_retries_save(self):
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            if len(calls) == 1:
                stream = io.BytesIO(json.dumps({"status": -1, "errno": 11001, "data": {}}).encode())
                raise urllib.error.HTTPError(request.full_url, 400, "expired", {}, stream)
            if "/access_token/rotate" in request.full_url:
                return _Response({"status": 0, "data": {"access_token": "new-token", "refresh_token": "new-refresh"}})
            return _Response({"status": 0, "data": {"task_id": "task-after-refresh"}})
        with patch.object(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "server"), \
             patch.object(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "old-token"), \
             patch.object(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "refresh"), \
             patch.object(config, "QUARK_OFFICIAL_DEVICE_ID", "device"), \
             patch("quark_vod.infrastructure.config.runtime_settings.save_official_oauth") as save:
            save.side_effect = lambda **credentials: setattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", credentials["access_token"])
            api = OfficialQuarkApi("old-token", opener=opener)
            task, _ = api.save_as(pwd_id="p", stoken="s", fid="f")
        self.assertEqual(task, "task-after-refresh")
        self.assertEqual(sum("access_token/rotate" in call for call in calls), 1)
        save.assert_called_once()
        self.assertEqual(api.access_token, "new-token")

    def test_structured_11001_without_refresh_is_non_uncertain(self):
        stream = io.BytesIO(json.dumps({"status": -1, "errno": 11001, "data": {}}).encode())
        def opener(request, **_kwargs):
            raise urllib.error.HTTPError(request.full_url, 400, "expired", {}, stream)
        with patch.object(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "server"), \
             patch.object(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "old-token"), \
             patch.object(config, "QUARK_OFFICIAL_REFRESH_TOKEN", ""), \
             patch.object(config, "QUARK_OFFICIAL_DEVICE_ID", ""):
            with self.assertRaises(OfficialQuarkError) as caught:
                OfficialQuarkApi("old-token", opener=opener).save_as(pwd_id="p", stoken="s", fid="f")
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(caught.exception.code, 11001)

    def test_concurrent_11001_requests_share_one_rotation(self):
        barrier = threading.Barrier(2)
        rotations = []
        def opener(request, **_kwargs):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
            if "/access_token/rotate" in request.full_url:
                rotations.append(1)
                return _Response({"status": 0, "data": {"access_token": "new-token",
                                                          "refresh_token": "refresh"}})
            if query.get("access_token") == ["old-token"]:
                barrier.wait(timeout=2)
                stream = io.BytesIO(b'{"status":-1,"errno":11001,"data":{}}')
                raise urllib.error.HTTPError(request.full_url, 400, "expired", {}, stream)
            return _Response({"status": 0, "data": {"task_id": "task"}})
        def persist(**credentials):
            config.QUARK_OFFICIAL_ACCESS_TOKEN = credentials["access_token"]
        with patch.object(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "server"), \
             patch.object(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "old-token"), \
             patch.object(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "refresh"), \
             patch.object(config, "QUARK_OFFICIAL_DEVICE_ID", "device"), \
             patch("quark_vod.infrastructure.config.runtime_settings.save_official_oauth", side_effect=persist):
            clients = [OfficialQuarkApi("old-token", opener=opener) for _ in range(2)]
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(
                    lambda api: api.save_as(pwd_id="p", stoken="s", fid="f")[0], clients))
        self.assertEqual(outcomes, ["task", "task"])
        self.assertEqual(len(rotations), 1)

    def test_failed_rotation_and_rejected_retry_return_terminal_11001(self):
        body = b'{"status":-1,"errno":11001,"data":{}}'
        def unauthorized(request):
            raise urllib.error.HTTPError(request.full_url, 400, "expired", {}, io.BytesIO(body))
        with patch.object(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "server"), \
             patch.object(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "old-token"), \
             patch.object(config, "QUARK_OFFICIAL_REFRESH_TOKEN", "refresh"), \
             patch.object(config, "QUARK_OFFICIAL_DEVICE_ID", "device"):
            api = OfficialQuarkApi("old-token", opener=lambda req, **_: unauthorized(req))
            with patch.object(api, "rotate_access_token", side_effect=OfficialQuarkError("rotate failed")):
                with self.assertRaises(OfficialQuarkError) as failed_rotation:
                    api.save_as(pwd_id="p", stoken="s", fid="f")
            self.assertFalse(failed_rotation.exception.uncertain)
            self.assertEqual(failed_rotation.exception.code, 11001)

            def repeated(request, **_kwargs):
                if "/access_token/rotate" in request.full_url:
                    return _Response({"status": 0, "data": {"access_token": "new-token"}})
                return unauthorized(request)
            with patch.object(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "old-token"), \
                 patch("quark_vod.infrastructure.config.runtime_settings.save_official_oauth",
                       side_effect=lambda **credentials: setattr(
                           config, "QUARK_OFFICIAL_ACCESS_TOKEN", credentials["access_token"])):
                api = OfficialQuarkApi("old-token", opener=repeated)
                with self.assertRaises(OfficialQuarkError) as repeated_rejection:
                    api.save_as(pwd_id="p", stoken="s", fid="f")
            self.assertFalse(repeated_rejection.exception.uncertain)
            self.assertEqual(repeated_rejection.exception.code, 11001)

    def test_http_validation_rejection_is_distinct_from_unknown_post(self):
        for http, body, uncertain in (
            (400, {'status': -1, 'errno': 41020, 'error_info': 'synthetic-private-token'}, False),
            (403, {'status': -1, 'errno': 41020}, True),
            (500, {'status': -1, 'errno': 41020}, True),
            (400, {'status': -1, 'errno': 99999}, True),
            (400, {'status': 0, 'errno': 11001, 'data': {}}, True),
            (400, {'status': -1, 'errno': 11001, 'data': {'task_id': 'unexpected'}}, True),
            (400, {'status': -1, 'errno': '11001', 'data': {}}, True),
            (409, {'status': -1, 'errno': 11001, 'data': {}}, True),
            (400, {'status': -1, 'errno': 41020, 'data': {'task_id': 'task'}}, True),
            (400, '<html>proxy</html>', True),
        ):
            with self.subTest(http=http, body=body):
                stream = io.BytesIO((body if isinstance(body, str) else json.dumps(body)).encode())
                def opener(request, **kwargs):
                    raise urllib.error.HTTPError(request.full_url, http, 'synthetic-private-token', {}, stream)
                api = OfficialQuarkApi('synthetic-oauth', opener=opener)
                with self.assertRaises(OfficialQuarkError) as caught:
                    api.save_as(pwd_id='p', stoken='s', fid='f')
                self.assertEqual(caught.exception.uncertain, uncertain)
                self.assertNotIn('synthetic-private-token', str(caught.exception))
                self.assertTrue(stream.closed)

    def test_business_error_never_echoes_upstream_tokens(self):
        api = OfficialQuarkApi('synthetic-oauth', opener=lambda *_args, **_kw: _Response({
            'status': -1, 'errno': 41020, 'error_info': 'synthetic-private-token https://private.invalid/?access_token=x',
        }))
        with self.assertRaises(OfficialQuarkError) as caught:
            api.save_as(pwd_id='p', stoken='s', fid='f')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(caught.exception.code, 41020)
        self.assertNotIn('private', str(caught.exception))

    def test_official_save_uses_signed_oauth_request(self):
        calls = []

        def opener(request, timeout):
            calls.append((request, timeout))
            return _Response({"status": 0, "data": {"task_id": "task-1"}})

        api = OfficialQuarkApi(
            "oauth-secret",
            base_url="https://api.example",
            opener=opener,
            clock=lambda: 1700000000123,
            request_id=lambda: "request-1",
        )
        task_id, _ = api.save_as(
            pwd_id="share-1", stoken="stoken-1", fid="file-1",
            fid_token="share-file-1", to_pdir_fid="target-1",
        )
        self.assertEqual(task_id, "task-1")
        request, timeout = calls[0]
        self.assertEqual(timeout, 30)
        self.assertIn("access_token=oauth-secret", request.full_url)
        self.assertIn("req_id=request-1", request.full_url)
        expected = hashlib.sha256(
            f"POST&/open/v1/share/saveas&1700000000123&{SIGN_KEY}".encode()
        ).hexdigest()
        self.assertEqual(request.headers["X-pan-client-id"], CLIENT_ID)
        self.assertEqual(request.headers["X-pan-tm"], "1700000000123")
        self.assertEqual(request.headers["X-pan-token"], expected)
        self.assertEqual(json.loads(request.data), {
            "pwd_id": "share-1",
            "stoken": "stoken-1",
            "fid_list": ["file-1"],
            "fid_token_list": ["share-file-1"],
            "to_pdir_fid": "target-1",
        })


    def test_official_task_wait_is_terminal_or_unknown_without_retry(self):
        responses = iter([
            {"status": 0, "data": {"status": 1}},
            {"status": 0, "data": {"status": 2}},
        ])
        api = OfficialQuarkApi(
            "oauth-secret",
            opener=lambda *_args, **_kwargs: _Response(next(responses)),
            clock=lambda: 1700000000123,
            request_id=lambda: "request-1",
        )
        with patch("quark_vod.engine.drives.providers.quark_official.time.sleep"):
            self.assertEqual(api.wait_task("task-1", timeout=2, interval=0), {"status": 2})

        api = OfficialQuarkApi(
            "oauth-secret",
            opener=lambda *_args, **_kwargs: _Response({
                "status": 1, "errno": 32003, "error_info": "quota",
            }),
        )
        try:
            api.save_as(pwd_id="p", stoken="s", fid="f")
        except OfficialQuarkError as exc:
            self.assertFalse(exc.uncertain)
            self.assertEqual(exc.code, 32003)
        else:
            self.fail("expected official API rejection")

        calls = []
        api = OfficialQuarkApi(
            "oauth-secret",
            opener=lambda request, **_kwargs: (calls.append(request) or _Response(
                {"status": 0, "data": {"task_id": "task-many"}}
            )),
        )
        api.save_as_files(pwd_id="p", stoken="s", fids=["f1", "f2"], fid_tokens=["", ""])
        self.assertNotIn("fid_token_list", json.loads(calls[0].data))


    def test_official_task_id_is_kept_separate_from_legacy_cookie_tasks(self):
        api = Mock()
        api.wait_task.return_value = {"status": 2}
        transfer = TransferService(QuarkDrive(None))
        transfer.drive._official_writer = Mock(return_value=api)
        transfer.drive._request = Mock(side_effect=AssertionError("legacy endpoint used"))
        transfer.drive.wait_task("official:task-1")
        api.wait_task.assert_called_once()
        self.assertEqual(api.wait_task.call_args.args, ("task-1",))

        transfer.drive._official_writer = Mock(return_value=None)
        try:
            transfer.drive.wait_task("official:task-2")
        except TransferNotReady as exc:
            self.assertIn("OAuth", str(exc))
        else:
            self.fail("missing OAuth token must preserve intent")

    def test_official_oauth_authorize_url_matches_skill_parameters(self):
        calls = []

        def opener(request, timeout):
            calls.append(request)
            return _Response({"status": 0, "data": {
                "authorize_page_url": "https://pan.quark.cn/agent-oauth?from=web",
                "page_code": "page-secret",
                "device_id": "server-device",
            }})

        api = OfficialQuarkApi("bootstrap", opener=opener, request_id=lambda: "req-1")
        url, page_code, device_id = api.get_authorize_page_url(
            client_device_id="client-device", device_name="Test WebUI",
            agent_id="quark-vod", work_dir="/var/data",
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query, keep_blank_values=True)
        self.assertEqual(page_code, "page-secret")
        self.assertEqual(device_id, "server-device")
        self.assertEqual(query["client_id"], ["third_party_agent"])
        self.assertEqual(query["scope"], ["clouddrive.base clouddrive.netdisk"])
        self.assertEqual(query["client_device_id"], ["client-device"])
        self.assertEqual(query["device_id"], ["server-device"])
        self.assertEqual(json.loads(calls[0].data)["agent_id"], "quark-vod")

    def test_official_oauth_poll_exchange_and_token_rotation(self):
        responses = iter([
            {"status": 0, "data": {"status": "pending"}},
            {"status": 0, "data": {"status": "success", "agent_auth_code": "auth-secret"}},
            {"status": 0, "data": {
                "access_token": "access-secret", "refresh_token": "refresh-secret",
                "access_token_expires_at": "2030-01-01T00:00:00Z", "device_id": "device-1",
            }},
            {"status": 0, "data": {"access_token": "rotated", "refresh_token": "refresh-2"}},
        ])
        calls = []

        def opener(request, timeout):
            calls.append(request)
            return _Response(next(responses))

        api = OfficialQuarkApi("bootstrap", opener=opener, request_id=lambda: "req-1")
        self.assertIsNone(api.get_authorization_code("page-1"))
        self.assertEqual(api.get_authorization_code("page-1"), "auth-secret")
        credentials = api.exchange_authorization_code(
            "auth-secret", client_device_id="client-1", device_name="Quark-VOD",
            agent_id="quark-vod", work_dir="/data",
        )
        self.assertEqual(credentials["access_token"], "access-secret")
        self.assertEqual(credentials["device_id"], "device-1")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[2].full_url).query)
        self.assertEqual(query["client_device_id"], ["client-1"])
        rotated = api.rotate_access_token("refresh-secret", "device-1")
        self.assertEqual(rotated["access_token"], "rotated")
        self.assertEqual(OfficialQuarkApi._expiry_epoch("2030-01-01T00:00:00Z"), 1893456000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
