"""Authenticated drive administration and native playback boundaries."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BOOT = tempfile.TemporaryDirectory(prefix="vod-drive-admin-")
for key in tuple(os.environ):
    if key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_")):
        os.environ.pop(key, None)
os.environ.update(
    VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
    VOD_STARTUP_SCAN="0", VOD_STARTUP_WRITE_PROBE="0",
    SELFHEAL_ENABLED="0", VOD_JELLYFIN_ENABLED="0", AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient
from quark_vod.application.playback import coordinator
from quark_vod import main
from quark_vod.infrastructure.config import config
from quark_vod.engine.drives import drive_settings
from quark_vod.infrastructure.config import drive_accounts
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives import drive_owners
from quark_vod.engine.drives.drive_common import MountedDrive, complete_page, safe_name
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.engine.transfer.transfer import TransferService

AUTH = {"Authorization": "Bearer synthetic-drive-admin-only"}
SETTINGS = {
    "enabled": True, "account_id": "123", "root_id": "7",
    "write_mount": "/fixture-write", "write_root": "/fixture-write/vod",
    "play_mount": "/fixture-play", "play_root": "/fixture-play/vod",
    "access_token": "synthetic-access-private", "cookie": "synthetic-cookie-private",
}


class Case(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="vod-drive-boundary-")
        self.addCleanup(self.temporary.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.temporary.name)
        self.data = root / "data"
        self.stack.enter_context(patch.multiple(
            config, DATA_DIR=str(self.data), STATE_DB=str(self.data / "state.db"),
        ))
        self.stack.enter_context(patch.object(config, "_ENV_FILE_VALUES", {}))
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        self.addCleanup(db.close)


class DriveAdminAPITests(Case):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(
            config, "get_admin_token", return_value="synthetic-drive-admin-only"))
        # Exercise only the route. Starting the DB would itself create DATA_DIR.
        app = main.create_app()
        self.runtime = self.enterContext(coordinator.Playback())
        app.state.playback = self.runtime
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.stack.enter_context(patch.object(self.runtime.backend, "get_openlist", return_value=Mock()))

    def save(self, revision=0, values=None, **options):
        return self.client.put(
            "/api/admin/drives/p115", headers=AUTH,
            json={"revision": revision, "enabled": True,
                  "values": {key: value for key, value in
                             (SETTINGS if values is None else values).items()
                             if key != "enabled"}, **options},
        )

    def test_every_drive_admin_method_authenticates_before_any_io(self):
        with patch.object(drive_settings, "public_view") as read, \
                patch.object(drive_settings, "update") as update, \
                patch("quark_vod.engine.drives.sessions.DriveSession.for_row") as factory, \
                patch.object(self.runtime.backend, "get_openlist") as openlist:
            for method, path, extra in (
                ("GET", "/api/admin/drives", {}),
                ("PUT", "/api/admin/drives/p115", {"content": b"{bad"}),
                ("POST", "/api/admin/drives/p115/test", {}),
            ):
                for headers in ({}, {"Authorization": "Basic synthetic"},
                                {"Authorization": "Bearer wrong"}):
                    with self.subTest(method=method, headers=bool(headers)):
                        response = self.client.request(method, path, headers=headers, **extra)
                        self.assertEqual(response.status_code, 401)
                        self.assertEqual(response.headers["cache-control"], "no-store")
            for operation in (read, update, factory, openlist):
                operation.assert_not_called()
        self.assertFalse(self.data.exists())

    def test_unconfigured_admin_disables_management_even_with_supplied_token(self):
        with patch.object(config, "get_admin_token", return_value=""):
            for method, path in (
                ("GET", "/api/admin/drives"), ("PUT", "/api/admin/drives/p115"),
                ("POST", "/api/admin/drives/p115/test"),
            ):
                response = self.client.request(method, path, headers=AUTH)
                self.assertEqual(response.status_code, 503)
        self.assertFalse(self.data.exists())

    def test_authenticated_read_is_private_and_does_not_create_data(self):
        response = self.client.get("/api/admin/drives", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["revision"], 0)
        self.assertTrue(all(not item["enabled"] for item in response.json()["drives"]))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertFalse(self.data.exists())

    def test_api_secret_write_cas_and_explicit_clear_are_one_state_machine(self):
        response = self.save()
        self.assertEqual(response.status_code, 200, response.text)
        for secret in ("synthetic-access-private", "synthetic-cookie-private"):
            self.assertNotIn(secret, response.text)
        config_path = self.data / drive_accounts.FILE
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        before = config_path.read_bytes()
        conflict = self.save(0, {"cookie": "synthetic-conflicting-private"})
        self.assertEqual(conflict.status_code, 409)
        self.assertNotIn("synthetic-conflicting-private", conflict.text)
        self.assertEqual(config_path.read_bytes(), before)
        blank = self.save(1, {"cookie": ""})
        self.assertEqual(blank.status_code, 200)
        self.assertEqual(drive_settings.effective("p115")["cookie"], "synthetic-cookie-private")
        cleared = self.client.put(
            "/api/admin/drives/p115", headers=AUTH,
            json={"revision": 2, "enabled": False, "clear_secrets": ["cookie"]},
        )
        self.assertEqual(cleared.status_code, 200)
        status = self.client.get("/api/admin/drives", headers=AUTH)
        row = next(item for item in status.json()["drives"] if item["id"] == "p115")
        self.assertFalse(row["secrets"]["cookie"])
        self.assertTrue(row["secrets"]["access_token"])
        self.assertNotIn("synthetic-access-private", status.text)

    def test_bad_request_duplicate_keys_and_oversized_body_do_not_write_settings(self):
        bad_json = (
            b'{"revision":0,"revision":1}',
            b'{"revision":NaN}',
            b'[]', b'{"values":{"cookie":"synthetic-invalid-private"}',
        )
        for body in bad_json:
            response = self.client.put(
                "/api/admin/drives/p115", headers=AUTH, content=body,
            )
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("synthetic-invalid-private", response.text)
        response = self.client.put(
            "/api/admin/drives/p115", headers=AUTH,
            content=b" " * (drive_accounts.MAX_BYTES + 1),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse((self.data / drive_accounts.FILE).exists())

    def test_broken_private_file_is_reported_without_path_or_secret(self):
        self.data.mkdir()
        config_path = self.data / drive_accounts.FILE
        config_path.write_text('{"synthetic-broken-private":')
        config_path.chmod(0o600)
        before = config_path.read_bytes()
        response = self.client.get("/api/admin/drives", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        failed_write = self.save()
        self.assertEqual(failed_write.status_code, 503)
        for body in (response.text, failed_write.text):
            self.assertNotIn("synthetic-broken-private", body)
            self.assertNotIn(str(self.data), body)
        self.assertEqual(config_path.read_bytes(), before)

    def test_symlink_file_cannot_be_read_or_overwritten_through_api(self):
        self.data.mkdir()
        outside = Path(self.temporary.name) / "outside.json"
        outside.write_text("synthetic-private-outside")
        outside.chmod(0o600)
        (self.data / drive_accounts.FILE).symlink_to(outside)
        response = self.client.get("/api/admin/drives", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.save().status_code, 503)
        self.assertEqual(outside.read_text(), "synthetic-private-outside")
        self.assertNotIn("synthetic-private-outside", response.text)

    def test_connect_test_verifies_account_and_root_without_cloud_file_mutation(self):
        service = Mock()
        with patch("quark_vod.engine.drives.sessions.DriveSession.for_row", return_value=service) as factory, \
                patch.object(self.runtime.backend, "get_openlist", return_value=Mock()):
            response = self.client.post("/api/admin/drives/p115/test", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(factory.call_args.args[0], {"pan_type": "p115"})
        service.drive.check_write_ready.assert_called_once_with()
        service.drive.ensure_root.assert_called_once_with()
        for operation in (service.transfer, service.mkdir, service.delete_remote, service.submit_save):
            operation.assert_not_called()

    def test_connect_test_failure_does_not_return_upstream_credentials(self):
        with patch("quark_vod.engine.drives.sessions.DriveSession.for_row", side_effect=TransferNotReady(
                "synthetic-private-upstream /private/credentials")):
            response = self.client.post("/api/admin/drives/p115/test", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("synthetic-private-upstream", response.text)
        self.assertNotIn("/private/credentials", response.text)

    def test_admin_authorization_and_routes_work_under_reverse_proxy_prefix(self):
        with TestClient(main.create_app(), root_path="/services/vod") as client:
            self.assertEqual(client.get("/services/vod/api/admin/drives").status_code, 401)
            response = client.get("/services/vod/api/admin/drives", headers=AUTH)
            self.assertEqual(response.status_code, 200)


    def test_environment_credentials_are_status_only_in_authenticated_response(self):
        with patch.dict(os.environ, {
            "VOD_DRIVE_P115_ACCESS_TOKEN": "synthetic-env-access-private",
            "VOD_DRIVE_P115_COOKIE": "synthetic-env-cookie-private",
        }):
            response = self.client.get("/api/admin/drives", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("synthetic-env-access-private", response.text)
        self.assertNotIn("synthetic-env-cookie-private", response.text)
        row = next(item for item in response.json()["drives"] if item["id"] == "p115")
        self.assertTrue(row["secrets"]["access_token"])
        self.assertTrue(row["secrets"]["cookie"])

    def test_invalid_environment_secret_source_is_sanitized_service_failure(self):
        with patch.dict(os.environ, {
            "VOD_DRIVE_P115_COOKIE_FILE": "/nonexistent/synthetic-private-credentials",
        }):
            response = self.client.get("/api/admin/drives", headers=AUTH)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("/nonexistent/synthetic-private-credentials", response.text)
            self.assertNotIn("VOD_DRIVE_P115_COOKIE_FILE", response.text)


class ConfigAndOwnershipTests(Case):
    def native(self, values=None):
        drive = MountedDrive(dict(SETTINGS if values is None else values))
        drive.drive_id = "p115"
        return TransferService(drive)

    def test_owner_rejects_changed_account_root_and_every_mount_axis(self):
        original = self.native()
        row = {"id": 1, "pan_type": "p115", "remote_path": "/fixture-write/vod/vod_a/file.mkv"}
        drive_owners.bind(row["id"], original)
        for key, value in (
            ("account_id", "different"), ("root_id", "different"),
            ("write_mount", "/changed"), ("write_root", "/changed/vod"),
            ("play_mount", "/changed"), ("play_root", "/changed/vod"),
        ):
            with self.subTest(key=key), self.assertRaises(TransferNotReady):
                drive_owners.require(row, self.native(dict(SETTINGS, **{key: value})))
        drive_owners.require(row, self.native(dict(SETTINGS, cookie="rotated-credential")))
        for file in self.data.rglob("*.json"):
            self.assertNotIn("synthetic-cookie-private", file.read_text())
            self.assertNotIn("synthetic-access-private", file.read_text())
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_owner_binds_internal_provider_drive_in_addition_to_user_id(self):
        first = self.native(dict(SETTINGS, drive_id="resource"))
        changed = self.native(dict(SETTINGS, drive_id="backup"))
        row = {"id": 1, "pan_type": "p115", "remote_path": "/fixture-write/vod/vod_a/file.mkv"}
        drive_owners.bind(1, first)
        with self.assertRaises(TransferNotReady):
            drive_owners.require(row, changed)

    def test_saved_file_fid_is_durable_even_without_other_intent_fields(self):
        service = self.native()
        with self.assertRaises(TransferNotReady):
            drive_owners.require({"id": 1, "pan_type": "p115", "save_file_fid": "99"}, service)

    def test_owner_file_corruption_is_unknown_and_never_recreated(self):
        service = self.native()
        row = {"id": 1, "pan_type": "p115", "remote_path": "/fixture-write/vod/vod_a/file.mkv"}
        drive_owners.bind(1, service)
        path, name = drive_owners._location(1)
        target = Path(path) / name
        target.write_text('{"synthetic-private-corruption":')
        target.chmod(0o600)
        before = target.read_bytes()
        with self.assertRaises(TransferNotReady) as caught:
            drive_owners.require(row, service)
        self.assertNotIn("synthetic-private-corruption", str(caught.exception))
        self.assertEqual(target.read_bytes(), before)

    def test_aggregate_settings_size_limit_is_checked_before_atomic_write(self):
        fields = {
            "p115": {"cookie": "a" * 32768, "access_token": "b" * 32768},
            "baidu": {"cookie": "c" * 32768},
        }
        for revision, (drive_id, values) in enumerate(fields.items()):
            drive_settings.update(drive_id, {"revision": revision, "values": values})
        before = (self.data / drive_accounts.FILE).read_bytes()
        with self.assertRaises(drive_settings.DriveSettingsError):
            drive_settings.update("cloud189", {
                "revision": 2, "values": {"cookie": "d" * 32768},
            })
        self.assertEqual((self.data / drive_accounts.FILE).read_bytes(), before)
        self.assertEqual(drive_settings.public_view()["revision"], 2)

    def test_persisted_schema_boolean_is_not_version_one(self):
        self.data.mkdir()
        path = self.data / drive_accounts.FILE
        path.write_text(json.dumps({"schema": True, "revision": 0, "drives": {}}))
        path.chmod(0o600)
        with self.assertRaises(drive_settings.DriveSettingsError):
            drive_settings.public_view()

    def test_unused_baidu_operation_token_is_not_configurable(self):
        item = next(item for item in drive_settings.public_view()["drives"] if item["id"] == "baidu")
        self.assertNotIn("bdstoken", item["secrets"])
        self.assertNotIn("bdstoken", [field["key"] for field in item["fields"]])
        with self.assertRaises(drive_settings.DriveSettingsError):
            drive_settings.update("baidu", {"revision": 0, "values": {"bdstoken": "unused"}})


    def test_concurrent_updates_from_same_revision_have_one_winner(self):
        gate = threading.Barrier(2)
        def save(ident):
            gate.wait(timeout=5)
            try:
                result = drive_settings.update("p115", {
                    "revision": 0, "values": {"cookie": "synthetic-writer-" + ident},
                })
                return result["revision"]
            except drive_settings.DriveSettingsError as exc:
                return exc.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(save, ident) for ident in ("one", "two")]
            result = [future.result(timeout=10) for future in futures]
        self.assertCountEqual(result, [1, 409])
        self.assertEqual(drive_settings.public_view()["revision"], 1)
        self.assertIn(drive_settings.effective("p115")["cookie"],
                      ("synthetic-writer-one", "synthetic-writer-two"))

    def test_maximum_revision_cannot_commit_an_unreadable_next_revision(self):
        self.data.mkdir()
        path = self.data / drive_accounts.FILE
        path.write_text(json.dumps({
            "schema": 1, "revision": 2**53 - 2, "drives": {},
        }))
        path.chmod(0o600)
        before = path.read_bytes()
        with self.assertRaises(drive_settings.DriveSettingsError):
            drive_settings.update("p115", {
                "revision": 2**53 - 2, "values": {"cookie": "synthetic-no-commit"},
            })
        self.assertEqual(path.read_bytes(), before)

    def test_owner_binding_is_separate_for_independent_state_databases(self):
        service = self.native()
        row = {"id": 1, "pan_type": "p115", "remote_path": "/fixture-write/vod/vod_a/a.mkv"}
        drive_owners.bind(1, service)
        with patch.object(config, "STATE_DB", str(self.data / "other-state.db")):
            with self.assertRaises(TransferNotReady):
                drive_owners.require(row, service)
        drive_owners.require(row, service)

    def test_owner_symlink_is_not_followed_or_overwritten(self):
        service = self.native()
        row = {"id": 1, "pan_type": "p115", "save_target": "/fixture-write/vod/vod_a/a.mkv"}
        drive_owners.bind(1, service)
        directory, name = drive_owners._location(1)
        owner = Path(directory) / name
        owner.unlink()
        target = Path(self.temporary.name) / "private-external-owner"
        target.write_text("synthetic-private-owner")
        target.chmod(0o600)
        owner.symlink_to(target)
        with self.assertRaises(TransferNotReady):
            drive_owners.require(row, service)
        with self.assertRaises(TransferNotReady):
            drive_owners.bind(1, service)
        self.assertEqual(target.read_text(), "synthetic-private-owner")

    def test_bad_private_configuration_excludes_native_search_but_preserves_quark(self):
        from quark_vod.engine.search.panshare_matrix import extract_drive_links_and_pwd
        self.data.mkdir()
        path = self.data / drive_accounts.FILE
        path.write_text('{"synthetic-broken-private":')
        path.chmod(0o600)
        links = extract_drive_links_and_pwd(
            "https://115.com/s/fixture https://pan.baidu.com/s/1fixture "
            "https://pan.quark.cn/s/abcd1234")
        self.assertEqual(links, ["https://pan.quark.cn/s/abcd1234"])

    def test_quark_link_normalization_does_not_load_native_runtime(self):
        from quark_vod.infrastructure.drives import runtime as drive_runtime
        from quark_vod.infrastructure.drives.catalogue import canonical_share
        from quark_vod.engine.search.panshare_matrix import extract_drive_links_and_pwd
        with patch.object(drive_runtime, 'read', side_effect=AssertionError('native runtime read')):
            self.assertEqual(canonical_share('https://pan.quark.cn/s/abcd1234?pwd=1234'),
                             'https://pan.quark.cn/s/abcd1234')
            self.assertEqual(extract_drive_links_and_pwd('https://pan.quark.cn/s/abcd1234#pwd=1234'),
                             ['https://pan.quark.cn/s/abcd1234#pwd=1234'])

    def test_unreadable_environment_secret_excludes_native_candidates(self):
        from quark_vod.engine.search.panshare_matrix import extract_drive_links_and_pwd
        with patch.dict(os.environ, {
            "VOD_DRIVE_P115_COOKIE_FILE": "/nonexistent/synthetic-private-credentials",
        }):
            links = extract_drive_links_and_pwd(
                "https://115.com/s/fixture https://pan.quark.cn/s/abcd1234")
        self.assertEqual(links, ["https://pan.quark.cn/s/abcd1234"])


class PlaybackBoundaryTests(Case):
    class VerifiedDrive(MountedDrive):
        drive_id = "p115"
        credential_fields = ("access_token", "cookie")
        default_mount = "/fixture-write"

        def check_write_ready(self):
            self.ensure_ready()
            self.verify_account()

    def native(self, *, configured=False):
        if configured:
            self.stack.enter_context(patch.object(
                drive_settings, "effective", return_value=dict(SETTINGS)))
        drive = self.VerifiedDrive(None if configured else SETTINGS)
        drive.verify_account = Mock()
        return drive

    def test_media_url_verifies_native_account_before_publishing(self):
        drive = self.native()
        path = "/fixture-write/vod/vod_a/file.mkv"
        self.assertIn("/fixture-play/vod/vod_a/file.mkv", drive.media_url(path))
        drive.verify_account.assert_called_once_with()
        drive.verify_account.side_effect = TransferNotReady("synthetic wrong user")
        with self.assertRaises(TransferNotReady):
            drive.media_url(path)

    def test_config_changed_during_account_check_does_not_publish_old_path(self):
        drive = self.native(configured=True)
        changed = dict(SETTINGS, account_id="changed-account")
        drive.verify_account.side_effect = lambda: setattr(
            drive_settings.effective, "return_value", changed)
        with self.assertRaises(TransferNotReady):
            drive.media_url("/fixture-write/vod/vod_a/file.mkv")

    def test_config_change_before_direct_url_never_reaches_openlist(self):
        drive = self.native(configured=True)
        drive.ol = Mock()
        drive_settings.effective.return_value = dict(SETTINGS, play_root="/changed/vod")
        with self.assertRaises(TransferNotReady):
            drive.direct_url("/fixture-play/vod/vod_a/file.mkv")
        drive.ol.direct_url.assert_not_called()

    def test_openlist_target_changed_during_account_check_is_not_published(self):
        drive = self.native()
        def change_public():
            self.stack.enter_context(patch.object(config, "OPENLIST_PUBLIC", "http://changed.invalid"))
        drive.verify_account.side_effect = change_public
        with self.assertRaises(TransferNotReady):
            drive.media_url("/fixture-write/vod/vod_a/file.mkv")


    def test_configuration_changed_during_openlist_response_is_not_returned(self):
        drive = self.native(configured=True)
        drive.ol = Mock()
        def changed(_path):
            drive_settings.effective.return_value = dict(SETTINGS, root_id="changed")
            return "https://synthetic-media.invalid/path"
        drive.ol.direct_url.side_effect = changed
        with self.assertRaises(TransferNotReady):
            drive.direct_url("/fixture-play/vod/vod_a/file.mkv")

    def test_wrong_account_cannot_resolve_openlist_direct_url(self):
        drive = self.native()
        drive.ol = Mock()
        drive.verify_account.side_effect = TransferNotReady("synthetic changed account")
        with self.assertRaises(TransferNotReady):
            drive.direct_url("/fixture-play/vod/vod_a/file.mkv")
        drive.ol.direct_url.assert_not_called()


class InventoryBoundaryTests(unittest.TestCase):
    def test_page_bound_and_empty_progress(self):
        for items, total, offset in (([], 1, 0), ([], 5, 1), ([{}], 10001, 0),
                                     ([], 0, False), ([{}], 0, -1), ([], "1" * 5000, 0)):
            with self.assertRaises(TransferNotReady):
                complete_page(items, total, offset)
        for value in ("  ", " .. ", "\u0080", "\ud800"):
            self.assertFalse(safe_name(value))

    def test_non_integer_total_cannot_prove_a_share_page_is_complete(self):
        first_file = {"fid": "first", "name": "剧集01.mkv"}
        for total in (
            True, False, -1, 1.0, 1.5, float("nan"), float("inf"),
            "", "-1", "-0", "+1", " 1", "1 ", "\t1", "1\n",
            "1.0", "1e0", "１", "١", None, {}, [],
        ):
            with self.subTest(total=repr(total)):
                with self.assertRaises(TransferNotReady):
                    complete_page([first_file], total, 0)

    def test_explicit_ascii_total_distinguishes_more_pages_from_completion(self):
        first_file = {"fid": "first", "name": "剧集01.mkv"}
        self.assertTrue(complete_page([], 0, 0))
        self.assertTrue(complete_page([], "0", 0))
        for total in (3, "3", "0003"):
            with self.subTest(total=total):
                self.assertFalse(complete_page([first_file], total, 0))
                self.assertTrue(complete_page([first_file], total, 2))

    def test_total_smaller_than_already_seen_inventory_is_not_completion(self):
        for total in (2, "2"):
            with self.subTest(total=total):
                with self.assertRaises(TransferNotReady):
                    complete_page([{"fid": "third"}], total, 2)

    def test_control_characters_cannot_become_remote_file_names(self):
        self.assertTrue(safe_name("剧集01 [1080p].mkv"))
        self.assertTrue(safe_name("Season 01"))
        for name in ("剧集\x7f01.mkv", "\x7f", "剧集\n01.mkv", "../剧集01.mkv"):
            with self.subTest(name=repr(name)):
                self.assertFalse(safe_name(name))


if __name__ == "__main__":
    unittest.main()
