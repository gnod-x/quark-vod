"""Offline tests for the server-side Quark OAuth browser flow."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from quark_vod import quark_official_oauth as oauth


class _FakeApi:
    codes = iter([None, "synthetic-auth-code"])

    def __init__(self, *_args, **_kwargs):
        pass

    def get_authorize_page_url(self, **_kwargs):
        return "https://pan.quark.cn/authorize?client_id=third_party_agent", "page-only", "server-device"

    def get_authorization_code(self, _page_code):
        return next(self.codes)

    def exchange_authorization_code(self, _auth_code, **_kwargs):
        return {
            "access_token": "synthetic-access-token",
            "refresh_token": "synthetic-refresh-token",
            "expires_at": "2030-01-01T00:00:00Z",
            "device_id": "server-device",
        }


class OfficialOAuthFlowTests(unittest.TestCase):
    def tearDown(self):
        with oauth._lock:
            oauth._sessions.clear()
        _FakeApi.codes = iter([None, "synthetic-auth-code"])

    def test_browser_flow_keeps_codes_and_tokens_server_side(self):
        with patch.object(oauth, "OfficialQuarkApi", _FakeApi), \
             patch.object(oauth.runtime_settings, "save_official_oauth") as save:
            started = oauth.start()
            self.assertIn("authorize_url", started)
            self.assertNotIn("page-only", str(started))
            self.assertNotIn("synthetic-auth-code", str(started))

            pending = oauth.poll(started["session_id"])
            self.assertEqual(pending["state"], "waiting")
            self.assertNotIn("page-only", str(pending))

            complete = oauth.poll(started["session_id"])
            self.assertEqual(complete, {"state": "complete", "configured": True})
            save.assert_called_once_with(
                access_token="synthetic-access-token",
                refresh_token="synthetic-refresh-token",
                expires_at="2030-01-01T00:00:00Z",
                device_id="server-device",
            )
            with self.assertRaises(Exception):
                oauth.poll(started["session_id"])

    def test_cancel_discards_opaque_session(self):
        with patch.object(oauth, "OfficialQuarkApi", _FakeApi):
            started = oauth.start()
            self.assertEqual(oauth.cancel(started["session_id"]), {"ok": True})
            self.assertEqual(oauth.cancel(started["session_id"]), {"ok": True})


if __name__ == "__main__":
    unittest.main(verbosity=2)
