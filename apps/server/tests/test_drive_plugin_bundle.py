"""Trusted plugin bundle discovery/loading uses synthetic files, never a network."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod import drive_common, drive_protocol, drives, plugin_api, transfer_runtime
from quark_vod.domain import transfer_errors
from quark_vod.engine.drives import drive_owners, drive_plugin_bundle as plugins, drive_plugins, drive_settings
from quark_vod.engine.drives.drive_common import MountedDrive
from quark_vod.engine.drives.drive_protocol import LeasedOperations
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.drives import runtime
from quark_vod.infrastructure.drives.manifest import PluginBundleError
from quark_vod.infrastructure.storage import private

MANIFEST = {
    "schema": 1, "api_version": 1, "id": "fixture_pan", "name": "合成网盘",
    "version": "1.2.3", "share_hosts": ["share.fixture.invalid"],
    "api_hosts": ["api.fixture.invalid"], "share_prefix": "/s/",
    "entry": "adapter:FixtureDrive", "fields": {
        "cookie": {"label": "授权 Cookie", "secret": True, "help": "仅合成凭据"},
        "region": {"label": "区域", "secret": False, "help": ""},
    },
    "capabilities": ["inspect", "save", "resume", "playback", "remove"],
}
# Both adapter strings and their digests are pinned to v4.0.0:tests/test_drive_plugin_bundle.py.
SOURCE = '''from quark_vod.drive_common import MountedDrive

class FixtureDrive(MountedDrive):
    drive_id = "fixture_pan"
    hosts = ("api.fixture.invalid",)
    credential_fields = ("cookie",)

    def __init__(self, *args, **kwargs):
        raise RuntimeError("loader must never construct the driver")

    def check_write_ready(self):
        return None

    def resolve_share(self, share_url, *, account="scout"):
        return "session", "share", []

    def list_share_children(self, token, share_id, parent):
        return []

    def prepare_save(self, share_url, token, share_id, selected):
        return token, share_id, selected

    def check_capacity(self, need_bytes=0):
        return True, 1000

    def list_folder(self, object_id):
        return []

    def create_folder(self, parent_id, name):
        return "folder"

    def submit_save(self, token, share_id, selected, destination_id):
        return "task"

    def wait_task(self, task_id):
        return None

    def rename_file(self, object_id, name):
        return True

    def remove_file(self, object_id, parent_id):
        return True
'''


class PluginBundleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="vod-drive-plugin-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "plugins"
        self.root.mkdir(mode=0o700)
        self.environ = patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": str(self.root)})
        self.environ.start()
        self.addCleanup(self.environ.stop)
        self.addCleanup(self.forget_all)

    @staticmethod
    def forget_all():
        with plugins._LOCK:
            for key in list(plugins._CACHE):
                plugins._drop(key)

    def bundle(self, name="fixture", manifest=None, source=SOURCE):
        directory = self.root / name
        directory.mkdir(mode=0o700)
        (directory / "manifest.json").write_text(
            json.dumps(manifest if manifest is not None else MANIFEST, ensure_ascii=False),
            encoding="utf-8")
        (directory / "adapter.py").write_text(source, encoding="utf-8")
        for path in directory.iterdir():
            path.chmod(0o600)
        return directory

    def assert_invalid(self, operation, *args, **kwargs):
        with self.assertRaises(PluginBundleError) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.code, "drive_plugin_invalid")
        self.assertEqual(caught.exception.status, 400)
        self.assertNotIn(str(self.base), str(caught.exception))
        self.assertNotIn("synthetic-private", str(caught.exception))
        return caught.exception

    def test_missing_default_directory_is_read_only_empty_catalog(self):
        path = self.base / "default"
        with patch.dict(os.environ, {}, clear=True), patch.object(config, "BASE_DIR", str(path)):
            self.assertEqual(plugins.scan(), {"candidates": [], "errors": []})
        self.assertFalse(path.exists())
        self.assert_invalid(plugins.read_bundle, "absent")

    def test_v400_full_bundle_loads_with_original_digest(self):
        directory = self.bundle()
        candidate, = plugins.scan()["candidates"]
        self.assertEqual(candidate["digest"], "bad9fc9f7e7b706b771f5590e50675e980d56e0d3043b1123667e861a86ac3d0")
        self.assertTrue(issubclass(plugins.load_class(candidate), MountedDrive))
        self.assertEqual((directory / "adapter.py").read_bytes(), SOURCE.encode())

    def test_legacy_symbols_are_the_same_classes_and_functions(self):
        # Pin the old import surface independently of today's __all__ declarations.
        legacy = {
            drive_common: ("DriveHttp", "DrivePaths", "LeasedOperations", "MountedDrive", "TransferFailed",
                           "TransferNotReady", "complete_page", "safe_name"),
            drive_protocol: ("Drive", "DrivePaths", "LeasedOperations"),
            drives: ("Drive", "DriveError", "DrivePaths", "ShareRef", "UnsupportedDriveError", "parse_share"),
            transfer_runtime: ("ConfirmedNonVideo", "SaveRejected", "TransferFailed", "TransferNeedsReview",
                               "TransferNotReady", "TransferTaskFailed"),
        }
        legacy_only = {"LeasedOperations": LeasedOperations, "ConfirmedNonVideo": transfer_errors.ConfirmedNonVideo}
        for module, names in legacy.items():
            self.assertCountEqual(module.__all__, names)
            for name in names:
                expected = legacy_only[name] if name in legacy_only else getattr(plugin_api, name)
                self.assertIs(getattr(module, name), expected)

    def test_public_api_runs_adapter_and_preserves_signature_validation(self):
        manifest = dict(MANIFEST, capabilities=["inspect"])
        source = '''from quark_vod.plugin_api import MountedDrive, parse_share, safe_name

class FixtureDrive(MountedDrive):
    drive_id = "fixture_pan"
    hosts = ("api.fixture.invalid",)
    credential_fields = ("cookie",)

    def resolve_share(self, share_url, *, account="scout"):
        ref = parse_share(share_url)
        assert safe_name(ref.share_id)
        return "session", ref.share_id, []

    def list_share_children(self, token, share_id, parent):
        return []
'''
        directory = self.bundle(manifest=manifest, source=source)
        with patch.object(config, "DATA_DIR", str(self.base / "data")):
            candidate, = plugins.scan()["candidates"]
            adapter = plugins.load_class(candidate)
            self.assertTrue(issubclass(adapter, plugin_api.MountedDrive))
            self.assertEqual(adapter(settings={}).resolve_share("https://pan.quark.cn/s/test"),
                             ("session", "test", []))
        (directory / "adapter.py").write_text(source.replace("*, account=", "*, other="))
        self.assert_invalid(plugins.load_class, plugins.read_bundle("fixture"))

    def test_scan_is_static_and_digest_uses_canonical_manifest_and_exact_code(self):
        marker = self.base / "executed"
        source = 'from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text("ran")\n' + SOURCE
        directory = self.bundle(source=source)
        scanned = plugins.scan()
        self.assertFalse(scanned["errors"])
        self.assertFalse(marker.exists())
        candidate = scanned["candidates"][0]
        self.assertEqual(set(candidate), {"bundle", "manifest", "digest"})
        canonical = json.dumps(MANIFEST, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")).encode()
        self.assertEqual(candidate["digest"], hashlib.sha256(canonical + source.encode()).hexdigest())
        self.assertEqual(plugins.read_bundle("fixture"), candidate)
        (directory / "manifest.json").write_text(json.dumps(MANIFEST, ensure_ascii=False, indent=4))
        self.assertEqual(plugins.read_bundle("fixture")["digest"], candidate["digest"])
        adapter = plugins.load_class({"bundle": "fixture", "digest": candidate["digest"]})
        self.assertTrue(marker.exists())
        self.assertTrue(issubclass(adapter, MountedDrive))
        self.assertEqual(adapter.drive_id, MANIFEST["id"])

    def test_scan_reports_individual_errors_without_executing_valid_or_bad_code(self):
        self.bundle("valid")
        broken = self.bundle("broken")
        (broken / "manifest.json").write_text('{"synthetic-private": invalid}')
        (self.root / "unsafe\nsynthetic-private").mkdir(mode=0o700)
        result = plugins.scan()
        self.assertEqual([item["bundle"] for item in result["candidates"]], ["valid"])
        self.assertEqual(len(result["errors"]), 2)
        self.assertNotIn("synthetic-private", json.dumps(result["errors"]))
        self.assertNotIn(str(self.base), json.dumps(result["errors"]))
        self.assertTrue(all(set(item) == {"bundle", "error"} for item in result["errors"]))

    def test_bundle_paths_cannot_traverse_or_target_arbitrary_files(self):
        self.bundle()
        for value in (None, 1, {}, "", ".", "..", "../fixture", "/fixture", "fixture/child",
                      "fixture\\child", "fixture\x00", "CAPS", "a" * 65):
            with self.subTest(value=repr(value)):
                self.assert_invalid(plugins.read_bundle, value)

    def test_empty_directory_setting_uses_the_default_without_creating_it(self):
        base = self.base / "empty-setting-default"
        with patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": ""}), \
             patch.object(config, "BASE_DIR", str(base)):
            self.assertEqual(plugins._root_path(), str(base / "drive-plugins"))
            self.assertEqual(plugins.scan(), {"candidates": [], "errors": []})
            self.assertFalse(base.exists())
            self.assert_invalid(plugins.read_bundle, "fixture")

    def test_root_requires_absolute_canonical_path_and_never_creates_it(self):
        for value in ("relative/plugins", "/", str(self.root) + "/../plugins",
                      str(self.root) + "//child", str(self.root) + "\\child"):
            with self.subTest(value=value), patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": value}):
                result = plugins.scan()
                self.assertFalse(result["candidates"])
                self.assertEqual(len(result["errors"]), 1)
                self.assert_invalid(plugins.read_bundle, "fixture")

    def test_symlink_root_bundle_files_and_ancestor_are_rejected(self):
        directory = self.bundle()
        original = self.root
        for path in (directory / "manifest.json", directory / "adapter.py"):
            contents = path.read_bytes()
            target = self.base / (path.name + ".target")
            target.write_bytes(contents)
            target.chmod(0o600)
            path.unlink()
            path.symlink_to(target)
            self.assert_invalid(plugins.read_bundle, "fixture")
            path.unlink()
            path.write_bytes(contents)
            path.chmod(0o600)
        (self.root / "linked").symlink_to(directory, target_is_directory=True)
        self.assert_invalid(plugins.read_bundle, "linked")
        self.root = self.base / "root-link"
        self.root.symlink_to(original, target_is_directory=True)
        with patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": str(self.root)}):
            self.assert_invalid(plugins.read_bundle, "fixture")
        ancestor = self.base / "parent-link"
        ancestor.symlink_to(self.base, target_is_directory=True)
        with patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": str(ancestor / "plugins")}):
            self.assert_invalid(plugins.read_bundle, "fixture")

    def test_writable_roots_ancestors_bundles_or_files_are_rejected(self):
        directory = self.bundle()
        for path in (self.base, self.root, directory, directory / "manifest.json", directory / "adapter.py"):
            original = stat.S_IMODE(path.stat().st_mode)
            for mode in (original | 0o020, original | 0o002):
                with self.subTest(path=path.name, mode=oct(mode)):
                    path.chmod(mode)
                    try:
                        self.assert_invalid(plugins.read_bundle, "fixture")
                    finally:
                        path.chmod(original)

    def test_file_and_directory_owner_checks_allow_only_root_or_service(self):
        directory = self.bundle()
        for path, is_directory in ((directory, True), (directory / "adapter.py", False)):
            values = list(path.stat())
            values[4] = os.geteuid() + 1000
            with self.subTest(directory=is_directory):
                self.assert_invalid(plugins._security, os.stat_result(values), directory=is_directory)

    def test_special_files_and_hard_links_are_not_read(self):
        directory = self.bundle()
        adapter = directory / "adapter.py"
        contents = adapter.read_bytes()
        alias = self.base / "hardlink"
        os.link(adapter, alias)
        self.assert_invalid(plugins.read_bundle, "fixture")
        alias.unlink()
        adapter.unlink()
        os.mkfifo(adapter, 0o600)
        self.assert_invalid(plugins.read_bundle, "fixture")
        adapter.unlink()
        adapter.mkdir(mode=0o700)
        self.assert_invalid(plugins.read_bundle, "fixture")
        adapter.rmdir()
        adapter.write_bytes(contents)
        adapter.chmod(0o600)
        self.assertEqual(plugins.read_bundle("fixture")["manifest"]["id"], "fixture_pan")

    def test_package_format_rejects_extra_files_and_multifile_modules(self):
        directory = self.bundle()
        for name in ("helper.py", "__init__.py", "notes.txt", "__pycache__"):
            path = directory / name
            path.write_text("synthetic-private")
            self.assert_invalid(plugins.read_bundle, "fixture")
            path.unlink()

    def test_bounded_scan_rejects_more_than_sixty_four_entries(self):
        self.assertEqual(plugins.MAX_BUNDLES, 64)
        for index in range(plugins.MAX_BUNDLES + 1):
            (self.root / ("bundle" + str(index))).mkdir(mode=0o700)
        result = plugins.scan()
        self.assertFalse(result["candidates"])
        self.assertEqual(len(result["errors"]), 1)

    def test_file_limits_and_ast_budget_are_enforced(self):
        directory = self.bundle()
        manifest_path = directory / "manifest.json"
        code_path = directory / "adapter.py"
        original_manifest = manifest_path.read_bytes()
        original_code = code_path.read_bytes()
        manifest_path.write_bytes(b" " * (plugins.MAX_MANIFEST_BYTES + 1))
        self.assert_invalid(plugins.read_bundle, "fixture")
        manifest_path.write_bytes(original_manifest)
        code_path.write_bytes(b"#" * (plugins.MAX_CODE_BYTES + 1))
        self.assert_invalid(plugins.read_bundle, "fixture")
        code_path.write_bytes(original_code)
        with patch.object(plugins, "_MAX_AST_NODES", 5):
            self.assert_invalid(plugins.read_bundle, "fixture")

    def test_duplicate_json_keys_nan_invalid_utf8_and_nested_documents_are_rejected(self):
        directory = self.bundle()
        path = directory / "manifest.json"
        documents = [
            b'{"schema":1,"schema":1}',
            b'{"fields":{"cookie":{"label":"a","secret":true,"secret":false,"help":""}}}',
            b'{"schema":NaN}', b'[]', b'\xff', b'[' * 1100 + b']' * 1100,
        ]
        for raw in documents:
            with self.subTest(raw=raw[:60]):
                path.write_bytes(raw)
                self.assert_invalid(plugins.read_bundle, "fixture")

    def test_manifest_schema_version_entry_fields_and_capabilities_are_strict(self):
        directory = self.bundle()
        changes = [
            {"schema": True}, {"schema": 2}, {"api_version": True}, {"api_version": 2},
            {"unknown": "value"}, {"id": "x"}, {"id": "../evil"},
            {"name": "synthetic-private\nlabel"}, {"name": ""},
            {"share_prefix": "/"}, {"share_prefix": "/s/../"},
            {"entry": "os:system"}, {"entry": "adapter:FixtureDrive.child"},
            {"entry": "adapter:class"}, {"name": "hidden\u200blabel"},
            {"api_hosts": ["plugin.123"]},
            {"fields": {"account_id": {"label": "reserved", "secret": False, "help": ""}}},
            {"fields": {"cookie": {"label": "credential", "secret": False, "help": ""}}},
            {"entry": "adapter:__dict__"},
            {"capabilities": []}, {"capabilities": ["upload"]},
            {"capabilities": ["save", "save"]}, {"capabilities": "save"},
            {"fields": []}, {"fields": {"Cookie": {}}},
            {"fields": {"enabled": {"label": "enabled", "secret": False, "help": ""}}},
            {"fields": {"cookie": {"label": "cookie", "secret": 1, "help": ""}}},
            {"fields": {"cookie": {"label": "cookie", "secret": True, "help": "", "default": "x"}}},
            {"pansou_type": "http://untrusted"},
        ]
        changes.extend({"version": value} for value in (
            "1", "1.2", "v1.2.3", "01.2.3", "1.02.3", "1.2.03", "1.2.3-dev", "1.2.3+build", "1.2.3\n"))
        changes.extend({"id": value} for value in ("quark", "alipan", "p115", "cloud189", "baidu"))
        for changed in changes:
            with self.subTest(changed=changed):
                value = deepcopy(MANIFEST)
                value.update(changed)
                (directory / "manifest.json").write_text(json.dumps(value))
                self.assert_invalid(plugins.read_bundle, "fixture")
        value = deepcopy(MANIFEST)
        value.update(version="0.0.0", share_prefix="/t/", pansou_type="fixture")
        (directory / "manifest.json").write_text(json.dumps(value))
        self.assertEqual(plugins.read_bundle("fixture")["manifest"]["version"], "0.0.0")

    def test_hosts_reject_origins_ips_wildcards_and_builtin_shadowing(self):
        directory = self.bundle()
        invalid = [
            [], "api.fixture.invalid", ["https://api.fixture.invalid"],
            ["api.fixture.invalid:443"], ["API.fixture.invalid"], ["api.fixture.invalid."],
            ["*.fixture.invalid"], ["127.0.0.1"], ["localhost"], ["[::1]"],
            ["-bad.fixture.invalid"], ["api..invalid"], ["api.fixture.invalid"] * 2,
            ["pan.quark.cn"], ["child.pan.quark.cn"], ["quark.cn"], ["www.alipan.com"],
            ["aliyundrive.com"], ["115.com"], ["cloud.189.cn"], ["pan.baidu.com"],
            ["yun.baidu.com"], ["child.yun.baidu.com"],
        ]
        for key in ("api_hosts", "share_hosts"):
            for hosts in invalid:
                with self.subTest(key=key, hosts=hosts):
                    value = deepcopy(MANIFEST)
                    value[key] = hosts
                    (directory / "manifest.json").write_text(json.dumps(value))
                    self.assert_invalid(plugins.read_bundle, "fixture")

    def test_python_syntax_utf8_and_relative_imports_are_static_format_errors(self):
        directory = self.bundle()
        for raw in (b"def incomplete(", b"\xff", b"from .helper import value\n" + SOURCE.encode(),
                    b"from .. import value\n" + SOURCE.encode()):
            with self.subTest(raw=raw[:40]):
                (directory / "adapter.py").write_bytes(raw)
                self.assert_invalid(plugins.read_bundle, "fixture")


    def test_semantic_errors_fail_during_discovery_and_async_generators_fail_on_load(self):
        directory = self.bundle(source="return 1\n")
        self.assert_invalid(plugins.read_bundle, "fixture")
        source = SOURCE.replace("def list_share_children", "async def list_share_children")
        source = source.replace("        return []", "        yield []")
        (directory / "adapter.py").write_text(source)
        self.assert_invalid(plugins.load_class, plugins.read_bundle("fixture"))
        self.assertFalse(plugins._CACHE)

    def test_root_name_and_digest_rechecked_before_publication(self):
        self.bundle()
        original = plugins._read_at
        def moved(root, bundle):
            item = original(root, bundle)
            self.root.rename(self.base / "previous")
            self.root.mkdir(mode=0o700)
            return item

        with patch.object(plugins, "_read_at", side_effect=moved):
            self.assert_invalid(plugins.read_bundle, "fixture")
        directory = self.bundle()
        candidate = plugins.read_bundle("fixture")
        validate = plugins._validate_class
        def changed(module, manifest):
            adapter = validate(module, manifest)
            (directory / "adapter.py").write_text(SOURCE + "\nVERSION = 2\n")
            return adapter

        with patch.object(plugins, "_validate_class", side_effect=changed):
            self.assert_invalid(plugins.load_class, candidate)
        self.assertFalse(plugins._CACHE)
        self.assertFalse(any(candidate["digest"] in key for key in sys.modules))

    def test_constructor_contract_is_checked_without_instantiating(self):
        original = "def __init__(self, *args, **kwargs):"
        for index, signature in enumerate((
                "def __init__(self):",
                "def __init__(self, required, *, openlist_client=None):",
                "def __init__(self, openlist_client, /):")):
            with self.subTest(signature=signature):
                name = "constructor-" + str(index)
                self.bundle(name, source=SOURCE.replace(original, signature))
                self.assert_invalid(plugins.load_class, plugins.read_bundle(name))
        self.bundle("constructor-valid", source=SOURCE.replace(
            original, "def __init__(self, *, openlist_client=None):"))
        self.assertTrue(issubclass(
            plugins.load_class(plugins.read_bundle("constructor-valid")), MountedDrive))

    def test_class_load_is_namespaced_cached_and_never_instantiated_or_bytecompiled(self):
        directory = self.bundle()
        candidate = plugins.read_bundle("fixture")
        original_path = list(sys.path)
        before = list(directory.iterdir())
        adapter = plugins.load_class(candidate)
        self.assertEqual(sys.path, original_path)
        self.assertEqual(list(directory.iterdir()), before)
        self.assertFalse((directory / "__pycache__").exists())
        self.assertIn(candidate["digest"], adapter.__module__)
        self.assertIn(adapter.__module__, sys.modules)
        self.assertIs(plugins.load_class(candidate), adapter)
        self.assertIs(plugins.load_class({key: candidate[key] for key in ("bundle", "digest")}), adapter)
        module_name = adapter.__module__
        plugins.forget("fixture_pan")
        self.assertNotIn(module_name, sys.modules)
        self.assertEqual(adapter.drive_id, "fixture_pan")  # Existing references survive forget.
        self.assertIsNot(plugins.load_class(candidate), adapter)

    def test_cas_rechecks_disk_code_manifest_and_permissions_even_on_cache_hit(self):
        directory = self.bundle()
        candidate = plugins.read_bundle("fixture")
        loaded = plugins.load_class(candidate)
        code_path = directory / "adapter.py"
        original = code_path.read_bytes()
        code_path.write_bytes(original + b"\nCHANGED = True\n")
        self.assert_invalid(plugins.load_class, candidate)
        code_path.write_bytes(original)
        self.assertIs(plugins.load_class(candidate), loaded)
        code_path.chmod(0o666)
        self.assert_invalid(plugins.load_class, candidate)
        code_path.chmod(0o600)
        manifest = deepcopy(MANIFEST)
        manifest["version"] = "2.0.0"
        (directory / "manifest.json").write_text(json.dumps(manifest))
        self.assert_invalid(plugins.load_class, candidate)
        replacement = plugins.load_class(plugins.read_bundle("fixture"))
        self.assertIsNot(replacement, loaded)
        self.assertNotEqual(replacement.__module__, loaded.__module__)

    def test_requested_digest_metadata_and_input_shape_are_not_trusted(self):
        self.bundle()
        candidate = plugins.read_bundle("fixture")
        for value in (None, {}, {"bundle": "fixture", "digest": "0" * 64},
                      dict(candidate, digest="ABC"), dict(candidate, code=SOURCE),
                      dict(candidate, manifest={"id": "forged"})):
            with self.subTest(value=repr(value)[:80]):
                self.assert_invalid(plugins.load_class, value)
        self.assertFalse(plugins._CACHE)

    def test_disk_replacement_during_read_is_not_loaded(self):
        directory = self.bundle()
        original = plugins._read_file
        marker = self.base / "executed"
        source = 'from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n' + SOURCE
        (directory / "adapter.py").write_text(source)
        def replace_after_manifest(parent, name, maximum):
            result = original(parent, name, maximum)
            if name == "adapter.py":
                manifest = deepcopy(MANIFEST)
                manifest["version"] = "2.0.0"
                (directory / "manifest.json").write_text(json.dumps(manifest))
            return result
        with patch.object(plugins, "_read_file", side_effect=replace_after_manifest):
            self.assert_invalid(plugins.read_bundle, "fixture")
        self.assertFalse(marker.exists())

    def test_load_rejects_wrong_base_id_hosts_credentials_and_missing_methods(self):
        directory = self.bundle()
        replacements = [
            SOURCE.replace("class FixtureDrive(MountedDrive):", "class FixtureDrive:"),
            SOURCE.replace('drive_id = "fixture_pan"', 'drive_id = "other_pan"'),
            SOURCE.replace('hosts = ("api.fixture.invalid",)', 'hosts = ("evil.fixture.invalid",)'),
            SOURCE.replace('credential_fields = ("cookie",)', 'credential_fields = ()'),
            SOURCE.replace('credential_fields = ("cookie",)', 'credential_fields = ("cookie", "cookie")'),
            SOURCE.replace("def submit_save(", "def missing_submit_save("),
            SOURCE.replace("def prepare_save(", "def missing_prepare_save("),
            SOURCE.replace("def check_capacity(", "def missing_check_capacity("),
            SOURCE.replace("def check_write_ready(", "def missing_check_write_ready("),
            SOURCE.replace("def list_folder(", "def missing_list_folder("),
            SOURCE.replace("def resolve_share(", "async def resolve_share("),
            SOURCE.replace("def wait_task(self, task_id):", "def wait_task(self):"),
            SOURCE.replace("def wait_task(self, task_id):\n        return None", "def wait_task(self, task_id):\n        yield None"),
        ]
        for source in replacements:
            with self.subTest(source=hashlib.sha256(source.encode()).hexdigest()[:8]):
                (directory / "adapter.py").write_text(source)
                self.assert_invalid(plugins.load_class, plugins.read_bundle("fixture"))
                self.assertFalse(plugins._CACHE)

    def test_v400_inspect_only_adapter_runs_with_original_owner_after_reload(self):
        manifest = deepcopy(MANIFEST)
        manifest["capabilities"] = ["inspect"]
        source = '''from quark_vod.drive_common import MountedDrive
class FixtureDrive(MountedDrive):
    drive_id = "fixture_pan"
    hosts = ("api.fixture.invalid",)
    credential_fields = ("cookie",)
    def resolve_share(self, share_url, *, account="scout"):
        return "session", "share", []
    def list_share_children(self, token, share_id, parent):
        return []
'''
        directory = self.bundle(manifest=manifest, source=source)
        digest = "9eafa8330501c2d57c1159d5e9ebaa283c2871dce98f3296203a548ceb2401f5"
        ident = manifest["id"]
        self.enterContext(patch.multiple(config, DATA_DIR=str(self.base / "data"),
                                         STATE_DB=str(self.base / "state.db")))
        self.enterContext(patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": str(self.root)}, clear=True))
        candidate, = plugins.scan()["candidates"]
        self.assertEqual(candidate["digest"], digest)
        self.assertFalse(plugins._CACHE)
        drive_plugins.update(ident, {"revision": 0, "action": "load", "bundle": "fixture", "digest": digest})
        drive_settings.update(ident, {"revision": 0, "enabled": True, "values": {
            "account_id": "legacy-user", "root_id": "root", "cookie": "synthetic",
        }})
        # Independently reconstruct the historical owner, never bind with today's implementation.
        row = {"id": 17, "pan_type": ident, "remote_path": "/fixture_pan/点播/vod_slot/sample.mkv"}
        owner = {
            "drive_id": ident, "implementation": digest,
            "account": hashlib.sha256(repr((ident, "legacy-user")).encode()).hexdigest(),
            "native_drive": "", "root_id": "root",
            "write_mount": "/fixture_pan", "write_root": "/fixture_pan/点播",
            "play_mount": "/fixture_pan", "play_root": "/fixture_pan/点播",
        }
        path, name = drive_owners._location(row["id"])
        with private.locked(path) as fd:
            private.write_json(fd, name, owner, 8192)
        before = (Path(path) / name).read_bytes()
        plugins.forget(ident)
        session = DriveSession.for_row(row)
        self.assertEqual(session.resolve_share("https://share.fixture.invalid/s/share"), ("session", "share", []))
        self.assertEqual(drive_owners.require(row, session), owner)
        self.assertEqual(runtime.implementation(ident), digest)
        self.assertEqual((Path(path) / name).read_bytes(), before)
        self.assertEqual((directory / "adapter.py").read_bytes(), source.encode())
        with private.locked(path) as fd:
            private.write_json(fd, name, dict(owner, implementation="0" * 64), 8192)
        with self.assertRaises(plugin_api.TransferNotReady):
            DriveSession.for_row(row)

    def test_same_class_names_from_other_ids_and_digests_remain_isolated(self):
        self.bundle()
        first = plugins.load_class(plugins.read_bundle("fixture"))
        manifest = deepcopy(MANIFEST)
        manifest["id"] = "fixture_other"
        self.bundle("other", manifest=manifest, source=SOURCE.replace("fixture_pan", "fixture_other"))
        second = plugins.load_class(plugins.read_bundle("other"))
        self.assertEqual(first.__name__, second.__name__)
        self.assertIsNot(first, second)
        self.assertNotEqual(first.__module__, second.__module__)
        plugins.forget("fixture_pan")
        self.assertNotIn(first.__module__, sys.modules)
        self.assertIn(second.__module__, sys.modules)

    def test_discovery_leaves_cross_bundle_id_and_host_conflicts_to_caller(self):
        self.bundle("first")
        self.bundle("second")
        result = plugins.scan()
        self.assertEqual(len(result["candidates"]), 2)
        self.assertFalse(result["errors"])

    def test_cache_eviction_is_bounded_and_removes_only_its_owned_modules(self):
        directory = self.bundle()
        classes = []
        with patch.object(plugins, "MAX_BUNDLES", 2):
            for version in ("1.0.0", "2.0.0", "3.0.0"):
                manifest = deepcopy(MANIFEST)
                manifest["version"] = version
                (directory / "manifest.json").write_text(json.dumps(manifest))
                classes.append(plugins.load_class(plugins.read_bundle("fixture")))
        self.assertEqual(len(plugins._CACHE), 2)
        self.assertNotIn(classes[0].__module__, sys.modules)
        self.assertIn(classes[1].__module__, sys.modules)
        self.assertIn(classes[2].__module__, sys.modules)

    def test_plugin_runtime_failures_are_sanitized_and_modules_do_not_linger(self):
        directory = self.bundle()
        for source in ('raise RuntimeError("synthetic-private")\n',
                       'raise SystemExit("synthetic-private")\n',
                       'import sys\nsys.modules[__name__] = None\n',
                       'from synthetic_missing_dependency import value\n'):
            with self.subTest(source=source):
                (directory / "adapter.py").write_text(source + SOURCE)
                candidate = plugins.read_bundle("fixture")
                before = {name for name in sys.modules if name.startswith("_quark_vod_drive_plugin_")}
                failure = self.assert_invalid(plugins.load_class, candidate)
                self.assertIsNone(failure.__cause__)
                self.assertTrue(failure.__suppress_context__)
                after = {name for name in sys.modules if name.startswith("_quark_vod_drive_plugin_")}
                self.assertEqual(after, before)
                self.assertFalse(plugins._CACHE)


if __name__ == "__main__":
    unittest.main()
