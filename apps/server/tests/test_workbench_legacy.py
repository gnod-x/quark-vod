"""Synthetic manual-stage/people adapters; no live network or account operations."""
from contextlib import ExitStack, nullcontext
import copy
import os
import sqlite3
import urllib.parse
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import job_store
from quark_vod.application.library import workbench_legacy as l
from quark_vod.application.library.workbench_library import WorkbenchError
from quark_vod.workers.automation import ai_night_worker as night
from quark_vod.integrations.hometheater import tmdb_populate

ORIGINAL_API=l._api
ORIGINAL_GATE=l._gate
SCOPE={'kind':'global'}
class LegacyWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='vod-manual-fixture-');self.root=Path(self.temp.name)
        self.stack=ExitStack()
        self.stack.enter_context(patch.object(config,'DATA_DIR',str(self.root)))
        self.stack.enter_context(patch.object(l,'_gate',return_value=[]))
        self.api=self.stack.enter_context(patch.object(l,'_api'))
        self.body={'Items':[{'Id':'fixture-item','Name':'Fixture','People':[
            {'Id':'actor','Name':'Actor','Type':'Actor'},{'Id':'writer','Name':'Writer','Type':'Writer'},
            {'Id':'unknown','Name':'Unknown'}]}],'TotalRecordCount':1}
        self.api.return_value=self.body
        self.stack.enter_context(patch.object(l,'maintenance_window',return_value=nullcontext()))

    def tearDown(self):
        self.stack.close();self.temp.cleanup()

    def prepare(self,op='people_governance',params=None):
        return l.prepare(op,SCOPE,params or {},[])

    def test_preview_only_get_and_unknown_roles_retained(self):
        preview=self.prepare()
        self.assertTrue(preview['executable'])
        self.assertEqual(preview['changes'][0]['changes'],1)
        self.assertTrue(all(c.args[0]=='GET' for c in self.api.call_args_list))
        self.assertEqual([p['Id'] for p in preview['snapshot']['items'][0]['kept']],['actor','unknown'])

    def test_gates_default_off_and_no_ai_probe_during_preview(self):
        with patch.object(l,'_gate',return_value=['manual-write-disabled']),patch.object(l,'_stage_snapshot',return_value={'tree':{'count':2}}),patch.object(night,'probe_free_models',side_effect=AssertionError('no AI in preview')):
            value=self.prepare('night_plot')
        self.assertFalse(value['executable']);self.assertIn('manual-write-disabled',value['warnings'])

    def test_changed_snapshot_rejected(self):
        value=self.prepare()
        self.api.return_value=copy.deepcopy(self.body)
        self.api.return_value['Items'][0]['People'][0]['Name']='Changed'
        with self.assertRaises(WorkbenchError):l.validate('people_governance',SCOPE,{},[],value['snapshot'])

    def test_governance_verifies_api_and_records_receipt(self):
        snap=self.prepare()['snapshot'];entry=snap['items'][0]
        original=copy.deepcopy(self.body['Items'][0]);verified={**original,'People':entry['kept']}
        calls=[]
        def api(method,path,payload=None):
            calls.append((method,path,payload))
            if path.startswith('/Items?'):return self.body
            if method=='POST':return {}
            return original if not any(c[0]=='POST' for c in calls) else verified
        self.api.side_effect=api
        result=l.execute('people_governance',SCOPE,{},[],snap,emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'complete');self.assertEqual(result['changed'],1)
        self.assertEqual([r['state'] for r in l._receipts()],['confirmed'])
        self.assertEqual([p['Type'] for p in calls[-2][2]['People'] if 'Type' in p],['Actor'])

    def test_unknown_post_blocks_retries_and_preserves_receipt(self):
        snap=self.prepare()['snapshot']
        def api(method,path,payload=None):
            if path.startswith('/Items?'):return self.body
            if method=='GET':return self.body['Items'][0]
            raise WorkbenchError('workbench_people_unknown',409)
        self.api.side_effect=api
        result=l.execute('people_governance',SCOPE,{},[],snap,emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'unknown');self.assertTrue(l._pending())
        self.assertFalse(self.prepare()['executable'])
        with self.assertRaises(WorkbenchError):l.execute('people_governance',SCOPE,{},[],snap,emit=lambda _:None,cancelled=lambda:False)
        self.assertTrue(self.prepare('people_inspect')['executable'])

    def test_explicit_forbidden_is_partial_and_does_not_forge_completion(self):
        snap=self.prepare()['snapshot']
        def api(method,path,payload=None):
            if path.startswith('/Items?'):return self.body
            if method=='GET':return self.body['Items'][0]
            raise WorkbenchError('workbench_people_rejected',409)
        self.api.side_effect=api
        result=l.execute('people_governance',SCOPE,{},[],snap,emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'partial');self.assertEqual(result['completed'],0)
        self.assertFalse(l._pending())

    def test_avatar_single_person_must_be_missing_in_server_enumeration(self):
        self.api.return_value={'Items':[{'Id':'fixture-person','Name':'Actor','ImageTags':{}}],'TotalRecordCount':1}
        value=self.prepare('people_avatar_recover',{'person_id':'fixture-person'})
        self.assertTrue(value['executable']);self.assertEqual(value['changes'][0]['person_id'],'fixture-person')
        wrong=self.prepare('people_avatar_recover',{'person_id':'outside-person'})
        self.assertFalse(wrong['executable'])
        with self.assertRaises(WorkbenchError):l._parameters('people_avatar_recover',SCOPE,{'person_id':'../etc'})

    def test_avatar_ack_is_not_claimed_downloaded(self):
        params={'person_id':'fixture-person'}
        self.api.return_value={'Items':[{'Id':'fixture-person','Name':'Actor','ImageTags':{}}],'TotalRecordCount':1}
        snap=self.prepare('people_avatar_recover',params)['snapshot']
        def api(method,path,payload=None):
            if path.startswith('/Persons?'):return self.api.return_value
            return {'Id':'fixture-person','ImageTags':{}} if method=='GET' else {}
        self.api.side_effect=api
        result=l.execute('people_avatar_recover',SCOPE,params,[],snap,emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['completed'],1);self.assertEqual(result['changed'],0)
        self.assertIn('核验实际头像',result['message'])

    def test_pagination_is_explicit_and_bounded(self):
        self.prepare(params={'limit':10,'start_index':20})
        self.assertIn('StartIndex=20',self.api.call_args.args[1])
        for params in ({'limit':0},{'start_index':True},{'start_index':-1},{'path':'/private'}):
            with self.assertRaises(WorkbenchError):l._parameters('people_governance',SCOPE,params)

    def test_cancel_before_mutation_does_not_write_receipt(self):
        snap=self.prepare()['snapshot']
        self.api.reset_mock()
        result=l.execute('people_governance',SCOPE,{},[],snap,emit=lambda _:None,cancelled=lambda:True)
        self.assertEqual(result['status'],'cancelled');self.api.assert_not_called();self.assertEqual(l._receipts(),[])

    def test_night_phase_runs_only_selected_function_and_reports_partial(self):
        def action():night.incomplete('fixture_unconfirmed')
        with patch.object(l,'_night_lock',return_value=nullcontext()),patch.object(night,'init_state_db'),patch.object(night,'is_timeout',return_value=False),patch.object(night,'run_library_integrity_check',side_effect=action) as selected,patch.object(night,'main',side_effect=AssertionError('no batch main')),patch.object(night,'probe_free_models',side_effect=AssertionError('non AI phase')):
            result=l._execute_night('night_artwork', {}, lambda _: None, lambda: False, night=night)
        selected.assert_called_once();self.assertEqual(result['status'],'partial')
        self.assertIn('fixture_unconfirmed',result['warnings'])

    def test_worker_loads_night_stage_only_after_preview_revalidation(self):
        from quark_vod.application.library import workbench_operations as operations
        from quark_vod.workers.scheduler import workbench_child

        op = "night_source_audit"
        frozen = {"tree": {"count": 1}}
        record = {
            "operation_id": op, "scope": SCOPE, "parameters": {},
            "files": {"_extension": {"snapshot": frozen}},
        }
        with (
            patch.object(operations, "load_preview", return_value=record),
            patch.object(l, "_stage_snapshot", return_value=frozen) as snapshot,
            patch.object(l, "_night_lock", return_value=nullcontext()),
            patch.object(night, "init_state_db"),
            patch.object(night, "is_timeout", return_value=False),
            patch.object(night, "run_vod_source_audit_and_lock") as audit,
            patch.object(workbench_child, "_load_night", wraps=workbench_child._load_night) as load,
        ):
            args = (op, SCOPE, {"_preview_id": "fixture"})
            options = {"emit": lambda _: None, "cancelled": lambda: False}
            with self.assertRaises(WorkbenchError):
                operations.execute_operation(*args, **options)
            snapshot.return_value = {"tree": {"count": 2}}
            with self.assertRaises(WorkbenchError):
                operations.execute_operation(*args, **options, load_night=load)
            load.assert_not_called()
            audit.assert_not_called()
            snapshot.return_value = frozen
            result = operations.execute_operation(*args, **options, load_night=load)
            self.assertEqual(result["status"], "complete")
            load.assert_called_once_with()
            audit.assert_called_once_with()

    def test_night_unknown_jellyfin_post_is_durable_and_not_replayed(self):
        import urllib.request
        def action():
            request=urllib.request.Request(config.JELLYFIN2_API+'/Items/fixture-person',
                     data=b'{"Overview":"fixture"}',method='POST')
            try:l.api_http.urlopen(request,timeout=1)
            except Exception:pass
        with patch.object(l,'_night_lock',return_value=nullcontext()),patch.object(night,'init_state_db'),patch.object(night,'is_timeout',return_value=False),patch.object(night,'run_library_integrity_check',side_effect=action),patch.object(l.api_http,'urlopen',side_effect=OSError('fixture lost response')) as network:
            first=l._execute_night('night_artwork', {}, lambda _: None, lambda: False, night=night)
            second=l._execute_night('night_artwork', {}, lambda _: None, lambda: False, night=night)
        self.assertEqual(first['status'],'unknown');self.assertEqual(second['status'],'unknown')
        self.assertEqual(network.call_count,1)
        self.assertEqual(l._receipts()[0]['item_id'],'/Items/fixture-person')

    def test_manual_stage_shares_existing_night_lock(self):
        from quark_vod.integrations.hometheater import paths
        from quark_vod.infrastructure.database.coordination import Busy
        with patch.object(paths,'DATA_DIR',str(self.root)),patch.object(night,'LOCK_FILE',str(self.root/'ai_night_worker.lock')):
            with l._night_lock():
                with self.assertRaises(Busy):
                    with l._night_lock():pass
                self.assertFalse(night.acquire_single_instance_lock())
            night.release_single_instance_lock()

    def orphan_setup(self,count=100):
        db=self.root/'jf.sqlite';con=sqlite3.connect(db)
        con.executescript('CREATE TABLE Peoples(Id,Name);CREATE TABLE PeopleBaseItemMap(PeopleId,ItemId);CREATE TABLE BaseItems(Id,Name,Type);')
        self.people=[]
        for index in range(count):
            pid='active-'+str(index);name='Active '+str(index)
            con.execute('INSERT INTO Peoples VALUES(?,?)',(pid,name));con.execute('INSERT INTO PeopleBaseItemMap VALUES(?,?)',(pid,'movie'))
            con.execute('INSERT INTO BaseItems VALUES(?,?,?)',(pid,name,'MediaBrowser.Controller.Entities.Person'))
            self.people.append({'Id':pid,'Name':name,'Type':'Person'})
        con.execute('INSERT INTO BaseItems VALUES(?,?,?)',('orphan-person','Orphan Person','MediaBrowser.Controller.Entities.Person'))
        con.commit();con.close();self.people.append({'Id':'orphan-person','Name':'Orphan Person','Type':'Person'})
        self.stack.enter_context(patch.object(config,'JELLYFIN2_DB',str(db)))
        self.stack.enter_context(patch.dict(os.environ,{'VOD_WEB_PEOPLE_CLEANUP_ENABLED':'1'}))
        self.stack.enter_context(patch.object(l,'_orphan_scan',return_value={'status':'Completed','state':'Idle','completed':'fixture'}))
        self.deleted=[]
        def api(method,path,payload=None,**kwargs):
            if path.startswith('/Persons?'):
                query=urllib.parse.parse_qs(urllib.parse.urlsplit(path).query);start=int(query['StartIndex'][0])
                return {'Items':self.people[start:start+100],'TotalRecordCount':len(self.people)}
            if method=='DELETE':
                self.deleted.append(path);return {}
            if method=='GET' and kwargs.get('missing_ok') and self.deleted:return None
            if method=='GET':return self.people[-1]
            raise AssertionError((method,path))
        self.api.side_effect=api
        return db

    def test_orphan_person_complete_pagination_and_exact_delete_verified_404(self):
        self.orphan_setup()
        value=self.prepare('people_orphan_entities')
        self.assertTrue(value['executable']);self.assertEqual(value['changes'][0]['person_id'],'orphan-person')
        self.assertEqual(value['snapshot']['active_count'],100)
        self.assertEqual(len([c for c in self.api.call_args_list if '/Persons?' in c.args[1]]),2)
        result=l.execute('people_orphan_entities',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'complete');self.assertEqual(result['changed'],1)
        self.assertEqual(self.deleted,['/Items/orphan-person']);self.assertFalse(l._pending())

    def test_orphan_person_small_or_incomplete_reference_sample_refuses(self):
        self.orphan_setup(99)
        self.assertFalse(self.prepare('people_orphan_entities')['executable']);self.assertEqual(self.deleted,[])
        self.api.assert_not_called()

    def test_orphan_person_new_reference_blocks_delete(self):
        db=self.orphan_setup();value=self.prepare('people_orphan_entities')
        con=sqlite3.connect(db);con.execute('INSERT INTO Peoples VALUES(?,?)',('orphan-ref','Orphan Person'));con.execute('INSERT INTO PeopleBaseItemMap VALUES(?,?)',('orphan-ref','movie'));con.commit();con.close()
        with self.assertRaises(WorkbenchError):l.execute('people_orphan_entities',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(self.deleted,[])

    def test_orphan_person_incomplete_pagination_never_deletes(self):
        self.orphan_setup()
        def api(method,path,payload=None,**kwargs):
            return {'Items':self.people[:100] if 'StartIndex=0' in path else [],'TotalRecordCount':101}
        self.api.side_effect=api
        self.assertFalse(self.prepare('people_orphan_entities')['executable']);self.assertEqual(self.deleted,[])

    def test_orphan_person_delete_ack_without_404_retains_unknown(self):
        self.orphan_setup();value=self.prepare('people_orphan_entities')
        original=self.api.side_effect
        def api(method,path,payload=None,**kwargs):
            if kwargs.get('missing_ok'):return self.people[-1]
            return original(method,path,payload,**kwargs)
        self.api.side_effect=api
        result=l.execute('people_orphan_entities',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'unknown');self.assertTrue(l._pending())
        with self.assertRaises(WorkbenchError):l.execute('people_orphan_entities',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(len(self.deleted),1)

    def test_orphan_person_disabled_does_not_enumerate(self):
        with patch.dict(os.environ,{'VOD_WEB_PEOPLE_CLEANUP_ENABLED':'0'}),patch.object(l,'_orphan_snapshot',side_effect=AssertionError('disabled scan')):
            self.assertFalse(self.prepare('people_orphan_entities')['executable'])

    def test_orphan_delete_accepted_but_verification_forbidden_remains_unknown(self):
        self.orphan_setup();value=self.prepare('people_orphan_entities')
        original=self.api.side_effect
        def api(method,path,payload=None,**kwargs):
            if kwargs.get('missing_ok'):raise WorkbenchError('workbench_people_rejected',409)
            return original(method,path,payload,**kwargs)
        self.api.side_effect=api
        result=l.execute('people_orphan_entities',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'unknown');self.assertTrue(l._pending())

    def test_corrupt_receipt_never_falls_back_to_empty(self):
        with job_store.locked() as directory:job_store.write_json(directory,l.RECEIPTS,{})
        with self.assertRaises(WorkbenchError):l._pending()

    def test_reconcile_orphan_404_confirms_without_delete(self):
        l._receipt('a'*64,'unknown',operation_id='people_orphan_entities',item_id='fixture-person')
        self.api.return_value=None;self.api.side_effect=None
        value=self.prepare('people_reconcile')
        result=l.execute('people_reconcile',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'complete');self.assertEqual(result['completed'],1)
        self.assertFalse(l._pending());self.assertTrue(all(c.args[0]=='GET' for c in self.api.call_args_list))

    def test_reconcile_projected_people_hash_confirms_no_repost(self):
        people=[{'Id':'actor','Type':'Actor'}]
        l._receipt('b'*64,'unknown',operation_id='people_governance',item_id='fixture-item',expected_hash=l._hash(people))
        self.api.return_value={'Id':'fixture-item','People':people}
        value=self.prepare('people_reconcile')
        result=l.execute('people_reconcile',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['completed'],1);self.assertFalse(l._pending())
        self.assertTrue(all(c.args[0]=='GET' for c in self.api.call_args_list))

    def test_reconcile_does_not_ack_unproven_write_or_night_stage(self):
        l._receipt('c'*64,'unknown',operation_id='people_orphan_entities',item_id='fixture-person')
        l._receipt('d'*64,'unknown',operation_id='night_plot',item_id='/Items/fixture')
        self.api.return_value={'Id':'fixture-person','Name':'Still here','Type':'Person'}
        value=self.prepare('people_reconcile')
        result=l.execute('people_reconcile',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'partial');self.assertEqual(result['failed'],2);self.assertTrue(l._pending())
        self.assertTrue(all(c.args[0]=='GET' for c in self.api.call_args_list))

    def test_reconcile_avatar_requires_exact_person_and_primary_projection(self):
        l._receipt('e'*64,'unknown',operation_id='people_avatar_recover',item_id='fixture-person')
        for malformed in ([], "unexpected", 1, {"Primary":True}, {"Primary":""}):
            self.api.return_value={"Id":"fixture-person","Type":"Person","ImageTags":malformed}
            value=self.prepare('people_reconcile')
            result=l.execute('people_reconcile',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
            self.assertEqual(result['status'],'partial');self.assertTrue(l._pending())
        for wrong in ({"Id":"different-person","Type":"Person","ImageTags":{"Primary":"fixture-hash"}},
                      {"Id":"fixture-person","Type":"Movie","ImageTags":{"Primary":"fixture-hash"}}):
            self.api.return_value=wrong;value=self.prepare('people_reconcile')
            self.assertEqual(l.execute('people_reconcile',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)['status'],'partial')
        self.api.return_value={"Id":"fixture-person","Type":"Person","ImageTags":{"Primary":"fixture-hash"}}
        value=self.prepare('people_reconcile')
        result=l.execute('people_reconcile',SCOPE,{},[],value['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'complete');self.assertFalse(l._pending())
        self.assertTrue(all(c.args[0]=='GET' for c in self.api.call_args_list))

    def test_reconcile_requires_frozen_receipts_and_accepts_disabled_write_switches(self):
        l._receipt('f'*64,'unknown',operation_id='people_orphan_entities',item_id='fixture-person')
        value=self.prepare('people_reconcile')
        l._receipt('f'*64,'confirmed')
        self.api.reset_mock()
        with self.assertRaises(WorkbenchError) as caught:
            l.validate('people_reconcile',SCOPE,{},[],value['snapshot'])
        self.assertEqual(caught.exception.code,'workbench_receipt_changed');self.api.assert_not_called()
        # The read-only gate does not depend on maintenance or any people-write opt-in.
        with patch.object(config,'VOD_JELLYFIN_ENABLED',True),patch.object(config,'VOD_MAINTENANCE_ENABLED',False),patch.object(config,'get_jellyfin2_key',return_value='synthetic-fixture-only'),patch.dict(os.environ,{'VOD_WEB_PEOPLE_WRITE_ENABLED':'0','VOD_WEB_PEOPLE_CLEANUP_ENABLED':'0'}):
            self.assertEqual(ORIGINAL_GATE('people_reconcile'),[])

    def test_exact_jellyfin2_transport_never_follows_redirect_with_credentials(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                self.send_response(302 if self.path.startswith('/Items/') else 200)
                if self.path.startswith('/Items/'):self.send_header('Location','/redirect-target')
                self.end_headers()
                self.wfile.write(b'{}')
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with patch.object(config,'VOD_JELLYFIN_ENABLED',True),patch.object(config,'JELLYFIN2_API','http://127.0.0.1:'+str(server.server_port)),patch.object(config,'get_jellyfin2_key',return_value='synthetic-fixture-only'):
                # Invoke the original transport, not this test class's mock.
                with self.assertRaises(WorkbenchError) as caught:ORIGINAL_API('GET','/Items/fixture-person')
            self.assertEqual(caught.exception.code,'workbench_people_rejected')
            self.assertEqual(calls,['/Items/fixture-person'])
        finally:
            server.shutdown();server.server_close();thread.join(timeout=2)

    def test_tree_rejects_symlink_and_detects_changes(self):
        media=self.root/'media';media.mkdir();metadata=media/'movie.nfo'
        metadata.write_text('one');before=metadata.stat()
        first=l._tree(media);metadata.write_text('two')
        # Filesystems can reuse timestamps for rapid same-size writes. Make the
        # inventory metadata change explicit instead of relying on clock speed.
        os.utime(metadata,ns=(before.st_atime_ns,before.st_mtime_ns+1_000_000_000))
        self.assertNotEqual(first,l._tree(media))
        (media/'outside').symlink_to(self.root)
        with self.assertRaises(WorkbenchError):l._tree(media)

if __name__=='__main__':unittest.main()
