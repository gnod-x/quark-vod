import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.config import config
from quark_vod.api.admin import workbench_api as api
from quark_vod.application.library import workbench_library as lib, workbench_operations as ops

class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name);self.root=root;self.cinema=root/'cinema2';self.data=root/'data';self.data.mkdir(mode=0o700)
        self.path=self.cinema/'剧集'/'测试 (2026)'/'Season 01'/'测试 (2026) - S01E01.strm'
        self.path.parent.mkdir(parents=True);self.path.write_text('https://private.invalid/d/secret?token=PRIVATE')
        self.nfo=self.path.with_suffix('.nfo');self.nfo.write_text('<episodedetails><title>第一集</title><season>9</season><episode>9</episode><plot>保留剧情</plot></episodedetails>')
        self.sub=self.path.with_suffix('.zh.srt');self.sub.write_text('1\n00:00:01,000 --> 00:00:02,000\n正常台词\n\n2\n00:00:03,000 --> 00:00:04,000\nQQ群:123456789\n\n')
        con=sqlite3.connect(root/'state.db');con.execute('CREATE TABLE strm_map(cat,title,season,episode,variant,strm_path)');con.execute('INSERT INTO strm_map VALUES(?,?,?,?,?,?)',('剧集','测试 (2026)',1,1,'',str(self.path)));con.commit();con.close()
        for key,value in dict(CINEMA2_DIR=str(self.cinema),DATA_DIR=str(self.data),STATE_DB=str(root/'state.db'),VOD_MAINTENANCE_ENABLED=False,VOD_JELLYFIN_ENABLED=False).items():p=patch.object(config,key,value);p.start();self.addCleanup(p.stop)
        self.key=lib.works()['items'][0]['key'];self.scope={'work_key':self.key}
        def auth(authorization:str=Header('')):
            if authorization!='Bearer fixture':raise HTTPException(401)
        app=FastAPI();app.include_router(api.create_router(auth));self.client=TestClient(app);self.headers={'Authorization':'Bearer fixture'}
    def preview(self,operation):return ops.preview(operation,self.scope,{})
    def execute(self,operation,preview,cancelled=lambda:False):
        with patch.object(ops,'maintenance_window',return_value=__import__('contextlib').nullcontext()),patch.object(ops,'_protected'):
            return ops.execute_operation(operation,self.scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=cancelled)
    def test_bearer_all_routes(self):
        for method,path,body in [('get','/features',None),('get','/works',None),('get','/works/'+self.key,None),('post','/preview',{}),('post','/run',{})]:
            response=getattr(self.client,method)('/api/admin/workbench'+path,**({'json':body} if body is not None else {}));self.assertEqual(response.status_code,401)
    def test_reads_have_no_state_writes_or_media_urls(self):
        before=sorted(str(x) for x in self.data.rglob('*'))
        for path in ['/features','/works','/works/'+self.key]:
            response=self.client.get('/api/admin/workbench'+path,headers=self.headers);self.assertEqual(response.status_code,200,response.text);self.assertNotIn('PRIVATE',response.text);self.assertNotIn('private.invalid',response.text)
        self.assertEqual(before,sorted(str(x) for x in self.data.rglob('*')))
    def test_preview_real_changes_without_mutation(self):
        original=self.sub.read_bytes();result=self.preview('subtitle_clean');self.assertEqual(result['summary']['files_changed'],1);self.assertFalse(result['executable']);self.assertEqual(original,self.sub.read_bytes());self.assertEqual((self.data/'workbench-previews'/(result['preview_id']+'.json')).stat().st_mode&0o777,0o600)
    def test_clean_preserves_dialogue_timestamps_mode_and_xattr(self):
        self.sub.chmod(0o640);os.setxattr(self.sub,'user.fixture',b'kept');before=self.sub.stat();result=self.execute('subtitle_clean',self.preview('subtitle_clean'));self.assertEqual(result['status'],'complete');text=self.sub.read_text();self.assertIn('正常台词',text);self.assertIn('00:00:03,000 --> 00:00:04,000',text);self.assertNotIn('123456789',text);self.assertEqual(self.sub.stat().st_mode&0o777,0o640);self.assertEqual(self.sub.stat().st_uid,before.st_uid);self.assertEqual(os.getxattr(self.sub,'user.fixture'),b'kept')
    def test_nfo_calibration_preserves_plot(self):
        self.execute('nfo_identity',self.preview('nfo_identity'));text=self.nfo.read_text();self.assertIn('<season>1</season>',text);self.assertIn('<episode>1</episode>',text);self.assertIn('保留剧情',text)
    def test_ass_conversion_real_sidecar(self):
        ass=self.path.with_suffix('.chs.ass');ass.write_text('[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:01.20,0:00:02.30,Default,,0,0,0,,{\\i1}你好\\N世界\n');self.execute('subtitle_convert',self.preview('subtitle_convert'));self.assertIn('00:00:01,200 --> 00:00:02,300',ass.with_suffix('.srt').read_text());self.assertIn('你好\n世界',ass.with_suffix('.srt').read_text())
    def test_preview_pruning_preserves_unknown_and_linked_documents(self):
        preview = self.preview("nfo_identity")
        root = self.data / "workbench-previews"
        expired = root / (preview["preview_id"] + ".json")
        value = json.loads(expired.read_bytes())
        expired.write_text(json.dumps({**value, "expires": 0}))
        invalid = root / ("d" * 48 + ".json")
        invalid.write_text("{}")
        invalid.chmod(0o600)
        unknown = root / "unknown.json"
        unknown.write_text("keep")
        outside = self.root / "outside.json"
        outside.write_text("protected")
        link = root / ("e" * 48 + ".json")
        link.symlink_to(outside)
        for path in (expired, invalid, unknown, link):
            os.utime(path, (1, 1), follow_symlinks=False)
        self.preview("nfo_identity")
        self.assertFalse(expired.exists())
        self.assertEqual(invalid.read_bytes(), b"{}")
        self.assertEqual(unknown.read_bytes(), b"keep")
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_text(), "protected")

    def test_ambiguous_or_multiply_linked_preview_never_authorizes_execution(self):
        preview = self.preview("nfo_identity")
        ident = preview["preview_id"]
        target = self.data / "workbench-previews" / (ident + ".json")
        alias = self.data / "alias"
        alias.hardlink_to(target)
        with self.assertRaises(lib.WorkbenchError):
            ops.queued_payload(ident)
        alias.unlink()
        target.write_bytes(b'{"version":1,' + target.read_bytes()[1:])
        with self.assertRaises(lib.WorkbenchError):
            ops.queued_payload(ident)

    def test_changed_file_and_expired_preview_rejected(self):
        p=self.preview('nfo_identity');self.nfo.write_text('<changed/>')
        with self.assertRaises(lib.WorkbenchError) as caught:ops.queued_payload(p['preview_id'])
        self.assertEqual(caught.exception.code,'workbench_preview_changed')
        filename=self.data/'workbench-previews'/(p['preview_id']+'.json');value=json.loads(filename.read_text());value['expires']=0;filename.write_text(json.dumps(value))
        with self.assertRaises(lib.WorkbenchError) as caught:ops.load_preview(p['preview_id'])
        self.assertEqual(caught.exception.code,'workbench_preview_expired')
    def test_symlinks_and_mapping_escape_rejected(self):
        self.sub.unlink();self.sub.symlink_to(self.root/'outside.srt');(self.root/'outside.srt').write_text('outside')
        with self.assertRaises(lib.WorkbenchError):self.preview('subtitle_clean')
        self.sub.unlink();self.path.unlink();self.path.symlink_to(self.root/'outside.srt')
        with self.assertRaises(lib.WorkbenchError):lib.resolve(self.key)
    def test_scope_parameter_injection_and_unknown_rejected(self):
        for scope in [dict(self.scope,path='/etc/passwd'),dict(self.scope,episode=1),dict(self.scope,season=True)]:
            with self.assertRaises(lib.WorkbenchError):ops.preview('work_audit',scope,{})
        with self.assertRaises(lib.WorkbenchError):ops.preview('subtitle_clean',self.scope,{'_preview_id':'injected'})
        with self.assertRaises(lib.WorkbenchError):ops.operation_spec('shell')
    def test_maintenance_disabled_run_fails(self):
        p=self.preview('subtitle_clean')
        with self.assertRaises(lib.WorkbenchError) as caught:ops.queued_payload(p['preview_id'])
        self.assertEqual(caught.exception.code,'workbench_maintenance_disabled')
    def test_cooperative_cancel_has_no_write(self):
        before=self.nfo.read_bytes();result=self.execute('nfo_identity',self.preview('nfo_identity'),lambda:True);self.assertEqual(result['status'],'cancelled');self.assertEqual(before,self.nfo.read_bytes())
    def test_body_duplicate_large_and_unknown_fields(self):
        route='/api/admin/workbench/preview'
        for body in ['{"operation_id":"work_audit","operation_id":"shell"}', '['*1200+'0'+']'*1200]:self.assertEqual(self.client.post(route,headers={**self.headers,'Content-Type':'application/json'},content=body).status_code,400)
        self.assertEqual(self.client.post(route,headers=self.headers,json={'x':'y'*17000}).status_code,413)
    def test_audit_result_real_counts(self):
        result=self.execute('work_audit',self.preview('work_audit'));self.assertEqual(result['diagnostics']['counts']['subtitle'],1);self.assertEqual(result['status'],'complete')
    def test_legacy_yearless_mapping_only_resolves_one_verified_directory(self):
        con=sqlite3.connect(self.root/'state.db');con.execute('UPDATE strm_map SET title=?',('测试',));con.commit();con.close()
        item=lib.works()['items'][0];self.assertEqual(item['year'],2026);self.assertEqual(item['title'],'测试');self.assertEqual(lib.resolve(item['key'])[0]['library_title'],'测试 (2026)')
        other=self.cinema/'剧集'/'测试 (2025)'/'Season 01'/'测试 (2025) - S01E02.strm';other.parent.mkdir(parents=True);other.write_text('https://fixture.invalid')
        con=sqlite3.connect(self.root/'state.db');con.execute('INSERT INTO strm_map VALUES(?,?,?,?,?,?)',('剧集','测试',1,2,'',str(other)));con.commit();con.close()
        with self.assertRaises(lib.WorkbenchError):lib.resolve(item['key'])
if __name__=='__main__':unittest.main()
