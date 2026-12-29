"""The shared transfer lifecycle works with independent synthetic drive adapters.

No fixture inherits a production driver or calls a network API. The two drives reuse
share IDs, source file IDs and mount paths deliberately so namespace mistakes
cannot hide behind different fixture values.
"""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime
from quark_vod.infrastructure.storage import private
from quark_vod.engine.drives import drive_settings
from quark_vod.engine.drives.drive_protocol import DrivePaths
from quark_vod.domain.shares import DriveDescriptor, UnsupportedDriveError
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.infrastructure.drives.catalogue import parse_share
from quark_vod.domain.identity import Work
from quark_vod.domain.transfer_errors import TransferFailed, TransferNeedsReview, TransferNotReady
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.engine.transfer.transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK

TITLE = "合成影片 (2026)"
NAME = "合成影片.1080p.mkv"
SHARE_ID = "shared-share"
SOURCE_ID = "shared-source"
CAPABILITIES = frozenset({"inspect", "save", "resume", "playback", "remove"})


class SyntheticDrive:
    def __init__(self, drive_id, size=800 * 1024**2):
        self.drive_id = drive_id
        self.paths = DrivePaths(
            "/fixture-write/vod", "/fixture-write",
            "/fixture-play", "/fixture-play/vod",
        )
        self.size = size
        self.ol = None
        self.folders = {}
        self.submit_count = 0
        self.share_reads = 0
        self.waited = []
        self.refreshed = []
        self.mode = "success"

    def is_ready(self):
        return True

    def ensure_ready(self):
        return None

    def account_scope(self):
        # Same value on both providers; drive_id must provide the isolation.
        return "fixture-account"

    def inventory_scope(self, share_id):
        return (self.drive_id, share_id), self.account_scope()

    def resolve_share(self, share_url, *, account="scout"):
        ref = parse_share(share_url)
        if ref.drive_id != self.drive_id:
            raise AssertionError("share dispatched to the wrong fixture drive")
        return "fixture-session", ref.share_id, [
            {"fid": "shared-folder", "file_name": TITLE, "dir": True},
        ]

    def list_share_children(self, token, share_id, parent):
        if (token, share_id, parent) != (
                "fixture-session", SHARE_ID, "shared-folder"):
            raise AssertionError("unexpected share identity")
        self.share_reads += 1
        return [{
            "fid": SOURCE_ID, "file_name": NAME, "size": self.size,
            "dir": False,
        }]

    def prepare_save(self, share_url, token, share_id, selected):
        if parse_share(share_url).drive_id != self.drive_id:
            raise AssertionError("wrong save provider")
        return token, share_id, selected

    def check_write_ready(self):
        return None

    def check_capacity(self, need_bytes=0):
        return True, 100 * 1024**3

    def ensure_root(self):
        self.folders.setdefault(self.paths.root, [])
        return self.paths.root

    def mkdir(self, path):
        if not self.paths.contains(path):
            raise AssertionError("fixture attempted an out-of-root write")
        self.folders.setdefault(self.paths.write(path), [])
        return True

    def folder_id(self, path):
        normalized = self.paths.write(path)
        return normalized if normalized in self.folders else None

    def list_folder(self, object_id):
        if object_id not in self.folders:
            raise TransferFailed("fixture folder missing")
        return deepcopy(self.folders[object_id])

    def list_path(self, path):
        return self.list_folder(self.paths.write(path))

    def submit_save(self, token, share_id, selected, destination_id):
        self.submit_count += 1
        # Inspect the real SQLite state to prove intent preceded cloud I/O.
        intents = db._conn().execute(
            "SELECT pan_type,save_started_at FROM transfers "
            "WHERE save_target=?", (destination_id + "/" + NAME,),
        ).fetchall()
        if not any(row["pan_type"] == self.drive_id and
                   row["save_started_at"] for row in intents):
            raise AssertionError("save submitted before durable intent")
        if self.mode != "unknown_empty":
            self.folders[destination_id].append({
                "fid": "shared-saved", "name": selected["file_name"],
                "is_dir": False, "size": selected["size"],
            })
        if self.mode.startswith("unknown"):
            raise TransferNotReady("synthetic accepted reply was lost")
        return "fixture-task"

    def wait_task(self, task_id):
        self.waited.append(task_id)

    def rename_file(self, object_id, name):
        raise AssertionError("standard MKV fixture needs no rename")

    def exists(self, path):
        parent, name = self.paths.write(path).rsplit("/", 1)
        return any(not entry["is_dir"] and entry["name"] == name
                   for entry in self.list_path(parent))

    def direct_url(self, playback_path):
        return "https://media.fixture.invalid/" + self.drive_id + playback_path

    def media_url(self, path):
        return self.direct_url(self.paths.play(path))

    def refresh_playback(self, playback_path):
        self.refreshed.append(playback_path)
        return True

    def remove(self, path):
        parent, name = self.paths.write(path).rsplit("/", 1)
        entries = self.folders[parent]
        found = [entry for entry in entries if entry["name"] == name]
        if len(found) != 1:
            return False
        entries.remove(found[0])
        return True


class MultiDriveServiceTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        temporary = tempfile.TemporaryDirectory(prefix="vod-multi-drive-service-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        settings = patch.multiple(
            config, DATA_DIR=str(root / "data"),
            STATE_DB=str(root / "data/state.db"),
            CINEMA2_DIR=str(root / "cinema2"), LOG_DIR=str(root / "logs"),
            VOD_JELLYFIN_ENABLED=False, SELFHEAL_ENABLED=False,
        )
        settings.start()
        self.addCleanup(settings.stop)
        self.addCleanup(db.close)
        config.ensure_dirs()
        db.init_db()
        self.work = Work("电影", TITLE, 0, 0)
        descriptors = (
            DriveDescriptor("fixture_a", "Fixture A", ("drive-a.invalid",), CAPABILITIES),
            DriveDescriptor("fixture_b", "Fixture B", ("drive-b.invalid",), CAPABILITIES),
            DriveDescriptor(
                "fixture_read", "Read only", ("drive-read.invalid",),
                frozenset({"inspect"}),
            ),
        )
        self.factories = {}
        # Synthetic adapters still cross the production runtime and per-drive lease.
        with private.locked(runtime.path()) as directory:
            doc = runtime._empty()
            for descriptor in descriptors:
                ident = descriptor.drive_id
                manifest = {
                    "schema": 1, "api_version": 1, "version": "1.0.0",
                    "id": ident, "name": descriptor.name, "fields": {},
                    "share_hosts": list(descriptor.hosts), "share_prefix": "/s/",
                    "api_hosts": ["api.fixture.invalid"], "entry": "adapter:SyntheticDrive",
                    "capabilities": sorted(descriptor.capabilities),
                }
                doc["plugins"][ident] = {
                    "manifest": manifest, "bundle": ident, "digest": "a" * 64,
                    "generation": "b" * 32, "state": "active",
                }
                os.close(runtime._ensure_gate(directory, ident, doc))
            runtime._initialize(directory, doc)
        self.enterContext(patch.object(drive_settings, "effective", return_value={"enabled": True}))
        self.enterContext(patch.object(
            DriveSession, "_create", side_effect=lambda entry, client: self.factories[entry.descriptor.drive_id](client),
        ))
        self.drive_a = SyntheticDrive("fixture_a")
        self.drive_b = SyntheticDrive("fixture_b", size=900 * 1024**2)
        self.service_a = TransferService(self.drive_a)
        self.service_b = TransferService(self.drive_b)
        # Direct calls in these tests use the same registered identity as a
        # production factory, including owner binding before the first write.
        for service in (self.service_a, self.service_b):
            handle = runtime.token(service.drive_id)
            with runtime.lease(handle):
                runtime.bind(handle, service, service.drive)
        self.factory_a = Mock(return_value=self.service_a)
        self.factory_b = Mock(return_value=self.service_b)
        self.factory_read = Mock(return_value=TransferService(SyntheticDrive("fixture_read")))
        self.factories["fixture_a"] = self.factory_a
        self.factories["fixture_b"] = self.factory_b
        self.factories["fixture_read"] = self.factory_read
        self.url_a = "https://drive-a.invalid/s/" + SHARE_ID
        self.url_b = "https://drive-b.invalid/s/" + SHARE_ID
        cookie = patch.object(config, "get_quark_cookie", return_value="")
        cookie.start()
        self.addCleanup(cookie.stop)
        # Any accidental provider/API request is a test failure.
        network = patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden"))
        network.start()
        self.addCleanup(network.stop)
        with _SHARE_TREE_CACHE_LOCK:
            _SHARE_TREE_CACHE.clear()
        self.addCleanup(self.clear_inventory_cache)

    @staticmethod
    def clear_inventory_cache():
        with _SHARE_TREE_CACHE_LOCK:
            _SHARE_TREE_CACHE.clear()

    def save(self, service, share_url, **options):
        return service.transfer(*self.work.args, share_url, **options)

    def test_same_share_and_fid_keep_inventory_and_slots_separate(self):
        first = self.service_a.inspect_share_video(self.url_a, TITLE)
        second = self.service_b.inspect_share_video(self.url_b, TITLE)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first["share"]["fid"], second["share"]["fid"])
        self.assertEqual(first["size"], self.drive_a.size)
        self.assertEqual(second["size"], self.drive_b.size)
        self.assertEqual((self.drive_a.share_reads, self.drive_b.share_reads), (1, 1))
        ref_a, ref_b = parse_share(self.url_a), parse_share(self.url_b)
        self.assertEqual(ref_a.share_id, ref_b.share_id)
        self.assertNotEqual(ref_a.scope_key, ref_b.scope_key)
        self.assertNotEqual(
            self.service_a.source_slot(self.work, ref_a, SOURCE_ID),
            self.service_b.source_slot(self.work, ref_b, SOURCE_ID),
        )
        self.assertIs(type(self.service_a), TransferService)
        self.assertIs(type(self.service_b), TransferService)

    def test_shared_service_saves_and_completes_real_state(self):
        transfer_id, remote = self.save(self.service_a, self.url_a)
        row = dict(db.get_transfer_by_id(transfer_id))
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["pan_type"], "fixture_a")
        self.assertEqual(row["remote_path"], remote)
        self.assertEqual(row["file_size"], self.drive_a.size)
        self.assertIsNone(row["save_started_at"])
        self.assertIsNone(row["save_task_id"])
        self.assertEqual(self.drive_a.submit_count, 1)
        self.assertEqual(self.drive_b.submit_count, 0)
        self.assertEqual(self.drive_a.waited, ["fixture-task"])
        queue = db._conn().execute(
            "SELECT transfer_id,remote_path FROM cleanup_queue",
        ).fetchall()
        self.assertEqual([(entry["transfer_id"], entry["remote_path"]) for entry in queue],
                         [(transfer_id, remote)])

    def test_two_staged_rows_do_not_reuse_other_drive_saved_object(self):
        id_a = history.insert(*self.work.args, share_url=self.url_a, pan_type="fixture_a")
        id_b = history.insert(*self.work.args, share_url=self.url_b, pan_type="fixture_b")
        result_a = self.save(self.service_a, self.url_a, transfer_id=id_a)
        result_b = self.save(self.service_b, self.url_b, transfer_id=id_b)
        self.assertEqual((result_a[0], result_b[0]), (id_a, id_b))
        self.assertNotEqual(result_a[1], result_b[1])
        self.assertEqual(db.get_transfer_by_id(id_a)["file_size"], self.drive_a.size)
        self.assertEqual(db.get_transfer_by_id(id_b)["file_size"], self.drive_b.size)
        self.assertEqual((self.drive_a.submit_count, self.drive_b.submit_count), (1, 1))

    def test_lost_reply_reconciles_saved_file_without_resubmission(self):
        self.drive_a.mode = "unknown_saved"
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        initial = dict(db.get_transfer(*self.work.args))
        self.assertIsNotNone(initial["save_started_at"])
        self.assertIsNone(initial["save_task_id"])
        transfer_id, remote = self.save(self.service_a, self.url_a)
        self.assertEqual(transfer_id, initial["id"])
        self.assertEqual(self.drive_a.submit_count, 1)
        self.assertEqual(db.get_transfer_by_id(transfer_id)["status"], "done")
        self.assertTrue(self.service_a.remote_exists(remote))

    def test_unknown_empty_target_needs_review_without_resubmission(self):
        self.drive_a.mode = "unknown_empty"
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        initial = dict(db.get_transfer(*self.work.args))
        with self.assertRaises(TransferNeedsReview):
            self.save(self.service_a, self.url_a)
        current = dict(db.get_transfer(*self.work.args))
        self.assertEqual(self.drive_a.submit_count, 1)
        self.assertEqual(current["save_target"], initial["save_target"])
        self.assertEqual(current["save_started_at"], initial["save_started_at"])

    def test_crash_after_intent_commit_never_enters_submit_on_restart(self):
        start = db.TransferLedger.start_save

        def committed(*args, **kwargs):
            start(*args, **kwargs)
            raise SystemExit("after intent commit")

        with patch.object(db.TransferLedger, "start_save", committed), self.assertRaises(SystemExit):
            self.save(self.service_a, self.url_a)
        db.close()
        original = dict(db.get_transfer(*self.work.args))
        self.assertEqual(original["status"], "saving")
        with self.assertRaises(TransferNeedsReview):
            self.save(self.service_a, self.url_a)
        self.assertEqual(dict(db.get_transfer(*self.work.args)), original)
        self.assertEqual(self.drive_a.submit_count, 0)

    def test_crash_after_accept_task_queries_only_the_durable_task(self):
        accept = db.TransferLedger.accept_task

        def committed(*args):
            accept(*args)
            raise SystemExit("after task receipt")

        with patch.object(db.TransferLedger, "accept_task", committed), self.assertRaises(SystemExit):
            self.save(self.service_a, self.url_a)
        db.close()
        row = dict(db.get_transfer(*self.work.args))
        self.assertEqual(row["save_task_id"], "fixture-task")
        parent = row["save_target"].rsplit("/", 1)[0]
        item = self.drive_a.folders[parent].pop()

        def completed(task):
            self.assertFalse(db._conn().in_transaction)
            self.drive_a.folders[parent].append(item)

        with patch.object(self.drive_a, "wait_task", side_effect=completed) as query:
            self.assertEqual(self.save(self.service_a, self.url_a), (row["id"], row["save_target"]))
        query.assert_called_once_with("fixture-task")
        self.assertEqual(self.drive_a.submit_count, 1)

    def test_crash_before_task_receipt_and_after_each_local_commit_submits_once(self):
        with patch.object(db.TransferLedger, "accept_task", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.save(self.service_a, self.url_a)
        db.close()
        initial = dict(db.get_transfer(*self.work.args))
        self.assertIsNone(initial["save_task_id"])
        self.assertTrue(initial["save_started_at"])
        for method in ("identify_file", "confirm"):
            original = getattr(db.TransferLedger, method)

            def committed(*args, **kwargs):
                original(*args, **kwargs)
                raise SystemExit(method)

            with patch.object(db.TransferLedger, method, committed), self.assertRaises(SystemExit):
                self.save(self.service_a, self.url_a)
            db.close()
            current = db.get_transfer_by_id(initial["id"])
            if method == "identify_file":
                self.assertEqual(current["save_file_fid"], "shared-saved")
                self.assertIsNone(current["remote_path"])
            else:
                self.assertEqual(current["status"], "done")
        self.assertEqual(self.save(self.service_a, self.url_a), (initial["id"], initial["save_target"]))
        self.assertEqual(self.drive_a.submit_count, 1)
        self.assertEqual(db._conn().execute("SELECT count(*) FROM cleanup_queue").fetchone()[0], 1)

    def test_equal_name_and_size_swapped_after_identification_cannot_publish(self):
        identify = db.TransferLedger.identify_file

        def swap(*args):
            row = identify(*args)
            parent = row["save_target"].rsplit("/", 1)[0]
            self.drive_a.folders[parent][0]["fid"] = "unrelated"
            return row

        with patch.object(db.TransferLedger, "identify_file", swap), self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        db.close()
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        row = db.get_transfer(*self.work.args)
        self.assertEqual(row["save_file_fid"], "shared-saved")
        self.assertIsNone(row["remote_path"])
        self.assertFalse(db._conn().execute("SELECT 1 FROM cleanup_queue").fetchall())
        self.assertEqual(self.drive_a.submit_count, 1)

    def test_late_file_before_submit_and_colliding_names_block_adoption(self):
        file = dict(name=NAME, fid="other", size=self.drive_a.size, is_dir=False)
        with patch.object(self.drive_a, "list_folder", side_effect=[[], [file]]):
            with self.assertRaises(TransferNeedsReview):
                self.save(self.service_a, self.url_a)
        self.assertIsNone(db.get_transfer(*self.work.args)["save_started_at"])
        for name in (NAME, NAME.upper()):
            entries = [file, dict(file, name=name, fid="second")]
            with patch.object(self.drive_a, "list_folder", return_value=entries):
                with self.assertRaises(TransferNotReady):
                    self.save(self.service_a, self.url_a)
        self.assertEqual(self.drive_a.submit_count, 0)

    def test_exhausted_transfer_slots_honor_deadline_and_release_after_exception(self):
        from quark_vod.engine.transfer import transfer
        from quark_vod.infrastructure.database import coordination
        from threading import BoundedSemaphore

        slots = BoundedSemaphore(1)
        with patch.object(transfer, "_transfer_semaphore", slots), patch.object(config, "TRANSFER_TIMEOUT", .03):
            with slots, self.assertRaises(coordination.Busy):
                self.save(self.service_a, self.url_a)
            self.assertFalse(coordination._local.held)
            with patch.object(self.service_a, "_do_transfer", side_effect=SystemExit), self.assertRaises(SystemExit):
                self.save(self.service_a, self.url_a)
            self.assertFalse(coordination._local.held)
            self.assertTrue(slots.acquire(False))
            self.assertFalse(slots.acquire(False))
            slots.release()
        self.assertEqual(self.drive_a.submit_count, 0)

    def test_cross_drive_read_mount_claim_blocks_even_existing_file_reuse(self):
        slot = self.service_a.source_slot(self.work, parse_share(self.url_a), SOURCE_ID)
        self.drive_a.folders[slot] = [dict(name=NAME, fid="other", size=self.drive_a.size, is_dir=False)]
        alias = self.drive_a.paths.play(slot + "/" + NAME)
        history.insert("电影", "其他 (2026)", 0, 0, status="done", pan_type="fixture_b",
                       remote_path=alias, file_size=self.drive_a.size)
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        self.assertEqual(self.drive_a.submit_count, 0)
        self.assertIsNone(db.get_transfer(*self.work.args)["remote_path"])

    def test_replaced_parent_before_submit_never_opens_intent(self):
        with patch.object(self.drive_a, "folder_id", side_effect=["before", "after"]), \
                patch.object(self.drive_a, "list_folder", return_value=[]) as listing:
            with self.assertRaises(TransferNotReady):
                self.save(self.service_a, self.url_a)
        listing.assert_called_once_with("before")
        self.assertEqual(self.drive_a.submit_count, 0)
        row = db.get_transfer(*self.work.args)
        self.assertIsNone(row["save_started_at"])
        self.assertIsNone(row["save_target"])

    def test_replaced_parent_after_unknown_response_cannot_be_adopted(self):
        self.drive_a.mode = "unknown_saved"
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        before = dict(db.get_transfer(*self.work.args))
        with patch.object(self.drive_a, "folder_id", return_value="another-parent"), \
                patch.object(self.drive_a, "list_folder", side_effect=AssertionError("wrong directory")):
            with self.assertRaises(TransferNotReady):
                self.save(self.service_a, self.url_a)
        self.assertEqual(before, dict(db.get_transfer_by_id(before["id"])))
        self.assertEqual(self.drive_a.submit_count, 1)
        self.assertEqual(self.save(self.service_a, self.url_a), (before["id"], before["save_target"]))
        self.assertEqual(self.drive_a.submit_count, 1)

    def test_new_empty_row_does_not_hide_unknown_intent(self):
        self.drive_a.mode = "unknown_empty"
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        previous = dict(db.get_transfer(*self.work.args))
        other = history.insert(*self.work.args, share_url=self.url_b, pan_type="fixture_b")
        with self.assertRaises(TransferNeedsReview):
            self.save(self.service_b, self.url_b)
        self.assertEqual(dict(db.get_transfer_by_id(previous["id"])), previous)
        self.assertEqual(db.get_transfer_by_id(other)["status"], "pending")
        self.assertEqual((self.drive_a.submit_count, self.drive_b.submit_count), (1, 0))

    def test_late_task_cannot_overwrite_an_updated_save_row(self):
        changed = {}

        def delayed(task_id):
            self.assertEqual(task_id, "fixture-task")
            history.seed(*self.work.args, error="external reconciliation", status="failed")
            changed.update(dict(db.get_transfer(*self.work.args)))

        with patch.object(self.drive_a, "wait_task", side_effect=delayed):
            with self.assertRaises(TransferNotReady):
                self.save(self.service_a, self.url_a)
        self.assertEqual(dict(db.get_transfer(*self.work.args)), changed)
        self.assertEqual(changed["save_task_id"], "fixture-task")
        self.assertFalse(db._conn().execute("SELECT 1 FROM cleanup_queue").fetchall())
        self.assertEqual(self.save(self.service_a, self.url_a), (changed["id"], changed["save_target"]))
        self.assertEqual(self.drive_a.submit_count, 1)

    def test_duplicate_destination_fid_in_readback_preserves_intent(self):
        def duplicate(_):
            entries = next(items for items in self.drive_a.folders.values() if items)
            entries.append(dict(entries[0], name="other.mkv"))

        with patch.object(self.drive_a, "wait_task", side_effect=duplicate):
            with self.assertRaises(TransferNotReady):
                self.save(self.service_a, self.url_a)
        before = dict(db.get_transfer(*self.work.args))
        self.assertEqual(before["save_task_id"], "fixture-task")
        self.assertIsNone(before["remote_path"])
        with self.assertRaises(TransferNotReady):
            self.save(self.service_a, self.url_a)
        self.assertEqual(self.drive_a.submit_count, 1)
        self.assertEqual(before, dict(db.get_transfer(*self.work.args)))

    def test_persisted_pan_type_controls_factory_and_preferred_reuse(self):
        selected = TransferService.for_row(
            {"pan_type": "fixture_b"}, capability="resume",
            preferred=self.service_a,
        )
        self.assertIs(selected, self.service_b)
        self.factory_b.assert_called_once()
        self.factory_a.assert_not_called()
        selected = TransferService.for_share(
            self.url_b, capability="save", preferred=self.service_b,
        )
        self.assertIs(selected, self.service_b)
        self.assertEqual(self.factory_b.call_count, 1)
        selected = TransferService.for_row({"pan_type": "fixture_a"}, capability="inspect")
        self.assertIs(selected, self.service_a)
        self.factory_a.assert_called_once()

    def test_wrong_persisted_drive_cannot_be_overwritten(self):
        transfer_id, remote = self.save(self.service_a, self.url_a)
        before = dict(db.get_transfer_by_id(transfer_id))
        with self.assertRaises(TransferFailed):
            self.save(self.service_b, self.url_b)
        self.assertEqual(dict(db.get_transfer_by_id(transfer_id)), before)
        self.assertEqual(self.drive_b.submit_count, 0)
        self.assertTrue(self.service_a.remote_exists(remote))

    def test_unsupported_capability_stops_before_factory_or_intent(self):
        read_only = "https://drive-read.invalid/s/" + SHARE_ID
        with self.assertRaises(UnsupportedDriveError):
            TransferService.for_share(read_only, capability="save")
        self.factory_read.assert_not_called()
        with self.assertRaises(UnsupportedDriveError):
            TransferService.for_row({"pan_type": "fixture_read"}, capability="remove")
        with self.assertRaises(TransferFailed):
            self.save(TransferService(SyntheticDrive("fixture_read")), read_only)
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM transfers").fetchone()[0], 0)


    def test_expiry_deletes_only_the_persisted_drive_object(self):
        from quark_vod.workers.cleanup import cleanup
        id_a = history.insert(*self.work.args, share_url=self.url_a, pan_type="fixture_a")
        id_b = history.insert(*self.work.args, share_url=self.url_b, pan_type="fixture_b")
        _, remote_a = self.save(self.service_a, self.url_a, transfer_id=id_a)
        _, remote_b = self.save(self.service_b, self.url_b, transfer_id=id_b)
        for ident in (id_a, id_b):
            history.seed(*self.work.args, row_id=ident, status="done")
        with db._conn() as con:
            con.execute("UPDATE cleanup_queue SET due_at=? WHERE transfer_id=?", (db.now()-1, id_a))
        self.drive_a.remove = Mock(wraps=self.drive_a.remove)
        self.drive_b.remove = Mock(wraps=self.drive_b.remove)
        with patch.object(cleanup, "OpenListClient", return_value=None), \
                patch.object(cleanup, "get_protected_titles", return_value=set()):
            result = cleanup.run_cleanup.__wrapped__(verbose=False)
        self.assertEqual(result, (1, 0, 0))
        self.drive_a.remove.assert_called_once_with(remote_a)
        self.drive_b.remove.assert_not_called()
        self.assertEqual(db.get_transfer_by_id(id_a)["status"], "cleaned")
        self.assertEqual(db.get_transfer_by_id(id_b)["status"], "done")
        self.assertTrue(self.drive_b.exists(remote_b))

    def test_unconfirmed_adapter_delete_keeps_saved_record(self):
        transfer_id, remote = self.save(self.service_a, self.url_a)
        before = dict(db.get_transfer_by_id(transfer_id))
        self.drive_a.remove = Mock(return_value=False)
        with self.assertRaises(TransferNotReady):
            self.service_a.delete_remote(remote)
        self.assertEqual(dict(db.get_transfer_by_id(transfer_id)), before)
        self.assertTrue(self.drive_a.exists(remote))

    def test_server_resolves_fixture_candidate_without_default_quark_service(self):
        from quark_vod.engine.search import search
        candidate = search.SearchResult(
            engine="panshare", source="fixture_a", name=TITLE, year="2026",
            poster="", episodes=[], share_url=self.url_a,
            pan_type="fixture_a", media_type="movie",
        )
        report = {"results": [candidate], "configured": True, "partial": False}
        with patch.object(self.runtime.backend, "get_transfer", return_value=None) as default_service, \
                patch.object(self.runtime.backend, "get_openlist", return_value=None), \
                patch.object(search, "search_report", return_value=report), \
                patch.object(self.runtime.backend, "wait_direct_url_ready", return_value=True), \
                patch.object(self.runtime.backend.probes, "clean_url_if_obfuscated", side_effect=lambda url: url), \
                patch("quark_vod.application.playback.subtitles.SubtitleRecovery.schedule"), \
                patch.dict("os.environ", {"VOD_PREFETCH_ENABLED": "0"}):
            result = playback_resolution.resolve_once(self.runtime._plan(), self.work)
        default_service.assert_called()
        row = dict(db.get_transfer_by_id(result.transfer_id))
        self.assertEqual(row["pan_type"], "fixture_a")
        self.assertEqual(row["status"], "done")
        self.assertEqual(result.url, self.drive_a.media_url(result.remote_path))
        self.assertEqual((self.drive_a.submit_count, self.drive_b.submit_count), (1, 0))
        self.assertGreaterEqual(self.factory_a.call_count, 1)
        self.factory_b.assert_not_called()

    def test_finish_and_saved_url_use_persisted_drive_media_url(self):
        transfer_id, remote = self.save(self.service_b, self.url_b)
        row = dict(db.get_transfer_by_id(transfer_id))
        expected = self.drive_b.media_url(remote)
        self.factory_a.reset_mock()
        self.factory_b.reset_mock()
        with patch.object(self.runtime.backend, "get_transfer", side_effect=AssertionError("default service forbidden")), \
                patch.object(self.runtime.backend, "get_openlist", return_value=None), \
                patch.object(self.drive_b, "media_url", wraps=self.drive_b.media_url) as media_url, \
                patch.object(self.runtime.backend, "wait_direct_url_ready", return_value=True) as ready, \
                patch.object(self.runtime.backend.probes, "clean_url_if_obfuscated", side_effect=lambda url: url), \
                patch("quark_vod.application.playback.subtitles.SubtitleRecovery.schedule"), \
                patch.dict("os.environ", {"VOD_PREFETCH_ENABLED": "0"}):
            with self.runtime.backend.admitted_url(row) as saved:
                self.assertEqual(saved, expected)
            result = self.runtime.finish(self.work, transfer_id, remote)
        self.assertEqual(result.url, expected)
        self.assertEqual(media_url.call_count, 2)
        ready.assert_called_once_with(expected, remote_path=remote, transfer=self.service_b, expected_size=row["file_size"])
        self.factory_a.assert_not_called()
        self.assertEqual(self.factory_b.call_count, 2)

    def test_saved_url_rejects_unsupported_owner_without_default_factory(self):
        default_factory = Mock(side_effect=AssertionError("default factory forbidden"))
        self.factories["quark"] = default_factory
        transfer_id = history.seed(
            *self.work.args, status="done", pan_type="fixture_read",
            remote_path="/fixture-write/vod/vod_unavailable/" + NAME,
        )
        row = dict(db.get_transfer_by_id(transfer_id))
        with patch.object(self.runtime.backend, "get_transfer", side_effect=AssertionError("default service forbidden")), \
                patch.object(self.runtime.backend, "get_openlist", return_value=None):
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as caught:
                with self.runtime.backend.admitted_url(row):
                    self.fail("an unverified owner cannot yield a playback URL")
        self.assertEqual(caught.exception.code, "unsupported_drive")
        default_factory.assert_not_called()
        self.factory_read.assert_not_called()
        self.factory_a.assert_not_called()
        self.factory_b.assert_not_called()
        self.assertEqual(dict(db.get_transfer_by_id(transfer_id)), row)

    def test_cross_drive_replacement_rejects_before_inspection_or_deletion(self):
        from types import SimpleNamespace
        from quark_vod.infrastructure.database import coordination
        from quark_vod.engine.transfer import replacement, replacement_journal
        transfer_id, remote = self.save(self.service_a, self.url_a)
        before = dict(db.get_transfer_by_id(transfer_id))
        request = SimpleNamespace(
            cat=self.work.cat, title=self.work.title, season=self.work.season,
            episode=self.work.episode, variant=self.work.variant,
            share_url=self.url_b, selected_fid=SOURCE_ID, reason="synthetic replacement",
        )
        with patch.object(self.service_b, "inspect_share_video", wraps=self.service_b.inspect_share_video) as inspect, \
                patch.object(self.service_a, "delete_remote", wraps=self.service_a.delete_remote) as delete_old, \
                patch.object(self.service_b, "delete_remote", wraps=self.service_b.delete_remote) as delete_new:
            with coordination.playback_lease():
                with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:
                    replacement.replace(request, self.service_b, Mock(), Mock())
        self.assertEqual(caught.exception.code, "cross_drive_replacement")
        inspect.assert_not_called()
        delete_old.assert_not_called()
        delete_new.assert_not_called()
        self.assertEqual(self.drive_b.submit_count, 0)
        self.assertEqual(dict(db.get_transfer_by_id(transfer_id)), before)
        self.assertTrue(self.service_a.remote_exists(remote))



if __name__ == "__main__":
    unittest.main()

