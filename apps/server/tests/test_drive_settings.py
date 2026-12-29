"""Offline configuration, transport and immutable native account ownership."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from quark_vod.infrastructure.config import config, drive_accounts
from quark_vod.engine.drives import drive_settings
from quark_vod.engine.drives import drive_owners
from quark_vod.infrastructure.database import db
from quark_vod.engine.drives.drive_common import DriveHttp, MountedDrive
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.shares import UnsupportedDriveError
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="vod-drives-")
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(db.close)
        root=Path(self.tmp.name)
        self.data=root/"data"
        p=patch.multiple(config, DATA_DIR=str(self.data), STATE_DB=str(self.data/"state.db"))
        p.start()
        self.addCleanup(p.stop)
        self.fields={
            "account_id":"synthetic-owner","root_id":"synthetic-root",
            "cookie":"synthetic-cookie","access_token":"synthetic-access",
        }

    def save(self, revision=0, **extra):
        return drive_settings.update("p115",{
            "revision":revision,"enabled":True,"values":self.fields,**extra})

    def test_read_defaults_creates_nothing_and_all_drives_disabled(self):
        result=drive_settings.public_view()
        self.assertEqual(result["revision"],0)
        self.assertFalse(any(item["enabled"] for item in result["drives"]))
        self.assertFalse(self.data.exists())

    def test_effective_accounts_use_one_coherent_provider_catalogue(self):
        catalogue = drive_settings.providers()
        with patch.object(drive_settings, 'providers', side_effect=[catalogue,
                AssertionError('provider catalogue reread for every account field')]) as read:
            values = {row["id"]: row for row in drive_settings.public_view()["drives"]}
        self.assertEqual(set(values), set(catalogue))
        self.assertFalse(any(item['enabled'] for item in values.values()))
        self.assertEqual(read.call_count, 1)
        self.assertFalse(self.data.exists())

    def test_search_scope_and_binding_identity_read_one_account_snapshot(self):
        self.save()
        for method in (drive_settings.search_scope, lambda: drive_settings.account_key("p115")):
            with patch.object(drive_settings, "providers", wraps=drive_settings.providers) as catalogue, \
                    patch.object(drive_accounts, "read", wraps=drive_accounts.read) as read:
                self.assertEqual(len(method()), 64)
                self.assertEqual(catalogue.call_count, 1)
                self.assertEqual(read.call_count, 1)
        before = drive_settings.search_scope()
        self.assertTrue(drive_settings.rotate_secret("p115", "access_token", "synthetic-access", "rotated"))
        self.assertEqual(before, drive_settings.search_scope())
        drive_settings.update("p115", {"revision": 1, "values": {"account_id": "synthetic-new"}})
        self.assertNotEqual(before, drive_settings.search_scope())

    def test_private_cas_and_write_only_credentials(self):
        result=self.save()
        self.assertEqual(result["revision"],1)
        serialized=json.dumps(result)
        self.assertNotIn("synthetic-cookie",serialized)
        self.assertNotIn("synthetic-access",serialized)
        self.assertEqual((self.data/"drive-settings.json").stat().st_mode & 0o777,0o600)
        before=(self.data/"drive-settings.json").read_bytes()
        with self.assertRaises(drive_settings.DriveSettingsError) as error:
            self.save()
        self.assertEqual(error.exception.status,409)
        self.assertEqual((self.data/"drive-settings.json").read_bytes(),before)

    def test_rotation_is_private_cas_and_preserves_user_revision(self):
        self.save()
        self.assertTrue(drive_settings.rotate_secret("p115","access_token","synthetic-access","rotated-access"))
        self.assertFalse(drive_settings.rotate_secret("p115","access_token","synthetic-access","stale-access"))
        self.assertEqual(drive_settings.public_view()["revision"],1)
        self.assertEqual(drive_settings.effective("p115")["access_token"],"rotated-access")
        self.assertNotIn("rotated-access",json.dumps(drive_settings.public_view()))

    def test_rotation_never_persists_environment_only_credential(self):
        with patch.dict(os.environ, {"VOD_DRIVE_P115_ACCESS_TOKEN":"environment-only"}):
            self.assertFalse(drive_settings.rotate_secret("p115","access_token","environment-only","new"))
        self.assertFalse(self.data.exists())

    def test_clear_and_new_secret_cannot_be_combined(self):
        with self.assertRaises(drive_settings.DriveSettingsError):
            self.save(clear_secrets=["cookie"])

    def test_environment_cannot_bypass_root_overlap_validation(self):
        with patch.dict(os.environ,{
            "VOD_DRIVE_P115_ENABLED":"1","VOD_DRIVE_P115_ACCOUNT_ID":"owner",
            "VOD_DRIVE_P115_ROOT_ID":"7","VOD_DRIVE_P115_WRITE_MOUNT":config.QUARK_MOUNT,
            "VOD_DRIVE_P115_WRITE_ROOT":config.QUARK_VOD_ROOT,
        }):
            with self.assertRaises(drive_settings.DriveSettingsError):
                drive_settings.effective("p115")

    def test_empty_secret_keeps_old_explicit_clear_removes(self):
        self.save()
        drive_settings.update("p115",{"revision":1,"values":{"cookie":""}})
        self.assertEqual(drive_settings.effective("p115")["cookie"],"synthetic-cookie")
        result=drive_settings.update("p115",{"revision":2,"clear_secrets":["cookie"],"enabled":False})
        self.assertFalse(next(item for item in result["drives"] if item["id"]=="p115")["secrets"]["cookie"])

    def test_overlapping_quark_root_rejected(self):
        self.fields.update(write_mount=config.QUARK_MOUNT,write_root=config.QUARK_VOD_ROOT)
        with self.assertRaises(drive_settings.DriveSettingsError):
            self.save()

    def test_unknown_fields_secret_clear_and_invalid_paths_rejected(self):
        for values in ({"bogus":"x"},{"write_root":"/a/../b"},{"write_mount":"/"},
                       {"cookie":"line\nCookie: bad"}):
            self.fields.update(values)
            with self.subTest(values=list(values)),self.assertRaises(drive_settings.DriveSettingsError):
                self.save()
            self.fields={"account_id":"owner","root_id":"root","cookie":"fixture","access_token":"fixture"}
        with self.assertRaises(drive_settings.DriveSettingsError):
            self.save(clear_secrets=["account_id"])

    def test_symlink_configuration_is_never_read_or_followed(self):
        self.data.mkdir()
        outside=Path(self.tmp.name)/"outside"
        outside.write_text("{}")
        (self.data/"drive-settings.json").symlink_to(outside)
        with self.assertRaises(Exception):
            drive_settings.public_view()
        self.assertEqual(outside.read_text(),"{}")

    def test_owner_survives_token_rotation_but_rejects_account_root_and_mount_changes(self):
        settings={"enabled":True,"account_id":"one","root_id":"root","cookie":"first"}
        service=TransferService(MountedDrive(dict(settings,write_mount="/demo",play_mount="/demo")))
        row={"id":1,"pan_type":"cloud189","remote_path":"/demo/vod_fixture/video.mkv"}
        service.drive.drive_id="cloud189"
        drive_owners.bind(1,service)
        service.drive.settings["cookie"]="rotated"
        drive_owners.require(row,service)
        for key,value in (("account_id","two"),("root_id","different"),("play_mount","/other")):
            changed=TransferService(MountedDrive({**settings,"write_mount":"/demo","play_mount":"/demo",key:value}))
            changed.drive.drive_id="cloud189"
            with self.assertRaises(TransferNotReady):
                drive_owners.require(row,changed)

    def test_external_owner_requires_a_bound_registration(self):
        service = TransferService(MountedDrive({"account_id": "fixture", "root_id": "root"}))
        service.drive.drive_id = "fixture_external"
        with self.assertRaises(TransferNotReady):
            drive_owners.bind(1, service)
        self.assertFalse((self.data / "drive-owners").exists())

    def test_missing_owner_never_reinterprets_saved_native_record(self):
        service=TransferService(MountedDrive({"enabled":True,"account_id":"one","root_id":"root"}))
        with self.assertRaises(TransferNotReady):
            drive_owners.require({"id":8,"remote_path":"/demo/vod_same/a.mkv"},service)
        drive_owners.require({"pan_type":"demo"},service)

    def test_disabled_native_share_is_rejected_before_factory_http(self):
        with self.assertRaises(UnsupportedDriveError):
            TransferService.for_share("https://pan.baidu.com/s/1synthetic")

    def test_provider_grammars_and_passwords_are_isolated(self):
        urls=("https://www.alipan.com/s/same?pwd=1234","https://115.com/s/same#1234",
              "https://cloud.189.cn/t/same?accessCode=1234","https://pan.baidu.com/s/1same?pwd=1234")
        refs=[parse_share(url) for url in urls]
        self.assertEqual(len({ref.scope_key for ref in refs}),4)
        self.assertTrue(all(ref.password=="1234" for ref in refs))
        self.assertNotIn("1234",repr(refs))


class HttpTests(unittest.TestCase):
    def test_canonical_endpoint_and_validation_before_transport(self):
        transport = Mock()
        transport.request.return_value = {}
        client = DriveHttp(("Api.Example.Invalid.",), transport)
        client.request("GET", "https://API.EXAMPLE.invalid.:443/file?q=1")
        self.assertEqual(transport.request.call_args.args[1], "https://api.example.invalid/file?q=1")
        for url in ("https://api.example.invalid:0", "https://api.example.invalid:bad",
                    "https://api.example.invalid/#", "https://api.example.invalid/#x",
                    "https://api.example.invalid../", "https://@api.example.invalid",
                    "https://api.example.invalid/\n", " https://api.example.invalid",
                    "https://api.example.invalid/x y", "https://[invalid"):
            with self.assertRaises(TransferFailed):
                client.request("GET", url)
        transport.request.assert_called_once()

    def test_wire_response_limits_status_and_credentials(self):
        client = DriveHttp(("api.example.invalid",))
        with patch("httpx.Client") as factory:
            stream = factory.return_value.__enter__.return_value.stream
            response = stream.return_value.__enter__.return_value
            response.headers = {}
            for status, chunks in (
                (302, [b"{}"]), (401, [b"fixture-private"]),
                (200, [b"x" * 65536] * 129), (200, [b'{"ok":1,"ok":0}']),
                (200, [b"fixture-private"]),
            ):
                response.status_code = status
                response.iter_raw.return_value = iter(chunks)
                with self.assertRaises(TransferNotReady) as error:
                    client.request("POST", "https://api.example.invalid/?item=fixture-private")
                self.assertNotIn("fixture-private", str(error.exception))
            self.assertFalse(factory.call_args.kwargs["trust_env"])
            self.assertFalse(factory.call_args.kwargs["follow_redirects"])
            response.iter_raw.return_value = iter([b'{"ok":', b'true}'])
            self.assertEqual(client.request("GET", "https://api.example.invalid/"), {"ok": True})

    def test_host_redirect_and_bad_port_rejected_before_credentials_sent(self):
        transport=Mock()
        client=DriveHttp(("api.example.invalid",),transport)
        for url in ("https://evil.invalid/a","http://api.example.invalid/a",
                    "https://api.example.invalid:444/a","https://owner@api.example.invalid/a"):
            with self.assertRaises(Exception):
                client.request("POST",url,headers={"Authorization":"synthetic-private"})
        transport.request.assert_not_called()

    def test_unknown_mutating_request_is_never_retried_or_leaked(self):
        transport=Mock()
        transport.request.side_effect=TimeoutError("synthetic-private")
        client=DriveHttp(("api.example.invalid",),transport)
        with self.assertRaises(TransferNotReady) as error:
            client.request("POST","https://api.example.invalid/save")
        self.assertNotIn("synthetic-private",str(error.exception))
        self.assertEqual(transport.request.call_count,1)

    def test_text_transport_preserves_bounded_html_and_sanitizes_errors(self):
        transport=Mock()
        transport.request_text.return_value="<html>fixture</html>"
        client=DriveHttp(("api.example.invalid",),transport)
        self.assertEqual(client.request_text("GET","https://api.example.invalid/share"),"<html>fixture</html>")
        transport.request_text.return_value="x"*(8*1024**2+1)
        with self.assertRaises(TransferNotReady):
            client.request_text("GET","https://api.example.invalid/share")


if __name__=="__main__":
    unittest.main()
