"""Offline automation config, scheduler, queue, API and process lifecycle regressions."""
from contextlib import ExitStack
from datetime import datetime
import copy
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
from zoneinfo import ZoneInfo

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from fastapi import FastAPI
from fastapi.testclient import TestClient
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.config import config, automation_settings as s
from quark_vod.infrastructure.storage import job_store
from quark_vod.workers.scheduler import automation_runner as r
from quark_vod.api.admin.automation_api import create_router


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='vod-auto-')
        self.root = Path(self.temp.name)
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(config,'DATA_DIR',str(self.root)))
        self.stack.enter_context(patch.object(config,'get_admin_token',return_value='offline-fixture'))
        app = FastAPI()
        app.include_router(create_router())
        self.client = TestClient(app)
        self.stack.callback(self.client.close)
        self.auth = {'Authorization':'Bearer offline-fixture'}

    def tearDown(self):
        self.stack.close()
        self.temp.cleanup()

    def enable(self, task='digest', scheduler=False):
        value = s.defaults()
        value['revision'] = s.get_settings()['revision']
        value['enabled'] = scheduler
        value['tasks'][task]['enabled'] = True
        return s.update_settings(value)

    def api_value(self):
        value = s.get_settings()
        return {key:value[key] for key in ('revision','enabled','timezone','ai','tasks')}

    def test_staging_without_facade_uses_local_gate_and_source_evidence(self):
        from quark_vod.application.automation import staging, vod_automation
        from quark_vod.engine.search import search
        from quark_vod.infrastructure.database import db

        db.close()
        self.stack.enter_context(patch.object(config, "STATE_DB", self.root / "state.db"))
        self.stack.enter_context(patch.object(config, "CINEMA2_DIR", self.root / "cinema"))
        self.stack.callback(db.close)
        row = staging.stage({"id": 73}, {"id": 73}, "movie", "Fixture", "movie")
        report = {"configured": True, "partial": False, "results": []}
        with patch.object(vod_automation, "gate_media", side_effect=AssertionError("facade gate")), \
                patch.object(vod_automation, "source_evidence", side_effect=AssertionError("facade search")), \
                patch.object(search, "search_report", return_value=report), \
                patch.object(search, "deep_search_allowed", return_value=False):
            result = staging.publish_staged(row)
        self.assertEqual(result["published"], 0)
        self.assertEqual(db.get_source_audit("movie", "Fixture")["check_status"], "no_source")
        self.assertEqual(db.list_staging_media()[0]["retry_count"], 1)

    def test_standalone_jobs_need_no_callback_arguments(self):
        from quark_vod.application.automation import airing, ghost_retirement, quality_upgrade, staging
        from quark_vod.infrastructure.database import coordination, db
        from quark_vod.infrastructure.library import protection

        with patch.object(config, "CINEMA2_DIR", self.root), \
                patch.object(coordination, "ensure_idle"), \
                patch.object(protection, "pruning_titles", return_value=set()), \
                patch.object(db, "list_airing_calendar", return_value=[]):
            self.assertEqual(ghost_retirement.retire_ghosts()["checked"], 0)
            self.assertEqual(quality_upgrade.quality_upgrade(limit=0)["checked"], 0)
            self.assertEqual(staging.run_staging(limit=0)["checked"], 0)
            self.assertEqual(airing._chase()["checked"], 0)

    def test_defaults_no_ai_no_execution_and_disabled_manual(self):
        value = s.get_settings()
        self.assertFalse(value['enabled'])
        self.assertFalse(any(t['enabled'] for t in value['tasks'].values()))
        self.assertEqual(s.ai_models(),[])
        self.assertFalse((self.root/job_store.SETTINGS).exists())
        self.assertEqual(r.tick(),{'queued':[],'scheduler_enabled':False})
        with self.assertRaises(job_store.AutomationError) as cm:
            r.enqueue('digest',0)
        self.assertEqual(cm.exception.code,'automation_task_disabled')

    def test_auth_blocks_all_side_effects(self):
        for method,url,kw in [('get','',{}),('put','',{'json':{}}),
                              ('get','/jobs',{}),('get','/runs',{}),
                              ('post','/tasks/digest/run',{'json':{'revision':0}})]:
            response=getattr(self.client,method)('/api/admin/automation'+url,**kw)
            self.assertEqual(response.status_code,401)
        self.assertEqual(list(self.root.iterdir()),[])
        with patch.object(config,'get_admin_token',return_value=''):
            self.assertEqual(self.client.get('/api/admin/automation',headers=self.auth).status_code,503)

    def test_atomic_settings_conflict_and_private_permissions(self):
        before=self.enable()
        target=self.root/job_store.SETTINGS
        inode=target.stat().st_ino
        value=self.api_value()
        value['ai'].update(enabled=True,base_url='https://example.invalid/v1/',primary_model='test/model',
                           fallback_models=['test/fallback'],reasoning=dict(s.REASONING))
        saved=s.update_settings(value)
        self.assertEqual(saved['revision'],2)
        self.assertNotEqual(inode,target.stat().st_ino)
        self.assertEqual(target.stat().st_mode&0o777,0o600)
        self.assertEqual(s.ai_models(),['test/model','test/fallback'])
        self.assertEqual(s.get_ai_config()['base_url'],'https://example.invalid/v1')
        content=target.read_bytes()
        with self.assertRaises(job_store.AutomationError) as cm:s.update_settings(value)
        self.assertEqual(cm.exception.code,'automation_revision_conflict')
        self.assertEqual(target.read_bytes(),content)

    def test_strict_values_credentials_unknown_fields_and_cron(self):
        for mutate in [
            lambda v:v.update(enabled=1),
            lambda v:v.update(timezone='Not/AZone'),
            lambda v:v['ai'].update(base_url='https://user:secret@example.invalid/v1'),
            lambda v:v['ai'].update(base_url='https://example.invalid/v1?key=secret'),
            lambda v:v['ai'].update(api_key='secret'),
            lambda v:v['ai'].update(primary_model='x; touch /tmp/injected'),
            lambda v:v['tasks']['digest'].update(timeout_seconds=True),
            lambda v:v['tasks']['digest'].update(schedules=['60 8 * * *']),
            lambda v:v['tasks']['digest'].update(schedules=['* * * *']),
            lambda v:v['tasks'].update(arbitrary={'enabled':True}),
        ]:
            value=s.defaults();mutate(value)
            with self.assertRaises(job_store.AutomationError):s.update_settings(value)
        for raw in (b'{"revision":0,"revision":1}',b'{"a":NaN}',b'[]',b'x'*32769):
            with self.assertRaises(job_store.AutomationError):s.parse_request(raw)

    def test_corrupt_and_symlink_settings_fail_closed(self):
        self.enable()
        target=self.root/job_store.SETTINGS
        target.write_text('{"version":1,"revision":1}')
        with self.assertRaises(job_store.AutomationError):s.get_settings()
        target.unlink()
        outside=self.root/'outside';outside.write_text('{}');outside.chmod(0o600)
        target.symlink_to(outside)
        with self.assertRaises(job_store.AutomationError):s.get_settings()
        self.assertEqual(outside.read_text(),'{}')

    def test_cron_timezone_or_semantics_and_minute_dedup(self):
        self.enable(scheduler=True)
        stamp=datetime(2026,11,26,8,0,tzinfo=ZoneInfo('Asia/Shanghai'))
        self.assertTrue(r.due('0 8 * * *',stamp))
        self.assertTrue(r.due('*/5 8 * * *',stamp))
        self.assertTrue(r.due('0 8 26 * 0',stamp))
        self.assertFalse(r.due('0 8 25 * 0',stamp))
        self.assertFalse(r.due('0 8 */1 * 0',stamp))
        self.assertEqual(len(r.tick(stamp)['queued']),1)
        self.assertEqual(r.tick(stamp)['queued'],[])
        self.assertEqual(r.run_next()['status'],'dry_run')
        self.assertEqual(r.tick(stamp)['queued'],[])

    def test_manual_cas_dry_run_dedup_and_disable_before_execution(self):
        self.enable()
        with self.assertRaises(job_store.AutomationError):r.enqueue('digest',0)
        job=r.enqueue('digest',1)
        with self.assertRaises(job_store.AutomationError):r.enqueue('digest',1)
        with patch.object(r.subprocess,'Popen',side_effect=AssertionError('must not spawn')):
            self.assertEqual(r.run_next()['status'],'dry_run')
        self.assertEqual(r.runs()['runs'][0]['status'],'dry_run')
        r.enqueue('digest',1)
        value=self.api_value();value['tasks']['digest']['enabled']=False;s.update_settings(value)
        self.assertEqual(r.run_next()['status'],'interrupted')

    def test_http_contract_body_and_queue(self):
        result=self.client.get('/api/admin/automation',headers=self.auth)
        self.assertEqual(result.status_code,200)
        value=self.api_value();value['tasks']['digest']['enabled']=True
        saved=self.client.put('/api/admin/automation',headers=self.auth,json=value)
        self.assertEqual(saved.status_code,200,saved.text)
        response=self.client.post('/api/admin/automation/tasks/digest/run',headers=self.auth,json={'revision':1})
        self.assertEqual(response.status_code,202,response.text)
        self.assertTrue(response.json()['dry_run'])
        self.assertEqual(len(self.client.get('/api/admin/automation/runs',headers=self.auth).json()['runs']),1)
        self.assertEqual(self.client.post('/api/admin/automation/tasks/digest/run',headers=self.auth,
                                         json={'revision':1,'command':'bad'}).status_code,400)
        self.assertEqual(self.client.put('/api/admin/automation',headers=self.auth,content='{}').status_code,400)

    def test_real_independent_process_fixed_argv_and_safe_status(self):
        self.enable()
        r.enqueue('digest',1,False)
        real_popen=subprocess.Popen
        def child(argv,**kwargs):
            self.assertEqual(argv[1:3],['-m','quark_vod.workers.scheduler.automation_child'])
            self.assertEqual(argv[-1],'digest')
            self.assertNotIn('shell',kwargs)
            return real_popen([sys.executable,'-c',
                              'print("https://secret.invalid/?token=private"); raise SystemExit(75)'],**kwargs)
        with patch.object(r.subprocess,'Popen',side_effect=child):
            result=r.run_next()
        self.assertEqual(result['status'],'busy')
        state=(self.root/r.STATE_FILE).read_text()
        self.assertNotIn('secret.invalid',state)
        self.assertNotIn('private',state)
        self.assertGreater(r.runs()['runs'][0]['output_bytes'],0)

    def test_timeout_kills_process_group_and_records_failure(self):
        self.enable()
        value=self.api_value();value['tasks']['digest']['timeout_seconds']=10;s.update_settings(value)
        r.enqueue('digest',2,False)
        real_popen=subprocess.Popen
        children=[]
        def child(argv,**kwargs):
            p=real_popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs);children.append(p);return p
        with patch.object(r.subprocess,'Popen',side_effect=child):
            self.assertEqual(r.run_next()['status'],'timeout')
        self.assertIsNotNone(children[0].poll())
        self.assertEqual(r.runs()['runs'][0]['error'],'task_timeout')

    def test_worker_singleton_and_graceful_stop(self):
        with r.worker_lock():
            with self.assertRaises(job_store.AutomationError):
                with r.worker_lock():pass
        event=threading.Event()
        thread=threading.Thread(target=r.worker,kwargs={'stop_event':event,'poll_seconds':.1})
        thread.start()
        time.sleep(.2);event.set();thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(r.runs()['worker']['status'],'stopped')

    def test_episode_entry_requires_valid_matching_nfo(self):
        from quark_vod.application.automation.vod_automation import _episode_nfo_present
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'episode.nfo'
            self.assertFalse(_episode_nfo_present(path, 1, 2))
            path.write_text('<episodedetails><season> 1 </season><episode>\n2\n</episode></episodedetails>')
            self.assertTrue(_episode_nfo_present(path, 1, 2))
            self.assertFalse(_episode_nfo_present(path, 1, 3))
            hardlink = Path(temp) / 'episode-link.nfo'
            os.link(path, hardlink)
            self.assertTrue(_episode_nfo_present(path, 1, 2))
            path.write_text('<broken')
            self.assertFalse(_episode_nfo_present(path, 1, 2))

    def test_publish_staged_repairs_missing_nfo_on_live_strm_without_entry_conflict(self):
        from quark_vod.application.automation import vod_automation as va
        from quark_vod.integrations.hometheater import tmdb_populate as tm
        from quark_vod.infrastructure.config import config
        from quark_vod.infrastructure.database import db
        from quark_vod.engine.matching import source_selection
        lib_dir = self.root / 'cinema2'
        state_db = self.root / 'state.db'
        db.close()
        self.addCleanup(db.close)
        with patch.object(config, 'CINEMA2_DIR', str(lib_dir)), \
                patch.object(config, 'STATE_DB', str(state_db)):
            db.init_db()
            cat, title = '国产剧集', 'LiveNfoRepair (2025)'
            show_dir = lib_dir / cat / title
            sdir = show_dir / 'Season 01'
            sdir.mkdir(parents=True, exist_ok=True)
            (show_dir / 'tvshow.nfo').write_text('<tvshow><tmdbid>9101</tmdbid></tvshow>')
            (sdir / 'season.nfo').write_text('<season><seasonnumber>1</seasonnumber></season>')
            strm_path = Path(tm.episode_strm_path(str(sdir), 'LiveNfoRepair', 1, 1))
            remote = f'{config.QUARK_VOD_ROOT}/LiveNfoRepair/S01E01.mkv'
            history.saved(cat, title, 1, 1, remote, 1024**3, db.now() + 86400)
            strm_path.write_text(f'{config.PENDING_BASE_URL}/play?cat={cat}&t={title}&s=1&e=1&r={remote}')
            db.save_strm_map(cat, title, 1, 1, str(strm_path))
            row = {
                'tmdb_id': 9101, 'cat': cat, 'title': title, 'media_type': 'tv',
                'calendar': True, 'scan': source_selection.ScanPosition(),
                'metadata': {
                    'item': {'id': 9101, 'name': 'LiveNfoRepair', 'first_air_date': '2025-01-01'},
                    'detail': {'id': 9101, 'name': 'LiveNfoRepair', 'status': 'Ended',
                               'seasons': [{'season_number': 1, 'episode_count': 1}]},
                },
            }
            body = {'season_number': 1, 'episodes': [
                {'episode_number': 1, 'season_number': 1, 'air_date': '2025-01-01', 'name': '第1集'},
            ]}
            with patch.object(tm, 'read_tmdb_key', return_value='synthetic'), \
                    patch.object(tm, 'tmdb_object', return_value=body), \
                    patch.object(tm, 'is_episode_aired', return_value=True), \
                    patch.object(tm, 'download_poster'), patch.object(tm, 'download_fanart'), \
                    patch.object(va, 'gate_media', side_effect=AssertionError('live STRM NFO repair must not re-search')):
                result = va.publish_staged(row, only_season=1)
            self.assertFalse(result['partial'])
            self.assertTrue(result['season_complete'])
            self.assertEqual(result['nfo_repaired'], [1])
            self.assertEqual(result['pending_nfo_repaired'], [])
            self.assertNotIn('entry_conflict', result['reasons'])
            self.assertTrue(va._episode_nfo_present(strm_path.with_suffix('.nfo'), 1, 1))

    def test_airing_chase_nfo_recovery_still_triggers_refresh_and_preheat(self):
        from quark_vod.application.automation import vod_automation as va
        from quark_vod.integrations.hometheater import tmdb_populate as tm
        from quark_vod.infrastructure.config import config
        from quark_vod.infrastructure.database import db
        lib_dir = self.root / 'cinema2'
        state_db = self.root / 'state.db'
        db.close()
        self.addCleanup(db.close)
        with patch.object(config, 'CINEMA2_DIR', str(lib_dir)), \
                patch.object(config, 'STATE_DB', str(state_db)):
            db.init_db()
            cat, title = '国产剧集', 'AiringNfoRecovery (2025)'
            item = {'id': 9102, 'name': 'AiringNfoRecovery', 'first_air_date': '2025-01-01'}
            detail = {'id': 9102, 'name': 'AiringNfoRecovery', 'status': 'Ended',
                      'seasons': [{'season_number': 1, 'episode_count': 1}]}
            body = {'season_number': 1, 'episodes': [
                {'episode_number': 1, 'season_number': 1, 'air_date': '2025-01-01', 'name': '第1集'},
            ]}
            db.upsert_airing_calendar(
                9102, cat, title, 1, '2025-01-01', is_user_watching=True,
                metadata={'item': item, 'detail': detail}, insert_only=True,
            )
            orig_gen = tm.gen_episode_nfo
            attempts = {'n': 0}
            def flaky_nfo(*args, **kwargs):
                attempts['n'] += 1
                if attempts['n'] == 1:
                    raise OSError('disk full during first nfo write')
                return orig_gen(*args, **kwargs)
            with patch.object(tm, 'read_tmdb_key', return_value='synthetic'), \
                    patch.object(tm, 'tmdb_object', side_effect=[detail, body, detail, body]), \
                    patch.object(tm, 'is_episode_aired', return_value=True), \
                    patch.object(tm, 'gen_episode_nfo', side_effect=flaky_nfo), \
                    patch.object(tm, 'download_poster'), patch.object(tm, 'download_fanart'), \
                    patch.object(va, 'gate_media', return_value=({1: {1}}, True)), \
                    patch.object(va, 'refresh_series') as refresh, \
                    patch('quark_vod.application.playback.coordinator.Playback.resolve_playback') as preheat:
                first = va.airing_chase(limit=5)
                self.assertEqual(first['errors'], 1)
                refresh.assert_not_called()
                preheat.assert_not_called()
                with db._conn() as con:
                    con.execute('UPDATE airing_calendar SET retry_after=0 WHERE tmdb_id=9102')
                second = va.airing_chase(limit=5)
            self.assertEqual(second['errors'], 0)
            refresh.assert_called_once_with(9102, title, cat)
            preheat.assert_called_once()
            cal = db._conn().execute('SELECT next_air_date FROM airing_calendar WHERE tmdb_id=9102').fetchone()
            self.assertEqual(cal['next_air_date'], '9999-12-31')

    def test_history_is_bounded_and_settings_changes_affect_next_run(self):
        self.enable()
        for _ in range(40):
            r.enqueue('digest',1);r.run_next()
        self.assertEqual(len(r.runs()['runs']),r.MAX_RUNS)
        self.assertLess((self.root/r.STATE_FILE).stat().st_size,16384)


    def test_actual_start_revision_and_ai_snapshot_are_frozen(self):
        self.enable()
        r.enqueue('digest',1,False)
        value=self.api_value()
        value['ai'].update(enabled=True,primary_model='new/model',base_url='https://example.invalid/v1')
        s.update_settings(value)
        real_popen=subprocess.Popen
        def child(argv,**kwargs):
            self.assertEqual(kwargs['env']['VOD_AUTOMATION_SETTINGS_REVISION'],'2')
            ai=json.loads(kwargs['env']['VOD_AUTOMATION_AI_SNAPSHOT'])
            self.assertEqual(ai['primary_model'],'new/model')
            return real_popen([sys.executable,'-c','pass'],**kwargs)
        with patch.object(r.subprocess,'Popen',side_effect=child):
            r.run_next()
        self.assertEqual(r.runs()['runs'][0]['settings_revision'],2)
        frozen=copy.deepcopy(value['ai'])
        with patch.dict(os.environ,{'VOD_AUTOMATION_AI_SNAPSHOT':json.dumps(frozen)}):
            value=self.api_value();value['ai']['primary_model']='later/model';s.update_settings(value)
            self.assertEqual(s.get_ai_config()['primary_model'],'new/model')

    def test_two_execution_slots_apply_to_all_claimers(self):
        value=s.defaults()
        for task in ('digest','rss_subscriber','airing_chase'):
            value['tasks'][task]['enabled']=True
        s.update_settings(value)
        for task in ('digest','rss_subscriber','airing_chase'):
            r.enqueue(task,1,False)
        real_popen=subprocess.Popen
        def child(argv,**kwargs):
            return real_popen([sys.executable,'-c','import time; time.sleep(.6)'],**kwargs)
        threads=[threading.Thread(target=r.run_next) for _ in range(2)]
        with patch.object(r.subprocess,'Popen',side_effect=child):
            for t in threads:t.start()
            deadline=time.monotonic()+2
            while sum(x['status']=='running' for x in r.runs()['runs'])<2 and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertIsNone(r.run_next())
            self.assertEqual(sum(x['status']=='running' for x in r.runs()['runs']),2)
            for t in threads:t.join(3)
        self.assertEqual(sum(x['status']=='queued' for x in r.runs()['runs']),1)

    def test_exited_parent_cannot_leave_writing_grandchild(self):
        self.enable();r.enqueue('digest',1,False)
        pidfile=self.root/'grandchild.pid'
        script = ('import os,signal,time; p=os.fork(); '
                  'time.sleep(.2) if p else None; '
                  'os._exit(0) if p else None; '
                  'signal.signal(signal.SIGTERM,signal.SIG_IGN); '
                  'open('+repr(str(pidfile))+',"w").write(str(os.getpid())); time.sleep(30)')
        real_popen=subprocess.Popen
        def child(argv,**kwargs):
            return real_popen([sys.executable,'-c',script],**kwargs)
        with patch.object(r.subprocess,'Popen',side_effect=child):
            result=r.run_next()
        self.assertEqual(result['status'],'failed')
        self.assertEqual(r.runs()['runs'][0]['error'],'task_descendants_left_running')
        pid=int(pidfile.read_text())
        self.assertIsNone(r._identity(pid))

    def test_recover_dead_owner_never_reexecutes_live_writer(self):
        self.enable();job=r.enqueue('digest',1,False)
        process=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],
                                 env={**os.environ,'VOD_AUTOMATION_RUN_ID':job['run_id']},
                                 start_new_session=True)
        try:
            with job_store.locked() as directory:
                state=r._state(directory)
                state['runs'][0].update(**r.execution_context())
                state['runs'][0].update(status='running',owner_pid=99999999,owner_identity='missing',
                                       child_pid=process.pid,child_identity=r._identity(process.pid))
                r._save(directory,state)
            recovered=r.recover()
            self.assertEqual(recovered['pending'],[job['run_id']])
            self.assertEqual(r.runs()['runs'][0]['status'],'running')
            recovered=r.recover(terminate=True)
            process.wait(timeout=3)
            self.assertEqual(recovered['recovered'],[job['run_id']])
            self.assertEqual(r.runs()['runs'][0]['status'],'interrupted')
            self.assertIsNotNone(process.poll())
        finally:
            if process.poll() is None:r._stop(process)

    def test_recover_dead_owner_without_writer_releases_task(self):
        self.enable();job=r.enqueue('digest',1,False)
        with job_store.locked() as directory:
            state=r._state(directory)
            state['runs'][0].update(**r.execution_context())
            state['runs'][0].update(status='running',owner_pid=99999999,owner_identity='missing')
            r._save(directory,state)
        self.assertEqual(r.recover()['recovered'],[job['run_id']])
        self.assertEqual(r.enqueue('digest',1)['status'],'queued')


    def test_real_launch_gate_and_packaged_digest_without_credentials(self):
        self.enable()
        env={key:value for key,value in os.environ.items()
             if not key.startswith(('VOD_','NOTIFY_','QUARK_','JELLYFIN_','OPENLIST_','AI_PARSE_','SELFHEAL_'))}
        env.update(VOD_BASE_DIR=str(self.root),VOD_DATA_DIR=str(self.root),AI_PARSE_ENABLED='0',
                   SELFHEAL_ENABLED='0')
        with patch.dict(os.environ,env,clear=True):
            job=r.enqueue('digest',1,False)
            result=r.run_next()
        self.assertEqual(result['status'],'complete',r.runs())
        self.assertEqual(r.runs()['runs'][0]['exit_code'],0)
        self.assertEqual(r.runs()['runs'][0]['settings_revision'],1)
        orphan_env={**env,'VOD_AUTOMATION_RUN_ID':'0'*32}
        result=subprocess.run([sys.executable,'-m','quark_vod.workers.scheduler.automation_child','digest'],
                              env=orphan_env,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,74)
        self.assertEqual(result.stdout,b'')

    def test_read_only_settings_import_does_not_create_directories(self):
        absent=self.root/'missing'/'data'
        with patch.object(config,'DATA_DIR',str(absent)):
            self.assertFalse(s.get_ai_config()['enabled'])
            self.assertFalse(absent.parent.exists())


    def test_recovery_refuses_mixed_pid_namespaces_on_same_boot(self):
        self.enable();job=r.enqueue('digest',1,False)
        with job_store.locked() as directory:
            state=r._state(directory)
            state['runs'][0].update(**r.execution_context())
            state['runs'][0].update(status='running',owner_pid=99999999,owner_identity='missing',
                                   execution_namespace='pid:[different]')
            r._save(directory,state)
        before=(self.root/r.STATE_FILE).read_bytes()
        for terminate in (False,True):
            with self.assertRaises(job_store.AutomationError) as cm:
                r.recover(terminate)
            self.assertEqual(cm.exception.code,'automation_recovery_namespace_mismatch')
        self.assertEqual((self.root/r.STATE_FILE).read_bytes(),before)

    def test_recovery_previous_boot_is_interrupted_without_pid_signals(self):
        self.enable();job=r.enqueue('digest',1,False)
        with job_store.locked() as directory:
            state=r._state(directory)
            state['runs'][0].update(**r.execution_context())
            state['runs'][0].update(status='running',owner_pid=os.getpid(),owner_identity=r._identity(os.getpid()),
                                   execution_boot_id='previous-boot')
            r._save(directory,state)
        with patch.object(r.os,'killpg',side_effect=AssertionError('must not signal current boot')):
            self.assertEqual(r.recover(True)['recovered'],[job['run_id']])
        self.assertEqual(r.runs()['runs'][0]['error'],'previous_boot')

    def test_unconfirmed_group_cleanup_never_releases_running_task(self):
        self.enable();r.enqueue('digest',1,False)
        real_popen=subprocess.Popen
        children=[]
        def child(argv,**kwargs):
            p=real_popen([sys.executable,'-c','pass'],**kwargs);children.append(p);return p
        with patch.object(r.subprocess,'Popen',side_effect=child), \
             patch.object(r,'_stop_group',side_effect=job_store.AutomationError('automation_processes_survived')):
            self.assertEqual(r.run_next()['status'],'running')
        for p in children:p.wait(timeout=2)
        self.assertEqual(r.runs()['runs'][0]['error'],'recovery_required')
        with self.assertRaises(job_store.AutomationError):r.enqueue('digest',1)


    def test_large_legal_settings_above_notification_limit_round_trip(self):
        value=s.defaults()
        schedule='0'+'\u2003'*111+'8 * * *'
        self.assertLessEqual(len(schedule),120)
        for task in value['tasks'].values():
            task['schedules']=[schedule]*8
        raw=json.dumps(value,ensure_ascii=False).encode()
        self.assertGreater(len(raw),16384)
        self.assertLess(len(raw),s.MAX_BYTES)
        parsed=s.parse_request(raw)
        saved=s.update_settings(parsed)
        self.assertEqual(s.get_settings()['tasks'],saved['tasks'])
        target=self.root/job_store.SETTINGS
        self.assertGreater(target.stat().st_size,16384)
        self.assertLessEqual(target.stat().st_size,s.MAX_BYTES)
        self.assertEqual(target.stat().st_mode&0o777,0o600)

    def test_32_real_full_runs_survive_16k_and_history_eviction(self):
        self.enable()
        real_popen=subprocess.Popen
        def child(argv,**kwargs):
            return real_popen([sys.executable,'-c','pass'],**kwargs)
        identifiers=[]
        # Use bounded valid context/timestamps, independent of host PID digit widths.
        # Child processes and their recorded PID/identity still come from real launches.
        context={**r.execution_context(), 'execution_namespace':'pid:[18446744073709551615]'}
        with patch.object(r, 'execution_context', return_value=context), \
             patch.object(r, 'now', return_value='2026-11-26T01:02:03.123456+08:00'), \
             patch.object(r.subprocess,'Popen',side_effect=child):
            for _ in range(34):
                identifiers.append(r.enqueue('digest',1,False)['run_id'])
                self.assertEqual(r.run_next()['status'],'complete')
        target=self.root/r.STATE_FILE
        self.assertGreater(target.stat().st_size,16384)
        self.assertLessEqual(target.stat().st_size,job_store.STATE_MAX_BYTES)
        records=r.runs()['runs']
        self.assertEqual(len(records),32)
        self.assertEqual({row['id'] for row in records},set(identifiers[2:]))
        for row in records:
            for field in ('child_pid','child_identity','execution_boot_id','execution_namespace',
                          'owner_pid','owner_identity','started_at','finished_at','settings_revision'):
                self.assertIn(field,row)
            self.assertEqual(row['status'],'complete')
        with job_store.locked() as directory:
            state=r._state(directory)
            r._save(directory,state)
        self.assertEqual(r.runs()['runs'],records)

    def test_storage_limits_refuse_oversize_without_changing_previous_value(self):
        self.enable()
        for filename,limit in ((job_store.SETTINGS,s.MAX_BYTES),(r.STATE_FILE,job_store.STATE_MAX_BYTES)):
            with job_store.locked() as directory:
                if filename == r.STATE_FILE:
                    r._save(directory,r._state(directory))
                target=self.root/filename
                before=target.read_bytes();inode=target.stat().st_ino
                with self.assertRaises(job_store.AutomationError) as cm:
                    job_store.write_json(directory,filename,{'padding':'x'*limit})
                self.assertEqual(cm.exception.code,'automation_file_too_large')
                self.assertEqual(target.read_bytes(),before)
                self.assertEqual(target.stat().st_ino,inode)
                self.assertFalse(any(p.name.startswith('.'+filename) for p in self.root.iterdir()))
                self.assertIsNotNone(job_store.read_json(directory,filename))
        # Invalid external oversized files fail closed rather than returning truncated JSON.
        target=self.root/r.STATE_FILE
        target.write_bytes(b' '*job_store.STATE_MAX_BYTES+b'{}')
        with job_store.locked() as directory:
            with self.assertRaises(job_store.AutomationError):job_store.read_json(directory,r.STATE_FILE)

if __name__ == '__main__':
    unittest.main()
