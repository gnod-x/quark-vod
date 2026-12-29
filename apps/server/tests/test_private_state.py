"""Offline file-boundary regressions, including process contention and late errors."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

_BOOT = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_BOOT.cleanup)
os.environ.update(VOD_BASE_DIR=_BOOT.name, VOD_DATA_DIR=_BOOT.name + "/data")

from quark_vod.infrastructure.config import config, runtime_document, runtime_settings
from quark_vod.infrastructure.storage import private, subtitle_intents
from quark_vod.domain.identity import Work


class PrivateStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "state.json"
        data = patch.object(config, "DATA_DIR", str(self.root))
        data.start()
        self.addCleanup(data.stop)

    def test_missing_is_distinct_from_untrusted_directory_or_file(self):
        missing = self.root / "never" / "created"
        with private.directory(missing) as directory:
            self.assertIsNone(directory)
        self.assertFalse(missing.parent.exists())
        link = self.root / "link"
        link.symlink_to(missing, target_is_directory=True)
        for create in (False, True):
            with self.assertRaises(private.StateError):
                private.open_directory(link / "child", create=create)
        self.assertFalse(missing.parent.exists())
        with private.directory(self.root) as directory:
            self.assertIsNone(private.read_bytes(directory, self.path.name, 64))
            for name in ("", ".", "..", "nested/file", "../state", "/absolute", "a\x00"):
                with self.subTest(name=name), self.assertRaises(private.StateError):
                    private.write_bytes(directory, name, b"unsafe", 64)
        with self.assertRaises(private.StateError):
            private.read_bytes(None, "state.json", 64)

    def test_reject_symlink_hardlink_permissions_and_non_regular_on_read_write_remove(self):
        original = self.root / "preserved"
        original.write_bytes(b"private")
        original.chmod(0o600)
        for kind in ("symlink", "hardlink", "permissions", "fifo"):
            if kind == "symlink":
                self.path.symlink_to(original)
            elif kind == "hardlink":
                self.path.hardlink_to(original)
            elif kind == "permissions":
                self.path.write_bytes(b"preserved")
                self.path.chmod(0o644)
            else:
                os.mkfifo(self.path, 0o600)
            before = self.path.lstat()
            with self.subTest(kind=kind), private.directory(self.root) as directory:
                with self.assertRaises(private.StateError):
                    private.read_bytes(directory, self.path.name, 64)
                with self.assertRaises(private.StateError):
                    private.write_bytes(directory, self.path.name, b"replacement", 64)
                with self.assertRaises(private.StateError):
                    private.remove(directory, self.path.name)
                self.assertEqual(before.st_ino, self.path.lstat().st_ino)
                self.assertEqual(original.read_bytes(), b"private")
            self.path.unlink()

    def test_strict_json_and_revision_bounds(self):
        for raw in (
            b"null",
            b"[]",
            b'{"bad":"\\ud800"}',
            b'{"a":{"b":1,"b":2}}',
            b'{"a":-Infinity}',
            b'{"a":NaN}',
            b'{"a":1e999}',
            b"\xff",
            b"{" * 2000,
        ):
            with self.assertRaises(private.StateError) as caught:
                private.parse_json(raw, 4096)
            self.assertEqual(str(caught.exception), "private state unavailable")
        self.assertEqual(private.parse_json(b'[{"number":1.5}]', 64, kind=list), [{"number": 1.5}])
        for value in (True, False, -1, 1.0, "0", 2**53 - 1):
            self.assertFalse(private.revision_valid(value))
        self.assertTrue(private.revision_valid(2**53 - 2))

    def test_write_and_read_use_same_budget_and_never_truncate(self):
        with private.locked(self.root) as directory:
            private.write_bytes(directory, self.path.name, b"{}\n", 3)
            before = self.path.stat()
            self.assertEqual(stat.S_IMODE(before.st_mode), 0o600)
            with self.assertRaises(private.TooLarge):
                private.read_json(directory, self.path.name, 2)
            with self.assertRaises(private.TooLarge):
                private.write_json(directory, self.path.name, {"a": "中文"}, 10)
            for doc in (None, {"number": float("nan")}, {"text": "\ud800"}):
                with self.assertRaises(private.StateError):
                    private.write_json(directory, self.path.name, doc, 1024)
            self.assertEqual(self.path.stat().st_ino, before.st_ino)
            self.assertEqual(self.path.read_bytes(), b"{}\n")

    def test_temporary_name_collision_and_destination_change_preserve_foreign_files(self):
        foreign = self.root / ".qv-fixed"
        foreign.write_bytes(b"keep")
        with private.directory(self.root) as directory:
            with patch.object(private.secrets, "token_hex", return_value="fixed"):
                with self.assertRaises(private.StateError):
                    private.write_bytes(directory, self.path.name, b"mine", 16)
            self.assertEqual(foreign.read_bytes(), b"keep")
            self.assertFalse(self.path.exists())
            original = os.fsync

            def replace_during_flush(fd):
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    self.path.write_bytes(b"changed")
                    self.path.chmod(0o600)
                original(fd)

            with patch.object(os, "fsync", side_effect=replace_during_flush):
                with self.assertRaises(private.StateError):
                    private.write_bytes(directory, self.path.name, b"mine", 16)
            self.assertEqual(self.path.read_bytes(), b"changed")
            self.assertEqual(set(self.root.iterdir()), {self.path, foreign})

    def test_cleanup_failure_does_not_mask_failed_publication(self):
        with private.directory(self.root) as directory:
            private.write_bytes(directory, self.path.name, b"old", 16)
            for failure in ("stat", "unlink"):
                primary = OSError("synthetic replace failure")
                original_stat = private._stat

                def fail_cleanup_stat(parent, name):
                    if replace.called:
                        raise private.StateError()
                    return original_stat(parent, name)

                with self.subTest(failure=failure), patch.object(os, "replace", side_effect=primary) as replace:
                    cleanup = (
                        patch.object(private, "_stat", side_effect=fail_cleanup_stat)
                        if failure == "stat"
                        else patch.object(os, "unlink", side_effect=OSError("synthetic cleanup failure"))
                    )
                    with cleanup, self.assertRaises(private.StateError) as caught:
                        private.write_bytes(directory, self.path.name, b"new", 16)
                    self.assertIs(caught.exception.__context__, primary)
                    self.assertTrue(caught.exception.__suppress_context__)
                    self.assertEqual(str(caught.exception), "private state unavailable")
                    self.assertEqual(self.path.read_bytes(), b"old")

    def test_fsync_failure_before_and_after_rename(self):
        with private.directory(self.root) as directory:
            private.write_json(directory, self.path.name, {"revision": 1}, 80)
            original = os.fsync
            for late, revision in ((False, 1), (True, 2)):

                def fail(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode) == late:
                        raise OSError("synthetic disk failure")
                    original(fd)

                with patch.object(os, "fsync", side_effect=fail):
                    with self.assertRaises(private.StateError):
                        private.write_json(directory, self.path.name, {"revision": 2}, 80)
                self.assertEqual(private.read_json(directory, self.path.name, 80), {"revision": revision})
                self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_nonfinite_or_negative_lock_timeout_never_opens_a_lock(self):
        for invalid in (True, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError), private.locked(self.root, timeout=invalid):
                self.fail("invalid timeout")
        self.assertFalse((self.root / private.CONTROL_LOCK).exists())

    def test_distinct_process_cannot_edit_until_stable_lock_released(self):
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from quark_vod.infrastructure.storage import private
try:
    with private.locked(sys.argv[2], timeout=0.05):
        sys.exit(0)
except private.LockBusy:
    sys.exit(17)
"""
        command = [
            sys.executable,
            "-BI",
            "-c",
            script,
            str(Path(private.__file__).parents[3]),
            str(self.root),
        ]
        with private.locked(self.root) as directory:
            lock = self.root / "runtime-settings.lock"
            before = lock.stat()
            private.write_json(directory, self.path.name, {"v": 1}, 80)
            self.assertEqual(subprocess.run(command, timeout=5).returncode, 17)
            private.write_json(directory, self.path.name, {"v": 2}, 80)
        self.assertEqual(subprocess.run(command, timeout=5).returncode, 0)
        self.assertEqual(before.st_ino, lock.stat().st_ino)
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o600)

    def test_lock_replaced_while_waiting_is_rejected_before_edit(self):
        original = private.fcntl.flock

        def swap(fd, operation):
            target = self.root / private.CONTROL_LOCK
            target.rename(self.root / "lost")
            target.touch(mode=0o600)
            original(fd, operation)

        with patch.object(private.fcntl, "flock", side_effect=swap):
            with self.assertRaises(private.StateError), private.locked(self.root):
                self.fail("admitted under an obsolete lock")

    def test_untrusted_runtime_never_becomes_environment_defaults(self):
        target = self.root / runtime_document.SETTINGS_FILE
        target.write_bytes(b'{"revision":1,"revision":2}')
        target.chmod(0o600)
        before = target.read_bytes()
        with self.assertRaises(runtime_document.RuntimeSettingsError):
            config.apply_runtime_settings()
        with self.assertRaises(runtime_document.RuntimeSettingsError):
            runtime_settings.save_settings({"revision": 0})
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(config.get_tmdb_api_key(), "")

    def test_invalid_cookie_file_neither_falls_back_nor_overwrites_an_unknown_file(self):
        self.path.write_bytes(b"untrusted")
        self.path.chmod(0o644)
        with (
            patch.object(config, "COOKIE_OVERRIDE_FILE", str(self.path)),
            patch.dict(os.environ, {"QUARK_COOKIE": "synthetic"}),
        ):
            with self.assertRaises(ValueError):
                config.get_quark_cookie()
            for value in ("update", ""):
                with self.assertRaises(OSError):
                    config.set_quark_cookie(value)
        self.assertEqual(self.path.read_bytes(), b"untrusted")

    def test_oauth_cannot_poison_the_next_read_at_revision_limit(self):
        value = runtime_settings.snapshot()
        value.pop("source")
        value["revision"] = 2**53 - 2
        target = self.root / runtime_document.SETTINGS_FILE
        target.write_text(json.dumps(value))
        target.chmod(0o600)
        before = target.read_bytes()
        with self.assertRaises(runtime_document.RuntimeSettingsError):
            runtime_settings.save_official_oauth(access_token="synthetic", refresh_token="synthetic")
        with self.assertRaises(runtime_document.RuntimeSettingsError):
            runtime_settings.clear_official_oauth()
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(runtime_settings.snapshot()["revision"], value["revision"])

    def test_subtitle_stale_or_missing_document_cannot_be_resurrected(self):
        work = Work("剧集", "样例 (2026)", 1, 1)
        source = {"fid": "sub", "file_name": "s.srt", "size": 100}
        self.assertTrue(subtitle_intents.enqueue(work, 7, source, {}, "synthetic", "slot"))
        with private.directory(subtitle_intents.root()) as directory:
            first = subtitle_intents.Intent.load(directory, 7, "sub")
            second = first.submitting()
            with self.assertRaises(private.StateError):
                first.defer(0)
            with self.assertRaises(private.StateError):
                second.submitting()
            current = second.accepted("known")
            with self.assertRaises(private.StateError):
                current.rejected()
            self.assertEqual(subtitle_intents.Intent.load(directory, 7, "sub").state["task_id"], "known")
            saved = current.saved("target")
            saved.complete()
            with self.assertRaises(private.StateError):
                saved.defer(100)
            self.assertIsNone(subtitle_intents.Intent.load(directory, 7, "sub"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
