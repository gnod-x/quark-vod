"""Native Alipan protocol fixtures; no real account, server or cloud data."""
from copy import deepcopy
import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.engine.drives.providers import alipan_drive as alipan
from quark_vod.engine.drives.providers.alipan_drive import AlipanDrive, NATIVE_APP_ID, SECP256K1_ORDER
from quark_vod.domain.transfer_errors import SaveRejected, TransferFailed, TransferNotReady, TransferTaskFailed


SETTINGS = {
    "enabled": True, "account_id": "fixture-user", "drive_id": "fixture-drive",
    "root_id": "fixture-root", "refresh_token": "synthetic-refresh",
    "write_mount": "/fixture-write", "write_root": "/fixture-write/vod",
    "play_mount": "/fixture-play", "play_root": "/fixture-play/vod",
}
URL = "https://www.alipan.com/s/fixture-share?pwd=synthetic-password"


class NativeFixture:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        self.user = "fixture-user"
        self.share = [{"file_id": "source-file", "name": "Fixture.1080p.mkv",
                       "type": "file", "size": 700 * 1024**2}]
        self.own = {"fixture-root": [], "save-slot": []}
        self.copy_reply = {
            "responses": [{"id": "source-file", "status": 201, "body": {
                "drive_id": "fixture-drive", "file_id": "saved-file",
            }}],
        }

    def request(self, method, url, *, json=None, data=None, headers=None):
        self.calls.append({"method": method, "url": url, "json": deepcopy(json),
                           "data": data, "headers": deepcopy(headers)})
        path = urlsplit(url).path
        if path in self.overrides:
            reply = self.overrides[path]
            if isinstance(reply, list):
                if not reply:
                    raise AssertionError("fixture responses exhausted")
                reply = reply.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return deepcopy(reply)
        if path == "/v2/account/token":
            return {"access_token": "synthetic-access", "refresh_token": "synthetic-renewed",
                    "expires_in": 7200, "user_id": self.user}
        if path == "/v2/user/get":
            return {"user_id": self.user, "default_drive_id": "fixture-drive"}
        if path == "/users/v1/users/device/create_session":
            return {}
        if path == "/v2/share_link/get_share_token":
            return {"share_token": "synthetic-share-session"}
        if path == "/adrive/v3/file/list":
            return {"items": deepcopy(self.share), "next_marker": ""}
        if path == "/v2/file/list":
            return {"items": deepcopy(self.own[json["parent_file_id"]]), "next_marker": ""}
        if path == "/adrive/v2/batch":
            self.own["save-slot"].append({
                "file_id": "saved-file", "name": "Fixture.1080p.mkv",
                "type": "file", "size": self.share[0]["size"],
            })
            return deepcopy(self.copy_reply)
        if path == "/v2/async_task/get":
            return {"async_task_id": json["async_task_id"], "state": "Succeed"}
        if path == "/adrive/v1/user/driveCapacityDetails":
            return {"drive_total_size": 100 * 1024**3, "drive_used_size": 10 * 1024**3}
        if path == "/adrive/v2/file/createWithFolders":
            item = {"file_id": "created-folder", "name": json["name"], "type": "folder"}
            self.own[json["parent_file_id"]].append(item)
            return item
        if path == "/v2/recyclebin/trash":
            for entries in self.own.values():
                entries[:] = [row for row in entries if row["file_id"] != json["file_id"]]
            return {}
        if path == "/v3/file/update":
            return {"file_id": json["file_id"], "name": json["name"]}
        raise AssertionError("unexpected native API path: " + path)

    def calls_to(self, path):
        return [call for call in self.calls if urlsplit(call["url"]).path == path]


