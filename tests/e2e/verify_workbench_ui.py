"""Workbench browser contract with local synthetic responses and credentials."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

def nav_click(page, selector):
    if not page.locator(selector).is_visible():
        page.locator('#mobileNavToggle').click()
    page.locator(selector).click()

def capture(target, **options):
    if os.environ.get('VOD_UI_SCREENSHOTS') == '1':
        target.screenshot(**options)

ROOT=Path(__file__).resolve().parents[2];STATIC=ROOT/'apps/server/src/quark_vod/static';OUT=ROOT/'evidence/v2-maintenance';OUT.mkdir(parents=True,exist_ok=True)
TOKEN='workbench-synthetic-fixture';results=[]
with sync_playwright() as p:
 browser=p.chromium.launch(executable_path='/usr/bin/chromium',headless=True,args=['--no-sandbox'])
 for width in (1440,1024,820,768,390,320):
  for theme in ('dark','light'):
   context=browser.new_context(viewport={'width':width,'height':900},color_scheme=theme,reduced_motion='reduce');page=context.new_page();errors=[];calls=[];state={'status':'queued','fail_features':False,'preview_executable':True,'submits':0,'memory':[{'raw_name':'legacy.collection','clean_title':'旧合集','media_type':'collection','year':None,'season':None,'episode':None,'tags':[],'manual_override':True,'is_ad':False}],'memory_revision':'a'*64,'settings_revision':1,'settings_conflict':False}
   page.on('pageerror',lambda error:errors.append(str(error)))
   settings={'revision':2,'enabled':False,'source':'server','timezone':'Asia/Shanghai','ai':{'enabled':False,'reasoning':{}},'tasks':{}}
   def route(r):
    request=r.request;path=urlsplit(request.url).path
    if path=='/services/vod/admin':return r.fulfill(body=(STATIC/'admin.html').read_text(),content_type='text/html')
    suffix=path.removeprefix('/services/vod')
    if suffix.startswith('/admin-assets/'):
     asset=STATIC/suffix.rsplit('/',1)[-1];return r.fulfill(body=asset.read_text(),content_type='text/css' if asset.suffix=='.css' else 'text/javascript')
    if suffix=='/health':return r.fulfill(json={'version':'fixture'})
    assert TOKEN not in request.url
    assert request.headers.get('authorization')=='Bearer '+TOKEN
    body=request.post_data_json if request.post_data else None;calls.append((suffix,request.method,body))
    if suffix=='/api/admin/workbench/settings':
     if request.method=='PUT':
      if state['settings_conflict']:return r.fulfill(status=409,json={'error':'workbench_revision_conflict'})
      assert set(body)=={'revision','rss_url','douban_feeds','telegram_allowed_chat_ids','wecom_corp_id','integrations'};state['settings_revision']+=1
     return r.fulfill(json={'revision':state['settings_revision'],'rss_url':'','douban_feeds':[],'telegram_allowed_chat_ids':[],'wecom_corp_id':'','integrations':{},'effective':'next_task','secrets':{}})
    if suffix=='/api/admin/runtime-settings':
     return r.fulfill(json={'revision':0,'source':'environment','openlist_api':'http://127.0.0.1:5244','openlist_public':'http://127.0.0.1:5244','openlist_admin_user':'admin','quark_mount':'/夸克网盘','quark_play_mount':'/夸克','quark_vod_root':'/夸克网盘/点播','quark_play_root':'/夸克/点播','pending_base_url':'http://127.0.0.1:8099','jellyfin_enabled':False,'jellyfin_api_base':'','jellyfin_public_url':'','secrets':{'openlist_pass_configured':False,'quark_cookie_configured':False,'tmdb_key_configured':False,'jellyfin_key_configured':False},'readiness':{'openlist_configured':False,'quark_cookie_configured':False,'search_sources_configured':False,'search_enabled_count':0,'tmdb_configured':False,'jellyfin_configured':False,'core_ready':False}})
    if suffix=='/api/admin/workbench/memory':
     if request.method=='PUT':state['memory']=[{**body['item'],'manual_override':True}];state['memory_revision']='b'*64;return r.fulfill(json={'saved':True,'revision':state['memory_revision']})
     if request.method=='DELETE':state['memory']=[];state['memory_revision']='c'*64;return r.fulfill(json={'saved':True,'revision':state['memory_revision']})
     return r.fulfill(json={'revision':state['memory_revision'],'items':state['memory'],'total':len(state['memory'])})
    if suffix=='/api/admin/workbench/skip-rules':return r.fulfill(json={'revision':7,'rules':[],'intents':[{'status':'unknown','work_key':'safe-work-1','revision':7}]})
    if suffix=='/api/admin/workbench/skip-rules/reconcile':assert body=={'work_key':'safe-work-1','revision':7};return r.fulfill(json={'status':'complete','revision':8,'work_key':'safe-work-1'})
    if suffix=='/api/admin/quark-official/oauth':return r.fulfill(json={'configured':False,'source':'none','active':0})
    if suffix=='/api/admin/overview':return r.fulfill(json={})
    if suffix=='/api/admin/workbench/features':
     if state['fail_features']:return r.fulfill(status=503,json={'detail':'unavailable'})
     return r.fulfill(json={'version':1,'features':[{'id':'subtitle','title':'字幕广告清理','group':'enhance','status':'available','configured':True,'enabled':True,'available':True,'scope':'work','operations':[{'id':'subtitle_clean','title':'只读审校','scopes':['work','season','episode'],'preview':True,'execute':True,'parameters':{'type':'object','properties':{}}}]},{'id':'global','title':'全库剧情增强','group':'enhance','status':'available','enabled':True,'available':True,'operations':[{'id':'ai_plot','title':'全库只读预检','scopes':['global'],'preview':True,'execute':True}]},{'id':'skip','title':'片头片尾规则','status':'disabled','operations':[{'id':'skip_rule','title':'编辑跳过规则','preview':True,'scopes':['work','season','episode'],'parameters':{'type':'object','required':['revision','intro_start','intro_end','outro_duration'],'properties':{'revision':{'type':'integer'},'intro_start':{'type':'number','title':'片头起点','default':0,'min':0,'max':3600},'intro_end':{'type':'number','title':'片头结束','default':0,'min':0,'max':3600},'outro_duration':{'type':'number','title':'片尾时长','default':0,'min':0,'max':3600}}}}]},{'id':'old','title':'传统库同步','status':'retired','enabled':False,'available':False,'reason':'旧实例已删除，不可恢复','operations':[]}]})
    if suffix.startswith('/api/admin/workbench/works'):
     work={'key':'safe-work-1','title':'合成剧集','tmdb_id':42,'media_type':'tv','year':2026,'season':0,'variant':'hdr'}
     return r.fulfill(json={'items':[work],'total':1} if suffix=='/api/admin/workbench/works' else {'work':work,'episodes':[{'season':2,'episode':3}],'diagnostics':{}})
    if suffix=='/api/admin/workbench/preview':return r.fulfill(json={'preview_id':'preview-1','summary':{'summary':'检查合成字幕，拟删除 1 条广告','work':{'title':'合成剧集'}},'changes':[{'summary':'移除明确导流字幕 1 条'}],'warnings':['保留原始时间轴'],'executable':state['preview_executable'],'expires_at':(datetime.now(timezone.utc)+timedelta(minutes=15)).isoformat()})
    if suffix=='/api/admin/workbench/run':state['submits']+=1;return r.fulfill(status=202,json={'run_id':'run-1','status':'queued'})
    if suffix=='/api/admin/automation':return r.fulfill(json=settings)
    if suffix=='/api/admin/automation/jobs':return r.fulfill(json={'jobs':[]})
    if suffix=='/api/admin/automation/runs':return r.fulfill(json={'runs':[{'id':'run-1','task':'workbench','status':state['status']}],'worker':{'status':'idle'}})
    if suffix=='/api/admin/automation/runs/run-1':return r.fulfill(json={'run':{'id':'run-1','task':'workbench','status':state['status']},'cancellable':state['status']=='queued','result':{'changed':1} if state['status']=='partial' else None})
    if suffix=='/api/admin/automation/runs/run-1/events':return r.fulfill(json={'events':[{'stage':'preview','message':'已核对作品范围'}] if 'after=0' in request.url else [],'next_cursor':1})
    if suffix=='/api/admin/automation/runs/run-1/cancel':state['status']='cancelled';return r.fulfill(json={'run_id':'run-1','status':'cancelled','cancel_requested':True})
    raise AssertionError(suffix)
   page.route('**/*',route);page.goto('http://fixture.test/services/vod/admin#enhance');page.locator('#token').fill(TOKEN);page.locator('#connect button').click();page.locator('.feature').first.wait_for()
   assert len(page.locator('[data-group]').all())==5
   assert page.locator('html').get_attribute('data-theme')==theme
   page.locator('#themeToggle').click()
   expect(page.locator('html')).to_have_attribute('data-theme', 'light' if theme == 'dark' else 'dark')
   page.locator('#themeToggle').click()
   expect(page.locator('html')).to_have_attribute('data-theme', theme)
   page.locator('#workQuery').fill('合成');page.locator('#workSearch button').click();page.locator('.work-result').click();page.locator('#workTitle').wait_for(state='visible')
   page.get_by_role('button',name='字幕广告清理',exact=True).click();page.get_by_role('button',name='只读审校',exact=True).click();page.locator('#operationScopeType').select_option('episode');page.locator('#workEpisode').select_option('3');page.locator('#operationPreview').click();page.get_by_text('检查合成字幕，拟删除 1 条广告',exact=True).wait_for()
   preview_body=next(body for path,method,body in reversed(calls) if path.endswith('/preview'));assert preview_body['scope']=={'work_key':'safe-work-1','season':2,'episode':3};assert preview_body['parameters']=={}
   assert page.get_by_role('button',name='确认执行',exact=True).is_disabled()
   page.get_by_label('我已核对作品范围、差异与警告，确认执行此次操作').check();page.get_by_role('button',name='确认执行',exact=True).click();page.locator('#runDetail').wait_for(state='visible');page.get_by_role('button',name='请求安全取消',exact=True).wait_for()
   assert state['submits']==1 and '#tasks/run-1' in page.url
   page.get_by_role('button',name='请求安全取消',exact=True).click();page.get_by_role('dialog').get_by_role('button',name='请求安全取消',exact=True).click();page.locator('#runDetail [role=status]').filter(has_text='已取消').wait_for()
   page.reload();page.locator('#token').fill(TOKEN);page.locator('#connect button').click();page.locator('#runDetail [role=status]').filter(has_text='已取消').wait_for()
   state['status']='partial';page.get_by_role('button',name='刷新详情',exact=True).click();page.locator('#runDetail .run-summary[role=status]').filter(has_text='部分完成').wait_for();assert page.get_by_role('button',name='请求安全取消',exact=True).count()==0
   nav_click(page,'[data-group=enhance]');page.locator('#featureMode').select_option('global');page.get_by_role('button',name='全库剧情增强',exact=True).click();page.get_by_role('button',name='全库只读预检',exact=True).click();page.locator('#operationPreview').click();page.get_by_text('检查合成字幕，拟删除 1 条广告',exact=True).wait_for();assert next(body for path,method,body in reversed(calls) if path.endswith('/preview'))['scope']=={'kind':'global'}
   assert page.locator('#workScopeContent').is_hidden()
   page.locator('#featureMode').select_option('work');page.locator('#workSearch button').click();page.locator('.work-result').click()
   page.get_by_role('button',name='片头片尾规则',exact=True).click();page.get_by_role('button',name='编辑跳过规则',exact=True).click();page.locator('[name=intro_end]').fill('85.5');page.locator('#operationPreview').click();page.get_by_text('检查合成字幕，拟删除 1 条广告',exact=True).wait_for();assert next(body for path,method,body in reversed(calls) if path.endswith('/preview'))['parameters']=={'revision':7,'intro_start':0,'intro_end':85.5,'outro_duration':0}
   page.locator('#skipDisclosure summary').click();page.get_by_text('unknown',exact=True).wait_for();page.locator('#skipReconcile').click();page.get_by_role('dialog').get_by_role('button',name='只读核实',exact=True).click();page.locator('#skipMessage').filter(has_text='完整确认').wait_for()
   page.locator('#memoryDisclosure summary').click();expect(page.locator('#memoryFields')).to_be_enabled();page.locator('#memoryList button').click();assert page.locator('#memory-media_type').input_value()=='collection';page.locator('#memoryNew').click();page.locator('#memory-raw_name').fill('fixture.S02E03.mkv');page.locator('#memory-clean_title').fill('合成剧集');page.locator('#memory-media_type').select_option('tv');page.locator('#memory-season').fill('2');page.locator('#memory-episode').fill('3');page.locator('#memoryForm button[type=submit]').click();page.locator('#memoryMessage').filter(has_text='已保存').wait_for();assert state['memory'][0]['season']==2;assert next(body for path,method,body in reversed(calls) if path.endswith('/memory') and method=='PUT')['revision']=='a'*64
   page.locator('#memoryList button').click();page.locator('#memoryDelete').click();page.get_by_role('dialog').get_by_role('button',name='删除识别记忆',exact=True).click();page.locator('#memoryMessage').filter(has_text='已删除').wait_for();assert state['memory']==[]
   nav_click(page,'[data-group=settings]');expect(page.locator('#configurationFields')).to_be_enabled();page.locator('#config-jellyfin_href').fill('/services/jellyfin/');page.locator('#config-telegram_allowed_chat_ids').fill('12345\n67890');page.locator('#configurationForm button[type=submit]').click();page.locator('#configurationMessage').filter(has_text='已保存').wait_for();saved=next(body for path,method,body in reversed(calls) if path.endswith('/settings') and method=='PUT');assert saved['integrations']['jellyfin_href']=='/services/jellyfin/';assert saved['telegram_allowed_chat_ids']==['12345','67890'];assert saved['revision']==1
   state['settings_conflict']=True;page.locator('#config-wecom_corp_id').fill('unsaved-corp');page.locator('#configurationForm button[type=submit]').click();page.locator('#configurationMessage').filter(has_text='当前输入已保留').wait_for();assert page.locator('#config-wecom_corp_id').input_value()=='unsaved-corp'
   capture(page,path=str(OUT/f'configuration-{width}-{theme}.png'),full_page=True);nav_click(page,'[data-group=enhance]');page.get_by_role('dialog').get_by_role('button',name='放弃更改并离开',exact=True).click()
   capture(page,path=str(OUT/f'workbench-{width}-{theme}.png'),full_page=True)
   assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
   assert page.evaluate('localStorage.length===0&&sessionStorage.length===0')
   state['fail_features']=True;page.locator('#featureReload').click();page.locator('#featureMessage.error').wait_for()
   page.locator('#disconnect').click();assert page.locator('#workspace').is_hidden();assert not errors,errors
   results.append({'width':width,'theme':theme,'api_calls':len(calls),'checks':'five-groups,feature-status,work-identity,episode-scope,preview,explicit-consent,run,cancel,reload-restore,partial,global-scope,skip-rule,settings-save-conflict,memory-add-delete,error,no-overflow,no-storage','errors':errors});context.close()
 browser.close()
(OUT/'workbench-fixtures.json').write_text(json.dumps(results,ensure_ascii=False,indent=2));print(json.dumps(results,ensure_ascii=False,indent=2))
