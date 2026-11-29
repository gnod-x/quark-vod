"""Offline contract tests for the official Quark Open API adapter."""

import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from quark_vod import config
from quark_vod.quark_official import (
    CLIENT_ID,
    SIGN_KEY,
    OfficialQuarkApi,
    OfficialQuarkError,
)
from quark_vod.transfer import QuarkTransfer, TransferNotReady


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
        with patch("quark_vod.quark_official.time.sleep"):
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
        transfer = QuarkTransfer(None)
        transfer._official_writer = Mock(return_value=api)
        transfer._request = Mock(side_effect=AssertionError("legacy endpoint used"))
        transfer._wait_saved_task("official:task-1")
        api.wait_task.assert_called_once()
        self.assertEqual(api.wait_task.call_args.args, ("task-1",))

        transfer._official_writer = Mock(return_value=None)
        try:
            transfer._wait_saved_task("official:task-2")
        except TransferNotReady as exc:
            self.assertIn("OAuth", str(exc))
        else:
            self.fail("missing OAuth token must preserve intent")


if __name__ == "__main__":
    unittest.main(verbosity=2)
