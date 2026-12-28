"""Real API + independent worker + browser, confined to an owned synthetic fixture.

Run with a test Python environment. No mocked application routes, cloud access or AI calls.
--serve keeps the loopback-only fixture available until SIGTERM/SIGINT.
"""
import argparse
import atexit
from contextlib import suppress
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request


def capture(target, **options):
    if os.environ.get('VOD_UI_SCREENSHOTS') == '1':
        target.screenshot(**options)

REPO=Path(__file__).resolve().parents[2]
TOKEN='jellyfin2-one-synthetic-acceptance'
JF_TOKEN='jellyfin2-one-synthetic-protection'
PORT=18199
CHILDREN=[]

class ProtectionFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        # The real maintenance guard must request this endpoint with its key.
        if self.path=='/Sessions' and self.headers.get('Authorization')=='MediaBrowser Token="'+JF_TOKEN+'"':
            self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(b'[]')
        else:
            self.send_response(404);self.end_headers()
    def do_POST(self):
        self.send_response(405);self.end_headers()
    def log_message(self,*args):
        pass

def stop_children():
    for process in reversed(CHILDREN):
        if process.poll() is None:
            with suppress(ProcessLookupError):os.killpg(process.pid,signal.SIGTERM)
    for process in reversed(CHILDREN):
        with suppress(subprocess.TimeoutExpired):process.wait(timeout=10)
        if process.poll() is None:
            with suppress(ProcessLookupError):os.killpg(process.pid,signal.SIGKILL)
            process.wait(timeout=5)
atexit.register(stop_children)

def eventually(fn,timeout=50):
    end=time.monotonic()+timeout;last=None
    while time.monotonic()<end:
        try:
            value=fn()
            if value:return value
        except (OSError,AssertionError,urllib.error.URLError) as error:last=error
        time.sleep(.15)
    raise AssertionError('condition timed out: '+str(last))

