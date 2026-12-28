"""Offline runtime repair uses synthetic state, frozen digests and stopped locks."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
import test_drive_hotplug as fixture
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.config import config
from quark_vod.engine.drives import drive_plugins
from quark_vod.infrastructure.drives import runtime
from quark_vod.workers.maintenance import drive_runtime_maintenance as maintenance
from quark_vod.cli import main


class RuntimeMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.DriveHotplugTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.load()
        self.data = self.case.data
        self.path = self.data / "drive-runtime" / runtime.FILE

    def current(self):
        return json.loads(self.path.read_text())

    def frozen(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def apply(self, **options):
        return maintenance.rebind_locks(
            apply=True, writers_stopped=True, expected_sha256=self.frozen(), **options)

    def snapshot(self, root=None):
        root = root or self.data
        return {
            str(path.relative_to(root)): (
                path.stat().st_mode, path.stat().st_mtime_ns,
                path.read_bytes() if path.is_file() else None,
            ) for path in root.rglob("*")
        }

    def assert_error(self, code, function, *args, **kwargs):
        with self.assertRaises(maintenance.RuntimeMaintenanceError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn("synthetic-private-cookie", str(caught.exception))
        self.assertNotIn(str(self.data), str(caught.exception))

    def test_dry_run_is_read_only_and_reports_frozen_source_and_counts(self):
        before = self.snapshot()
        revision = self.current()["revision"]
        result = maintenance.rebind_locks()
        self.assertEqual(result["mode"], "dry-run")
        self.assertEqual(result["source_sha256"], self.frozen())
        self.assertEqual(result["source_schema"], 2)
        self.assertEqual(result["target_schema"], 2)
        self.assertEqual(result["revision"], revision)
        self.assertEqual(result["next_revision"], revision + 1)
        self.assertEqual(result["generation_changes"], 6)
        self.assertEqual(result["gate_bindings"], 7)
        self.assertEqual(result["missing_locks"], 5)
        self.assertTrue(result["writers_must_be_stopped"])
        self.assertEqual(self.snapshot(), before)

    def test_copied_schema_two_restore_preserves_states_settings_and_owner(self):
        self.case.configure()
        self.case.change("drain")
        self.case.change("unload")
        for name in ("drive-owners/fixture.json", "other-private.json"):
            path = self.data / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('{"synthetic-owner":"unchanged"}')
            path.chmod(0o600)
        original_doc = self.current()
        old_token = runtime.token(fixture.IDENT)
        restored = self.case.base / "restored-data"
        shutil.copytree(self.data, restored)
        before_other = {
            str(path.relative_to(restored)): path.read_bytes()
            for path in restored.rglob("*")
            if path.is_file() and "drive-runtime" not in path.parts
        }
        with patch.object(config, "DATA_DIR", str(restored)):
            with self.assertRaises(runtime.DrivePluginError):
                drive_plugins.public_view()
            preview = maintenance.rebind_locks()
            result = maintenance.rebind_locks(
                apply=True, writers_stopped=True,
                expected_sha256=preview["source_sha256"])
            self.assertEqual(result["revision"], original_doc["revision"] + 1)
            repaired = runtime.read()
            self.assertEqual(repaired["plugins"][fixture.IDENT]["state"], "unloaded")
            for key in ("manifest", "bundle", "digest"):
                self.assertEqual(repaired["plugins"][fixture.IDENT][key],
                                 original_doc["plugins"][fixture.IDENT][key])
            self.assertEqual(set(repaired["plugins"]), set(runtime.BUILTINS) | {fixture.IDENT})
            self.assertEqual(drive_plugins.public_view()["revision"], repaired["revision"])
            for ident, entry in repaired["plugins"].items():
                self.assertNotEqual(entry["generation"], "0" * 32, ident)
            for name, body in before_other.items():
                self.assertEqual((restored / name).read_bytes(), body)
        self.assertEqual(runtime.token(fixture.IDENT), old_token)
        self.assertEqual(self.current(), original_doc)

    def test_schema_one_only_migrates_through_explicit_offline_command(self):
        old = self.current()
        old["schema"] = 1
        old.pop("gates")
        self.path.write_text(json.dumps(old))
        with self.assertRaises(runtime.DrivePluginError):
            drive_plugins.public_view()
        before = self.path.read_bytes()
        preview = maintenance.rebind_locks()
        self.assertEqual(preview["source_schema"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.apply()
        migrated = runtime.read()
        self.assertEqual(migrated["schema"], 2)
        self.assertEqual(migrated["plugins"][fixture.IDENT]["manifest"],
                         old["plugins"][fixture.IDENT]["manifest"])
        self.assertNotEqual(migrated["plugins"][fixture.IDENT]["generation"],
                            old["plugins"][fixture.IDENT]["generation"])

    def test_apply_requires_both_explicit_stop_assertion_and_frozen_digest(self):
        original = self.snapshot()
        variants = (
            {}, {"writers_stopped": True},
            {"expected_sha256": self.frozen()},
            {"writers_stopped": True, "expected_sha256": "invalid"},
        )
        for options in variants:
            with self.subTest(options=options):
                self.assert_error(
                    "drive_runtime_apply_confirmation_required",
                    maintenance.rebind_locks, apply=True, **options)
                self.assertEqual(self.snapshot(), original)

    def test_stale_expected_digest_rejects_before_recreating_missing_locks(self):
        lock = self.data / "drive-runtime" / (fixture.IDENT + ".lock")
        lock.unlink()
        before = self.snapshot()
        self.assert_error(
            "drive_runtime_source_changed", maintenance.rebind_locks,
            apply=True, writers_stopped=True, expected_sha256="f" * 64)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(lock.exists())

    def test_existing_busy_lock_rejects_preview_and_apply(self):
        process = self.case.process("""import sys
