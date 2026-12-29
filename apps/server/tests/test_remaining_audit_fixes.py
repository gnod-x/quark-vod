"""Regression evidence for R01–R10 using local state and synthetic upstreams."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlencode
from unittest.mock import Mock, patch

INSTALLED = os.environ.get('QV_TEST_INSTALLED') == '1'
if not INSTALLED:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quark_vod.application.playback import coordinator
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.workers.scheduler import automation_child, automation_runner as runner
from quark_vod.infrastructure.config import automation_settings as settings, config
from quark_vod.infrastructure.storage import job_store
from quark_vod.workers.cleanup import cleanup
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import download_http
from quark_vod.engine.transfer import media_probe
from quark_vod.integrations.strm import strm_manager
from quark_vod.infrastructure.library import protection
from quark_vod.application.library import workbench_library as library
from quark_vod.workers.automation import daily_update_and_prune as daily
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.application.automation import vod_automation as va
from quark_vod.workers.scheduler import execute
from quark_vod.integrations.openlist.openlist_client import OpenListClient, OpenListError
if INSTALLED:
    assert Path(config.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())


class Response(io.BytesIO):
    def __init__(self, body=b'\0' * 64, status=206, **headers):
        super().__init__(body)
        self.status = status
        self.headers = {'Content-Range':'bytes 0-63/1024', 'Content-Length':'64', **headers}


class AuditFixTests(unittest.TestCase):
    def owned_file(self, tid, path, size):
        from quark_vod.engine.drives import drive_owners
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        from quark_vod.engine.transfer.transfer import TransferService
        self.stack.enter_context(patch.object(config, "get_quark_cookie", return_value="__uid=fixture"))
        service = TransferService(QuarkDrive())
        drive_owners.bind(tid, service)
        drive_owners.remember_file(tid, service, path, {"fid": "fixture-id", "size": size})

    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.temp = tempfile.TemporaryDirectory(prefix='vod-remaining-audit-')
        self.root = Path(self.temp.name)
        self.stack = ExitStack()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.stack.close)
        db.close()
        for name, value in {'DATA_DIR':str(self.root/'data'), 'STATE_DB':str(self.root/'data/state.db'),
                            'CINEMA2_DIR':str(self.root/'cinema'), 'VOD_JELLYFIN_ENABLED':True,
                            'VOD_MAINTENANCE_ENABLED':True, 'RESTORE_STRM_AFTER_CLEAN':True}.items():
            self.stack.enter_context(patch.object(config, name, value))
        self.stack.enter_context(patch.object(daily, 'DATA_DIR', config.DATA_DIR))
        self.stack.enter_context(patch.object(coordination, 'ensure_idle'))
        self.stack.enter_context(patch('quark_vod.infrastructure.logging.operational_events.emit'))
        Path(config.CINEMA2_DIR).mkdir()
        db.init_db()
        self.stack.callback(db.close)

    def pending(self, cat='movie', title='Fixture (2026)', season=0, episode=0):
        path = Path(strm_manager.strm_path_for(cat,title,season,episode))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.assertTrue(tm.add_pending_strm(str(path),cat,title,season,episode))
        db.save_strm_map(cat,title,season,episode,str(path))
        return path

    def child_env(self):
        env = {k:v for k,v in os.environ.items() if not k.startswith(
            ('VOD_', 'HOMETHEATER_', 'QUARK_', 'JELLYFIN', 'AI_', 'TMDB_', 'OPENLIST', 'OPENAI'))}
        env.update(VOD_BASE_DIR=str(self.root),VOD_DATA_DIR=config.DATA_DIR,VOD_STATE_DB=config.STATE_DB,
                   VOD_CINEMA2_DIR=config.CINEMA2_DIR,VOD_JELLYFIN_ENABLED='1',VOD_MAINTENANCE_ENABLED='1',
                   AI_PARSE_ENABLED='0')
        env.pop('PYTHONPATH',None)
        if not INSTALLED:
            env['PYTHONPATH']=str(Path(__file__).resolve().parents[1]/'src')
        return env

    def test_prune_removes_only_regular_pending_entries_with_known_sidecars(self):
        cat = "电影"
        self.stack.enter_context(patch.object(daily, "CINEMA2", config.CINEMA2_DIR))
        self.stack.enter_context(patch.object(daily, "QUARK_DB", config.STATE_DB))
        old = self.pending(cat, "纯占位 (2020)")
        old.write_text(strm_manager.pending_prefix() + "?cat=电影&t=纯占位+(2020)\n")
        old.with_suffix(".NFO").write_text("<movie/>")
        old.with_suffix(".JPG").write_bytes(b"picture")
        conflict = self.pending(cat, "错配占位 (2020)")
        conflict.write_text(strm_manager.pending_prefix() + "?cat=movie&t=old\n")
        keep = [conflict]
        for index, suffix in enumerate((".mkv", ".MP4", ".ass", ".srt", ".zip", ".unknown", "")):
            path = self.pending(cat, f"混放{index} (2020)")
            sidecar = path.parent / "Season 01" / ("local" + suffix)
            sidecar.parent.mkdir()
            sidecar.write_bytes(b"local")
            keep.append(sidecar)
        local = Path(config.CINEMA2_DIR) / cat / "本地 (2020)" / "only.mkv"
        local.parent.mkdir()
        local.write_bytes(b"local")
        keep.append(local)
        metadata = self.pending(cat, "只有元数据 (2020)")
        metadata.unlink()
        metadata.with_suffix(".nfo").write_text("<movie/>")
        keep.append(metadata.with_suffix(".nfo"))
        for index, query in enumerate(("?x=1", "?cat=a&t=b&s=1&s=2", "?cat=a&t=b\nhttp://invalid",
                                      "?cat=a&t=b&variant=unknown", "more?cat=a&t=b")):
            malformed = self.pending(cat, f"异常{index} (2020)")
            malformed.write_text(strm_manager.pending_prefix() + query)
            keep.append(malformed)
        linked = self.pending(cat, "硬链接 (2020)")
        os.link(linked, linked.with_suffix(".jpg"))
        symlinked = self.pending(cat, "符号链接 (2020)")
        symlinked.with_suffix(".jpg").symlink_to(local)
        keep.extend((linked, symlinked))
        self.assertEqual(daily.prune_category(cat, set(), current_year=2026), 1)
        self.assertFalse(old.parent.exists())
        for path in keep:
            self.assertTrue(path.is_file(), path.name)

    def test_pruning_rechecks_late_pin_and_inventory_before_removing_maps(self):
        cat, title = "电影", "临时置顶？ (2020)"
        self.stack.enter_context(patch.object(daily, "CINEMA2", config.CINEMA2_DIR))
        self.stack.enter_context(patch.object(daily, "QUARK_DB", config.STATE_DB))
        path = self.pending(cat, title)
        with patch.object(daily, "is_item_active_or_done", side_effect=[False, True]) as check:
            self.assertFalse(daily._prune_pending(path.parent, cat, title))
            self.assertEqual(check.call_count, 2)
        with patch.object(db, "is_pinned", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                daily._prune_pending(path.parent, cat, title)
        db.pin_item(cat, "临时置顶?", "manual")
        self.assertEqual(daily.prune_category(cat, set(), current_year=2026), 0)
        self.assertTrue(path.is_file())
        self.assertEqual(db.get_strm_path(cat, title, 0, 0), str(path))

    def test_daily_transfer_protection_normalizes_width_and_case_but_keeps_year(self):
        cat = "电影"
        self.stack.enter_context(patch.object(daily, "CINEMA2", config.CINEMA2_DIR))
        self.stack.enter_context(patch.object(daily, "QUARK_DB", config.STATE_DB))
        self.stack.enter_context(patch.object(daily, "JF_DB", str(self.root / "no-jellyfin")))
        self.stack.enter_context(patch.object(protection, "get_protected_titles", return_value=set()))
        active = self.pending(cat, "Test？：！ (2020)")
        remake = self.pending(cat, "Test？：！ (2010)")
        legacy = self.pending(cat, "未标年？ (2021)")
        history.seed(cat, "TEST?:! (2020)", 0, 0, status="searching")
        history.seed(cat, "未标年?", 0, 0, status="done", remote_path="/fixture")
        self.assertEqual(daily.prune_category(cat, daily.get_protected_titles(), current_year=2026), 1)
        self.assertFalse(remake.exists())
        with patch.object(tm, "read_tmdb_key", return_value=None), \
                patch.object(tm, "is_ai_directory", return_value=(True, "fixture")) as classify:
            self.assertEqual(daily.prune_ai_shows(), 0)
            classify.assert_not_called()
        self.assertTrue(active.exists())
        self.assertTrue(legacy.exists())

    def test_r08_incomplete_inventory_never_falls_back_to_empty(self):
        client = object.__new__(OpenListClient)
        entry = {'name':'video.mkv','is_dir':False,'size':1024}
        invalid = (None, {}, {'total':3}, {'total':2,'content':[entry]},
                   {'total':True,'content':[]}, {'total':2,'content':[entry,entry]},
                   {'total':1,'content':[dict(entry,name='../escape')]})
        for data in invalid:
            with self.subTest(data=data), patch.object(client,'_request',return_value={'code':200,'data':data}) as called:
                with self.assertRaises(OpenListError): client.list('/vod',refresh=True)
                self.assertEqual(called.call_count,1)
        for content in ([],None):
            with patch.object(client,'_request',return_value={'code':200,'data':{'total':0,'content':content}}):
                self.assertEqual(client.list('/vod'),[])
        with patch.object(client,'_request',side_effect=[{'code':403}, {'code':200,'data':{'total':1,'content':[entry]}}]):
            self.assertEqual(client.list('/vod',refresh=True),[entry])
        with patch.object(client,'_request',side_effect=OpenListError('OpenList request failed: JSONDecodeError')) as called:
            with self.assertRaises(OpenListError):client.list('/vod',refresh=True)
            self.assertEqual(called.call_count,1)
        first=[{'name':f'{i:04}.mkv','is_dir':False,'size':i+1} for i in range(500)]
        second=[{'name':'0500.mkv','is_dir':False,'size':501}]
        with patch.object(client,'_request',side_effect=[{'code':200,'data':{'total':501,'content':first}},
                                                         {'code':200,'data':{'total':501,'content':second}}]) as called:
            self.assertEqual(len(client.list('/vod')),501)
            self.assertEqual([call.args[1]['page'] for call in called.call_args_list],[1,2])
        with patch.object(client,'_request',side_effect=[{'code':200,'data':{'total':501,'content':first}},
                                                         {'code':200,'data':{'total':502,'content':second}}]):
            with self.assertRaises(OpenListError): client.list('/vod')

    def quota_fixture(self, *, size_change=False, unknown_size=False):
        gib = 1024**3
        slot = config.QUARK_VOD_ROOT+'/vod_fixture'
        path = self.pending(title='Quota (2026)')
        tid = history.seed('movie','Quota (2026)',0,0,status='done',
                                 remote_path=slot+'/known.mkv',file_size=0 if unknown_size else 80*gib)
        strm_manager.write_live(str(path),config.PENDING_BASE_URL+'/play?'+urlencode(
            {'cat':'movie','t':'Quota (2026)','s':0,'e':0,'r':slot+'/known.mkv'}),force=True)
        client = Mock()
        inventory = {
            config.QUARK_VOD_ROOT:[{'name':'vod_fixture','is_dir':True,'size':0},
                                   {'name':'other','is_dir':True,'size':0}],
            slot:[{'name':'known.mkv','is_dir':False,'size':80*gib},
                  {'name':'private.mkv','is_dir':False,'size':20*gib}],
            config.QUARK_VOD_ROOT+'/other':[{'name':'unmanaged.mkv','is_dir':False,'size':300*gib}]}
        def listing(remote, **kwargs):
            values = inventory[remote]
            return [dict(e,size=81*gib) if e['name']=='known.mkv' else e for e in values] if kwargs and size_change else values
        client.list.side_effect = listing
        client.remove.return_value = True
        from quark_vod.engine.drives.sessions import DriveSession
        if not unknown_size:
            self.owned_file(tid, slot+'/known.mkv', 80*gib)
        self.stack.enter_context(patch.object(DriveSession, "list_remote", return_value=[
            {"name": "known.mkv", "size": 80*gib, "is_dir": False, "fid": "fixture-id"}]))
        with patch.object(cleanup,'resolve_quotas',return_value=(1700*gib,1400*gib,2000*gib,1900*gib)), \
                patch.object(cleanup,'get_protected_titles',return_value=set()), redirect_stdout(io.StringIO()):
            result = cleanup.enforce_vod_quota(ol=client,verbose=False)
        return client, result, tid, path, slot

    def test_r01_only_registered_leaf_is_removed_and_freed(self):
        client, result, tid, path, slot = self.quota_fixture()
        client.remove.assert_called_once_with(slot+'/known.mkv')
        self.assertEqual(result,(1,80*1024**3,320*1024**3))
        self.assertEqual(result.deferred,1)
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'cleaned')
        self.assertTrue(strm_manager.is_pending(path.read_text().strip()))

    def test_r01_changed_leaf_or_unknown_size_is_retained(self):
        for options in ({'size_change':True},{'unknown_size':True}):
            client,result,tid,_,_ = self.quota_fixture(**options)
            client.remove.assert_not_called()
            self.assertEqual(result[1],0)
            self.assertEqual(db.get_transfer_by_id(tid)['status'],'done')
            # The next subcase reuses the same exact map and transfer identity.
            db._conn().execute('DELETE FROM transfers');db._conn().commit()
            for path in Path(config.CINEMA2_DIR).rglob('*.strm'): path.unlink()

    def test_r01_expiry_directory_requires_complete_leaf_ownership(self):
        from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
        from quark_vod.engine.transfer.transfer import TransferService

        remote = config.QUARK_VOD_ROOT + "/vod_slot"
        leaf = remote + "/known.mkv"
        tid = history.saved("movie", "Full directory", 0, 0, leaf, 100, 1)
        self.owned_file(tid, leaf, 100)
        service = TransferService(QuarkDrive())
        service.list_remote = Mock()
        rows = [db.get_transfer_by_id(tid)]
        known = {"name": "known.mkv", "size": 100, "is_dir": False, "fid": "fixture-id"}
        service.list_remote.return_value=[known,{'name':'private.bin','size':50,'is_dir':False}]
        self.assertFalse(cleanup._owned_directory(service, remote, rows))
        service.list_remote.return_value=[known]
        self.assertTrue(cleanup._owned_directory(service, remote, rows))
        service.list_remote.return_value = [dict(known, fid="swapped")]
        self.assertFalse(cleanup._owned_directory(service, remote, rows))
        service.list_remote.side_effect=OpenListError('incomplete')
        self.assertFalse(cleanup._owned_directory(service, remote, rows))

    def test_r01_mismatch_cleanup_removes_only_registered_file(self):
        slot=config.QUARK_VOD_ROOT+'/短剧包'
        path=self.pending(title='Quota (2026)')
        tid=history.seed('movie','Quota (2026)',0,0,status='done',remote_path=slot+'/known.mkv')
        strm_manager.write_live(str(path),config.PENDING_BASE_URL+'/play?'+urlencode(
            {'cat':'movie','t':'Quota (2026)','s':0,'e':0,'r':slot+'/known.mkv'}),force=True)
        db._conn().execute('UPDATE transfers SET file_size=100 WHERE id=?',(tid,));db._conn().commit()
        client=Mock();client.remove.return_value=True
        self.owned_file(tid, slot+'/known.mkv', 100)
        from quark_vod.engine.drives.sessions import DriveSession
        with patch.object(DriveSession,'list_remote',return_value=[{'name':'known.mkv','size':100,'is_dir':False,'fid':'fixture-id'}]), \
                patch.object(cleanup,'OpenListClient',return_value=client), \
                patch.object(cleanup,'get_protected_titles',return_value=set()),redirect_stdout(io.StringIO()):
            self.assertEqual(cleanup.clean_mismatched_short_dramas(),1)
        client.remove.assert_called_once_with(slot+'/known.mkv')
        self.assertEqual(db.get_transfer_by_id(tid)['status'],'cleaned')

    def test_r02_more_than_twenty_thousand_mappings_and_known_key(self):
        path = self.pending(title='A Needle (2026)')
        key = library.work_key({'cat':'movie','title':'A Needle (2026)','variant':''})
        con = db._conn()
        con.executemany('INSERT INTO strm_map(cat,title,season,episode,variant,strm_path) VALUES(?,?,?,?,?,?)',
                        [('series',f'Z Fixture {i//21:04}',1,i%21+1,'',str(self.root/f'unselected-{i}.strm'))
                         for i in range(21021)])
        con.commit()
        self.assertEqual(len(list(library.rows())),21022)
        self.assertEqual(library.resolve(key)[0]['strm_path'],str(path))
        self.assertEqual(library.works('needle',1)['total'],1)
        self.assertEqual(library.works(limit=1)['items'][0]['key'],key)
        self.assertEqual(len(list(library.work_groups(seasons=True))),1001)
        self.assertEqual(len(runner._work_titles()),1002)
        self.assertEqual(library.selection({'work_key':key})[0]['strm_path'],str(path))
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from quark_vod.api.admin.workbench_api import create_router
        app=FastAPI();app.include_router(create_router())
        with patch.object(config,'get_admin_token',return_value='fixture-admin'),TestClient(app) as client:
            headers={'Authorization':'Bearer fixture-admin'}
            result=client.get('/api/admin/workbench/works?query=needle&limit=1',headers=headers)
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()['items'][0]['key'],key)
            self.assertEqual(client.get('/api/admin/workbench/works/'+key,headers=headers).status_code,200)

    def test_r03_publisher_serializes_with_resolver_season_lock(self):
        path = self.pending()
        started, done = threading.Event(), threading.Event()
        errors = []
        def publish():
            started.set()
            try: tm.add_pending_strm(str(path),'movie','Fixture (2026)',0,0)
            except Exception as exc: errors.append(type(exc).__name__)
            done.set()
        with coordination.playback_lease(), coordination.file_lock(coordination.work_lock_name('movie','Fixture (2026)',0)):
            thread=threading.Thread(target=publish);thread.start()
            self.assertTrue(started.wait(1));self.assertFalse(done.wait(.1))
            strm_manager.write_live(str(path),config.PENDING_BASE_URL+'/play?fixture=1',force=True)
        thread.join(3)
        self.assertTrue(done.is_set());self.assertEqual(errors,[])
        self.assertIn('/play?',path.read_text())

    def test_r03_saved_playback_bypasses_another_episode_season_lock(self):
        from quark_vod.domain.identity import Work
        work=Work('series','Fixture (2026)',1,1)
        history.seed(*work.args,status='done',remote_path=config.QUARK_VOD_ROOT+'/saved.mkv',file_size=1024)
        result=[];completed=threading.Event()
        def resolve_saved():
            result.append(playback_resolution.resolve_once(self.runtime._plan(), work));completed.set()
        with patch.object(self.runtime.backend,'remote_still_exists',return_value=True), \
                patch.object(self.runtime,'finish',return_value={'state':'ready'}), \
                coordination.playback_lease(), \
                coordination.file_lock(coordination.work_lock_name(work.cat,work.title,work.season)):
            thread=threading.Thread(target=resolve_saved);thread.start()
            self.assertTrue(completed.wait(1),'saved playback waited for a season writer')
        thread.join(2)
        self.assertEqual(result,[{'state':'ready'}])

    def test_r03_saved_activation_and_pending_check_write_share_short_lock(self):
        path = self.pending()
        # Force a repair so the publisher reaches its atomic write boundary.
        path.write_text(path.read_text().strip()+'&old=1\n')
        entered, release, activated = threading.Event(), threading.Event(), threading.Event()
        errors=[]
        original=strm_manager._atomic_write
        def paused(target, content):
            if '/pending?' in content:
                entered.set()
                if not release.wait(3): raise TimeoutError('test barrier')
            return original(target,content)
        def run(action):
            try: action()
            except Exception as exc: errors.append(type(exc).__name__)
        with patch.object(strm_manager,'_atomic_write',side_effect=paused):
            publisher=threading.Thread(target=lambda:run(lambda:tm.add_pending_strm(str(path),'movie','Fixture (2026)',0,0)))
            publisher.start();self.assertTrue(entered.wait(1))
            def activate():
                strm_manager.write_live(str(path),config.PENDING_BASE_URL+'/play?fixture=1',force=True);activated.set()
            player=threading.Thread(target=lambda:run(activate));player.start()
            self.assertFalse(activated.wait(.1));release.set()
            publisher.join(3);player.join(3)
        self.assertEqual(errors,[]);self.assertTrue(activated.is_set());self.assertIn('/play?',path.read_text())

    def test_r07_repeat_publish_preserves_inode_and_does_not_notify(self):
        row={'tmdb_id':123,'cat':'movie','title':'Fixture (2026)','media_type':'movie',
             'metadata':{'item':{'id':123,'title':'Fixture','release_date':'2026-01-01'},'detail':{}}}
        with ExitStack() as stack:
            stack.enter_context(patch.object(va,'gate_media',return_value=({0:{0}},True)))
            for name in ('gen_movie_nfo','download_poster','download_fanart'): stack.enter_context(patch.object(tm,name))
            notify=stack.enter_context(patch.object(va,'notify'))
            self.assertEqual(va.publish_staged(row)['published'],1)
            path=Path(strm_manager.strm_path_for('movie','Fixture (2026)',0,0));before=path.stat()
            self.assertEqual(va.publish_staged(row)['published'],0)
            self.assertEqual(path.stat().st_ino,before.st_ino);self.assertEqual(path.stat().st_mtime_ns,before.st_mtime_ns)
            notify.assert_called_once()
            self.assertIs(tm.add_pending_strm(str(path),'movie','Fixture (2026)',0,0),tm.PendingWrite.UNCHANGED)
            path.write_text(path.read_text().strip()+'&old=1\n')
            self.assertIs(tm.add_pending_strm(str(path),'movie','Fixture (2026)',0,0),tm.PendingWrite.CHANGED)
            self.assertEqual(int(tm.PendingWrite.CHANGED),0)
            strm_manager.write_live(str(path),config.PENDING_BASE_URL+'/play?fixture=1',force=True)
            self.assertIs(tm.add_pending_strm(str(path),'movie','Fixture (2026)',0,0),tm.PendingWrite.REJECTED)

    def test_r06_generated_tv_pending_roundtrips_exact_season_episode(self):
        path=self.pending('series','Fixture (2026)',2,3)
        folder=Path(config.CINEMA2_DIR)/'series'/'Fixture (2026)'
        (folder/'tvshow.nfo').write_text('<tvshow><tmdbid>123</tmdbid><year>2026</year></tvshow>')
        with patch.object(va,'source_evidence',return_value={'no_source':True}) as evidence, \
                patch.object(protection, 'pruning_titles', return_value=set()):
            result=va.retire_ghosts()
        self.assertEqual(result['retired'],1);self.assertEqual(result['protected'],0)
        evidence.assert_called_once_with('series','Fixture (2026)',2,[3],require_matrix=True)
        self.assertFalse(path.exists());self.assertEqual(len(list((self.root/'data/staging_archive').rglob('*.strm'))),1)

    def test_r06_ambiguous_pending_is_unknown_and_never_archived(self):
        path=self.pending()
        path.write_text(path.read_text().strip()+'&s=8\n')
        with patch.object(va,'source_evidence') as evidence:
            result=va.retire_ghosts()
        self.assertEqual(result['unknown'],1);self.assertEqual(result['protected'],0)
        evidence.assert_not_called();self.assertTrue(path.is_file())

    def test_ghost_retirement_rechecks_protection_and_work_identity_after_search(self):
        from quark_vod.infrastructure.database.coordination import Busy

        path = self.pending()
        nfo = path.parent / 'movie.nfo'
        nfo.write_text('<movie><tmdbid>123</tmdbid></movie>')
        protected = set()

        def mark_protected(*args, **kwargs):
            protected.add(path.parent.name)
            return {'no_source': True}

        with patch.object(va, 'source_evidence', side_effect=mark_protected), \
                patch.object(protection, 'pruning_titles', return_value=protected):
            self.assertEqual(va.retire_ghosts()['protected'], 1)
        self.assertTrue(path.is_file())

        def change_identity(*args, **kwargs):
            nfo.write_text('<movie><tmdbid>456</tmdbid></movie>')
            return {'no_source': True}

        with patch.object(va, 'source_evidence', side_effect=change_identity), \
                patch.object(protection, 'pruning_titles', return_value=set()):
            with self.assertRaises(Busy):
                va.retire_ghosts()
        self.assertTrue(path.is_file())
        self.assertFalse((self.root / 'data/staging_archive').exists())

    def test_r04_real_paused_manual_child_completes_without_enabling_schedule(self):
        before=settings.get_settings()
        self.assertFalse(before['tasks']['digest']['enabled'])
        with patch.dict(os.environ,self.child_env(),clear=True):
            job=runner.enqueue('digest',before['revision'],dry_run=False,manual_run=True)
            result=runner.run_next(run_id=job['run_id'])
        self.assertEqual(result['status'],'complete',runner.run_detail(job['run_id']))
        self.assertEqual(result['exit_code'],0);self.assertEqual(settings.get_settings(),before)

    def test_r04_environment_alone_and_wrong_task_cannot_authorize_manual_run(self):
        with patch.dict(os.environ,{'VOD_AUTOMATION_RUN_ID':'f'*32}), redirect_stdout(io.StringIO()):
            self.assertIsNone(automation_child.registered_run('digest'))
            with patch.object(execute,'dispatch') as dispatch:
                self.assertEqual(execute.main(['digest']),1);dispatch.assert_not_called()
        with patch.object(execute,'dispatch') as dispatch:
            self.assertEqual(execute.main(['auto_sync']),1);dispatch.assert_not_called()

    def test_r04_manual_authorization_rejects_wrong_task_or_process_identity(self):
        identity=runner._identity(os.getpid())
        row={'id':'e'*32,'task':'digest','status':'running','manual_run':True,
             'owner_pid':os.getpid(),'owner_identity':identity,'child_pid':os.getpid(),
             'child_identity':identity,**runner.execution_context()}
        state={'version':1,'runs':[row],'slots':{},'worker':{}}
        with job_store.locked() as directory: runner._save(directory,state)
        with patch.dict(os.environ,{'VOD_AUTOMATION_RUN_ID':row['id']}):
            self.assertIsNotNone(automation_child.registered_run('digest'))
            self.assertIsNone(automation_child.registered_run('airing_chase'))
            row['child_identity']='wrong-identity'
            with job_store.locked() as directory: runner._save(directory,state)
            self.assertIsNone(automation_child.registered_run('digest'))

    def test_r05_expiry_failures_and_deferrals_propagate(self):
        for quota,expiry,status in ((cleanup.QuotaResult(0,0,0),(0,2,3),'partial'),
                                    (cleanup.QuotaResult(0,0,0,deferred=1),(0,0,3),'deferred'),
                                    (cleanup.QuotaResult(0,0,0),(1,0,3),'complete')):
            with patch.object(daily,'get_protected_titles',return_value=set()), \
                    patch.object(cleanup,'clean_mismatched_short_dramas',return_value=0), \
                    patch.object(cleanup,'enforce_vod_quota',return_value=quota), \
                    patch.object(cleanup,'run_cleanup',return_value=expiry),patch('quark_vod.integrations.openlist.openlist_client.OpenListClient'):
                result=daily.run_inline_cleanup()
            self.assertEqual(result['status'],status);self.assertEqual(result['errors'],expiry[1])
            self.assertEqual(result['complete'],status=='complete');self.assertEqual(result['skipped'],3)

    def test_r09_range_framing_size_encoding_and_error_bodies(self):
        self.assertEqual(media_probe.read_response(Response(),1024),b'\0'*64)
        cases=(Response(status=200),Response(**{'Content-Range':'bytes 0-63/2048'}),
               Response(**{'Content-Encoding':'gzip'}),Response(**{'Content-Length':'63'}),
               Response(b'x'*63),Response(b'<html>'+b'x'*58),Response(b'upstream unavailable'.ljust(64)),
               Response('上游不可用，请稍后重试'.encode().ljust(64)),
               Response(b'PK\x03\x04'+b'\0'*60),
               Response(**{'Content-Type':'text/html'}))
        for response in cases:
            with self.subTest(headers=response.headers): self.assertIsNone(media_probe.read_response(response,1024))

    def test_r09_readiness_and_canary_use_same_evidence(self):
        history.seed('movie','Fixture (2026)',0,0,status='done',remote_path=config.QUARK_VOD_ROOT+'/video.mkv',file_size=1024)
        service=Mock();service.remote_exists.return_value=True;service.playback_url.return_value='https://fixture.invalid/video'
        for good in (False,True):
            def response(*args,**kwargs):
                return Response() if good else Response(b'<html>unavailable</html>',200,**{'Content-Type':'text/plain'})
            with patch.object(download_http,'urlopen',side_effect=response), \
                    patch('quark_vod.engine.drives.sessions.DriveSession.for_row',return_value=service), redirect_stdout(io.StringIO()):
                self.assertEqual(self.runtime.backend.wait_direct_url_ready('https://fixture.invalid/video',max_wait=.01,expected_size=1024),good)
                result=daily.run_vod_canary_test(1)
                self.assertEqual(result['readable'],int(good));self.assertEqual(result['unknown'],int(not good))

    def test_r10_real_child_stage_failure_reaches_run_detail(self):
        # Cloud actions are synthetic; runner registration, child authorization,
        # fixed dispatcher, daily pipeline and event drain are all real.
        script=self.root/'daily_fixture.py'
        script.write_text('''import sys
from unittest.mock import patch
from contextlib import ExitStack
from quark_vod.workers.scheduler.automation_child import launch_gate
from quark_vod.workers.automation import daily_update_and_prune as d
from quark_vod.application.automation import vod_automation as v
from quark_vod.workers.scheduler import execute
code=launch_gate('daily_update_and_prune')
if code: raise SystemExit(code)
with ExitStack() as stack:
    for name,value in {'run_pruning':0,'run_update':None,'refresh_jellyfin':True,'clean_orphan_people':None,'precheck_newly_added':None,'run_vod_canary_test':{'sampled':1,'readable':1},'run_inline_cleanup':{'complete':False,'errors':2,'skipped':3}}.items():
        stack.enter_context(patch.object(d,name,return_value=value))
    stack.enter_context(patch.object(v,'run_staging',return_value={'errors':0}))
    stack.enter_context(patch.object(v.episode_artwork,'run',return_value={
        'status':'complete','checked':2,'added':4,'pending':0,'errors':0}))
    stack.enter_context(patch.object(v,'airing_chase',return_value={'checked':2,'added':0,'errors':1,'partial':True,'error_counts':{'source_incomplete':1}}))
    stack.enter_context(patch.object(v,'retire_ghosts',return_value={'retired':0}))
    raise SystemExit(execute.main(['daily_update_and_prune']))
''')
        original=subprocess.Popen
        def launch(args,**kwargs): return original([args[0],str(script)],**kwargs)
        with patch.dict(os.environ,self.child_env(),clear=True),patch.object(runner.subprocess,'Popen',side_effect=launch):
            job=runner.enqueue('daily_update_and_prune',0,dry_run=False,manual_run=True)
            result=runner.run_next(run_id=job['run_id'])
        detail=runner.run_detail(job['run_id'])
        self.assertEqual(result['status'],'partial');self.assertEqual(detail['run']['error'],'daily_incomplete')
        self.assertEqual(detail['result']['status'],'partial');self.assertEqual(detail['result']['failed'],2)
        self.assertTrue(any(event.get('stage')=='episodes' and event.get('failed')==1 for event in detail['events']))
        self.assertTrue(any(event.get('stage')=='episode_artwork' and event.get('changed')==4
                            for event in detail['events']))
        self.assertTrue(any(event.get('stage')=='cleanup' and event.get('failed')==2 for event in detail['events']))
        report=json.loads((self.root/'data/daily_update_status.json').read_text())
        self.assertEqual(report['run_id'],job['run_id'])


if __name__ == '__main__':
    unittest.main()
