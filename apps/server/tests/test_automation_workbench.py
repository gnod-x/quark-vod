"""Offline workbench queue, authentication, cancellation and telemetry regression."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from fastapi import FastAPI
from fastapi.testclient import TestClient
from quark_vod.infrastructure.config import config, automation_settings as s
from quark_vod.infrastructure.storage import job_store
from quark_vod.workers.scheduler import automation_runner as r
from quark_vod.application.automation import automation_events as e
from quark_vod.api.admin.automation_api import create_router

class WorkbenchQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='vod-workbench-queue-')
        self.root=Path(self.temp.name)
        self.stack=ExitStack()
        self.stack.enter_context(patch.object(config,'DATA_DIR',str(self.root)))
        self.stack.enter_context(patch.object(config,'get_admin_token',return_value='fixture-admin'))
        self.stack.enter_context(patch.object(r,'_operation_spec',return_value={'cancellable':True,'timeout_seconds':10}))
        app=FastAPI();app.include_router(create_router())
        self.client=TestClient(app);self.stack.callback(self.client.close)
        self.auth={'Authorization':'Bearer fixture-admin'}

    def tearDown(self):
        self.stack.close();self.temp.cleanup()

    def enqueue(self,key='work:1',idem='fixture-key-1',**kw):
        return r.enqueue_operation('work_audit',{'work_key':key},{'_frozen':{}},0,
                                   preview_id='fixture-preview',idempotency_key=idem,**kw)

    def test_unknown_queue_commit_keeps_published_payload_and_idempotency(self):
        original = job_store.write_json

        def fail_after_publish(directory, name, value, **options):
            original(directory, name, value, **options)
            if name == r.STATE_FILE:
                raise OSError("directory sync failed after rename")

        with patch.object(job_store, "write_json", side_effect=fail_after_publish):
            with self.assertRaises(job_store.AutomationError):
                self.enqueue()
        state = json.loads((self.root / r.STATE_FILE).read_bytes())
        self.assertEqual(len(state["runs"]), 1)
        run_id = state["runs"][0]["id"]
        payload = json.loads((self.root / r._payload_name(run_id)).read_bytes())
        self.assertEqual(payload["operation_id"], "work_audit")
        self.assertEqual(self.enqueue()["run_id"], run_id)
        self.assertEqual(len(r.runs()["runs"]), 1)

    def test_unpublished_queue_payload_is_removed_only_after_reread(self):
        with patch.object(r, "_save", side_effect=OSError("before rename")):
            with self.assertRaises(job_store.AutomationError):
                self.enqueue()
        self.assertFalse(list(self.root.glob("automation-payload-*.json")))
        self.assertFalse((self.root / r.STATE_FILE).exists())

    def test_trusted_queue_identity_never_overwrites_existing_unknown_payload(self):
        from uuid import UUID

        run_id = "a" * 32
        target = self.root / r._payload_name(run_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'{"preserve":true}')
        target.chmod(0o600)
        with patch.object(r.uuid, "uuid4", return_value=UUID(hex=run_id)):
            with self.assertRaises(job_store.AutomationError):
                self.enqueue()
        self.assertEqual(target.read_bytes(), b'{"preserve":true}')
        self.assertFalse((self.root / r.STATE_FILE).exists())

    def test_malformed_events_are_never_reset_and_rewritten(self):
        job = self.enqueue()
        target = self.root / r.events.filename(job["run_id"])
        for raw in (b"[]", b"{}", b'{"next":1,"truncated":false,"events":[{"cursor":2}]}'):
            target.write_bytes(raw)
            target.chmod(0o600)
            with self.assertRaises(job_store.AutomationError), job_store.locked() as directory:
                r.events.append(directory, job["run_id"], {"stage": "done"})
            self.assertEqual(target.read_bytes(), raw)

    def test_manual_paused_and_retired(self):
        before=s.get_settings()
        job=r.enqueue('digest',0,manual_run=True)
        self.assertEqual(r.run_next()['status'],'dry_run')
        self.assertEqual(s.get_settings(),before)
        for manual in (False,True):
            with self.assertRaises(job_store.AutomationError) as cm:r.enqueue('auto_sync',0,manual_run=manual)
            self.assertEqual(cm.exception.code,'automation_task_retired')
        value=s.defaults();value['tasks']['auto_sync']['enabled']=True
        with self.assertRaises(job_store.AutomationError):s.update_settings(value)

    def test_idempotency_conflicts_scope_conflicts_and_revision(self):
        first=self.enqueue()
        self.assertEqual(self.enqueue(),first)
        with self.assertRaises(job_store.AutomationError) as cm:self.enqueue('work:2')
        self.assertEqual(cm.exception.code,'automation_idempotency_conflict')
        with self.assertRaises(job_store.AutomationError) as cm:self.enqueue(idem='fixture-key-2')
        self.assertEqual(cm.exception.code,'automation_task_busy')
        with self.assertRaises(job_store.AutomationError) as cm:
            r.enqueue_operation('work_audit',{'work_key':'work:2'},{},1,
                                preview_id='preview',idempotency_key='fixture-key-3')
        self.assertEqual(cm.exception.code,'automation_revision_conflict')
        self.assertEqual(len(r.runs()['runs']),1)
        self.assertNotIn('fixture-key', (self.root/r.STATE_FILE).read_text())

    def test_payload_bounds_and_private_permissions(self):
        for scope in ({'path':'/tmp/x'},{'work_key':'../../etc/passwd'},{'work_key':'safe','season':True}):
            with self.assertRaises(job_store.AutomationError):
                r.enqueue_operation('work_audit',scope,{},0,preview_id='preview',idempotency_key='fixture-key')
        with self.assertRaises(job_store.AutomationError):
            r.enqueue_operation('work_audit',{'work_key':'safe'},{'huge':'x'*40000},0,
                                preview_id='preview',idempotency_key='fixture-key')
        job=self.enqueue()
        for f in self.root.iterdir():self.assertEqual(f.stat().st_mode&0o777,0o600)
        self.assertTrue((self.root/r._payload_name(job['run_id'])).exists())

    def test_queue_full_and_cancelled_release(self):
        jobs=[self.enqueue('work:'+str(i),'fixture-key-'+str(i)) for i in range(r.MAX_QUEUE)]
        with self.assertRaises(job_store.AutomationError) as cm:self.enqueue('work:more','fixture-key-more')
        self.assertEqual(cm.exception.code,'automation_queue_full')
        response=r.cancel(jobs[0]['run_id'])
        self.assertEqual(response['status'],'cancelled')
        self.assertIsNone(r.run_next(run_id=jobs[0]['run_id']))
        self.assertEqual(self.enqueue('work:more','fixture-key-more')['status'],'queued')

    def test_authenticated_observation_and_cancel(self):
        for method,url,kwargs in [('get','/runs/'+'0'*32,{}),('get','/runs/'+'0'*32+'/events',{}),
                                  ('post','/runs/'+'0'*32+'/cancel',{'json':{}})]:
            self.assertEqual(getattr(self.client,method)('/api/admin/automation'+url,**kwargs).status_code,401)
        job=self.enqueue()
        base='/api/admin/automation/runs/'+job['run_id']
        self.assertEqual(self.client.get(base,headers=self.auth).json()['run']['status'],'queued')
        self.assertEqual(self.client.get(base+'/events?after=-1',headers=self.auth).status_code,400)
        self.assertEqual(self.client.post(base+'/cancel',headers=self.auth,json={'kill':True}).status_code,400)
        self.assertEqual(self.client.post(base+'/cancel',headers=self.auth,json={}).json()['status'],'cancelled')
        self.assertEqual(self.client.get('/api/admin/automation/runs/not-an-id',headers=self.auth).status_code,404)
        self.assertEqual(self.client.post('/api/admin/automation/tasks/digest/run',headers=self.auth,
                         json={'revision':0,'manual_run':True}).status_code,202)

    def test_events_bounded_redacted_and_cursor(self):
        job=self.enqueue()
        with job_store.locked() as directory:
            for i in range(120):
                e.append(directory,job['run_id'],{'stage':'audit','count':i,
                         'message':'https://private.invalid/?token=abc /private/media/file token=secret',
                         'cookie':'do-not-publish','result':{'password':'never','count':i}})
        data=r.run_events(job['run_id'])
        self.assertEqual(len(data['events']),e.MAX_EVENTS);self.assertTrue(data['truncated'])
        self.assertEqual(data['next_cursor'],120)
        self.assertEqual(r.run_events(job['run_id'],120)['events'],[])
        raw=json.dumps(data)
        for private in ('private.invalid','/private/','secret','do-not-publish','never'):
            self.assertNotIn(private,raw)
        detail=r.run_detail(job['run_id']);self.assertEqual(detail['result'],{'count':119})

    def test_operation_stdout_protocol_discards_unframed_and_oversize(self):
        self.enqueue()
        real_popen=subprocess.Popen
        code="import os;os.write(1,b'raw cookie=private\\n'+b'X'*9000+b'\\n'+b'QV_EVENT_1 '+b'{\\\"stage\\\":\\\"audit\\\",\\\"result\\\":{\\\"count\\\":2},\\\"message\\\":\\\"https://secret.invalid/?token=private\\\"}'+b'\\n')"
        def child(argv,**kw):
            self.assertEqual(argv[2],'quark_vod.workers.scheduler.workbench_child')
            return real_popen([sys.executable,'-c',code],**kw)
        with patch.object(r.subprocess,'Popen',side_effect=child):
            row=r.run_next()
        self.assertEqual(row['status'],'complete')
        detail=r.run_detail(row['id'])
        self.assertEqual(detail['result'],{'count':2})
        for f in self.root.glob('*events*'):
            self.assertNotIn('secret.invalid',f.read_text());self.assertNotIn('private',f.read_text())

    def test_automation_task_events_record_safe_failure_codes(self):
        job = r.enqueue('digest', 0, dry_run=False, manual_run=True)
        real_popen = subprocess.Popen
        event = {
            'stage': 'airing_item_failure',
            'status': 'partial',
            'error_code': 'upstream_unavailable',
            'count': 3,
            'message': 'See https://private.example.test/resource?token=synthetic and /private/file',
        }
        encoded = json.dumps(event, separators=(',', ':'))
        summary = {'stage': 'result', 'result': {'status': 'partial', 'count': 4,
                                               'changed': 1, 'failed': 3}}
        summary_bytes = json.dumps(summary).encode()
        code = (f"import os;os.write(1,b'QV_EVENT_1 '+{encoded.encode()!r}+b'\\n');"
                f"os.write(1,b'QV_EVENT_1 '+{summary_bytes!r}+b'\\n')")

        def child(argv, **kwargs):
            self.assertEqual(argv[2], 'quark_vod.workers.scheduler.automation_child')
            return real_popen([sys.executable, '-c', code], **kwargs)

        with patch.object(r.subprocess, 'Popen', side_effect=child):
            row = r.run_next(run_id=job['run_id'])

        self.assertEqual(row['status'], 'complete')
        result = r.run_events(job['run_id'])
        failure = next(event for event in result['events']
                       if event.get('error_code') == 'upstream_unavailable')
        self.assertEqual(failure['count'], 3)
        self.assertEqual(r.run_detail(job['run_id'])['result'], summary['result'])
        raw = json.dumps(result)
        self.assertNotIn('private.example.test', raw)
        self.assertNotIn('/private/file', raw)
        self.assertNotIn('synthetic', raw)
        self.assertNotIn('https://', raw)

    def test_running_legacy_cancellation_unsafe(self):
        job=r.enqueue('digest',0,False,manual_run=True)
        with job_store.locked() as directory:
            state=r._state(directory);state['runs'][0]['status']='running';r._save(directory,state)
        with self.assertRaises(job_store.AutomationError) as cm:r.cancel(job['run_id'])
        self.assertEqual(cm.exception.code,'automation_cancel_unsafe')

    def test_running_operation_cancel_cooperates_without_signal(self):
        job=self.enqueue()
        real_popen=subprocess.Popen
        def child(argv,**kw):
            code=("import json,time;from pathlib import Path;p=Path("+repr(str(self.root/r.STATE_FILE))+");"
                  "\nwhile not json.loads(p.read_text())['runs'][0].get('cancel_requested'):time.sleep(.02)"
                  "\nraise SystemExit(76)")
            return real_popen([sys.executable,'-c',code],**kw)
        values=[]
        with patch.object(r.subprocess,'Popen',side_effect=child):
            t=threading.Thread(target=lambda:values.append(r.run_next()));t.start()
            deadline=time.monotonic()+3
            while not r.runs()['runs'][0].get('child_pid') and time.monotonic()<deadline:time.sleep(.02)
            with patch.object(r.os,'killpg',wraps=os.killpg) as signals:
                self.assertTrue(r.cancel(job['run_id'])['cancel_requested']);t.join(4)
                self.assertFalse(any(call.args[1] != 0 for call in signals.call_args_list))
        self.assertFalse(t.is_alive())
        self.assertEqual(values[0]['status'],'cancelled')

    def test_frozen_snapshot_and_cross_process_visibility(self):
        job=self.enqueue(dry_run=True)
        s.update_settings(s.defaults())
        self.assertEqual(r.run_next()['settings_revision'],0)
        env={**os.environ,'VOD_DATA_DIR':str(self.root),'VOD_BASE_DIR':str(self.root)}
        result=subprocess.run([sys.executable,'-c',"from quark_vod.workers.scheduler.automation_runner import run_detail; print(run_detail('"+job['run_id']+"')['run']['status'])"],
                              env=env,capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout.strip(),'dry_run')

    def test_operation_dead_owner_recovery_does_not_repeat(self):
        job=self.enqueue()
        with job_store.locked() as directory:
            state=r._state(directory);state['runs'][0].update(**r.execution_context())
            state['runs'][0].update(status='running',owner_pid=99999999,owner_identity='gone')
            r._save(directory,state)
        self.assertEqual(r.recover()['recovered'],[job['run_id']])
        self.assertEqual(r.runs()['runs'][0]['status'],'interrupted')

    def test_global_scope_mutual_exclusion_and_fixed_registry(self):
        self.enqueue()
        with patch.object(r,'_operation_spec',return_value={'cancellable':True,'timeout_seconds':10,'scopes':['global']}):
            with self.assertRaises(job_store.AutomationError) as cm:
                r.enqueue_operation('global_check',{'kind':'global'},{},0,preview_id='global-preview',idempotency_key='global-idem-1')
            self.assertEqual(cm.exception.code,'automation_task_busy')
            r.cancel(r.runs()['runs'][0]['id'])
            global_job=r.enqueue_operation('global_check',{'kind':'global'},{},0,preview_id='global-preview',idempotency_key='global-idem-1')
            with self.assertRaises(job_store.AutomationError):
                r.enqueue_operation('global_check',{'work_key':'work:bad'},{},0,preview_id='global-preview',idempotency_key='global-idem-2')
        with self.assertRaises(job_store.AutomationError) as cm:self.enqueue('work:2','fixture-key-2')
        self.assertEqual(cm.exception.code,'automation_task_busy')

    def test_child_result_status_maps_partial_busy_failed_unknown_cancelled(self):
        from quark_vod.workers.scheduler import workbench_child as child
        from quark_vod.application.library import workbench_operations
        job=self.enqueue()
        for status,expected in (('complete',0),('partial',1),('busy',75),('failed',2),('unknown',77),('cancelled',76)):
            with patch.object(child,'launch_gate',return_value=0),patch.object(child.sys,'argv',['workbench_child',r.OPERATION_TASK]),patch.dict(os.environ,{'VOD_AUTOMATION_RUN_ID':job['run_id']}),patch.object(workbench_operations,'execute_operation',return_value={'status':status}),patch.object(child.os,'write'):
                self.assertEqual(child.main(),expected)

    def test_history_eviction_cleans_bounded_sidecars(self):
        for i in range(36):
            job=self.enqueue('work:'+str(i),'fixture-key-'+str(i),dry_run=True)
            r.run_next()
            with job_store.locked() as directory:e.append(directory,job['run_id'],{'stage':'done'})
        self.assertEqual(len(r.runs()['runs']),32)
        self.assertEqual(len(list(self.root.glob('automation-payload-*'))),32)
        self.assertEqual(len(list(self.root.glob('automation-events-*'))),32)

if __name__=='__main__':unittest.main()