from quark_vod.infrastructure.drives.runtime import lease, token
with lease(token(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.readline()
""", fixture.IDENT)
        self.assertEqual(self.case.line(process), "held")
        before = self.snapshot()
        self.assert_error("drive_runtime_busy", maintenance.rebind_locks)
        self.assert_error(
            "drive_runtime_busy", maintenance.rebind_locks,
            apply=True, writers_stopped=True, expected_sha256=self.frozen())
        self.assertEqual(self.snapshot(), before)
        self.case.release(process)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_rebind_invalidates_all_old_generations_including_implicit_builtins(self):
        self.case.configure()
        service = self.case.service()
        old = {ident: runtime.token(ident)
               for ident in (*runtime.BUILTINS, fixture.IDENT)}
        generation = self.current()["plugins"][fixture.IDENT]["generation"]
        self.apply()
        current = runtime.read()
        self.assertEqual(current["plugins"][fixture.IDENT]["state"], "active")
        self.assertNotEqual(current["plugins"][fixture.IDENT]["generation"], generation)
        for ident, handle in old.items():
            with self.subTest(ident=ident), self.assertRaises(runtime.DrivePluginError):
                with runtime.lease(handle):
                    self.fail("old token was admitted")
        with self.assertRaises(runtime.DrivePluginError):
            service.drive.check_write_ready()

    def test_missing_state_or_marker_never_reinitializes_runtime(self):
        marker = self.data / runtime.MARKER
        original = self.path.read_bytes()
        marker_bytes = marker.read_bytes()
        self.path.unlink()
        self.assert_error("drive_runtime_missing", maintenance.rebind_locks)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(original)
        self.path.chmod(0o600)
        marker.unlink()
        before = self.snapshot()
        self.assert_error("drive_runtime_marker_invalid", maintenance.rebind_locks)
        self.assertEqual(self.snapshot(), before)
        marker.write_bytes(marker_bytes)
        marker.chmod(0o600)
        for value in (b"", b"bad"):
            marker.write_bytes(value)
            self.assert_error("drive_runtime_marker_invalid", maintenance.rebind_locks)
        marker.write_bytes(marker_bytes)
        marker.chmod(0o644)
        self.assert_error("drive_runtime_invalid", maintenance.rebind_locks)

    def test_malformed_json_and_schema_are_rejected_without_writes(self):
        original = self.current()
        variants = [
            b"not-json", b'{"schema":1,"schema":1}',
            json.dumps({**original, "schema": True}).encode(),
            json.dumps({**original, "revision": False}).encode(),
            json.dumps({**original, "gates": {}}).encode(),
            json.dumps({**original, "plugins": []}).encode(),
        ]
        for raw in variants:
            with self.subTest(raw=raw[:40]):
                self.path.write_bytes(raw)
                before = self.snapshot()
                self.assert_error("drive_runtime_invalid", maintenance.rebind_locks)
                self.assertEqual(self.snapshot(), before)

    def test_abnormal_existing_locks_fail_without_blocking_or_rewriting(self):
        lock = self.data / "drive-runtime" / (fixture.IDENT + ".lock")
        held = lock.with_suffix(".held")
        lock.rename(held)
        try:
            for kind in ("symlink", "mode", "fifo", "hardlink"):
                with self.subTest(kind=kind):
                    if kind == "symlink":
                        lock.symlink_to(held)
                    elif kind == "mode":
                        lock.write_bytes(b"synthetic")
                        lock.chmod(0o644)
                    elif kind == "fifo":
                        os.mkfifo(lock, 0o600)
                    else:
                        os.link(held, lock)
                    before = self.path.read_bytes()
                    self.assert_error("drive_runtime_invalid", maintenance.rebind_locks)
                    self.assertEqual(self.path.read_bytes(), before)
                    lock.unlink()
        finally:
            if lock.exists():
                lock.unlink()
            held.rename(lock)

    def test_missing_control_and_drive_locks_are_created_only_on_apply(self):
        locks = [
            self.data / "drive-runtime" / (fixture.IDENT + ".lock"),
            self.data / "drive-runtime" / private.CONTROL_LOCK,
        ]
        for path in locks:
            path.unlink()
        before = self.snapshot()
        self.assertEqual(maintenance.rebind_locks()["missing_locks"], 7)
        self.assertEqual(self.snapshot(), before)
        self.apply()
        doc = runtime.read()
        for ident, identity in doc["gates"].items():
            lock = self.data / "drive-runtime" / runtime.lock_name(ident)
            self.assertEqual(runtime.lock_identity(lock.stat()), identity)
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_digest_change_after_lock_acquisition_prevents_write_and_creation(self):
        old_raw = self.path.read_bytes()
        altered = self.current()
        altered["revision"] += 1
        changed = json.dumps(altered).encode()
        before = self.snapshot()
        with patch.object(maintenance, "_source", side_effect=[old_raw, changed]):
            self.assert_error(
                "drive_runtime_source_changed", maintenance.rebind_locks,
                apply=True, writers_stopped=True,
                expected_sha256=hashlib.sha256(old_raw).hexdigest())
        self.assertEqual(self.snapshot(), before)

    def test_source_change_after_missing_lock_creation_removes_only_task_created_inodes(self):
        raw = self.path.read_bytes()
        changed = self.current()
        changed["revision"] += 1
        later = json.dumps(changed).encode()
        before = self.snapshot()
        with patch.object(maintenance, "_source", side_effect=[raw, raw, later]):
            self.assert_error(
                "drive_runtime_source_changed", maintenance.rebind_locks,
                apply=True, writers_stopped=True,
                expected_sha256=hashlib.sha256(raw).hexdigest())
        # Directory mtime can change while our temporary locks are added/removed.
        self.assertEqual({name: data[2] for name, data in self.snapshot().items()},
                         {name: data[2] for name, data in before.items()})

    def test_late_atomic_write_error_preserves_gates_for_unknown_commit_outcome(self):
        original_write = private.write_bytes
        def write_then_fail(directory, name, raw, limit):
            original_write(directory, name, raw, limit)
            raise OSError("synthetic fsync outcome")
        with patch.object(private, "write_bytes", side_effect=write_then_fail):
            self.assert_error(
                "drive_runtime_invalid", maintenance.rebind_locks,
                apply=True, writers_stopped=True, expected_sha256=self.frozen())
        # The new state may already be committed. Never delete its lock inodes.
        doc = runtime.read()
        for ident, identity in doc["gates"].items():
            path = self.data / "drive-runtime" / runtime.lock_name(ident)
            self.assertEqual(runtime.lock_identity(path.stat()), identity)

    def test_implicit_builtin_expansion_over_capacity_is_rejected_before_changes(self):
        doc = self.current()
        doc["schema"] = 1
        doc.pop("gates")
        for index in range(68):
            ident = "synthetic_" + str(index)
            row = deepcopy(doc["plugins"][fixture.IDENT])
            row["manifest"]["id"] = ident
            row["manifest"]["share_hosts"] = ["s" + str(index) + ".restore.invalid"]
            doc["plugins"][ident] = row
        self.path.write_text(json.dumps(doc))
        before = self.snapshot()
        self.assert_error("drive_runtime_limit", maintenance.rebind_locks)
        self.assertEqual(self.snapshot(), before)

    def test_cli_paths_are_selected_before_dispatch_and_no_web_import_is_needed(self):
        fake = types.ModuleType("quark_vod.workers.maintenance.drive_runtime_maintenance")
        captured = []
        def run(argv):
            captured.append((argv, os.environ.get("VOD_BASE_DIR"),
                             os.environ.get("VOD_ENV_FILE")))
            return 17
        fake.cli_main = run
        for values in (
            ["drives", "--data-dir", "synthetic-state", "--env", "synthetic.env", "rebind-locks"],
            ["--data-dir", "synthetic-state", "--env", "synthetic.env", "drives", "rebind-locks"],
        ):
            with patch.dict(sys.modules, {"quark_vod.workers.maintenance.drive_runtime_maintenance": fake}), \
                    patch.dict(os.environ, {}, clear=True):
                self.assertEqual(main(values), 17)
        self.assertEqual(captured, [
            (["rebind-locks"], os.path.abspath("synthetic-state"),
             os.path.abspath("synthetic.env"))] * 2)

    def test_cli_installed_process_dry_run_and_explicit_apply(self):
        env = dict(os.environ, VOD_BASE_DIR=str(self.case.base),
                   VOD_DRIVE_PLUGIN_DIR=str(self.case.plugins),
                   PYTHONDONTWRITEBYTECODE="1")
        env.pop("VOD_DATA_DIR", None)
        env.pop("VOD_ENV_FILE", None)
        command = [sys.executable, "-BI", "-c",
                   "from quark_vod.cli import main; raise SystemExit(main())", "drives",
                   "--data-dir", str(self.case.base), "rebind-locks"]
        before = self.snapshot()
        preview = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        result = json.loads(preview.stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(self.snapshot(), before)
        bad = subprocess.run(command + ["--apply"], env=env, capture_output=True,
                             text=True, timeout=10)
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(json.loads(bad.stdout)["code"],
                         "drive_runtime_apply_confirmation_required")
        self.assertEqual(self.snapshot(), before)
        applied = subprocess.run(
            command + ["--apply", "--writers-stopped", "--expected-sha256",
                       result["source_sha256"]],
            env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertEqual(json.loads(applied.stdout)["result"], "rebound")
        self.assertEqual(runtime.read()["revision"], result["next_revision"])


if __name__ == "__main__":
    unittest.main()
