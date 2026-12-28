"""Real synthetic Matroska and local HTTP-free Intro Skipper fixture tests."""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.application.library import skip_journal
from quark_vod.infrastructure.config import config
from quark_vod.application.library import workbench_media as media, workbench_operations as ops
from quark_vod.integrations.hometheater import mkv_sub_extractor as extractor
spec=importlib.util.spec_from_file_location('workbench_base',Path(__file__).with_name('test_workbench.py'));base=importlib.util.module_from_spec(spec);spec.loader.exec_module(base)

def ebml(identifier,data):
    key=identifier.to_bytes((identifier.bit_length()+7)//8,'big')
    size=len(data)
    for length in range(1,9):
        if size<(1<<(7*length))-1:return key+((1<<(7*length))|size).to_bytes(length,'big')+data
    raise ValueError()
def integer(identifier,value,width=4):return ebml(identifier,value.to_bytes(width,'big'))
def matroska(dialogue="你好世界",oversized_codec=False):
    def seek(track,cue):
        return ebml(0x114d9b74,b''.join(ebml(0x4dbb,ebml(0x53ab,key.to_bytes(4,'big'))+integer(0x53ac,offset)) for key,offset in ((0x1654ae6b,track),(0x1c53bb6b,cue))))
    tracks=ebml(0x1654ae6b,ebml(0xae,integer(0xd7,1,1)+(bytes.fromhex('86')+((1<<35)|(1<<30)).to_bytes(5,'big') if oversized_codec else ebml(0x86,b'S_TEXT/UTF8'))+ebml(0x536e,'简体'.encode())))
    block=ebml(0xa1,b'\x81\x00\x00\x00'+dialogue.encode())
    seek_size=len(seek(0,0));block_offset=seek_size+len(tracks);cue_offset=block_offset+len(block)
    cues=ebml(0x1c53bb6b,ebml(0xbb,integer(0xb3,1000)+ebml(0xb7,integer(0xf7,1,1)+integer(0xf1,block_offset)+integer(0xf0,0)+integer(0xb2,2000))))
    payload=seek(seek_size,cue_offset)+tracks+block+cues
    return ebml(0x1a45dfa3,b'')+ebml(0x18538067,payload)

class MediaTests(base.WorkbenchTests):
    def enable(self,values):
        p=patch.dict(os.environ,values);p.start();self.addCleanup(p.stop)
        for key in ('VOD_MAINTENANCE_ENABLED','VOD_JELLYFIN_ENABLED'):
            p=patch.object(config,key,True);p.start();self.addCleanup(p.stop)
    def test_mkv_disabled_preview_performs_no_media_read(self):
        with patch.object(media,'_source',side_effect=AssertionError('should not read mount')):
            result=ops.preview('subtitle_extract',dict(self.scope,season=1,episode=1),{})
        self.assertFalse(result['executable']);self.assertTrue(result['warnings'])
    def test_real_ebml_source_extracts_sidecar(self):
        from quark_vod.integrations.hometheater import paths
        root=self.root/'mount';root.mkdir();(root/'fixture.mkv').write_bytes(matroska())
        self.enable({'VOD_WORKBENCH_MKV_ENABLED':'1'})
        with patch.object(paths,'SOURCE_DIR',str(root)),patch.object(extractor,'MEDIA_DIR',str(root)),patch.object(config,'OPENLIST_PUBLIC','https://openlist.invalid'):
            self.path.write_text('https://openlist.invalid/d/fixture.mkv');scope=dict(self.scope,season=1,episode=1)
            preview=ops.preview('subtitle_extract',scope,{})
            self.assertTrue(preview['executable'])
            with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'):
                result=ops.execute_operation('subtitle_extract',scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
            self.assertEqual(result['changed'],1)
            target=self.path.with_suffix('.zh.default.srt');self.assertIn('你好世界',target.read_text());self.assertIn('00:00:01,000 --> 00:00:03,000',target.read_text())
    def skip_setup(self):
        from quark_vod.integrations.hometheater import skip_manager as manager
        self.enable({'INTRO_SKIPPER_WRITE_ENABLED':'1'})
        filename=self.root/'jf.db';con=sqlite3.connect(filename);con.execute('CREATE TABLE BaseItems(Id,Path)');relative=self.path.relative_to(self.cinema);container=str(Path(config.JELLYFIN_LIBRARY_ROOT)/relative);con.execute('INSERT INTO BaseItems VALUES(?,?)',('fixture-id',container));con.commit();con.close()
        p=patch.object(config,'JELLYFIN2_DB',str(filename));p.start();self.addCleanup(p.stop)
        self.segments=[];self.writes=[]
        def api(method,path,payload=None):
            if method=='GET' and path.startswith('/Items/'):return {'Path':container,'ParentIndexNumber':1,'IndexNumber':1,'RunTimeTicks':1800*10000000}
            if method=='GET' and path.startswith('/MediaSegments/'):return {'Items':list(self.segments)}
            if method=='POST':self.writes.append(payload);self.segments.append(dict(payload));return {}
            raise AssertionError((method,path))
        p=patch.object(manager,'_api',side_effect=api);p.start();self.addCleanup(p.stop)
        return {'revision':0,'intro_start':0,'intro_end':90,'outro_duration':60}
    def test_skip_preview_readonly_then_apply_revisioned_api(self):
        parameters=self.skip_setup();preview=ops.preview('skip_rule',self.scope,parameters)
        self.assertTrue(preview['executable']);self.assertEqual(self.writes,[])
        with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'):
            result=ops.execute_operation('skip_rule',self.scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['revision'],1);self.assertEqual(len(self.writes),2);self.assertEqual(skip_journal.rules()['revision'],1);self.assertFalse(skip_journal.pending(self.key))
        with self.assertRaises(media.WorkbenchError):ops.preview('skip_rule',self.scope,parameters)
    def test_skip_unknown_retains_intent_and_blocks_retry(self):
        parameters=self.skip_setup();preview=ops.preview('skip_rule',self.scope,parameters)
        from quark_vod.integrations.hometheater import skip_manager
        with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'),patch.object(skip_manager,'write_episode_timestamps',side_effect=TimeoutError('synthetic timeout')):
            result=ops.execute_operation('skip_rule',self.scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'unknown');self.assertTrue(skip_journal.pending(self.key))
        with self.assertRaises(media.WorkbenchError) as caught:ops.preview('skip_rule',self.scope,parameters)
        self.assertEqual(caught.exception.code,'workbench_skip_unresolved_intent')
    def test_malformed_or_linked_intent_cannot_be_acknowledged(self):
        self.skip_setup()
        intent = self.data / ("workbench-skip-intent-" + self.key + ".json")
        intent.write_text(json.dumps({"work_key": self.key, "items": [], "revision": 0,
                                      "status": "unknown", "scope": self.scope, "parameters": {}}))
        intent.chmod(0o600)
        with self.assertRaises(media.WorkbenchError):
            media.reconcile_intent(self.key, 0)
        before = intent.read_bytes()
        (self.data / "alias").hardlink_to(intent)
        with self.assertRaises(media.WorkbenchError):
            media.reconcile_intent(self.key, 0)
        self.assertEqual(intent.read_bytes(), before)
        self.assertEqual(skip_journal.rules()["revision"], 0)
        self.assertEqual(self.writes, [])

    def test_reconcile_after_lost_rules_commit_does_not_publish_or_send_twice(self):
        from quark_vod.infrastructure.storage import private

        preview = ops.preview("skip_rule", self.scope, self.skip_setup())
        write = private.write_json

        def late(directory, name, *args, **options):
            write(directory, name, *args, **options)
            if name == "workbench-skip-rules.json":
                raise OSError("directory sync failed")

        with patch.object(media, "maintenance_window", return_value=contextlib.nullcontext()), \
                patch.object(ops, "_protected"), patch.object(private, "write_json", side_effect=late):
            result = ops.execute_operation("skip_rule", self.scope, {"_preview_id": preview["preview_id"]},
                                           emit=lambda _: None, cancelled=lambda: False)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(skip_journal.rules()["revision"], 1)
        self.assertEqual(skip_journal.status()[0]["completed"], 1)
        self.assertEqual(media.reconcile_intent(self.key, 1)["revision"], 1)
        self.assertFalse(skip_journal.pending(self.key))
        self.assertEqual(len(self.writes), 2)

    def test_skip_disabled_and_parameter_invalid(self):
        parameters={'revision':0,'intro_start':0,'intro_end':90,'outro_duration':60}
        result=ops.preview('skip_rule',self.scope,parameters);self.assertFalse(result['executable'])
        for bad in [dict(parameters,intro_start=True),dict(parameters,intro_end=float('nan')),dict(parameters,revision=-1),dict(parameters,path='/tmp/evil')]:
            with self.assertRaises(media.WorkbenchError):ops.preview('skip_rule',self.scope,bad)
    def test_aniskip_readonly_preview_then_frozen_intervals_apply(self):
        self.skip_setup();self.enable({'VOD_WORKBENCH_ANISKIP_ENABLED':'1'})
        scope=dict(self.scope,season=1)
        with patch.object(media,'_fetch_aniskip',return_value={'op':[5,95],'ed':[1740,1800]}) as fetch:
            preview=ops.preview('skip_aniskip',scope,{'revision':0,'mal_id':123})
            self.assertEqual(fetch.call_args.args,(123,1));self.assertTrue(preview['executable']);self.assertEqual(self.writes,[])
        with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'):
            result=ops.execute_operation('skip_aniskip',scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'complete');self.assertEqual(self.writes[0]['StartTicks'],50000000)
    def test_unknown_projected_intent_reconcile_does_not_rewrite(self):
        parameters=self.skip_setup();preview=ops.preview('skip_rule',self.scope,parameters)
        from quark_vod.integrations.hometheater import skip_manager
        original=skip_manager.write_episode_timestamps
        def timed_out_after_projection(*args,**kwargs):
            original(*args,**kwargs)
            raise TimeoutError('synthetic lost response')
        with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'),patch.object(skip_manager,'write_episode_timestamps',side_effect=timed_out_after_projection):
            result=ops.execute_operation('skip_rule',self.scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'unknown');writes=len(self.writes)
        result=media.reconcile_intent(self.key,0);self.assertEqual(result['revision'],1);self.assertEqual(len(self.writes),writes);self.assertFalse(skip_journal.pending(self.key))
    def test_intent_reconcile_refuses_unprojected_unknown(self):
        parameters=self.skip_setup();preview=ops.preview('skip_rule',self.scope,parameters)
        from quark_vod.integrations.hometheater import skip_manager
        with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'),patch.object(skip_manager,'write_episode_timestamps',side_effect=TimeoutError()):
            ops.execute_operation('skip_rule',self.scope,{'_preview_id':preview['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        with self.assertRaises(media.WorkbenchError) as caught:media.reconcile_intent(self.key,0)
        self.assertEqual(caught.exception.code,'workbench_skip_still_unconfirmed');self.assertTrue(skip_journal.pending(self.key))
    def test_long_ebml_dialogue_is_complete_not_651_byte_prefix(self):
        from quark_vod.integrations.hometheater import paths
        root=self.root/'mount';root.mkdir();dialogue='很长的正常对白'*100+'完整结束标记';(root/'long.mkv').write_bytes(matroska(dialogue))
        self.enable({'VOD_WORKBENCH_MKV_ENABLED':'1'})
        with patch.object(paths,'SOURCE_DIR',str(root)),patch.object(extractor,'MEDIA_DIR',str(root)),patch.object(config,'OPENLIST_PUBLIC','https://openlist.invalid'):
            self.path.write_text('https://openlist.invalid/d/long.mkv');scope=dict(self.scope,season=1,episode=1);p=ops.preview('subtitle_extract',scope,{})
            with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'):
                result=ops.execute_operation('subtitle_extract',scope,{'_preview_id':p['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(result['status'],'complete');self.assertIn(dialogue,self.path.with_suffix('.zh.default.srt').read_text())
    def test_oversized_ebml_codec_declaration_rejected_without_publication(self):
        from quark_vod.integrations.hometheater import paths
        root=self.root/'mount';root.mkdir();(root/'bad.mkv').write_bytes(matroska(oversized_codec=True));self.enable({'VOD_WORKBENCH_MKV_ENABLED':'1'})
        with patch.object(paths,'SOURCE_DIR',str(root)),patch.object(extractor,'MEDIA_DIR',str(root)),patch.object(config,'OPENLIST_PUBLIC','https://openlist.invalid'):
            self.path.write_text('https://openlist.invalid/d/bad.mkv');scope=dict(self.scope,season=1,episode=1);p=ops.preview('subtitle_extract',scope,{})
            with patch.object(media,'maintenance_window',return_value=contextlib.nullcontext()),patch.object(ops,'_protected'):
                with self.assertRaises(media.WorkbenchError) as caught:ops.execute_operation('subtitle_extract',scope,{'_preview_id':p['preview_id']},emit=lambda _:None,cancelled=lambda:False)
        self.assertEqual(caught.exception.code,'workbench_mkv_element_limit');self.assertFalse(self.path.with_suffix('.zh.default.srt').exists())
    def test_skip_transport_rejects_cross_origin_redirect_without_forwarding_key(self):
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        import threading
        import urllib.error
        from quark_vod.integrations.hometheater import skip_manager
        origin_calls=[];target_calls=[]
        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                target_calls.append((self.path,self.headers.get('Authorization')))
                self.send_response(200);self.end_headers();self.wfile.write(b'{}')
            do_POST=do_GET
            def log_message(self,*args):pass
        target=ThreadingHTTPServer(('127.0.0.1',0),Target)
        class Origin(BaseHTTPRequestHandler):
            def redirect(self,code):
                origin_calls.append((self.command,self.headers.get('Authorization')))
                self.send_response(code);self.send_header('Location','http://127.0.0.1:'+str(target.server_port)+'/unexpected-target');self.end_headers()
            def do_GET(self):self.redirect(302)
            def do_POST(self):self.redirect(307)
            def log_message(self,*args):pass
        origin=ThreadingHTTPServer(('127.0.0.1',0),Origin)
        servers=(target,origin);threads=[threading.Thread(target=s.serve_forever,daemon=True) for s in servers]
        for t in threads:t.start()
        try:
            with patch.object(skip_manager,'JELLYFIN_API_BASE','http://127.0.0.1:'+str(origin.server_port)),patch.object(config,'JELLYFIN2_API','http://127.0.0.1:'+str(origin.server_port)),patch.object(config,'get_jellyfin2_key',return_value='synthetic-skip-token'),patch.dict(os.environ,{'INTRO_SKIPPER_WRITE_ENABLED':'1'}):
                for method,code in (('GET',302),('POST',307)):
                    with self.assertRaises(urllib.error.HTTPError) as caught:skip_manager._api(method,'/Items/fixture',{} if method=='POST' else None)
                    self.assertEqual(caught.exception.code,code)
            self.assertEqual(len(origin_calls),2)
            self.assertTrue(all(c[1]=='MediaBrowser Token="synthetic-skip-token"' for c in origin_calls))
            self.assertEqual(target_calls,[])
        finally:
            for s in servers:s.shutdown();s.server_close()
            for t in threads:t.join(timeout=2)

    def test_legacy_jellyfin_endpoint_override_rejected_without_network(self):
        parameters=self.skip_setup()
        from quark_vod.integrations.hometheater import skip_manager
        with patch.object(skip_manager,'JELLYFIN_API_BASE','https://legacy-instance.invalid'),patch.object(skip_manager,'_api',side_effect=AssertionError('must not send JF2 key to legacy')):
            with self.assertRaises(media.WorkbenchError) as caught:ops.preview('skip_rule',self.scope,parameters)
        self.assertEqual(caught.exception.code,'workbench_jellyfin2_endpoint_mismatch')
if __name__=='__main__':unittest.main()
