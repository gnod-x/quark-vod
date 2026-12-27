import contextlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.config import config
from quark_vod.workers.cleanup import metadata_cleanup
from quark_vod.application.library import workbench_operations as ops, workbench_metadata as metadata
from quark_vod.application.library.workbench_library import WorkbenchError

class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name);self.images=self.root/'metadata'/'library';self.images.mkdir(parents=True);self.data=self.root/'data';self.data.mkdir(mode=0o700);self.people=self.root/'metadata'/'People';self.people.mkdir()
        self.db=self.root/'jf.db';con=sqlite3.connect(self.db);con.execute('CREATE TABLE BaseItemImageInfos(Path)')
        for index in range(100):
            path=self.images/f'{index:03}.jpg';path.write_bytes(b'kept');con.execute('INSERT INTO BaseItemImageInfos VALUES(?)',('/config/metadata/library/'+path.name,))
        # Explicit external People namespace remains outside the cleanup scope.
        (self.people/'active.jpg').write_bytes(b'person');con.execute('INSERT INTO BaseItemImageInfos VALUES(?)',('/config/metadata/People/active.jpg',));con.commit();con.close()
        self.orphan=self.images/'orphan.jpg';self.orphan.write_bytes(b'orphan')
        mapping=json.dumps([{'prefix':'/config/metadata/People','root':str(self.people)}])
        for key,value in dict(DATA_DIR=str(self.data),JELLYFIN2_DB=str(self.db),JELLYFIN_METADATA_LIBRARY_DIR=str(self.images),JELLYFIN_METADATA_LIBRARY_PREFIX='/config/metadata/library',JELLYFIN_METADATA_EXTERNAL_ROOTS=mapping,VOD_MAINTENANCE_ENABLED=True,VOD_JELLYFIN_ENABLED=True).items():
            p=patch.object(config,key,value);p.start();self.addCleanup(p.stop)
        p=patch.object(metadata_cleanup,'JF_DB',str(self.db));p.start();self.addCleanup(p.stop)
        p=patch.dict(os.environ,{'VOD_WORKBENCH_METADATA_CLEANUP_ENABLED':'1'});p.start();self.addCleanup(p.stop)
        self.scan={'Id':'scan','Key':'RefreshLibrary','State':'Idle','LastExecutionResult':{'Status':'Completed','EndTimeUtc':'2026-11-27T00:00:00Z'}}
        from quark_vod.integrations.hometheater import skip_manager
        p=patch.object(skip_manager,'_api',side_effect=lambda *args:[self.scan]);p.start();self.addCleanup(p.stop)
    def preview(self):return ops.preview('metadata_orphan_cleanup',{'kind':'global'},{})
    def execute(self,p,cancelled=lambda:False):
        with patch.object(metadata,'maintenance_window',return_value=contextlib.nullcontext()):return ops.execute_operation('metadata_orphan_cleanup',{'kind':'global'},{'_preview_id':p['preview_id']},emit=lambda _:None,cancelled=cancelled)
    def test_real_audit_frozen_delete_keeps_all_references_and_people(self):
        p=self.preview();self.assertTrue(p['executable']);self.assertEqual(p['changes'][0]['file'],'orphan.jpg');self.assertTrue(self.orphan.exists());self.assertNotIn(str(self.root),json.dumps(p));result=self.execute(p);self.assertEqual(result['changed'],1);self.assertFalse(self.orphan.exists());self.assertEqual(len(list(self.images.glob('*.jpg'))),100);self.assertTrue((self.people/'active.jpg').exists())
    def test_changed_candidate_rejected_before_any_delete(self):
        p=self.preview();self.orphan.write_bytes(b'changed')
        with self.assertRaises(WorkbenchError):ops.queued_payload(p['preview_id'])
        self.assertTrue(self.orphan.exists())
    def test_new_reference_prevents_delete(self):
        p=self.preview();con=sqlite3.connect(self.db);con.execute('INSERT INTO BaseItemImageInfos VALUES(?)',('/config/metadata/library/orphan.jpg',));con.commit();con.close()
        with self.assertRaises(WorkbenchError):self.execute(p)
        self.assertTrue(self.orphan.exists())
    def test_scan_running_or_failed_refuses_preview(self):
        for state,status in [('Running','Completed'),('Idle','Failed')]:
            self.scan['State']=state;self.scan['LastExecutionResult']['Status']=status
            with self.assertRaises(WorkbenchError):self.preview()
    def test_unmapped_external_reference_or_symlink_refuses(self):
        with patch.object(config,'JELLYFIN_METADATA_EXTERNAL_ROOTS','[]'):
            with self.assertRaises(WorkbenchError):self.preview()
        (self.images/'escape').symlink_to(self.people,target_is_directory=True)
        with self.assertRaises(WorkbenchError):self.preview()
    def test_cancel_no_deletion_and_disabled_no_scan(self):
        p=self.preview();result=self.execute(p,lambda:True);self.assertEqual(result['status'],'cancelled');self.assertTrue(self.orphan.exists())
        with patch.dict(os.environ,{'VOD_WORKBENCH_METADATA_CLEANUP_ENABLED':'0'}),patch.object(metadata,'_audit',side_effect=AssertionError('no scan')):self.assertFalse(self.preview()['executable'])
    def test_new_orphan_after_preview_never_expands_plan(self):
        p=self.preview();new=self.images/'new-orphan.jpg';new.write_bytes(b'new');self.execute(p);self.assertTrue(new.exists());self.assertFalse(self.orphan.exists())
    def test_legacy_scan_endpoint_override_rejected_before_request(self):
        from quark_vod.integrations.hometheater import skip_manager
        with patch.object(skip_manager,'JELLYFIN_API_BASE','https://legacy-instance.invalid'),patch.object(skip_manager,'_api',side_effect=AssertionError('no legacy request')):
            with self.assertRaises(WorkbenchError) as caught:self.preview()
        self.assertEqual(caught.exception.code,'workbench_jellyfin2_endpoint_mismatch')
if __name__=='__main__':unittest.main()
