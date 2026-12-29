"""Signed login and logout contracts using only temporary state and synthetic secrets."""

from concurrent.futures import ProcessPoolExecutor
import hashlib
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi import Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
BOOT = tempfile.TemporaryDirectory(prefix="session-boot-")
os.environ.update(
    VOD_BASE_DIR=BOOT.name,
    VOD_ENV_FILE="",
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    VOD_JELLYFIN_ENABLED="0",
    SELFHEAL_ENABLED="0",
)
from quark_vod import main
from quark_vod.infrastructure.security import admin_auth as auth
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private


def revoke_in_process(directory, value, secret):
    with patch.object(config, "DATA_DIR", directory):
        return auth.revoke_session(value, secret, now=500)


def digest_of(value):
    return hashlib.sha256(value.split(".")[1].encode("ascii")).hexdigest()


class SessionFixture(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = self.directory / "admin-session-revocations.json"
        self.secret = secrets.token_urlsafe(24)
        self.enterContext(patch.object(config, "DATA_DIR", str(self.directory)))
        self.enterContext(patch.object(config, "get_admin_token", return_value=self.secret))

    def issue(self, now):
        return auth.issue_session(self.secret, now)[0]


class RevocationTests(SessionFixture):
    def test_stateless_issue_and_read_on_fresh_and_read_only_storage(self):
        missing = self.directory / "absent"
        with patch.object(config, "DATA_DIR", str(missing)):
            value, expiry = auth.issue_session(self.secret, now=100)
            self.assertEqual(expiry, 100 + auth.SESSION_TTL_SECONDS)
            self.assertTrue(auth.valid_session(value, self.secret, now=100))
            self.assertFalse(missing.exists())
        self.directory.chmod(0o500)
        self.addCleanup(self.directory.chmod, 0o700)
        self.assertTrue(auth.valid_session(value, self.secret, now=expiry - 1))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_invalid_expired_and_wrong_secret_do_no_storage_io(self):
        value, expiry = auth.issue_session(self.secret, 100)
        with patch.object(private, "open_directory") as reader, \
                patch.object(private, "locked") as writer:
            for candidate in (None, "", "NaN.x.y", "1.中文.!", "９" + value, value + "x",
                              "1" + value, value[:-1] + "!", "0" * 600):
                self.assertFalse(auth.valid_session(candidate, self.secret, 100))
                self.assertFalse(auth.revoke_session(candidate, self.secret, 100))
            self.assertFalse(auth.valid_session(value, "rotated", 100))
            self.assertFalse(auth.revoke_session(value, "rotated", 100))
            self.assertFalse(auth.valid_session(value, self.secret, expiry))
            self.assertFalse(auth.revoke_session(value, self.secret, expiry))
            reader.assert_not_called()
            writer.assert_not_called()

    def test_private_digest_only_idempotent_and_pruned_after_last_possible_renewal(self):
        first, expiry = auth.issue_session(self.secret, 100)
        horizon = expiry - 1 + auth.SESSION_TTL_SECONDS
        for _ in range(2):
            self.assertTrue(auth.revoke_session(first, now=expiry - 1))
        self.assertEqual(stat.S_IMODE(self.ledger.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.ledger.read_bytes()), {
            "version": 1, "revoked_before": 0, "revoked": {digest_of(first): horizon},
        })
        self.assertFalse(auth.valid_session(first, self.secret, expiry - 1))
        second = self.issue(horizon)
        self.assertTrue(auth.valid_session(second, self.secret, horizon))
        self.assertTrue(auth.revoke_session(second, self.secret, horizon))
        self.assertEqual(json.loads(self.ledger.read_bytes())["revoked"], {
            digest_of(second): horizon + auth.SESSION_TTL_SECONDS,
        })

    def test_global_cutoff_is_exclusive_monotonic_and_keeps_same_second_revocations(self):
        old, revoked, current = self.issue(99), self.issue(100), self.issue(100)
        auth.revoke_session(revoked, self.secret, 100)
        auth.revoke_all_sessions(100)
        auth.revoke_all_sessions(90)
        self.assertEqual(json.loads(self.ledger.read_bytes())["revoked_before"], 100)
        self.assertFalse(auth.valid_session(old, self.secret, 101))
        self.assertFalse(auth.valid_session(revoked, self.secret, 101))
        self.assertTrue(auth.valid_session(current, self.secret, 101))

    def test_overflow_covers_evicted_logins_including_ties(self):
        # Start at the actual on-disk limit without doing 512 synchronous writes.
        oldest = self.issue(100)
        peer = self.issue(100)
        newest = self.issue(102)
        revoked = {digest_of(oldest): 100 + auth.SESSION_TTL_SECONDS}
        for i in range(511):
            revoked[hashlib.sha256(str(i).encode()).hexdigest()] = 101 + auth.SESSION_TTL_SECONDS
        self.ledger.write_text(json.dumps({"version": 1, "revoked_before": 0, "revoked": revoked}))
        self.ledger.chmod(0o600)
        self.assertTrue(auth.revoke_session(newest, self.secret, 102))
        stored = json.loads(self.ledger.read_bytes())
        self.assertEqual(stored["revoked_before"], 101)
        self.assertEqual(len(stored["revoked"]), 512)
        self.assertNotIn(digest_of(oldest), stored["revoked"])
        for cookie in (oldest, peer, newest):
            self.assertFalse(auth.valid_session(cookie, self.secret, 102))
        self.assertTrue(auth.valid_session(self.issue(101), self.secret, 102))

    def test_concurrent_processes_preserve_every_revocation(self):
        cookies = [self.issue(500) for _ in range(16)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            tasks = [pool.submit(revoke_in_process, str(self.directory), value, self.secret) for value in cookies]
            self.assertTrue(all(task.result(timeout=15) for task in tasks))
        self.assertEqual(set(json.loads(self.ledger.read_bytes())["revoked"]), set(map(digest_of, cookies)))
        self.assertTrue(all(not auth.valid_session(value, self.secret, 501) for value in cookies))

    def test_corrupt_or_untrusted_ledger_is_never_replaced_or_ignored(self):
        value = self.issue(10)
        valid = {"version": 1, "revoked_before": 0, "revoked": {}}
        invalid = [
            b"{", b"[]", b" " * 65537, b"\xff",
            b'{"version":1,"revoked_before":0,"revoked":{},"revoked":{}}',
            *[json.dumps({**valid, **fields}).encode() for fields in (
                {"version": True}, {"version": 2}, {"revoked_before": -1},
                {"revoked_before": False}, {"revoked": []}, {"revoked": {"bad": 100}},
                {"revoked": {"a" * 64: True}}, {"revoked": {"b" * 64: "100"}},
                {"revoked": {"c" * 64: -1}}, {"extra": {}},
            )],
        ]
        for index, raw in enumerate(invalid):
            with self.subTest(index=index):
                self.ledger.write_bytes(raw)
                self.ledger.chmod(0o600)
                self.assertFalse(auth.valid_session(value, self.secret, 11))
                with self.assertRaises(private.StateError):
                    auth.revoke_session(value, self.secret, 11)
                self.assertEqual(self.ledger.read_bytes(), raw)

    def test_links_unsafe_modes_and_read_errors_fail_closed(self):
        value = self.issue(100)
        target = self.directory / "private.json"
        target.write_text(json.dumps({"version": 1, "revoked_before": 0, "revoked": {}}))
        target.chmod(0o600)
        for link in (self.ledger.symlink_to, self.ledger.hardlink_to):
            link(target)
            self.assertFalse(auth.valid_session(value, self.secret, 101))
            with self.assertRaises(private.StateError):
                auth.revoke_session(value, self.secret, 101)
            self.ledger.unlink()
        target.rename(self.ledger)
        self.ledger.chmod(0o644)
        self.assertFalse(auth.valid_session(value, self.secret, 101))
        self.ledger.chmod(0o600)
        with patch.object(private, "read_bytes", side_effect=OSError):
            self.assertFalse(auth.valid_session(value, self.secret, 101))
        with patch.object(private, "open_directory", return_value=None):
            self.assertFalse(auth.valid_session(value, self.secret, 101))


class BrowserSessionTests(SessionFixture):
    def test_duplicate_or_empty_explicit_authorization_never_uses_cookie(self):
        browser = self.client()
        self.login(browser)
        header = ("Authorization", "Bearer " + self.secret)
        for headers in ([header, header], [("Authorization", "")]):
            result = browser.get("/api/admin/plugins", headers=headers)
            self.assertEqual(result.status_code, 401)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertNotIn("set-cookie", result.headers)

    def test_all_cookie_write_methods_require_one_exact_origin(self):
        browser = self.client()
        self.login(browser)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for origins in ([], ["http://testserver?"], ["http://testserver#"],
                            ["http://testserver:0"], ["http://testserver."],
                            ["http://testserver", "http://testserver"]):
                response = browser.request(method, "/api/admin/plugins",
                                           headers=[("Origin", value) for value in origins])
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn("set-cookie", response.headers)
            local = browser.request(method, "/api/admin/plugins", headers={"Origin": "http://TESTSERVER:80"})
            self.assertEqual(local.status_code, 405)

    def client(self, **options):
        client = TestClient(main.create_app(), **options)
        self.addCleanup(client.close)
        return client

    def login(self, client, prefix=""):
        response = client.post(prefix + "/api/session/login", json={"token": self.secret})
        self.assertEqual(response.status_code, 200)
        return SimpleCookie(response.headers["set-cookie"])[auth.SESSION_COOKIE]

    def test_bad_login_never_opens_the_ledger_or_issues_a_cookie(self):
        client = self.client()
        with patch.object(private, "open_directory") as reader:
            for payload in (b'{"token":"\\ud800"}', b'{"token":"\\u4e2d"}', b'{"token":false}', b'{}'):
                response = client.post(
                    "/api/session/login", content=payload, headers={"Content-Type": "application/json"}
                )
                self.assertEqual(response.status_code, 401)
                self.assertNotIn("set-cookie", response.headers)
            reader.assert_not_called()
        self.assertFalse(self.ledger.exists())

    def test_logout_revokes_renewals_and_older_copies_but_not_other_logins(self):
        browser, other = self.client(), self.client()
        with patch.object(auth, "_now", return_value=100):
            original = self.login(browser).value
            self.login(other)
        with patch.object(auth, "_now", return_value=120):
            renewal = browser.get("/api/admin/plugins")
            self.assertEqual(renewal.status_code, 200)
            renewed = renewal.cookies[auth.SESSION_COOKIE]
            self.assertEqual(int(renewed.partition(".")[0]), 120 + auth.SESSION_TTL_SECONDS)
            self.assertEqual(digest_of(original), digest_of(renewed))
            logout = browser.post("/api/session/logout", headers={"Origin": "http://testserver"})
            self.assertEqual(logout.status_code, 200)
            self.assertEqual(logout.json(), {"ok": True})
            self.assertNotIn(auth.SESSION_COOKIE, browser.cookies)
            for value in (original, renewed):
                browser.cookies.set(auth.SESSION_COOKIE, value)
                self.assertFalse(browser.get("/api/session/status").json()["authenticated"])
                self.assertEqual(browser.get("/api/admin/plugins").status_code, 401)
            self.assertTrue(other.get("/api/session/status").json()["authenticated"])

    def test_logout_covers_renewal_after_first_expiry_and_ledger_compaction(self):
        browser = self.client()
        with patch.object(auth, "_now", return_value=100):
            original = self.login(browser).value
        with patch.object(auth, "_now", return_value=200):
            renewed = browser.get("/api/admin/plugins").cookies[auth.SESSION_COOKIE]
        self.assertTrue(auth.revoke_session(original, self.secret, 210))
        later = 101 + auth.SESSION_TTL_SECONDS
        self.assertTrue(auth.revoke_session(self.issue(later), self.secret, later))
        self.assertFalse(auth.valid_session(renewed, self.secret, later))
        self.assertTrue(auth.valid_session(self.issue(later), self.secret, later))

    def test_renewal_keeps_initial_login_time_across_cutoff(self):
        browser = self.client()
        with patch.object(auth, "_now", return_value=100):
            original = self.login(browser).value
        self.assertEqual(len(original.split(".")), 3)
        for timestamp in (150, 200):
            with patch.object(auth, "_now", return_value=timestamp):
                renewed = browser.get("/api/admin/plugins").cookies[auth.SESSION_COOKIE]
            self.assertTrue(auth.valid_session(renewed, self.secret, timestamp))
            self.assertEqual(digest_of(renewed), digest_of(original))
        auth.revoke_all_sessions(125)
        self.assertFalse(auth.valid_session(renewed, self.secret, 201))
        self.assertTrue(auth.valid_session(self.issue(125), self.secret, 201))

    def test_csrf_rejection_preserves_login_and_anonymous_logout_is_idempotent(self):
        browser = self.client()
        self.login(browser)
        for headers in ({}, {"Origin": "https://foreign.invalid"}):
            rejected = browser.post("/api/session/logout", headers=headers)
            self.assertEqual(rejected.status_code, 403)
            self.assertNotIn("set-cookie", rejected.headers)
            self.assertTrue(browser.get("/api/session/status").json()["authenticated"])
        self.assertEqual(self.client().post("/api/session/logout").status_code, 200)
        self.assertFalse(self.ledger.exists())

    def test_mount_scopes_login_renewal_and_logout_with_identical_attributes(self):
        prefix = "/services/vod"
        origin = "https://gateway.invalid"
        browser = self.client(root_path=prefix, base_url=origin)
        login = self.login(browser, prefix)
        renew = browser.get(prefix + "/api/admin/plugins")
        self.assertEqual(renew.status_code, 200)
        logout = browser.post(prefix + "/api/session/logout", headers={"Origin": origin})
        self.assertEqual(logout.status_code, 200)
        for cookie in (login, SimpleCookie(renew.headers["set-cookie"])[auth.SESSION_COOKIE],
                       SimpleCookie(logout.headers["set-cookie"])[auth.SESSION_COOKIE]):
            self.assertEqual(cookie["path"], prefix)
            self.assertTrue(cookie["secure"])
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"].lower(), "strict")
        self.assertNotIn(auth.SESSION_COOKIE, browser.cookies)
        for root, expected in (("", "/"), ("/", "/"), ("relative", "/"), (prefix + "//", prefix)):
            request = Request({"type": "http", "root_path": root})
            self.assertEqual(auth.cookie_path(request), expected)

    def test_corruption_blocks_cookie_auth_and_logout_still_clears_cookie(self):
        browser = self.client()
        self.login(browser)
        self.ledger.write_bytes(b"{")
        self.ledger.chmod(0o600)
        self.assertFalse(browser.get("/api/session/status").json()["authenticated"])
        self.assertEqual(browser.get("/api/admin/plugins").status_code, 401)
        headers = {"Authorization": f"Bearer {self.secret}"}
        self.assertEqual(browser.get("/api/admin/plugins", headers=headers).status_code, 200)
        logout = browser.post("/api/session/logout", headers={"Origin": "http://testserver"})
        self.assertEqual(logout.status_code, 503)
        self.assertEqual(logout.json()["code"], "session_store_unavailable")
        self.assertEqual(logout.headers["cache-control"], "no-store")
        self.assertIn("Max-Age=0", logout.headers["set-cookie"])
        self.assertNotIn(auth.SESSION_COOKIE, browser.cookies)
        self.assertEqual(self.ledger.read_bytes(), b"{")
        login = browser.post("/api/session/login", json={"token": self.secret})
        self.assertEqual(login.status_code, 503)
        self.assertNotIn("set-cookie", login.headers)

    def test_failed_atomic_write_is_reported_and_never_claims_success(self):
        browser = self.client()
        self.login(browser)
        with patch.object(private, "write_bytes", side_effect=OSError):
            logout = browser.post("/api/session/logout", headers={"Origin": "http://testserver"})
        self.assertEqual(logout.status_code, 503)
        self.assertFalse(logout.json().get("ok"))
        self.assertNotIn(auth.SESSION_COOKIE, browser.cookies)
        self.assertFalse(self.ledger.exists())


if __name__ == "__main__":
    unittest.main()
