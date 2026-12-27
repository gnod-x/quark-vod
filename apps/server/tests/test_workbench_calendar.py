import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import unittest
from unittest.mock import patch
from quark_vod.application.library import workbench_calendar as calendar, workbench_operations as ops
from quark_vod.application.library.workbench_library import WorkbenchError
spec=importlib.util.spec_from_file_location('workbench_base',Path(__file__).with_name('test_workbench.py'));base=importlib.util.module_from_spec(spec);spec.loader.exec_module(base)

ORIGINAL_TMDB_API=calendar._api

class CalendarTests(base.WorkbenchTests):
    def setUp(self):
        super().setUp();self.series=self.path.parent.parent/'tvshow.nfo';self.series.write_text('<tvshow><title>测试</title><tmdbid>123</tmdbid></tvshow>')
        con=sqlite3.connect(self.root/'state.db');con.execute("CREATE TABLE airing_calendar(tmdb_id INTEGER,cat TEXT,title TEXT,season INTEGER,next_air_date TEXT,typical_air_hour INTEGER,is_user_watching INTEGER,metadata_json TEXT,updated_at INTEGER,PRIMARY KEY(tmdb_id,season))");con.commit();con.close()
        self.detail={'id':123,'name':'测试','status':'Returning Series','first_air_date':'2026-01-01','seasons':[{'season_number':1}]};self.season={'season_number':1,'episodes':[{'season_number':1,'episode_number':1,'air_date':'2099-01-01'}]}
        p=patch.object(calendar,'_key',return_value='fixture-not-real');p.start();self.addCleanup(p.stop)
        p=patch.object(calendar,'_api',side_effect=lambda path,key:self.season if '/season/' in path else self.detail);self.remote=p.start();self.addCleanup(p.stop)
    def calendar_preview(self):return ops.preview('calendar_backfill',{'kind':'global'},{'limit':10})
    def calendar_rows(self):
        con=sqlite3.connect(self.root/'state.db')
        try:return con.execute('SELECT tmdb_id,title,season,next_air_date,is_user_watching,metadata_json FROM airing_calendar').fetchall()
        finally:con.close()
    def test_continuation_executes_tail_after_first_500_existing_seasons(self):
        identities={self.key:123}
        con=sqlite3.connect(self.root/'state.db')
        for index in range(500):
            title=f'Batch {index:03d} (2026)'
            folder=self.cinema/'剧集'/title
            path=folder/'Season 01'/(title+' - S01E01.strm')
            path.parent.mkdir(parents=True)
            path.write_text('https://fixture.invalid/video')
            (folder/'tvshow.nfo').write_text(f'<tvshow><tmdbid>{1000+index}</tmdbid></tvshow>')
            con.execute('INSERT INTO strm_map VALUES(?,?,?,?,?,?)',('剧集',title,1,1,'',str(path)))
            identities[calendar.work_key({'cat':'剧集','title':title,'variant':''})]=1000+index
        ordered=sorted(identities)
        for key in ordered[:500]:
            con.execute('INSERT INTO airing_calendar VALUES(?,?,?,?,?,?,?,?,?)',
                (identities[key],'剧集','existing',1,'2099-01-01',18,0,'{}',1))
        con.commit()
        con.close()
        first=calendar.prepare('calendar_backfill',{'kind':'global'},{'limit':10},[])
        self.assertFalse(first['executable'])
        self.assertEqual(first['snapshot']['next_index'],500)
        self.remote.assert_not_called()
        target=identities[ordered[-1]]
        detail={**self.detail,'id':target}
        with patch.object(calendar,'_api',side_effect=lambda path,key:self.season if '/season/' in path else detail):
            preview=ops.preview('calendar_backfill',{'kind':'global'},{'limit':10,'start_index':500})
        self.assertTrue(preview['executable'])
        self.assertEqual(preview['changes'][0]['tmdb_id'],target)
        result=ops.execute_operation('calendar_backfill',{'kind':'global'},
            {'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['changed'],1)
        self.assertEqual(len(self.calendar_rows()),501)
        self.assertFalse(calendar.prepare('calendar_backfill',{'kind':'global'},
            {'limit':10,'start_index':500},[])['executable'])
    def test_readonly_preview_then_real_insert_without_prewarm(self):
        preview=self.calendar_preview();self.assertTrue(preview['executable']);self.assertFalse(any('维护写入开关关闭' in warning for warning in preview['warnings']));self.assertEqual(preview['changes'][0]['next_air_date'],'2099-01-01');self.assertEqual(self.calendar_rows(),[])
        result=ops.execute_operation('calendar_backfill',{'kind':'global'},{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['changed'],1);rows=self.calendar_rows();self.assertEqual(rows[0][0],123);self.assertEqual(rows[0][4],0);self.assertEqual(json.loads(rows[0][5])['item']['id'],123)
        self.assertFalse(self.calendar_preview()['executable']);self.assertEqual(len(self.calendar_rows()),1)
    def test_tmdb_unconfigured_no_api_or_calendar_write(self):
        with patch.object(calendar,'_key',side_effect=WorkbenchError('workbench_tmdb_unconfigured',409)):
            preview=self.calendar_preview()
        self.assertFalse(preview['executable']);self.remote.assert_not_called();self.assertEqual(self.calendar_rows(),[])
    def test_existing_subscription_fields_never_overwritten(self):
        con=sqlite3.connect(self.root/'state.db');con.execute('INSERT INTO airing_calendar VALUES(?,?,?,?,?,?,?,?,?)',(123,'old','original',1,'2098-01-01',20,1,'{"keep":true}',7));con.commit();con.close()
        before=self.calendar_rows();self.assertFalse(self.calendar_preview()['executable']);self.assertEqual(before,self.calendar_rows());self.remote.assert_not_called()
    def test_changed_identity_nfo_refuses_queued_execution(self):
        preview=self.calendar_preview();self.series.write_text('<tvshow><tmdbid>456</tmdbid></tvshow>')
        with self.assertRaises(WorkbenchError):ops.queued_payload(preview['preview_id'])
        self.assertEqual(self.calendar_rows(),[])
    def test_duplicate_calendar_concurrent_insert_cas_no_overwrite(self):
        prepared=calendar.prepare('calendar_backfill',{'kind':'global'},{'limit':10},[])
        con=sqlite3.connect(self.root/'state.db');con.execute('INSERT INTO airing_calendar VALUES(?,?,?,?,?,?,?,?,?)',(123,'peer','peer',1,'2098-01-01',20,1,'{}',7));con.commit();con.close()
        result=calendar.execute('calendar_backfill',{'kind':'global'},{'limit':10},[],prepared['snapshot'],emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'partial');self.assertEqual(result['changed'],0);self.assertEqual(result['skipped'],1);self.assertEqual(self.calendar_rows()[0][1],'peer');self.assertEqual(self.calendar_rows()[0][4],1)
    def test_invalid_nfo_or_remote_identity_fail_closed(self):
        self.series.write_text('<tvshow><tmdbid>123</tmdbid><uniqueid type="tmdb">456</uniqueid></tvshow>');preview=self.calendar_preview();self.assertFalse(preview['executable']);self.remote.assert_not_called()
        self.series.write_text('<tvshow><tmdbid>123</tmdbid></tvshow>');self.detail['id']=456;self.assertFalse(self.calendar_preview()['executable']);self.assertEqual(self.calendar_rows(),[])
    def test_limit_and_cancellation(self):
        for limit in (0,21,True):
            with self.assertRaises(WorkbenchError):ops.preview('calendar_backfill',{'kind':'global'},{'limit':limit})
        preview=self.calendar_preview();result=ops.execute_operation('calendar_backfill',{'kind':'global'},{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:True);self.assertEqual(result['status'],'cancelled');self.assertEqual(self.calendar_rows(),[])
    def test_independent_remote_failure_reports_partial_after_safe_insert(self):
        other=self.path.parent.parent/'Season 02'/'测试 (2026) - S02E01.strm';other.parent.mkdir();other.write_text('https://private.invalid/fixture')
        con=sqlite3.connect(self.root/'state.db');con.execute('INSERT INTO strm_map VALUES(?,?,?,?,?,?)',('剧集','测试 (2026)',2,1,'',str(other)));con.commit();con.close()
        def remote(path,key):
            if '/season/2' in path:raise TimeoutError('fixture')
            return self.season if '/season/' in path else self.detail
        with patch.object(calendar,'_api',side_effect=remote):preview=self.calendar_preview()
        self.assertTrue(preview['executable']);self.assertTrue(preview['warnings'])
        result=ops.execute_operation('calendar_backfill',{'kind':'global'},{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'partial');self.assertEqual(result['changed'],1);self.assertEqual(result['failed'],1)
    def test_tmdb_transport_rejects_redirect_and_preserves_fixed_authority(self):
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        import threading
        import urllib.request
        target_calls=[];original_urls=[];origin_calls=[]
        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                target_calls.append(self.path);self.send_response(200);self.end_headers();self.wfile.write(b'{}')
            def log_message(self,*args):pass
        target=ThreadingHTTPServer(('127.0.0.1',0),Target)
        class Origin(BaseHTTPRequestHandler):
            def do_GET(self):
                origin_calls.append(self.path);self.send_response(302)
                # Deliberately attempt to propagate the query credential to another authority.
                self.send_header('Location','http://127.0.0.1:'+str(target.server_port)+'/unexpected-target?'+self.path.split('?',1)[1]);self.end_headers()
            def log_message(self,*args):pass
        origin=ThreadingHTTPServer(('127.0.0.1',0),Origin)
        servers=(target,origin);threads=[threading.Thread(target=s.serve_forever,daemon=True) for s in servers]
        original_request=urllib.request.Request
        class FixtureRequest(original_request):
            def __init__(self,url,*args,**kwargs):
                original_urls.append(url)
                if url.startswith('https://api.themoviedb.org/3/'):
                    url='http://127.0.0.1:'+str(origin.server_port)+url[len('https://api.themoviedb.org/3'):]
                super().__init__(url,*args,**kwargs)
        for t in threads:t.start()
        try:
            # Rewrite only the already-generated official request for this real local HTTP fixture.
            # There is no production endpoint override and no request reaches the public Internet.
            with patch.object(urllib.request,'Request',FixtureRequest):
                with self.assertRaises(WorkbenchError) as caught:ORIGINAL_TMDB_API('/tv/123','synthetic-tmdb-token')
            self.assertEqual(caught.exception.code,'workbench_tmdb_request_rejected')
            self.assertEqual(len(original_urls),1);self.assertTrue(original_urls[0].startswith('https://api.themoviedb.org/3/tv/123?'))
            self.assertIn('api_key=synthetic-tmdb-token',original_urls[0])
            self.assertEqual(len(origin_calls),1);self.assertEqual(target_calls,[])
            self.assertNotIn('synthetic-tmdb-token',str(caught.exception))
        finally:
            for s in servers:s.shutdown();s.server_close()
            for t in threads:t.join(timeout=2)

    def test_legacy_calendar_uses_verified_canonical_directory_title(self):
        con=sqlite3.connect(self.root/'state.db');con.execute('UPDATE strm_map SET title=?',('测试',));con.commit();con.close()
        preview=self.calendar_preview();self.assertEqual(preview['changes'][0]['title'],'测试 (2026)')
if __name__=='__main__':unittest.main()
