"""Browser regression with isolated HTTP fixtures; no real model or cloud writes."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright


def nav_click(page, selector):
    if selector.startswith('#tab-') and not page.locator(selector).is_visible():
        page.locator('[data-page="' + selector.removeprefix('#tab-') + '"]').click()
        return
    toggle = page.locator('#mobileNavToggle')
    if selector.startswith('[data-group=') and toggle.is_visible():
        if toggle.get_attribute('aria-expanded') != 'true':
            toggle.click()
        page.wait_for_function("document.querySelector('#mobileNavToggle')?.getAttribute('aria-expanded') === 'true'")
    page.locator(selector).click()

def capture(target, **options):
    if os.environ.get('VOD_UI_SCREENSHOTS') == '1':
        target.evaluate('window.scrollTo(0, 0)')
        target.screenshot(animations='disabled', **options)

ROOT=Path(__file__).resolve().parents[2]
OUT=Path(os.environ.get('VOD_UI_EVIDENCE', ROOT/'evidence'/'v2-library'))
OUT.mkdir(parents=True,exist_ok=True)
HTML=(ROOT/'apps/server/src/quark_vod/static/admin.html').read_text()
ITEM={'id':42,'media_type':'tv','title':'测试剧集','year':'2026','overview':'用于验证季集、版本、片源选择和任务状态的隔离片目。'}
TOKEN='isolated-browser-fixture'
results=[]
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox'])
    for width in (1440,390):
        context=browser.new_context(viewport={'width':width,'height':1000 if width>500 else 844},reduced_motion='reduce')
        page=context.new_page();errors=[];calls=[];saved=[];conflict=[False];expired=[False];empty_season=[False];hold_add=[False];pending_add=[];job_pending=[False]
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.add_init_script('HTMLMediaElement.prototype.play = () => Promise.resolve()')
        settings={'version':1,'revision':0,'source':'defaults','enabled':False,'timezone':'Asia/Shanghai','ai':{'enabled':False,'base_url':'','primary_model':'','fallback_models':[],'reasoning':{'probe':'none','subtitle':'low','people':'low','plot':'high','filename':'low'}},'tasks':{'ai_night_worker':{'enabled':False,'schedules':['0 23 * * *'],'timeout_seconds':16200}}}
        integration = {'revision': 3, 'rss_url': 'https://feed.invalid/rss', 'douban_feeds': [],
                       'telegram_allowed_chat_ids': [], 'wecom_corp_id': '',
                       'integrations': {'jellyfin_href': '/jellyfin', 'cinema_href': '/cinema',
                                        'iptv_href': '', 'danmaku_href': ''},
                       'secrets': {'ai_configured': True}}
        notification = {'revision': 7, 'source': 'server', 'viewing_enabled': True,
                        'telegram': {'enabled': True, 'configured': True,
                                     'token_configured': True, 'chat_id': '-10012'}}
        source_config = {'version': 1, 'revision': 'a' * 64, 'nodes': [
            {'id': 'synthetic', 'name': '合成搜索源', 'provider': 'html',
             'base': 'https://search.invalid', 'timeout': 4, 'enabled': True}]}
        source_status = {'generation': 1, 'enabled_count': 1, 'health': [
            {'node': 'synthetic', 'state': 'closed', 'attempts': 10,
             'success_rate_24h': 0.9, 'ewma_seconds': 0.4, 'candidates': 3}]}
        settings_conflict = [False]
        source_conflict = [False]
        notification_tests = []
        def route(r):
            req=r.request;path=urlsplit(req.url).path
            if path=='/services/vod/admin':return r.fulfill(status=200,body=HTML,content_type='text/html')
            assert path.startswith('/services/vod/'),path
            suffix=path[len('/services/vod'):]
            if suffix.startswith('/admin-assets/'):
                asset=ROOT/'apps/server/src/quark_vod/static'/suffix.rsplit('/',1)[-1]
                return r.fulfill(body=asset.read_text(),content_type='text/css' if asset.suffix=='.css' else 'text/javascript')
            if suffix=='/health':return r.fulfill(json={'version':'isolated-fixture'})
            if suffix=='/play':return r.fulfill(body='',content_type='video/mp4')
            assert req.headers.get('authorization')=='Bearer '+TOKEN,(path,req.headers)
            assert TOKEN not in req.url
            calls.append((suffix,req.method,req.post_data_json if req.post_data else None))
            if expired[0]:return r.fulfill(status=401,json={'error':'unauthorized'})
            if suffix=='/api/admin/overview':return r.fulfill(json={'stats':{},'capability':{},'strm_summary':{}})
            if suffix=='/api/admin/quota':return r.fulfill(json={'total_gb':0,'quota_limit_gb':100})
            if suffix=='/api/admin/automation':
                if req.method=='PUT':
                    body=req.post_data_json;saved.append(body)
                    if conflict[0]:return r.fulfill(status=409,json={'error':'automation_revision_conflict'})
                    settings.update(body);settings['revision']+=1;settings['source']='server'
                return r.fulfill(json=settings)
            if suffix=='/api/admin/automation/jobs':return r.fulfill(json={'jobs':[{'id':'ai_night_worker','label':'夜间维护','description':'检查片源、字幕和资料。'}]})
            if suffix=='/api/admin/automation/runs':return r.fulfill(json={'runs':[],'worker':{'status':'not_started'}})
            if suffix == '/api/admin/workbench/settings':
                if req.method == 'PUT':
                    if settings_conflict[0]:
                        return r.fulfill(status=409, json={'error': 'workbench_settings_revision_conflict'})
                    body = req.post_data_json
                    assert body['revision'] == integration['revision']
                    integration.update(body)
                    integration['revision'] += 1
                return r.fulfill(json=integration)
            if suffix == '/api/admin/quark-official/oauth':
                return r.fulfill(json={'configured': False, 'source': 'none', 'active': 0})
            if suffix == '/api/admin/runtime-settings':
                return r.fulfill(json={'revision': 0, 'source': 'environment', 'openlist_api': 'http://127.0.0.1:5244', 'openlist_public': 'http://127.0.0.1:5244', 'openlist_admin_user': 'admin', 'quark_mount': '/夸克网盘', 'quark_play_mount': '/夸克', 'quark_vod_root': '/夸克网盘/点播', 'quark_play_root': '/夸克/点播', 'pending_base_url': 'http://127.0.0.1:8099', 'jellyfin_enabled': False, 'jellyfin_api_base': '', 'jellyfin_public_url': '', 'secrets': {'openlist_pass_configured': False, 'quark_cookie_configured': False, 'tmdb_key_configured': False, 'jellyfin_key_configured': False}, 'readiness': {'openlist_configured': False, 'quark_cookie_configured': False, 'search_sources_configured': False, 'search_enabled_count': 0, 'tmdb_configured': False, 'jellyfin_configured': False, 'core_ready': False}})
            if suffix == '/api/admin/plugins/config':
                if req.method == 'PUT':
                    body = req.post_data_json
                    assert body['revision'] == source_config['revision']
                    if source_conflict[0]:
                        return r.fulfill(status=409, json={'code': 'search_revision_conflict'})
                    source_config.update(nodes=body['nodes'], revision='b' * 64)
                return r.fulfill(json=source_config)
            if suffix in ('/api/admin/plugins', '/api/admin/plugins/reload'):
                return r.fulfill(json=source_status)
            if suffix == '/api/admin/plugins/test-node':
                assert req.post_data_json['id'] == 'synthetic'
                return r.fulfill(json={'elapsed_ms': 80, 'count': 3, 'partial': False,
                                       'nodes': [{'http_status': 200}]})
            if suffix == '/api/admin/notifications':
                if req.method == 'PUT':
                    body = req.post_data_json
                    assert body['revision'] == notification['revision']
                    notification['revision'] += 1
                    notification['viewing_enabled'] = body['viewing_enabled']
                    notification['telegram'].update({key: value for key, value in body['telegram'].items()
                                                     if key in ('enabled', 'chat_id')})
                return r.fulfill(json=notification)
            if suffix == '/api/admin/notifications/test':
                notification_tests.append(req.post_data_json)
                return r.fulfill(status=429, headers={'Retry-After': '3'},
                                 json={'code': 'notification_rate_limited'})
            if suffix.startswith('/api/admin/cinema/'):
                op=suffix.rsplit('/',1)[-1]
                data={
                    'discovery':{'code':0,'saved':[],'watching':[],'trending_error':'未配置 TMDB，可先搜索作品。','trending':[]},
                    'search':{'code':0,'data':[ITEM]},
                    'catalogue':{'code':0,'item':ITEM,'seasons':[{'number':1,'name':'第一季'},{'number':2,'name':'第二季'}],'season':(req.post_data_json or {}).get('season',1),'episodes':[{'number':2,'name':'第二集','aired':True},{'number':3,'name':'第三集','aired':True},{'number':4,'name':'待播','aired':False}]},
                    'sources':{'code':0,'partial':False,'candidates':[{'token':'a'*24,'name':'测试剧集 S02E03 HDR','size':2000000000,'quality':{'level':'4k'}}]},
                    'files':{'code':0,'files':[{'token':'b'*24,'name':'S02E03.mkv','size':2000000000,'quality':{'level':'4k'}}]},
                    'add':{'code':0,'job':'j'*24,'msg':'已排队'},'replace':{'code':0,'job':'k'*24,'msg':'换源已排队'},
                    'subscribe':{'code':0,'msg':'已订阅本季自动追更'},
                    'job':{'code':0,'state':'running' if job_pending[0] else 'ready','message':'正在保存' if job_pending[0] else '文件已保存，入口已激活','play_url':'/play?cat=test&t=fixture','jellyfin_url':'http://jellyfin.invalid/web/index.html#!/details?id=fixture','item':ITEM}
                }.get(op)
                if op=='catalogue' and empty_season[0] and (req.post_data_json or {}).get('season')==1:
                    data={**data,'episodes':[{'number':1,'name':'待播','aired':False}]}
                if op=='add' and hold_add[0]:
                    pending_add.append(r);return
                if data is not None:return r.fulfill(json=data)
            raise AssertionError('unexpected route '+path)
        page.route('**/*',route)
        page.goto('http://quark.test/services/vod/admin#cinema');page.locator('#token').fill(TOKEN);page.locator('#connect button').click();page.locator('#workspace').wait_for(state='visible')
        assert page.locator('#tab-cinema').get_attribute('aria-selected')=='true'
        assert page.locator('#panel-cinema').is_visible()
        assert TOKEN not in page.url
        nav_click(page,'[data-group=tasks]');page.locator('#automationAiDisclosure > summary').click();page.wait_for_function("document.querySelector('#automationFields').disabled===false")
        assert not page.locator('#schedulerEnabled').is_checked()
        assert page.locator('#automationPrimary').input_value()==''
        page.locator('#automationPrimary').fill('fixture-model');page.locator('#automationBaseUrl').fill('https://ai.invalid/v1');page.locator('#automationFallback').fill('fallback-one\nfallback-two')
        page.locator('#automationSave').click();page.wait_for_function("document.querySelector('#automationMessage').textContent.includes('已保存')")
        assert saved[-1]['ai']['fallback_models']==['fallback-one','fallback-two']
        assert set(saved[-1])=={'revision','enabled','timezone','ai','tasks'}
        assert not saved[-1]['enabled'] and not saved[-1]['ai']['enabled']
        conflict[0]=True;page.locator('#automationPrimary').fill('unsaved-model');page.locator('#automationSave').click();page.wait_for_function("document.querySelector('#automationMessage').textContent.includes('已保留')")
        assert page.locator('#automationPrimary').input_value()=='unsaved-model'
        nav_click(page,'[data-group=cinema]')
        page.get_by_role('button',name='继续编辑',exact=True).click()
        assert page.evaluate('location.hash')=='#automation'
        assert page.locator('#automationPrimary').input_value()=='unsaved-model'
        nav_click(page,'[data-group=cinema]')
        page.get_by_role('button',name='放弃更改并离开',exact=True).click()
        page.locator('#panel-cinema').wait_for(state='visible')
        page.wait_for_function("""document.querySelector('#tab-cinema')?.getAttribute('aria-selected') === 'true'
            && document.querySelector('#mobileNavToggle')?.getAttribute('aria-expanded') !== 'true'
            && !document.querySelector('#confirmDialog')?.open""")
        nav_click(page,'[data-group=tasks]')
        page.wait_for_function("document.querySelector('#automationPrimary').value==='fixture-model'")
        assert page.locator('#automationPrimary').input_value()=='fixture-model'
        capture(page,path=str(OUT/f'automation-{width}.png'),full_page=True)
        # Integration settings: revisioned save, dirty leave guard, explicit normal reload, conflict preservation.
        nav_click(page, '[data-group=settings]')
        page.wait_for_function("document.querySelector('#configurationFields')?.disabled === false")
        page.locator('#config-rss_url').fill('https://updated.invalid/rss')
        page.locator('#configurationForm button[type=submit]').click()
        page.wait_for_function("document.querySelector('#configurationMessage').textContent.includes('已保存')")
        assert integration['rss_url'] == 'https://updated.invalid/rss'
        settings_conflict[0] = True
        page.locator('#config-rss_url').fill('https://unsaved.invalid/rss')
        page.locator('#configurationForm button[type=submit]').click()
        page.wait_for_function("document.querySelector('#configurationMessage').textContent.includes('已保留')")
        assert page.locator('#config-rss_url').input_value() == 'https://unsaved.invalid/rss'
        nav_click(page, '#tab-sources')
        page.locator('#confirmDialogCancel').click()
        assert page.locator('#panel-configuration').is_visible()
        page.locator('#configurationReload').click()
        page.locator('#confirmDialog').wait_for(state='visible')
        assert '当前版本' in page.locator('#confirmDialog').inner_text()
        page.locator('#confirmDialogAccept').click()
        page.wait_for_function("document.querySelector('#config-rss_url').value === 'https://updated.invalid/rss'")
        # Search sources: real-sample gauge, per-node test, CAS save and conflict-preserved editing.
        nav_click(page, '#tab-sources')
        page.locator('#sourceList > details > summary').first.click()
        page.get_by_label('显示名称', exact=True).wait_for()
        page.get_by_label('显示名称', exact=True).fill('已保存合成源')
        page.locator('#sourceForm button[type=submit]').click()
        page.wait_for_function("document.querySelector('#sourceMessage').textContent.includes('已保存')")
        assert source_config['nodes'][0]['name'] == '已保存合成源'
        assert page.locator('#healthRows [role=meter]').get_attribute('aria-valuenow') == '90'
        page.get_by_role('button', name='单节点测速', exact=True).click()
        page.wait_for_function("document.querySelector('#node-result-0').textContent.includes('3 个候选')")
        source_conflict[0] = True
        page.get_by_label('显示名称', exact=True).fill('尚未保存合成源')
        page.locator('#sourceForm button[type=submit]').click()
        page.wait_for_function("document.querySelector('#sourceMessage').textContent.includes('已保留')")
        assert page.get_by_label('显示名称', exact=True).input_value() == '尚未保存合成源'
        page.locator('#reloadPlugins').click()
        page.locator('#confirmDialogAccept').click()
        page.wait_for_function("document.querySelector('#sourceDirty').textContent === ''")
        # Notification token is write-only, revisioned, cleared after successful save; 429 does not auto-retry.
        nav_click(page, '#tab-notifications')
        page.wait_for_function("document.querySelector('#notificationFields')?.disabled === false")
        assert page.locator('#notificationToken').input_value() == ''
        page.locator('#notificationToken').fill('123456:synthetic_token_abcdefghijklmnopqrstuvwxyz')
        page.locator('#notificationChat').fill('-10099')
        page.locator('#saveNotifications').click()
        page.wait_for_function("document.querySelector('#notificationMessage').textContent.includes('已保存')")
        assert page.locator('#notificationToken').input_value() == ''
        assert notification['telegram']['chat_id'] == '-10099'
        page.locator('#testNotifications').click()
        page.wait_for_function("document.querySelector('#notificationMessage').textContent.includes('3')")
        page.wait_for_timeout(100)
        assert len(notification_tests) == 1
        capture(page, path=str(OUT / f'notifications-{width}.png'), full_page=True)
        nav_click(page,'[data-group=cinema]');page.locator('#cinemaLibraryTable').wait_for(state='visible')
        page.locator('.search-tool').click()
        page.locator('#cinemaKeyword').fill('测试')
        page.locator('#cinemaSearch button.button-primary').click()
        page.locator('#cinemaSearchTable .cinema-item').first.click()
        page.locator('#cinemaTitle').wait_for(state='visible')
        page.wait_for_function("document.querySelector('#cinemaSeason').options.length===2")
        page.locator('#cinemaSeason').select_option('2');page.wait_for_timeout(100)
        page.locator('#cinemaVariant').select_option('hdr');page.wait_for_timeout(100)
        page.get_by_role('button',name='第 3 集 第三集',exact=True).click();page.locator('#cinemaSourcesButton').click();page.locator('#cinemaSources .cinema-source').wait_for(state='visible')
        assert next(v for suffix,method,v in reversed(calls) if suffix.endswith('/sources'))['episode']==3
        page.get_by_role('button',name='检查包内文件',exact=True).click();page.locator('#cinemaFileList .cinema-source').wait_for(state='visible')
        assert page.locator('#cinemaFiles').evaluate('(e) => e instanceof HTMLDialogElement && e.open')
        page.locator('#cinemaFileList').get_by_role('button',name='点播此源',exact=True).click();page.wait_for_function("document.querySelector('#cinemaTaskMessage').textContent.includes('入口已激活')")
        page.locator('#cinemaFiles').wait_for(state='detached')
        assert next(v for suffix,method,v in reversed(calls) if suffix.endswith('/add'))=={'token':'b'*24}
        page.locator('#cinemaPreview').click()
        assert page.locator('#cinemaPlayer').get_attribute('src').startswith('/services/vod/play?')
        page.locator('#cinemaSources .source-more > summary').first.click()
        page.locator('#cinemaSources').get_by_role('button',name='换用此源',exact=True).click();page.locator('#cinemaReason').select_option('wrong_audio');page.locator('#cinemaReplace').click();page.locator('#confirmDialog').wait_for(state='visible');assert 'wrong_audio' not in page.locator('#confirmDialog').inner_text();assert '音轨不符' in page.locator('#confirmDialog').inner_text();page.locator('#confirmDialogAccept').click();page.wait_for_timeout(100)
        page.locator('#cinemaReplacement').wait_for(state='detached')
        assert next(v for suffix,method,v in reversed(calls) if suffix.endswith('/replace'))['reason']=='wrong_audio'
        page.locator('#cinemaSubscribe').click();page.wait_for_function("document.querySelector('#cinemaSourceMessage').textContent.includes('已订阅')")
        capture(page,path=str(OUT/f'cinema-{width}.png'),full_page=True)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),width
        assert page.evaluate('localStorage.length')==0
        assert page.evaluate('Object.values(sessionStorage).every(v=>!v.includes('+json.dumps(TOKEN)+'))')
        # Returning to the library clears player/task details but preserves compact in-flight progress.
        job_pending[0]=True
        page.locator('#cinemaSources').get_by_role('button',name='点播此源',exact=True).click()
        page.wait_for_function("document.querySelector('#cinemaTaskMessage').textContent.includes('正在保存')")
        page.go_back()
        page.locator('#cinemaSearchSheet[open]').wait_for()
        page.go_back()
        page.locator('#cinemaSearchSheet').wait_for(state='hidden')
        assert page.locator('#cinemaTask').is_hidden()
        assert page.locator('#cinemaPlayer').is_hidden()
        assert not page.locator('#cinemaPlayer').get_attribute('src')
        page.locator('#cinemaBackgroundTask').wait_for(state='visible')
        job_pending[0]=False
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function("document.querySelector('#cinemaBackgroundTask').textContent.includes('入口已激活')")
        assert page.locator('#cinemaTask').is_hidden()
        page.locator('.cinema-item').first.click()
        page.wait_for_function("document.querySelector('#cinemaSourcesButton').disabled===false")

        # Leaving the cinema while a job runs restores the complete work/task without a duplicate banner.
        page.locator('#cinemaSourcesButton').click();page.locator('#cinemaSources .cinema-source').wait_for(state='visible')
        job_pending[0]=True
        page.locator('#cinemaSources').get_by_role('button',name='点播此源',exact=True).click()
        page.wait_for_function("document.querySelector('#cinemaTaskMessage').textContent.includes('正在保存')")
        nav_click(page,'[data-group=tasks]')
        page.wait_for_function("document.querySelector('#panel-automation') !== null")
        nav_click(page,'[data-group=cinema]')
        page.locator('#cinemaWork').wait_for(state='visible')
        page.wait_for_function("document.querySelector('#cinemaTaskMessage').textContent.includes('正在保存')")
        assert page.locator('#cinemaTitle').inner_text()=='测试剧集'
        assert page.locator('#cinemaTask').is_visible()
        assert page.locator('#cinemaBackgroundTask').count()==0
        job_pending[0]=False
        page.locator('#cinemaRetryStatus').click()
        page.wait_for_function("document.querySelector('#cinemaTaskMessage').textContent.includes('入口已激活')")

        # A season with no aired episode disables source actions, not changing the season.
        empty_season[0]=True
        page.locator('#cinemaSeason').select_option('1');page.wait_for_function("document.querySelector('#cinemaSourcesButton').disabled")
        page.locator('#cinemaSeason').select_option('2');page.wait_for_function("document.querySelector('#cinemaSourcesButton').disabled===false")
        # A late add response must not restore a task or session after logout.
        page.locator('#cinemaSourcesButton').click();page.locator('#cinemaSources .cinema-source').wait_for(state='visible')
        hold_add[0]=True;page.locator('#cinemaSources').get_by_role('button',name='点播此源',exact=True).click();page.wait_for_timeout(100)
        assert pending_add
        page.locator('#disconnect').click();pending_add.pop().fulfill(json={'code':0,'job':'z'*24,'msg':'delayed'})
        page.wait_for_timeout(100);assert page.locator('#cinemaTask').is_hidden();assert page.locator('#workspace').is_hidden()
        assert page.locator('#token').input_value()==''
        # Reconnect and verify an expired session still clears the interface.
        hold_add[0]=False;empty_season[0]=False;page.locator('#token').fill(TOKEN);page.locator('#connect button').click();page.locator('#workspace').wait_for(state='visible')
        page.locator('.search-tool').click()
        page.locator('#cinemaKeyword').fill('测试')
        page.locator('#cinemaSearch button.button-primary').click()
        page.locator('#cinemaSearchTable .cinema-item').first.click()
        page.wait_for_function("document.querySelector('#cinemaSourcesButton').disabled===false")
        page.locator('#cinemaSourcesButton').click();page.locator('#cinemaSources .cinema-source').wait_for(state='visible');page.locator('#cinemaSources').get_by_role('button',name='点播此源',exact=True).click();page.wait_for_function("document.querySelector('#cinemaTaskMessage').textContent.includes('入口已激活')")
        page.locator('#cinemaTask').wait_for(state='visible');expired[0]=True;page.locator('#cinemaRetryStatus').click();page.locator('#connection').wait_for(state='visible');assert page.locator('#token').input_value()==''
        assert page.locator('#cinemaWork').is_hidden()
        assert not errors,errors
        results.append({'width':width,'checks':'auth,proxy-prefix,empty,settings-save,configuration-revision-dirty-reload,sources-cas-health-test,notifications-write-only-429,conflict-preserves-input,cinema-leave-restore,season-episode-variant,file-selection,replace,subscribe,job-ready,unaired-season,late-response-logout,logout,no-overflow,no-token-storage','api_calls':len(calls),'page_errors':errors})
        context.close()
    browser.close()
(OUT/'browser-fixtures.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
print(json.dumps(results,ensure_ascii=False,indent=2))