def main():
    global PORT
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--root',type=Path);parser.add_argument('--serve',action='store_true');parser.add_argument('--port',type=int,default=18199,help='Loopback-only fixture port');parser.add_argument('--runtime-python',type=Path,help='Run API/worker from an installed wheel venv, without source PYTHONPATH');args=parser.parse_args();PORT=args.port;runtime=str(args.runtime_python.absolute()) if args.runtime_python else os.environ.get('VOD_RUNTIME_PYTHON') or sys.executable
    temp=None
    if args.root:
        root=args.root.absolute();root.mkdir(parents=True,exist_ok=True)
        marker=root/'SYNTHETIC_FIXTURE'
        if any(root.iterdir()) and not marker.exists():raise RuntimeError('Refusing non-fixture directory')
        marker.write_text('Owned synthetic Jellyfin2 acceptance fixture; no production media or credentials.\n')
    else:
        temp=tempfile.TemporaryDirectory(prefix='jellyfin2-live-');root=Path(temp.name);(root/'SYNTHETIC_FIXTURE').write_text('synthetic\n')
    # Refuse an occupied port before resetting any prior synthetic fixture files.
    with socket.socket() as check:check.bind(('127.0.0.1',PORT))
    base=root/'base'
    if base.exists():shutil.rmtree(base)
    base.mkdir(mode=0o700);out=root/'evidence';out.mkdir(exist_ok=True)
    fake=ThreadingHTTPServer(('127.0.0.1',0),ProtectionFixture);thread=threading.Thread(target=fake.serve_forever,daemon=True);thread.start()
    fake_url='http://127.0.0.1:'+str(fake.server_port)
    env={key:os.environ[key] for key in ('PATH','HOME','LANG','LC_ALL','TZ') if key in os.environ}
    env.update(PYTHONPATH=str(REPO/'apps/server/src'),PYTHONDONTWRITEBYTECODE='1',VOD_ENV_FILE=str(root/'synthetic.env'),VOD_BASE_DIR=str(base),VOD_CINEMA2_DIR=str(base/'cinema2'),VOD_DATA_DIR=str(base/'data'),VOD_LOG_DIR=str(base/'logs'),VOD_ADMIN_TOKEN=TOKEN,VOD_HOST='127.0.0.1',VOD_PORT=str(PORT),VOD_STARTUP_SCAN='0',VOD_STARTUP_WRITE_PROBE='0',SELFHEAL_ENABLED='0',AI_PARSE_ENABLED='0',VOD_JELLYFIN_ENABLED='1',VOD_MAINTENANCE_ENABLED='1',JELLYFIN2_API_BASE=fake_url,JELLYFIN2_KEY=JF_TOKEN,JELLYFIN2_DB=str(base/'jellyfin.db'),OPENLIST_API=fake_url,OPENLIST_PUBLIC=fake_url,PENDING_BASE_URL='http://127.0.0.1:'+str(PORT),VOD_WEB_NIGHT_STAGE_ENABLED='0',VOD_WEB_PEOPLE_WRITE_ENABLED='0',VOD_WEB_SUBTITLE_EXTRACT_ENABLED='0',INTRO_SKIPPER_WRITE_ENABLED='0',AI_CACHE_DB_PATH=str(base/'data/ai_cache.db'))
    if args.runtime_python:env.pop('PYTHONPATH',None)
    runtime_cwd=root if args.runtime_python else REPO
    runtime_info=json.loads(subprocess.run([runtime,'-c',"import json,quark_vod;print(json.dumps({'package_file':quark_vod.__file__,'version':quark_vod.__version__}))"],env=env,cwd=runtime_cwd,text=True,capture_output=True,check=True).stdout)
    if args.runtime_python:assert not Path(runtime_info['package_file']).resolve().is_relative_to(REPO/'apps/server/src'),'installed verification must not import source'
    (root/'synthetic.env').write_text('# Synthetic local fixture. Credentials have no access outside this fixture.\n');(root/'synthetic.env').chmod(0o600)
    # Private launcher state contains only explicitly synthetic values.
    state={'api_port':PORT,'protection_port':fake.server_port,'base':str(base),'synthetic_token':TOKEN,'production_data':False}
    (root/'fixture.json').write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n');(root/'fixture.json').chmod(0o600)
    database=sqlite3.connect(base/'jellyfin.db');database.executescript('CREATE TABLE BaseItems(Id TEXT,Type TEXT,Name TEXT,SeriesName TEXT);CREATE TABLE UserData(ItemId TEXT,IsFavorite INTEGER,PlaybackPositionTicks INTEGER,Played INTEGER);');database.close();(base/'jellyfin.db').chmod(0o444)
    init=r"""
import json,os
from pathlib import Path
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.integrations.strm.strm_manager import strm_path_for
from quark_vod.application.library.workbench_library import works
Path(config.DATA_DIR).mkdir(mode=0o700,parents=True)
db.init_db()
for episode in (1,2):
 p=Path(strm_path_for('剧集','验收剧集 (2026)',1,episode));p.parent.mkdir(parents=True,exist_ok=True);p.write_text('http://127.0.0.1:1/synthetic-media-never-requested')
 db.save_strm_map('剧集','验收剧集 (2026)',1,episode,str(p))
 p.with_suffix('.nfo').write_text('<episodedetails><title>合成第'+str(episode)+'集</title><season>9</season><episode>9</episode><plot>验收保留剧情</plot></episodedetails>')
 if episode==1:
  sub=p.with_suffix('.zh.srt');sub.write_text('1\n00:00:01,000 --> 00:00:02,000\n保留正常台词\n\n2\n00:00:03,000 --> 00:00:04,000\nQQ群:123456789\n\n');sub.chmod(0o640);os.setxattr(sub,'user.fixture',b'preserved')
 else:
  p.with_suffix('.chs.ass').write_text('[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:01.20,0:00:02.30,Default,,0,0,0,,{\\i1}你好\\N世界\n')
root=Path(config.CINEMA2_DIR)/'剧集'/'验收剧集 (2026)';(root/'tvshow.nfo').write_text('<tvshow><title>验收剧集</title><uniqueid type="tmdb">42</uniqueid></tvshow>')
print(json.dumps(works()['items'],ensure_ascii=False))
db.close()
"""
    initialized=subprocess.run([runtime,'-c',init],env=env,cwd=runtime_cwd,text=True,capture_output=True,check=True)
    items=json.loads(initialized.stdout.strip().splitlines()[-1]);key=items[0]['key'];scope={'work_key':key}
    def start(command,name):
        stream=(root/(name+'.log')).open('ab');process=subprocess.Popen(command,cwd=runtime_cwd,env=env,stdout=stream,stderr=subprocess.STDOUT,start_new_session=True);stream.close();CHILDREN.append(process);return process
    api=start([runtime,'-m','uvicorn','quark_vod.main:create_app','--factory','--host','127.0.0.1','--port',str(PORT),'--no-access-log'],'api')
    origin='http://127.0.0.1:'+str(PORT)
    calls=[]
    def request(path,method='GET',body=None,status=200,auth=True):
        headers={'Authorization':'Bearer '+TOKEN} if auth else {}
        data=None
        if body is not None:headers['Content-Type']='application/json';data=json.dumps(body,ensure_ascii=False).encode()
        req=urllib.request.Request(origin+path,method=method,data=data,headers=headers)
        try:
            with urllib.request.urlopen(req,timeout=20) as response:actual=response.status;raw=response.read()
        except urllib.error.HTTPError as error:actual=error.code;raw=error.read()
        value=json.loads(raw)
        assert actual==status,(path,actual,value)
        calls.append({'path':path.split('?')[0],'method':method,'status':actual})
        return value
    eventually(lambda:request('/health',auth=False),30)
    assert request('/api/admin/workbench/works')['items'][0]['key']==key
    request('/api/admin/workbench/features',auth=False,status=401)
    config=request('/api/admin/automation');assert not config['enabled'] and not config['ai']['enabled'] and not any(row['enabled'] for row in config['tasks'].values())
    revision=config['revision']
    def preview(operation):return request('/api/admin/workbench/preview','POST',{'operation_id':operation,'scope':scope,'parameters':{}})
    def run(preview_value,idem):return request('/api/admin/workbench/run','POST',{'preview_id':preview_value['preview_id'],'revision':revision,'idempotency_key':idem},202)
    # A real queued task is idempotent and can be cancelled before a worker claims it.
    p=preview('subtitle_clean');assert p['executable'] and p['summary']['files_changed']==1
    first=run(p,'synthetic-cancel-key-0001');assert run(p,'synthetic-cancel-key-0001')['run_id']==first['run_id']
    cancelled=request('/api/admin/automation/runs/'+first['run_id']+'/cancel','POST',{});assert cancelled['status']=='cancelled'
    assert '123456789' in next((base/'cinema2').rglob('*.zh.srt')).read_text()
    # A file changed after preview is rejected at the actual HTTP admission boundary.
    p=preview('nfo_identity');nfo=next((base/'cinema2').rglob('*S01E01.nfo'));original=nfo.read_bytes();nfo.write_bytes(original+b'\n')
    request('/api/admin/workbench/run','POST',{'preview_id':p['preview_id'],'revision':revision,'idempotency_key':'synthetic-changed-0001'},409);nfo.write_bytes(original)
    worker=start([runtime,'-c','from quark_vod.cli import main;raise SystemExit(main())','jobs','worker'],'worker')
    def wait_run(run_id):
        def done():
            detail=request('/api/admin/automation/runs/'+run_id)
            return detail if detail['run']['status'] not in ('queued','running') else None
        detail=eventually(done,60);assert detail['run']['status']=='complete',detail
        events=request('/api/admin/automation/runs/'+run_id+'/events?after=0');assert events['events'];return detail,events
    # The browser uses real HTTP routes and the real independent worker to clean SRT.
    from playwright.sync_api import sync_playwright
    browser_results=[]
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE', '/usr/bin/chromium'),headless=True,args=['--no-sandbox'])
        for width in (1440,390):
            context=browser.new_context(viewport={'width':width,'height':950 if width>500 else 844},color_scheme='dark' if width==1440 else 'light',reduced_motion='reduce');page=context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            response = page.goto(origin + '/admin#enhance')
            assert response is not None
            csp = response.headers.get('content-security-policy', '')
            assert "script-src 'self'" in csp and "'unsafe-eval'" not in csp
            csp_probe = page.evaluate("""async () => {
                let directive = '';
                let listener;
                const violation = new Promise(resolve => {
                    listener = event => {
                        if (event.blockedURI === 'inline') {
                            directive = event.effectiveDirective;
                            resolve();
                        }
                    };
                    document.addEventListener('securitypolicyviolation', listener);
                    setTimeout(resolve, 200);
                });
                const probe = document.createElement('script');
                probe.textContent = "document.documentElement.dataset.cspInlineProbe = 'executed'";
                document.head.append(probe);
                await violation;
                const blocked = !document.documentElement.hasAttribute('data-csp-inline-probe');
                probe.remove();
                delete document.documentElement.dataset.cspInlineProbe;
                document.removeEventListener('securitypolicyviolation', listener);
                return {blocked, directive};
            }""")
            assert csp_probe['blocked'] and csp_probe['directive'].startswith('script-src'), csp_probe
            page.locator('#token').fill(TOKEN)
            page.locator('#connect button').click()
            page.locator('.feature').first.wait_for()
            page.locator('#workQuery').fill('验收剧集');page.locator('#workSearch button').click();page.locator('.work-result').click();page.locator('#workTitle').wait_for(state='visible')
            assert page.locator('#workSeason').input_value()=='1'
            if width==390:
                for node in page.locator('.feature').all():
                    if node.is_visible():
                        box=node.bounding_box();assert box['width']>=44 and box['height']>=44,(node.inner_text(),box)
                capture(page.locator('[data-feature=people]'),path=str(out/'mobile-people-card.png'))
            if width==1440:
                page.locator('[data-feature=subtitle_clean]').click();page.get_by_role('button',name='清理字幕明确导流广告（不调用AI）',exact=True).click();page.locator('#operationPreview').click();page.locator('#previewResult .report-subtitle-diff').wait_for()
                assert '[object Object]' not in page.locator('#previewResult').inner_text()
                page.get_by_label('我已核对作品范围、差异与警告，确认执行此次操作').check();page.get_by_role('button',name='确认执行',exact=True).click();page.locator('#runDetail [role=status]').filter(has_text='已完成').wait_for(timeout=60000)
                browser_run=page.url.split('#tasks/')[-1];wait_run(browser_run)
                subtitle=next((base/'cinema2').rglob('*.zh.srt'));text=subtitle.read_text();assert '123456789' not in text and '保留正常台词' in text and '00:00:03,000 --> 00:00:04,000' in text;assert subtitle.stat().st_mode&0o777==0o640 and os.getxattr(subtitle,'user.fixture')==b'preserved'
                capture(page,path=str(out/'real-task-1440.png'),full_page=True)
                # The same browser context restores its HttpOnly session on reload.
                page.reload()
                page.locator('#runDetail [role=status]').filter(has_text='已完成').wait_for()
                assert page.url.endswith('#tasks/' + browser_run)
                assert page.locator('#token').count() == 0
            else:
                page.locator('[data-feature=metadata_audit]').click();page.get_by_role('button',name='元数据、字幕、图片与播放保护检查',exact=True).first.click();page.locator('#operationPreview').click();page.locator('#previewResult .structured-report').first.wait_for();assert '[object Object]' not in page.locator('#previewResult').inner_text();capture(page,path=str(out/'real-preview-390-light.png'),full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth');assert page.evaluate('localStorage.length===0&&sessionStorage.length===0');assert not errors,errors
            browser_results.append({'width':width,'errors':errors,'overflow':False,'csp':csp,'inline_script_blocked':csp_probe['blocked'],'csp_blocked_directive':csp_probe['directive']});context.close()
        browser.close()
    operations=[]
    for operation in ('nfo_identity','subtitle_convert'):
        p=preview(operation);assert p['executable'];queued=run(p,'synthetic-real-'+operation);detail,events=wait_run(queued['run_id']);operations.append({'operation':operation,'run_id':queued['run_id'],'status':detail['run']['status'],'events':len(events['events'])})
    assert '<season>1</season>' in nfo.read_text() and '<episode>1</episode>' in nfo.read_text() and '验收保留剧情' in nfo.read_text()
    converted=next((base/'cinema2').rglob('*.chs.srt')).read_text();assert '00:00:01,200 --> 00:00:02,300' in converted and '你好\n世界' in converted
    # Real revisioned integration preferences and future-recognition-only memory.
    saved=request('/api/admin/workbench/settings');body={k:saved[k] for k in ('revision','rss_url','douban_feeds','telegram_allowed_chat_ids','wecom_corp_id','integrations')};body['integrations']['jellyfin_href']='/services/jellyfin/';changed=request('/api/admin/workbench/settings','PUT',body);assert changed['revision']==saved['revision']+1;request('/api/admin/workbench/settings','PUT',body,409)
    memory=request('/api/admin/workbench/memory');item={'raw_name':'synthetic.collection.mkv','clean_title':'合成验收合集','year':2026,'media_type':'collection','season':None,'episode':None,'tags':['fixture'],'is_ad':False};written=request('/api/admin/workbench/memory','PUT',{'revision':memory['revision'],'item':item});assert written['scrape_triggered'] is False and written['applies_to']=='future_recognition';listed=request('/api/admin/workbench/memory');assert listed['items'][0]['media_type']=='collection';request('/api/admin/workbench/memory','PUT',{'revision':memory['revision'],'item':item},409);request('/api/admin/workbench/memory','DELETE',{'revision':listed['revision'],'raw_name':item['raw_name']});assert request('/api/admin/workbench/memory')['total']==0
    after=request('/api/admin/automation');assert after==config,'manual tasks must not enable the schedule'
    report={'runtime':runtime_info,'installed_runtime':bool(args.runtime_python),'synthetic':True,'external_cloud_or_ai':False,'api':'real Quark-VOD','worker':'independent process','browser':browser_results,'operations':operations,'checks':['bearer-auth','queued-idempotency','queued-cancel','changed-preview-409','real-browser-subtitle-clean','mode-xattr-retained','nfo-calibration-plot-retained','ass-to-srt','events','task-reload','memory-future-only','settings-revision','schedule-remains-paused'],'http_calls':calls}
    (out/'live-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    (root/'processes.json').write_text(json.dumps({'supervisor':os.getpid(),'api':api.pid,'worker':worker.pid,'api_port':PORT,'protection_port':fake.server_port},indent=2)+'\n')
    print(json.dumps({'status':'passed','runtime':runtime_info,'installed_runtime':bool(args.runtime_python),'root':str(root),'browser':browser_results,'operations':operations,'http_calls':len(calls),'serving':args.serve},ensure_ascii=False),flush=True)
    if args.serve:
        stopped=threading.Event()
        for signum in (signal.SIGTERM,signal.SIGINT):signal.signal(signum,lambda *_:stopped.set())
        while not stopped.wait(1):
            if api.poll() is not None or worker.poll() is not None:raise RuntimeError('acceptance child exited')
    stop_children();fake.shutdown();fake.server_close()
    if temp:temp.cleanup()

if __name__=='__main__':
    main()
