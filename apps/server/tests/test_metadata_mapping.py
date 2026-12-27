"""Metadata reference mappings never infer a host layout or drop unknown paths."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
TMP=tempfile.TemporaryDirectory(prefix='vod-metadata-')
os.environ.update(VOD_BASE_DIR=TMP.name,VOD_DATA_DIR=str(Path(TMP.name)/'data'),VOD_JELLYFIN_ENABLED='0',AI_PARSE_ENABLED='0',SELFHEAL_ENABLED='0')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.workers.cleanup import metadata_cleanup
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db

class MetadataMappingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="metadata-library-fixture-")
        self.addCleanup(self.temp.cleanup)
        self.library = Path(self.temp.name) / "library"
        (self.library / "aa").mkdir(parents=True)
        (self.library / "aa/poster.jpg").write_bytes(b"synthetic image")

    def references(self,paths):
        con=sqlite3.connect(':memory:')
        con.execute('CREATE TABLE BaseItemImageInfos(Path TEXT)')
        con.executemany('INSERT INTO BaseItemImageInfos VALUES (?)',[(p,) for p in paths])
        try:
            with patch.object(config,'JELLYFIN_METADATA_LIBRARY_PREFIX','/custom/jf/library'):
                return metadata_cleanup._metadata_references(con,str(self.library))
        finally:con.close()

    def test_explicit_custom_mapping_and_unrelated_remote_url(self):
        self.assertEqual(self.references(['/custom/jf/library/aa/poster.jpg','https://images.example/a.jpg']),{str(self.library / 'aa/poster.jpg')})

    def test_unknown_local_prefix_is_not_silently_filtered(self):
        with self.assertRaises(metadata_cleanup.MetadataCleanupError):
            self.references(['/custom/jf/library/aa/poster.jpg','/unknown/images/a.jpg'])

    def test_parent_reference_cannot_escape_local_root(self):
        with self.assertRaises(metadata_cleanup.MetadataCleanupError):
            self.references(['/custom/jf/library/../../other.jpg'])

    def test_same_size_replacement_after_orphan_inventory_is_preserved(self):
        database = Path(self.temp.name) / "fixture.db"
        with sqlite3.connect(database) as con:
            con.execute("CREATE TABLE BaseItemImageInfos(Path TEXT)")
            for i in range(100):
                (self.library / f"{i}.jpg").write_bytes(b"live")
                con.execute("INSERT INTO BaseItemImageInfos VALUES (?)", (f"/library/{i}.jpg",))
        poster = self.library / "aa/poster.jpg"
        plan = metadata_cleanup._plan_orphan_metadata

        def replace(*args, **kwargs):
            result = plan(*args, **kwargs)
            new = self.library / "replacement"
            new.write_bytes(b"x" * poster.stat().st_size)
            new.replace(poster)
            return result

        with patch.object(config, "JELLYFIN_METADATA_LIBRARY_DIR", str(self.library)), \
                patch.object(config, "JELLYFIN_METADATA_LIBRARY_PREFIX", "/library"), \
                patch.object(metadata_cleanup, "JF_DB", str(database)), \
                patch.object(metadata_cleanup, "_plan_orphan_metadata", side_effect=replace), \
                patch.object(coordination, "ensure_idle"), \
                self.assertRaisesRegex(metadata_cleanup.MetadataCleanupError, "file_changed_during_cleanup"):
            metadata_cleanup.prune_jellyfin2_orphan_metadata(strict=True, verbose=False)
        self.assertEqual(poster.read_bytes(), b"x" * len(b"synthetic image"))

    def test_reference_database_replaced_after_second_read_stops_unlink(self):
        database = Path(self.temp.name) / "db"
        newer = Path(self.temp.name) / "new"
        for target in (database, newer):
            with sqlite3.connect(target) as con:
                con.execute("CREATE TABLE BaseItemImageInfos(Path TEXT)")
                for i in range(100):
                    (self.library / f"{i}.jpg").write_bytes(b"live")
                    con.execute("INSERT INTO BaseItemImageInfos VALUES (?)", (f"/library/{i}.jpg",))
                if target == newer:
                    con.execute("INSERT INTO BaseItemImageInfos VALUES ('/library/aa/poster.jpg')")
        refs = metadata_cleanup._metadata_references
        reads = 0

        def changed(*args, **kwargs):
            nonlocal reads
            reads += 1
            result = refs(*args, **kwargs)
            if reads == 2:
                newer.replace(database)
            return result

        with patch.object(config, "JELLYFIN_METADATA_LIBRARY_DIR", str(self.library)), \
                patch.object(config, "JELLYFIN_METADATA_LIBRARY_PREFIX", "/library"), \
                patch.object(metadata_cleanup, "JF_DB", str(database)), \
                patch.object(metadata_cleanup, "_metadata_references", side_effect=changed), \
                patch.object(coordination, "ensure_idle"), \
                self.assertRaisesRegex(metadata_cleanup.MetadataCleanupError, "references_unavailable"):
            metadata_cleanup.prune_jellyfin2_orphan_metadata(strict=True, verbose=False)
        self.assertEqual((self.library / "aa/poster.jpg").read_bytes(), b"synthetic image")

    def test_prune_unconfigured_never_uses_default_host_tree(self):
        with patch.object(config,'JELLYFIN_METADATA_LIBRARY_DIR',''),patch.object(config,'JELLYFIN_METADATA_LIBRARY_PREFIX',''),patch.object(coordination,'ensure_idle'),patch.object(metadata_cleanup,'_plan_orphan_metadata') as plan:
            self.assertEqual(metadata_cleanup.prune_jellyfin2_orphan_metadata(),(0,0))
            plan.assert_not_called()

def tearDownModule():
    if hasattr(db._local,'conn'):
        db._local.conn.close();del db._local.conn
    TMP.cleanup()
if __name__=='__main__':unittest.main(verbosity=2)
