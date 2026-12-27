"""网盘身份注册表和夸克边界的离线回归。"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.engine.drives.drives import (DRIVES, DriveCapabilities, DriveDescriptor, DriveError,
                              DriveRegistry, UnsupportedDriveError, driver_for_row,
                              driver_for_share, parse_share, share_scope)
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService, TransferFailed


class DriveRegistryTests(unittest.TestCase):
    def test_same_id_on_different_drives_has_different_identity(self):
        quark = parse_share("https://pan.quark.cn/s/shared-id?pwd=1234")
        alipan = parse_share("https://www.alipan.com/s/shared-id?pwd=1234")
        self.assertNotEqual(quark.drive_id, alipan.drive_id)
        self.assertNotEqual(share_scope(quark), share_scope(alipan))
        self.assertNotEqual(quark.scope_key, alipan.scope_key)

    def test_password_is_part_of_scope_but_not_canonical_url(self):
        first = parse_share("https://pan.quark.cn/s/abc123?pwd=1111")
        second = parse_share("https://pan.quark.cn/s/abc123?pwd=2222")
        self.assertEqual(first.canonical_url, second.canonical_url)
        self.assertNotEqual(first.scope_key, second.scope_key)

    def test_disabled_native_drive_fails_closed(self):
        ref = parse_share("https://www.aliyundrive.com/s/abc123")
        self.assertEqual(ref.drive_id, "alipan")
        with self.assertRaises(UnsupportedDriveError):
            DRIVES.require(ref, "inspect")
        with self.assertRaises(UnsupportedDriveError):
            DRIVES.require_id("alipan", "save")
        with self.assertRaises(TransferFailed):
            QuarkDrive.parse_share(ref.canonical_url)

    def test_driver_factory_selects_quark_and_rejects_alipan(self):
        self.assertIsInstance(driver_for_share("https://pan.quark.cn/s/abc123"), TransferService)
        with self.assertRaises(UnsupportedDriveError):
            driver_for_share("https://www.alipan.com/s/abc123")
        with self.assertRaises(UnsupportedDriveError):
            driver_for_row({"pan_type": "alipan"})

    def test_driver_factory_uses_persisted_type_without_default_fallback(self):
        with self.assertRaises(UnsupportedDriveError):
            driver_for_row({"pan_type": "future-drive"})

    def test_quark_transfer_rejects_unsupported_share_before_creating_intent(self):
        transfer = TransferService(QuarkDrive(Mock()))
        with patch.object(transfer.drive, 'ensure_ready') as ready, \
                patch("quark_vod.infrastructure.database.db.upsert_transfer") as upsert:
            with self.assertRaises(TransferFailed):
                transfer._do_transfer("电影", "阿里测试 (2026)", 0, 0,
                                      "https://www.alipan.com/s/abc123")
        ready.assert_not_called()
        upsert.assert_not_called()

    def test_unknown_or_malformed_links_do_not_guess_a_drive(self):
        with self.assertRaises(UnsupportedDriveError):
            parse_share("https://example.com/s/abc123")
        with self.assertRaises(DriveError):
            parse_share("https://pan.quark.cn/share/abc123")


    def test_all_native_share_formats_and_password_conflicts(self):
        examples = (
            ("https://www.alipan.com/s/same#pwd=ab12", "alipan"),
            ("https://115cdn.com/s/same#ab12", "p115"),
            ("https://anxia.com/s/same?password=ab12", "p115"),
            ("https://cloud.189.cn/t/same?accessCode=ab12", "cloud189"),
            ("https://pan.baidu.com/s/1same?pwd=ab12", "baidu"),
        )
        for url, drive_id in examples:
            with self.subTest(drive_id=drive_id):
                ref = parse_share(url)
                self.assertEqual(ref.drive_id, drive_id)
                self.assertEqual(ref.password, "ab12")
                self.assertNotIn("ab12", repr(ref))
        for suffix in ("?pwd=abcd&pwd=efgh", "?pwd=abcd#pwd=efgh",
                       "?pwd=abcd&password=efgh", "?pwd=bad%20value"):
            with self.subTest(suffix=suffix), self.assertRaises(DriveError):
                parse_share("https://pan.quark.cn/s/same" + suffix)

    def test_registry_rejects_duplicate_drive_ids(self):
        registry = DriveRegistry()
        descriptor = DriveDescriptor("demo", "Demo", ("demo.example",), DriveCapabilities())
        registry.register(descriptor)
        with self.assertRaises(DriveError):
            registry.register(descriptor)


if __name__ == "__main__":
    unittest.main()
