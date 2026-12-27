"""Packaged frontend assets have a narrow, integrity-checked public boundary."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.api.admin import admin_assets


class AdminAssets(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="vod-admin-assets-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = b"export const fixture = true;\n"
        self.name = "admin-fixture-" + hashlib.sha256(self.data).hexdigest()[:12] + ".js"
        (self.root / "admin.html").write_text("<!doctype html><title>fixture</title>")
        (self.root / self.name).write_bytes(self.data)
        self.document = {"version": 1, "entry": "admin.html", "assets": [self.name]}
        self.write_manifest()
        self.patcher = patch.object(admin_assets, "STATIC_DIR", self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def write_manifest(self):
        (self.root / "admin-manifest.json").write_text(json.dumps(self.document))

    def test_page_is_uncached_and_asset_is_immutable(self):
        page = admin_assets.page_response()
        asset = admin_assets.asset_response(self.name)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(asset.status_code, 200)
        self.assertIn("immutable", asset.headers["cache-control"])
        self.assertEqual(asset.headers["x-content-type-options"], "nosniff")
        self.assertTrue(asset.media_type.startswith("application/javascript"))

    def test_only_the_manifest_allowlist_can_be_served(self):
        other = "admin-other-" + "0" * 12 + ".js"
        (self.root / other).write_text("private")
        for name in (other, "../admin.html", "admin.html", "admin-manifest.json",
                     "admin-source.js", ".env", self.name + "/../secret", "%2e%2e"):
            with self.subTest(name=name):
                self.assertEqual(admin_assets.asset_response(name).status_code, 404)

    def test_invalid_or_missing_manifest_fails_closed(self):
        for content in ("{}", "[]", '{"version": 1}', "{", " " * 16385):
            (self.root / "admin-manifest.json").write_text(content)
            self.assertEqual(admin_assets.page_response().status_code, 503)
            self.assertEqual(admin_assets.asset_response(self.name).status_code, 503)
        (self.root / "admin-manifest.json").unlink()
        self.assertEqual(admin_assets.page_response().status_code, 503)

    def test_untrusted_manifest_names_and_duplicates_fail_closed(self):
        for names in (["../secret.js"], [self.name, self.name], ["admin.html"], [3], []):
            self.document["assets"] = names
            self.write_manifest()
            self.assertEqual(admin_assets.page_response().status_code, 503)

    def test_changed_content_cannot_use_old_immutable_url(self):
        (self.root / self.name).write_text("changed")
        self.assertEqual(admin_assets.asset_response(self.name).status_code, 503)

    def test_symlink_asset_and_entry_are_rejected(self):
        for name in (self.name, "admin.html"):
            target = self.root / name
            original = target.read_bytes()
            target.unlink()
            (self.root / "secret").write_bytes(original)
            target.symlink_to(self.root / "secret")
            self.assertEqual(admin_assets.page_response().status_code, 503)
            target.unlink()
            target.write_bytes(original)

    def test_packaged_manifest_resources_and_hashes(self):
        with patch.object(admin_assets, "STATIC_DIR", Path(admin_assets.__file__).resolve().parents[2] / "static"):
            document = admin_assets.manifest()
            self.assertEqual(document["entry"], "admin.html")
            for name in document["assets"]:
                self.assertEqual(admin_assets.asset_response(name).status_code, 200)


if __name__ == "__main__":
    unittest.main()