class AlipanDriveTests(unittest.TestCase):
    def setUp(self):
        with alipan._AUTH_LOCK:
            alipan._AUTH_SESSIONS.clear()
        self.addCleanup(self.clear_sessions)
        self.transport = NativeFixture()
        self.drive = AlipanDrive(SETTINGS, transport=self.transport)
        network = patch("httpx.Client", side_effect=AssertionError("network forbidden"))
        network.start()
        self.addCleanup(network.stop)

    @staticmethod
    def clear_sessions():
        with alipan._AUTH_LOCK:
            alipan._AUTH_SESSIONS.clear()

    def prepared(self):
        session, share_id, roots = self.drive.resolve_share(URL)
        selected = dict(roots[0], parent_fid="0")
        return self.drive.prepare_save(URL, session, share_id, selected)

    def test_inventory_scope_retains_legacy_and_invalidates_managed_generations(self):
        from quark_vod.infrastructure.config import config
        from quark_vod.engine.drives import drive_plugins
        import tempfile
        with tempfile.TemporaryDirectory(prefix="vod-alipan-generation-") as root, \
                patch.object(config, "DATA_DIR", root):
            old_scope = self.drive.inventory_scope("share")
            self.assertEqual(old_scope[0], ("alipan", "share"))
            document = drive_plugins.update("alipan", {"revision": 0, "action": "drain"})
            draining_scope = self.drive.inventory_scope("share")
            self.assertNotEqual(draining_scope, old_scope)
            document = drive_plugins.update("alipan", {
                "revision": document["revision"], "action": "resume"})
            resumed_scope = self.drive.inventory_scope("share")
            self.assertNotEqual(resumed_scope, draining_scope)
            document = drive_plugins.update("alipan", {
                "revision": document["revision"], "action": "drain"})
            document = drive_plugins.update("alipan", {
                "revision": document["revision"], "action": "unload"})
            unloaded_scope = self.drive.inventory_scope("share")
            document = drive_plugins.update("alipan", {
                "revision": document["revision"], "action": "load"})
            self.assertNotEqual(self.drive.inventory_scope("share"), unloaded_scope)
            self.assertNotEqual(self.drive.inventory_scope("share"), resumed_scope)
            self.assertEqual(self.drive.inventory_scope("share")[1], old_scope[1])

    def test_real_account_identity_precedes_device_and_file_writes(self):
        self.drive.check_write_ready()
        self.assertEqual(self.drive._auth.verified_user, SETTINGS["account_id"])
        paths = [urlsplit(call["url"]).path for call in self.transport.calls]
        self.assertEqual(paths, [
            "/v2/account/token", "/v2/user/get", "/users/v1/users/device/create_session",
        ])
        token = self.transport.calls[0]
        self.assertEqual(token["json"], {
            "grant_type": "refresh_token", "refresh_token": "synthetic-refresh",
        })
        self.assertNotIn("Authorization", token["headers"])

    def test_account_mismatch_blocks_device_registration_and_copy(self):
        self.transport.user = "different-fixture-user"
        with self.assertRaises(TransferNotReady):
            self.drive.check_write_ready()
        self.assertFalse(self.transport.calls_to("/users/v1/users/device/create_session"))
        self.assertFalse(self.transport.calls_to("/adrive/v2/batch"))
        self.assertEqual(self.drive._auth.access_token, "")

    def test_recoverable_device_signature_verifies_with_registered_public_key(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        self.drive.ensure_ready()
        call = self.transport.calls_to("/users/v1/users/device/create_session")[0]
        public = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256K1(), b"\x04" + bytes.fromhex(call["json"]["pubKey"]))
        signature = bytes.fromhex(call["headers"]["X-Signature"])
        self.assertEqual(len(signature), 65)
        r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:64], "big")
        self.assertGreater(r, 0)
        self.assertLessEqual(s, SECP256K1_ORDER // 2)
        self.assertIn(signature[-1], (0, 1, 2, 3))
        message = (NATIVE_APP_ID + ":" + call["headers"]["X-Device-Id"]
                   + ":fixture-user:0").encode()
        public.verify(utils.encode_dss_signature(r, s), hashlib.sha256(message).digest(),
                      ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        self.assertEqual(call["json"]["nonce"], 0)

    def test_rotated_tokens_and_device_state_survive_adapter_factories_in_memory(self):
        self.drive.ensure_ready()
        other = AlipanDrive(SETTINGS, transport=self.transport)
        other.ensure_ready()
        self.assertIs(other._auth, self.drive._auth)
        self.assertEqual(len(self.transport.calls_to("/v2/account/token")), 1)
        self.assertEqual(len(self.transport.calls_to("/users/v1/users/device/create_session")), 1)
        other._auth.expires_at = 0
        other.ensure_ready()
        refresh = self.transport.calls_to("/v2/account/token")
        self.assertEqual(len(refresh), 2)
        self.assertEqual(refresh[1]["json"]["refresh_token"], "synthetic-renewed")
        self.assertEqual(SETTINGS["refresh_token"], "synthetic-refresh")
        self.assertNotIn("synthetic", repr(other._auth))

    def test_credential_or_account_changes_start_a_separate_memory_session(self):
        self.drive.ensure_ready()
        changed = AlipanDrive(dict(SETTINGS, refresh_token="other-synthetic"),
                              transport=self.transport)
        self.assertIsNot(changed._auth, self.drive._auth)
        mismatch = AlipanDrive(dict(SETTINGS, account_id="other-user"), transport=self.transport)
        self.assertIsNot(mismatch._auth, self.drive._auth)

    def test_explicit_settings_never_persist_rotated_credentials(self):
        with patch("quark_vod.engine.drives.drive_settings.rotate_secret", create=True) as rotate:
            self.drive.ensure_ready()
        rotate.assert_not_called()
        self.assertEqual(self.drive.settings["refresh_token"], "synthetic-refresh")
        self.assertEqual(self.drive._auth.refresh_token, "synthetic-renewed")

    def test_new_and_old_credential_generations_alias_one_authenticated_session(self):
        self.drive.ensure_ready()
        renewed = AlipanDrive(dict(SETTINGS, refresh_token="synthetic-renewed"),
                              transport=self.transport)
        renewed.ensure_ready()
        old = AlipanDrive(SETTINGS, transport=self.transport)
        old.ensure_ready()
        self.assertIs(renewed._auth, self.drive._auth)
        self.assertIs(old._auth, self.drive._auth)
        self.assertEqual(len(self.transport.calls_to("/v2/account/token")), 1)
        self.assertEqual(len(self.transport.calls_to("/users/v1/users/device/create_session")), 1)

    def test_config_factory_rotates_after_identity_check_and_reuses_new_generation(self):
        file_settings = dict(SETTINGS)

        def rotate_secret(provider, key, old, new):
            self.assertEqual((provider, key), ("alipan", "refresh_token"))
            self.assertEqual(len(self.transport.calls_to("/v2/user/get")), 1)
            if file_settings[key] != old:
                return False
            file_settings[key] = new
            return True

        with patch("quark_vod.engine.drives.drive_settings.effective", side_effect=lambda _, **kwargs: dict(file_settings)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret", side_effect=rotate_secret,
                      create=True) as rotate:
            configured = AlipanDrive(transport=self.transport)
            configured.ensure_ready()
            configured.ensure_ready()
            renewed = AlipanDrive(transport=self.transport)
            renewed.ensure_ready()
        rotate.assert_called_once_with(
            "alipan", "refresh_token", "synthetic-refresh", "synthetic-renewed")
        self.assertEqual(file_settings["refresh_token"], "synthetic-renewed")
        self.assertEqual(configured.settings["refresh_token"], "synthetic-renewed")
        self.assertIs(renewed._auth, configured._auth)
        self.assertEqual(len(self.transport.calls_to("/v2/account/token")), 1)

    def test_config_factory_persists_a_shared_session_rotated_by_explicit_settings(self):
        self.drive.ensure_ready()
        with patch("quark_vod.engine.drives.drive_settings.effective", return_value=dict(SETTINGS)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret", return_value=True,
                      create=True) as rotate:
            configured = AlipanDrive(transport=self.transport)
            configured.ensure_ready()
        rotate.assert_called_once_with(
            "alipan", "refresh_token", "synthetic-refresh", "synthetic-renewed")
        self.assertIs(configured._auth, self.drive._auth)
        self.assertEqual(len(self.transport.calls_to("/v2/account/token")), 1)

    def test_environment_or_competing_cas_does_not_overwrite_explicit_credential(self):
        with patch("quark_vod.engine.drives.drive_settings.effective", return_value=dict(SETTINGS)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret", return_value=False,
                      create=True) as rotate:
            configured = AlipanDrive(transport=self.transport)
            configured.ensure_ready()
            configured.ensure_ready()
        rotate.assert_called_once_with(
            "alipan", "refresh_token", "synthetic-refresh", "synthetic-renewed")
        self.assertEqual(configured.settings["refresh_token"], "synthetic-refresh")
        self.assertEqual(configured._auth.refresh_token, "synthetic-renewed")
        external = AlipanDrive(dict(SETTINGS, refresh_token="manual-new-generation"),
                               transport=self.transport)
        self.assertIsNot(external._auth, configured._auth)

    def test_private_rotation_error_preserves_new_memory_token_and_sanitizes_failure(self):
        with patch("quark_vod.engine.drives.drive_settings.effective", return_value=dict(SETTINGS)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret",
                      side_effect=OSError("synthetic-renewed must stay private"),
                      create=True) as rotate:
            configured = AlipanDrive(transport=self.transport)
            with self.assertRaises(TransferNotReady) as failed:
                configured.ensure_ready()
            self.assertNotIn("synthetic-renewed", str(failed.exception))
            self.assertEqual(configured._auth.refresh_token, "synthetic-renewed")
            self.assertFalse(self.transport.calls_to("/users/v1/users/device/create_session"))
            rotate.side_effect = None
            rotate.return_value = True
            configured.ensure_ready()
        self.assertEqual(len(self.transport.calls_to("/v2/account/token")), 1)
        self.assertEqual(rotate.call_count, 2)
        self.assertEqual(configured.settings["refresh_token"], "synthetic-renewed")

    def test_live_worker_accepts_rotated_file_token_without_reusing_old_refresh(self):
        file_settings = dict(SETTINGS)

        def rotate_secret(provider, key, old, new):
            if file_settings[key] != old:
                return False
            file_settings[key] = new
            return True

        with patch("quark_vod.engine.drives.drive_settings.effective", side_effect=lambda _, **kwargs: dict(file_settings)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret", side_effect=rotate_secret):
            configured = AlipanDrive(transport=self.transport)
            configured.ensure_ready()
            # Another process rotates the same configured account while this
            # worker's adapter and device session remain alive.
            file_settings["refresh_token"] = "synthetic-other-process"
            self.transport.overrides["/v2/account/token"] = {
                "access_token": "synthetic-current-access",
                "refresh_token": "synthetic-final-refresh",
                "expires_in": 7200, "user_id": "fixture-user",
            }
            configured.ensure_ready()
        refreshes = self.transport.calls_to("/v2/account/token")
        self.assertEqual(len(refreshes), 2)
        self.assertEqual(refreshes[-1]["json"]["refresh_token"], "synthetic-other-process")
        self.assertEqual(file_settings["refresh_token"], "synthetic-final-refresh")
        self.assertEqual(configured.settings["refresh_token"], "synthetic-final-refresh")

    def test_live_adapter_rejects_account_root_or_device_changes_before_new_auth(self):
        file_settings = dict(SETTINGS)

        def rotate_secret(provider, key, old, new):
            if file_settings[key] != old:
                return False
            file_settings[key] = new
            return True

        with patch("quark_vod.engine.drives.drive_settings.effective", side_effect=lambda _, **kwargs: dict(file_settings)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret", side_effect=rotate_secret):
            configured = AlipanDrive(transport=self.transport)
            configured.ensure_ready()
            for key, value in (("account_id", "different-user"),
                               ("root_id", "different-root"),
                               ("device_id", "different-device")):
                with self.subTest(field=key):
                    old = file_settings.get(key)
                    file_settings[key] = value
                    with self.assertRaises(TransferNotReady):
                        configured.ensure_ready()
                    if old is None:
                        file_settings.pop(key)
                    else:
                        file_settings[key] = old
        self.assertEqual(len(self.transport.calls_to("/v2/account/token")), 1)

    def test_private_file_rotation_survives_process_restart_without_changing_revision(self):
        import json
        import tempfile
        from quark_vod.infrastructure.config import config
        from quark_vod.engine.drives import drive_settings
        with tempfile.TemporaryDirectory(prefix="vod-alipan-rotation-") as temporary, \
                patch.object(config, "DATA_DIR", temporary):
            drive_settings.update("alipan", {
                "revision": 0, "enabled": True,
                "values": {key: value for key, value in SETTINGS.items() if key != "enabled"},
            })
            configured = AlipanDrive(transport=self.transport)
            configured.ensure_ready()
            self.assertEqual(drive_settings.effective("alipan")["refresh_token"],
                             "synthetic-renewed")
            self.assertEqual(drive_settings.public_view()["revision"], 1)
            # A restarted worker has no alias cache or device keys.
            self.clear_sessions()
            self.transport.overrides["/v2/account/token"] = {
                "access_token": "synthetic-after-restart",
                "refresh_token": "synthetic-after-restart-refresh",
                "expires_in": 7200, "user_id": "fixture-user",
            }
            restarted = AlipanDrive(transport=self.transport)
            restarted.ensure_ready()
            refreshes = self.transport.calls_to("/v2/account/token")
            self.assertEqual(len(refreshes), 2)
            self.assertEqual(refreshes[-1]["json"]["refresh_token"], "synthetic-renewed")
            self.assertEqual(drive_settings.effective("alipan")["refresh_token"],
                             "synthetic-after-restart-refresh")
            view = drive_settings.public_view()
            self.assertEqual(view["revision"], 1)
            self.assertNotIn("synthetic-after-restart-refresh", json.dumps(view))
            private_file = Path(temporary) / "drive-settings.json"
            self.assertEqual(private_file.stat().st_mode & 0o777, 0o600)

    def test_wrong_real_account_cannot_rotate_private_configuration(self):
        self.transport.user = "different-fixture-user"
        with patch("quark_vod.engine.drives.drive_settings.effective", return_value=dict(SETTINGS)), \
                patch("quark_vod.engine.drives.drive_settings.rotate_secret", create=True) as rotate:
            configured = AlipanDrive(transport=self.transport)
            with self.assertRaises(TransferNotReady):
                configured.ensure_ready()
        rotate.assert_not_called()

    def test_disabled_or_incomplete_configuration_performs_no_api_call(self):
        for settings in (dict(SETTINGS, enabled=False), dict(SETTINGS, drive_id=""),
                         dict(SETTINGS, refresh_token="")):
            with self.subTest(field=settings):
                adapter = AlipanDrive(settings, transport=self.transport)
                with self.assertRaises(TransferNotReady):
                    adapter.ensure_ready()
        self.assertEqual(self.transport.calls, [])

    def test_share_listing_normalizes_file_and_keeps_share_secrets_in_memory(self):
        session, share_id, roots = self.drive.resolve_share(URL)
        self.assertEqual(share_id, "fixture-share")
        self.assertEqual(roots, [{
            "fid": "source-file", "file_name": "Fixture.1080p.mkv",
            "dir": False, "size": 700 * 1024**2,
        }])
        token_call = self.transport.calls_to("/v2/share_link/get_share_token")[0]
        self.assertEqual(token_call["json"], {
            "share_id": share_id, "share_pwd": "synthetic-password",
        })
        listing = self.transport.calls_to("/adrive/v3/file/list")[0]
        self.assertEqual(listing["json"]["parent_file_id"], "root")
        self.assertNotIn("Authorization", listing["headers"])
        self.assertEqual(listing["headers"]["X-Share-Token"], "synthetic-share-session")
        self.assertNotIn("synthetic", repr(session))
        self.assertNotIn("synthetic", repr(roots))

    def test_complete_multi_page_listing_uses_native_markers(self):
        self.drive.ensure_ready()
        self.transport.overrides["/v2/file/list"] = [
            {"items": [{"file_id": "one", "name": "One", "type": "folder"}],
             "next_marker": "page-two"},
            {"items": [{"file_id": "two", "name": "Two.mkv", "type": "file", "size": 23}],
             "next_marker": ""},
        ]
        self.assertEqual(self.drive.list_folder("fixture-root"), [
            {"fid": "one", "name": "One", "is_dir": True, "size": 0},
            {"fid": "two", "name": "Two.mkv", "is_dir": False, "size": 23},
        ])
        calls = self.transport.calls_to("/v2/file/list")
        self.assertEqual([call["json"]["marker"] for call in calls], ["", "page-two"])
        self.assertTrue(all(call["json"]["drive_id"] == "fixture-drive" for call in calls))

    def test_incomplete_or_repeated_pages_never_become_empty_inventory(self):
        self.drive.ensure_ready()
        one = {"file_id": "one", "name": "One", "type": "folder"}
        cases = [
            [{"items": []}],
            [{"items": [], "next_marker": "", "total_count": 2}],
            [{"items": [one], "next_marker": "more"}, {"items": [], "next_marker": ""}],
            [{"items": [one], "next_marker": "m" * 4097}],
            [{"items": [dict(one, parent_file_id="another")], "next_marker": ""}],
            [{"items": [dict(one, file_id=str(i)) for i in range(201)], "next_marker": ""}],
            [{"items": [one], "next_marker": "repeat"},
             {"items": [dict(one, file_id="two")], "next_marker": "repeat"}],
            [{"items": [one], "next_marker": "two"},
             {"items": [one], "next_marker": ""}],
        ]
        for replies in cases:
            with self.subTest(replies=replies):
                self.transport.overrides["/v2/file/list"] = replies
                with self.assertRaises(TransferNotReady):
                    self.drive.list_folder("fixture-root")

    def test_listing_rejects_other_drive_and_invalid_names(self):
        self.drive.ensure_ready()
        for item in ({"file_id": "file", "name": "../outside", "type": "file", "size": 1},
                     {"file_id": "file", "name": "One", "type": "file", "size": 1,
                      "drive_id": "other-drive"}):
            self.transport.overrides["/v2/file/list"] = {"items": [item], "next_marker": ""}
            with self.assertRaises(TransferNotReady):
                self.drive.list_folder("fixture-root")

    def test_prepare_revalidates_exact_source_before_single_file_copy(self):
        session, share_id, selected = self.prepared()
        self.assertEqual(len(self.transport.calls_to("/v2/share_link/get_share_token")), 2)
        task = self.drive.submit_save(session, share_id, selected, "save-slot")
        self.assertIsNone(task)
        request = self.transport.calls_to("/adrive/v2/batch")[0]
        self.assertEqual(len(request["json"]["requests"]), 1)
        item = request["json"]["requests"][0]
        self.assertEqual(item["url"], "/file/copy")
        self.assertEqual(item["body"], {
            "share_id": "fixture-share", "file_id": "source-file",
            "to_drive_id": "fixture-drive", "to_parent_file_id": "save-slot",
            "auto_rename": False,
        })
        self.assertNotIn("fid_list", item["body"])
        self.assertNotIn("refresh_token", item["body"])
        self.assertEqual(request["headers"]["Authorization"], "Bearer synthetic-access")
        self.assertIn("X-Signature", request["headers"])

    def test_changed_source_or_unprepared_session_cannot_submit(self):
        session, share_id, roots = self.drive.resolve_share(URL)
        selected = dict(roots[0], parent_fid="0")
        with self.assertRaises(TransferFailed):
            self.drive.submit_save(session, share_id, selected, "save-slot")
        self.transport.share[0]["size"] += 1
        with self.assertRaises(TransferFailed):
            self.drive.prepare_save(URL, session, share_id, selected)
        self.assertFalse(self.transport.calls_to("/adrive/v2/batch"))

    def test_async_copy_returns_recovery_id_and_wait_only_polls_existing_task(self):
        session, share_id, selected = self.prepared()
        self.transport.copy_reply["responses"][0]["body"]["async_task_id"] = "fixture-task"
        task = self.drive.submit_save(session, share_id, selected, "save-slot")
        self.assertEqual(task, "fixture-task")
        self.transport.overrides["/v2/async_task/get"] = [
            {"async_task_id": task, "state": "Running"},
            {"async_task_id": task, "state": "Succeed", "punished_file_count": 0},
        ]
        with patch.object(alipan.time, "sleep"):
            self.drive.wait_task(task)
        self.assertEqual(len(self.transport.calls_to("/adrive/v2/batch")), 1)
        self.assertEqual([call["json"] for call in self.transport.calls_to("/v2/async_task/get")],
                         [{"async_task_id": task}, {"async_task_id": task}])

    def test_rejected_save_is_distinct_from_lost_or_malformed_response(self):
        session, share_id, selected = self.prepared()
        rejected = {"responses": [{"id": "source-file", "status": 403,
                                  "body": {"code": "QuotaExhausted.Drive"}}]}
        self.transport.overrides["/adrive/v2/batch"] = rejected
        with self.assertRaises(SaveRejected):
            self.drive.submit_save(session, share_id, selected, "save-slot")
        self.transport.overrides["/adrive/v2/batch"] = OSError("synthetic-access must not leak")
        with self.assertRaises(TransferNotReady) as uncertain:
            self.drive.submit_save(session, share_id, selected, "save-slot")
        self.assertNotIn("synthetic-access", str(uncertain.exception))
        self.transport.overrides["/adrive/v2/batch"] = {"responses": []}
        with self.assertRaises(TransferNotReady):
            self.drive.submit_save(session, share_id, selected, "save-slot")
        self.assertEqual(len(self.transport.calls_to("/adrive/v2/batch")), 3)

    def test_internal_service_error_never_fabricates_a_rejected_submission(self):
        session, share_id, selected = self.prepared()
        for reply in ({"code": "InternalError"},
                      {"responses": [{"id": "source-file", "status": 500,
                                      "body": {"code": "InternalError"}}]}):
            self.transport.overrides["/adrive/v2/batch"] = reply
            with self.assertRaises(TransferNotReady):
                self.drive.submit_save(session, share_id, selected, "save-slot")
        self.assertEqual(len(self.transport.calls_to("/adrive/v2/batch")), 2)

    def test_task_failure_and_unknown_status_keep_different_semantics(self):
        self.drive.ensure_ready()
        self.transport.overrides["/v2/async_task/get"] = {
            "async_task_id": "fixture-task", "state": "Failed"}
        with self.assertRaises(TransferTaskFailed):
            self.drive.wait_task("fixture-task")
        for response in ({"async_task_id": "fixture-task", "state": "Unrecognized"},
                         {"async_task_id": "other-task", "state": "Succeed"}):
            self.transport.overrides["/v2/async_task/get"] = response
            with self.assertRaises(TransferNotReady):
                self.drive.wait_task("fixture-task")
        self.assertFalse(self.transport.calls_to("/adrive/v2/batch"))

    def test_capacity_is_explicit_and_unknown_quota_does_not_allow_save(self):
        enough, free = self.drive.check_capacity(1024)
        self.assertTrue(enough)
        self.assertEqual(free, 90 * 1024**3)
        self.transport.overrides["/adrive/v1/user/driveCapacityDetails"] = {}
        with self.assertRaises(TransferNotReady):
            self.drive.check_capacity(1024)

    def test_native_folder_create_and_rename_refuse_name_conflicts(self):
        self.assertEqual(self.drive.create_folder("fixture-root", "vod_fixture"), "created-folder")
        request = self.transport.calls_to("/adrive/v2/file/createWithFolders")[0]
        self.assertEqual(request["json"]["check_name_mode"], "refuse")
        self.assertTrue(self.drive.rename_file("saved-file", "Fixed.mkv"))
        request = self.transport.calls_to("/v3/file/update")[0]
        self.assertEqual(request["json"]["check_name_mode"], "refuse")
        with self.assertRaises(TransferFailed):
            self.drive.rename_file("saved-file", "../outside.mkv")

    def test_exact_delete_moves_only_one_leaf_to_trash_and_confirms_readback(self):
        self.transport.own["save-slot"] = [
            {"file_id": "saved-file", "name": "Fixture.mkv", "type": "file", "size": 17},
            {"file_id": "sibling", "name": "Keep.mkv", "type": "file", "size": 19},
        ]
        self.assertTrue(self.drive.remove_file("saved-file", "save-slot"))
        calls = self.transport.calls_to("/v2/recyclebin/trash")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["json"], {"drive_id": "fixture-drive", "file_id": "saved-file"})
        self.assertEqual([row["file_id"] for row in self.transport.own["save-slot"]], ["sibling"])
        self.assertFalse(any("clear" in call["url"] or "delete" in call["url"]
                             for call in self.transport.calls))

    def test_directory_and_unconfirmed_delete_are_not_reported_as_success(self):
        self.transport.own["save-slot"] = [
            {"file_id": "folder", "name": "Nested", "type": "folder"},
        ]
        with self.assertRaises(TransferNotReady):
            self.drive.remove_file("folder", "save-slot")
        self.assertFalse(self.transport.calls_to("/v2/recyclebin/trash"))
        self.transport.own["save-slot"] = [
            {"file_id": "saved-file", "name": "Fixture.mkv", "type": "file", "size": 17},
        ]
        self.transport.overrides["/v2/recyclebin/trash"] = {}
        with self.assertRaises(TransferNotReady):
            self.drive.remove_file("saved-file", "save-slot")

    def test_inconsistent_receipt_precedes_any_disappearance_check(self):
        self.transport.own["save-slot"] = [
            {"file_id": "saved-file", "name": "Fixture.mkv", "type": "file", "size": 17},
        ]
        for reply in ({"code": False}, {"success": False}, {"file_id": "other"}, {"async_task_id": "job"}):
            self.transport.overrides["/v2/recyclebin/trash"] = reply
            with self.assertRaises(TransferNotReady):
                self.drive.remove_file("saved-file", "save-slot")


if __name__ == "__main__":
    unittest.main()
