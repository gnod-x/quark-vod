"""Offline tests for the server-side Quark OAuth browser flow."""

from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.engine.drives.providers import quark_official_oauth as oauth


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

    def test_persistence_failure_discards_session_and_allows_new_flow(self):
        _FakeApi.codes = iter(["first-code", "second-code"])
        failure = oauth.runtime_settings.RuntimeSettingsError()
        with patch.object(oauth, "OfficialQuarkApi", _FakeApi), \
             patch.object(oauth.runtime_settings, "save_official_oauth",
                          side_effect=[failure, None]) as save:
            old = oauth.start()
            with self.assertRaises(oauth.runtime_settings.RuntimeSettingsError):
                oauth.poll(old["session_id"])
            self.assertNotIn(old["session_id"], oauth._sessions)
            with self.assertRaises(oauth.runtime_settings.RuntimeSettingsError) as expired:
                oauth.poll(old["session_id"])
            self.assertEqual(expired.exception.code, "oauth_session_expired")
            current = oauth.start()
            self.assertEqual(oauth.poll(current["session_id"])["state"], "complete")
            self.assertEqual(save.call_count, 2)

    def test_duplicate_poll_and_expired_inflight_exchange_cannot_persist(self):
        entered = threading.Event()
        release = threading.Event()
        failures = []

        class BlockingApi(_FakeApi):
            def get_authorization_code(self, _page_code):
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("fixture barrier expired")
                return "synthetic-code"

        with patch.object(oauth, "OfficialQuarkApi", BlockingApi), \
             patch.object(oauth.runtime_settings, "save_official_oauth") as save:
            started = oauth.start()

            def check():
                try:
                    oauth.poll(started["session_id"])
                except Exception as exc:
                    failures.append(exc)

            worker = threading.Thread(target=check)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                with self.assertRaises(oauth.runtime_settings.RuntimeSettingsError) as duplicate:
                    oauth.poll(started["session_id"])
                self.assertEqual(duplicate.exception.code, "oauth_poll_in_progress")
                with oauth._lock:
                    oauth._sessions[started["session_id"]]["expires"] = 0
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            save.assert_not_called()
            self.assertEqual([getattr(exc, "code", None) for exc in failures],
                             ["oauth_session_expired"])

    def test_cancelled_inflight_poll_cannot_overwrite_new_credentials(self):
        entered = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        calls = {"count": 0}
        failures = []

        class RacingApi(_FakeApi):
            def get_authorization_code(self, _page_code):
                with lock:
                    calls["count"] += 1
                    current = calls["count"]
                if current == 1:
                    entered.set()
                    if not release.wait(3):
                        raise TimeoutError("fixture barrier expired")
                    return "old-code"
                return "new-code"

            def exchange_authorization_code(self, auth_code, **_kwargs):
                return {
                    "access_token": auth_code + "-access",
                    "refresh_token": auth_code + "-refresh",
                    "expires_at": "2030-01-01T00:00:00Z",
                    "device_id": "fixture-device",
                }

        saved = []

        def capture_credentials(**credentials):
            saved.append(credentials)

        with patch.object(oauth, "OfficialQuarkApi", RacingApi), \
             patch.object(oauth.runtime_settings, "save_official_oauth", side_effect=capture_credentials):
            cancelled = oauth.start()

            def poll_cancelled():
                try:
                    oauth.poll(cancelled["session_id"])
                except Exception as exc:
                    failures.append(exc)

            worker = threading.Thread(target=poll_cancelled)
            worker.start()
            self.assertTrue(entered.wait(2))
            self.assertEqual(oauth.cancel(cancelled["session_id"]), {"ok": True})

            current = oauth.start()
            result = oauth.poll(current["session_id"])
            self.assertEqual(result["state"], "complete")
            release.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())

        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["access_token"], "new-code-access")
        self.assertEqual(len(failures), 1)
        self.assertEqual(getattr(failures[0], "code", None), "oauth_session_expired")

    def test_new_flow_supersedes_uncancelled_inflight_poll(self):
        entered = threading.Event()
        release = threading.Event()
        failures = []

        class RacingApi(_FakeApi):
            def get_authorization_code(self, page_code):
                if threading.current_thread().name == "old-poll":
                    entered.set()
                    if not release.wait(3):
                        raise TimeoutError("fixture barrier expired")
                    return "old-code"
                return "new-code"

        def old_poll(session_id):
            try:
                oauth.poll(session_id)
            except Exception as exc:
                failures.append(exc)

        with patch.object(oauth, "OfficialQuarkApi", RacingApi), \
             patch.object(oauth.runtime_settings, "save_official_oauth") as save:
            old = oauth.start()
            worker = threading.Thread(target=old_poll, args=(old["session_id"],), name="old-poll")
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                current = oauth.start()
                self.assertEqual(oauth.poll(current["session_id"])["state"], "complete")
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(save.call_count, 1)
            self.assertEqual([getattr(exc, "code", None) for exc in failures],
                             ["oauth_session_expired"])

    def test_slow_old_start_cannot_replace_a_newer_flow(self):
        entered = threading.Event()
        release = threading.Event()
        failures = []

        class SlowStartApi(_FakeApi):
            def get_authorize_page_url(self, **kwargs):
                if threading.current_thread().name == "old-start":
                    entered.set()
                    if not release.wait(3):
                        raise TimeoutError("fixture barrier expired")
                return super().get_authorize_page_url(**kwargs)

        def old_start():
            try:
                oauth.start()
            except Exception as exc:
                failures.append(exc)

        with patch.object(oauth, "OfficialQuarkApi", SlowStartApi):
            worker = threading.Thread(target=old_start, name="old-start")
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                current = oauth.start()
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(list(oauth._sessions), [current["session_id"]])
            self.assertEqual([getattr(exc, "code", None) for exc in failures],
                             ["oauth_session_expired"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
