"""Real People image references and files; no production imports or network."""
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.infrastructure.config import config
from quark_vod.workers.cleanup import cleanup
from quark_vod.application.library import workbench_operations as ops, workbench_people_images as people
from quark_vod.application.library.workbench_library import WorkbenchError


class PeopleImageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vod-people-images-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.library = self.root / "library"
        self.library.mkdir()
        self.images = self.root / "People"
        self.images.mkdir()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.database = self.root / "jf.db"
        con = sqlite3.connect(self.database)
        con.executescript("CREATE TABLE BaseItemImageInfos(Path); CREATE TABLE Peoples(Id,Name,PersonType); CREATE TABLE PeopleBaseItemMap(PeopleId,ItemId);")
        for index in range(100):
            name = f"Actor{index:03}"
            image = self.images / "a" / name / "folder.jpg"
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_bytes(b"active fixture")
            con.execute("INSERT INTO Peoples VALUES(?,?,?)", (index, name, "Actor"))
            con.execute("INSERT INTO PeopleBaseItemMap VALUES(?,?)", (index, "movie"))
            con.execute("INSERT INTO BaseItemImageInfos VALUES(?)", ("/config/metadata/People/a/" + name + "/folder.jpg",))
        con.execute("INSERT INTO Peoples VALUES(?,?,?)", (1000, "Orphan", "Actor"))
        con.commit()
        con.close()
        self.orphan = self.images / "o" / "Orphan" / "folder.jpg"
        self.orphan.parent.mkdir(parents=True)
        self.orphan.write_bytes(b"orphan fixture")
        self.unknown = self.images / "u" / "Unknown" / "folder.jpg"
        self.unknown.parent.mkdir(parents=True)
        self.unknown.write_bytes(b"unknown preserve")
        mapping = json.dumps([{"prefix": "/config/metadata/People", "root": str(self.images)}])
        values = dict(DATA_DIR=str(self.data), JELLYFIN2_DB=str(self.database),
                      JELLYFIN_METADATA_LIBRARY_DIR=str(self.library),
                      JELLYFIN_METADATA_LIBRARY_PREFIX="/config/metadata/library",
                      JELLYFIN_METADATA_EXTERNAL_ROOTS=mapping,
                      VOD_MAINTENANCE_ENABLED=True, VOD_JELLYFIN_ENABLED=True)
        for key, value in values.items():
            p = patch.object(config, key, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(os.environ, VOD_WEB_PEOPLE_CLEANUP_ENABLED="1",
                       VOD_WORKBENCH_PEOPLE_IMAGES_DIR=str(self.images),
                       VOD_WORKBENCH_PEOPLE_IMAGES_PREFIX="/config/metadata/People")
        p.start()
        self.addCleanup(p.stop)
        self.scan = {"id": "fixture-scan", "state": "Idle", "status": "Completed", "completed": "2026-11-27T00:00:00Z"}
        p = patch.object(people, "_scan_state", return_value=self.scan)
        p.start()
        self.addCleanup(p.stop)

    def preview(self):
        return ops.preview("people_orphan_images", {"kind": "global"}, {})

    def execute(self, preview, cancelled=lambda: False):
        with patch.object(people, "maintenance_window", return_value=contextlib.nullcontext()):
            return ops.execute_operation("people_orphan_images", {"kind": "global"},
                                         {"_preview_id": preview["preview_id"]}, emit=lambda _: None, cancelled=cancelled)

    def test_exact_frozen_orphan_removed_unknown_and_references_kept(self):
        preview = self.preview()
        self.assertTrue(preview["executable"])
        self.assertEqual([change["file"] for change in preview["changes"]], ["o/Orphan/folder.jpg"])
        self.assertNotIn(str(self.root), json.dumps(preview))
        self.assertTrue(self.orphan.exists())
        result = self.execute(preview)
        self.assertEqual(result["changed"], 1)
        self.assertFalse(self.orphan.exists())
        self.assertTrue(self.unknown.exists())
        self.assertEqual(len(list((self.images / "a").rglob("*.jpg"))), 100)

    def test_new_reference_rejects_whole_plan(self):
        preview = self.preview()
        con = sqlite3.connect(self.database)
        con.execute("INSERT INTO BaseItemImageInfos VALUES(?)", ("/config/metadata/People/o/Orphan/folder.jpg",))
        con.commit()
        con.close()
        with self.assertRaises(WorkbenchError):
            self.execute(preview)
        self.assertTrue(self.orphan.exists())

    def test_new_active_mapping_prevents_removal(self):
        preview = self.preview()
        con = sqlite3.connect(self.database)
        con.execute("INSERT INTO PeopleBaseItemMap VALUES(?,?)", (1000, "movie"))
        con.commit()
        con.close()
        with self.assertRaises(WorkbenchError):
            self.execute(preview)
        self.assertTrue(self.orphan.exists())

    def test_changed_file_permissions_or_scan_refused(self):
        preview = self.preview()
        self.orphan.chmod(0o600)
        with self.assertRaises(WorkbenchError):
            self.execute(preview)
        self.assertTrue(self.orphan.exists())
        preview = self.preview()
        self.scan["completed"] = "changed"
        # The result object from a reader is independent, like real HTTP JSON.
        with patch.object(people, "_scan_state", return_value=dict(self.scan)):
            with self.assertRaises(WorkbenchError):
                self.execute(preview)

    def test_frozen_scope_does_not_expand_to_new_orphan(self):
        preview = self.preview()
        new = self.orphan.parent / "other.jpg"
        new.write_bytes(b"new file")
        self.execute(preview)
        self.assertTrue(new.exists())

    def test_small_or_unknown_reference_sample_refuses(self):
        con = sqlite3.connect(self.database)
        con.execute("DELETE FROM PeopleBaseItemMap WHERE PeopleId=0")
        con.commit()
        con.close()
        with self.assertRaises(WorkbenchError):
            self.preview()

    def test_symlink_and_mapping_mismatch_refused(self):
        (self.images / "escape").symlink_to(self.library, target_is_directory=True)
        with self.assertRaises(WorkbenchError):
            self.preview()
        (self.images / "escape").unlink()
        with patch.dict(os.environ, VOD_WORKBENCH_PEOPLE_IMAGES_PREFIX="/other"):
            with self.assertRaises(WorkbenchError):
                self.preview()

    def test_default_disabled_is_read_free_and_cancel_writes_nothing(self):
        with patch.dict(os.environ, VOD_WEB_PEOPLE_CLEANUP_ENABLED="0"), patch.object(people, "_audit", side_effect=AssertionError("scan")):
            self.assertFalse(self.preview()["executable"])
        preview = self.preview()
        self.assertEqual(self.execute(preview, lambda: True)["status"], "cancelled")
        self.assertTrue(self.orphan.exists())


if __name__ == "__main__":
    unittest.main()
