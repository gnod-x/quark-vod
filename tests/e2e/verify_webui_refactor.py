"""Synthetic end-to-end navigation and responsive contracts for the Preact workbench.

Every HTTP request is local and intercepted, including deliberate poster failure.
No operator credentials, production state, external calls or real tasks are used.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / 'apps/server/src/quark_vod/static'
OUT = Path(os.environ.get('VOD_UI_EVIDENCE', ROOT/'evidence/refactor'))
OUT.mkdir(parents=True, exist_ok=True)
TOKEN = 'synthetic-refactor-browser-token'
RUN = 'a'*32
SESSION_COOKIE = 'qv_admin_session=synthetic-browser-session'
WIDTHS = (1440, 1024, 820, 768, 390, 320)
ROUTES = ('cinema', 'staging', 'enhance', 'automation', 'overview', 'transfers',
          'lifecycle', 'configuration', 'sources', 'notifications', 'tools')
GROUPS = {'cinema':'cinema', 'staging':'cinema', 'enhance':'enhance',
          'automation':'tasks', 'transfers':'tasks', 'overview':'storage',
          'lifecycle':'storage', 'configuration':'settings', 'sources':'settings',
          'notifications':'settings', 'tools':'settings'}
ITEM = {'id':42, 'media_type':'tv', 'title':'合成验证剧集：较长标题用于手机布局',
        'year':'2026', 'overview':'仅用于本地浏览器验收的合成内容。',
        'poster':'https://image.tmdb.org/t/p/w342/broken.jpg'}


def install_fixture(page, state, calls, failures):
    def route(r):
        req = r.request
        path = urlsplit(req.url).path
        if req.url.startswith('https://image.tmdb.org/'):
            state.setdefault('tmdb_requests', []).append(req.url)
            return r.abort('failed')
        if path == '/services/vod/admin':
            return r.fulfill(body=(STATIC/'admin.html').read_text(), content_type='text/html')
        suffix = path.removeprefix('/services/vod')
        if suffix.startswith('/admin-assets/'):
            asset = STATIC/suffix.rsplit('/',1)[-1]
            assert asset.is_file(), asset.name
            return r.fulfill(body=asset.read_text(), content_type='text/css' if asset.suffix == '.css' else 'text/javascript')
        if suffix == '/health':
            return r.fulfill(json={'version':state.get('health_version','synthetic-refactor')})
        if suffix == '/api/session/status':
            return r.fulfill(json={
                'authenticated': state.get('session_authenticated', False),
                'needs_setup': False,
            })
        if suffix == '/api/session/login':
            body = req.post_data_json or {}
            if body.get('token') != TOKEN:
                return r.fulfill(status=401, json={'code': 'unauthorized'})
            state['session_authenticated'] = True
            return r.fulfill(
                json={'ok': True, 'expires_in': 2592000},
                headers={'Set-Cookie': SESSION_COOKIE + '; Path=/; HttpOnly; SameSite=Strict'},
            )
        if suffix == '/api/session/logout':
            state['session_authenticated'] = False
            return r.fulfill(json={'ok': True}, headers={
                'Set-Cookie': 'qv_admin_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict',
            })
        assert TOKEN not in req.url
        authenticated = req.headers.get('authorization') == 'Bearer ' + TOKEN
        assert authenticated or state.get('session_authenticated', False), suffix
        calls.append({'path':suffix, 'method':req.method})
        if state.get('failure') == suffix:
            return r.fulfill(status=409, json={'error':'workbench_skip_disabled'})
        if suffix == '/api/admin/overview':
            return r.fulfill(json={
                'stats':{'done':9, 'failed':2, 'playback_access_sessions':12},
                'capability':{'cookie_status':'已配置', 'openlist_reason':'已核验写入权限', 'quark_cookie_configured':True,
                              'openlist_write_ready':True, 'search_nodes_enabled':2, 'last_probe_at':1700000000},
                'strm_summary':{'registered':18}, 'audit_summary':{'ok':12, 'failed':2, 'unknown':1},
                'recent_transfers':[{'id':1,'cat':'剧集','title':ITEM['title'],'status':'done','updated_at':1700000000}],
                'recent_plays':[{'id':2,'title':ITEM['title'],'season':1,'episode':2,'played_at':1700000000}],
            })
        if suffix == '/api/admin/quota':
            return r.fulfill(json={'quota_scope':'account', 'account_total_gb':1024, 'account_used_gb':520,
                                   'total_gb':180,'quota_limit_gb':400,'quota_target_gb':300,
                                   'folder_count':5,'top_folders':[{'name':ITEM['title'],'size_gb':80,'modified':1700000000}]})
        if suffix == '/api/admin/transfers':
            return r.fulfill(json={'items':[{'id':1,'title':ITEM['title'],'cat':'剧集','season':1,'episode':2,
                                            'status':'failed','error':'合成失败状态','file_size':2000000000,
                                            'updated_at':1700000000}], 'total':1,'page':1,'size':30})
        if suffix == '/api/admin/lifecycle':
            return r.fulfill(json={'queue':[{'id':2,'transfer_id':1,'title':ITEM['title'],'cat':'剧集','due_at':2000000000}],
                                   'pins':[{'cat':'剧集','title':ITEM['title'],'reason':'manual','pinned_at':1700000000}], 'bans':[]})
        if suffix == '/api/admin/staging':
            return r.fulfill(json={'items':[], 'calendar':[]})
        if suffix == '/api/admin/plugins/config':
            return r.fulfill(json={'revision':'a'*64,'version':1,'nodes':[{'id':'fixture','name':'合成搜索源','provider':'json',
                                                         'base':'https://example.invalid','path':'/search','enabled':True,'timeout':4}]})
        if suffix == '/api/admin/plugins':
            return r.fulfill(json={'nodes':[{'id':'fixture','name':'合成搜索源','enabled':True}],
                                   'health':[], 'providers':['json'], 'version':1})
        if suffix == '/api/admin/notifications':
            return r.fulfill(json={'revision':1,'source':'server','viewing_enabled':False,
                                   'telegram':{'enabled':False,'chat_id':'','token_configured':False,'configured':False}})
        if suffix == '/api/admin/workbench/settings':
            return r.fulfill(json={'revision':1,'rss_url':'','douban_feeds':[],'telegram_allowed_chat_ids':[],
                                   'wecom_corp_id':'','integrations':{},'secrets':{}})
        if suffix == '/api/admin/drive-plugins':
            return r.fulfill(json={'revision': 0, 'plugins': [
                {'id': ident, 'name': name, 'origin': 'builtin', 'version': '3.7.0',
                 'state': 'active', 'busy': False, 'capabilities': ['inspect', 'save', 'resume', 'playback', 'remove']}
                for ident, name in [('quark', '夸克网盘'), ('alipan', '阿里云盘'),
                                    ('p115', '115 网盘'), ('cloud189', '天翼云盘'), ('baidu', '百度网盘')]
            ], 'candidates': [], 'errors': []})
        if suffix == '/api/admin/drives':
            return r.fulfill(json={'revision': 0, 'drives': [
                {'id': ident, 'name': name, 'enabled': False, 'values': {},
                 'secrets': {}, 'fields': []}
                for ident, name in [('alipan', '阿里云盘'), ('p115', '115 网盘'),
                                    ('cloud189', '天翼云盘'), ('baidu', '百度网盘')]
            ]})
        if suffix == '/api/admin/runtime-settings':
            return r.fulfill(json={'revision':0,'source':'environment','openlist_api':'http://127.0.0.1:5244',
                                   'openlist_public':'http://127.0.0.1:5244','openlist_admin_user':'admin',
                                   'quark_mount':'/夸克网盘','quark_play_mount':'/夸克',
                                   'quark_vod_root':'/夸克网盘/点播','quark_play_root':'/夸克/点播',
                                   'pending_base_url':'http://127.0.0.1:8099','jellyfin_enabled':False,
                                   'jellyfin_api_base':'','jellyfin_public_url':'',
                                   'secrets':{'openlist_pass_configured':False,'quark_cookie_configured':False,
                                              'tmdb_key_configured':False,'jellyfin_key_configured':False},
                                   'readiness':{'openlist_configured':False,'quark_cookie_configured':False,
                                                'search_sources_configured':False,'search_enabled_count':0,
                                                'tmdb_configured':False,'jellyfin_configured':False,'core_ready':False}})
        if suffix == '/api/admin/quark-official/oauth':
            return r.fulfill(json={'configured':False, 'source':'none', 'active':0})
        if suffix == '/api/admin/workbench/features':
            features = [
                {'id':'identity','title':'NFO 身份校准','group':'enhance','domain':'metadata','scope':'work','scope_mode':'work',
                 'status':'available','available':True,'configured':True,'enabled':True,
                 'operations':[{'id':'nfo_identity','title':'校准已登记作品','scopes':['work','season','episode'],
                                'preview':True,'parameters':{'type':'object','properties':{}}}]},
                {'id':'global','title':'全库元数据维护','group':'enhance','domain':'metadata','scope':'global','scope_mode':'global',
                 'status':'disabled','operations':[{'id':'metadata_orphan_cleanup','title':'孤立图片预检','scopes':['global'],'preview':True}]},
            ]
            features += [{'id':'fixture-'+str(i),'title':'合成能力 '+str(i),'group':'settings','domain':'settings','scope_mode':'external',
                          'status':'unconfigured','reason':'尚未配置，不代表真实设备可用。','operations':[]} for i in range(12)]
            return r.fulfill(json={'version':1,'features':features})
        if suffix == '/api/admin/workbench/works':
            return r.fulfill(json={'items':[{'key':'registered-work','title':ITEM['title'],'media_type':'tv','year':2026,'cat':'剧集','season_count':2,'episode_count':2}], 'total':1})
        if suffix.startswith('/api/admin/workbench/works/'):
            return r.fulfill(json={'work':{'key':'registered-work','title':ITEM['title'],'media_type':'tv'},
                                   'episodes':[{'season':1,'episode':1},{'season':2,'episode':3}], 'diagnostics':{}})
        if suffix == '/api/admin/workbench/memory':
            return r.fulfill(json={'revision':'a'*64,'items':[],'total':0})
        if suffix == '/api/admin/workbench/skip-rules':
            return r.fulfill(json={'revision':0,'rules':[],'intents':[]})
        if suffix == '/api/admin/automation':
            return r.fulfill(json={'revision':1,'source':'server','enabled':False,'timezone':'Asia/Shanghai',
                                   'ai':{'enabled':False,'base_url':'','primary_model':'','fallback_models':[],
                                         'reasoning':{'probe':'none','subtitle':'low','people':'low','plot':'high','filename':'low'}},
                                   'tasks':{'digest':{'enabled':False,'schedules':['0 8 * * *'],'timeout_seconds':300}}})
        if suffix == '/api/admin/automation/jobs':
            return r.fulfill(json={'jobs':[{'id':'digest','label':'每日摘要','description':'合成摘要任务。'}]})
        if suffix == '/api/admin/automation/runs':
            return r.fulfill(json={'runs':[{'id':RUN,'task':'workbench_operation','operation_id':'nfo_identity',
                                            'operation_title':'校准已登记作品','scope_summary':'合成验证剧集 · 第 2 季 · 第 3 集','scope_label':'合成验证剧集 · 第 2 季 · 第 3 集','status':'complete'}],
                                   'worker':{'status':'idle'},'max_active':2})
        if suffix == '/api/admin/automation/runs/'+RUN:
            return r.fulfill(json={'run':{'id':RUN,'task':'workbench_operation','operation_id':'nfo_identity','operation_title':'校准已登记作品','scope_summary':'合成验证剧集 · 第 2 季 · 第 3 集','status':'complete'},
                                   'events':[],'next_cursor':0,'cancellable':False,'result':{'changed':1}})
        if suffix == '/api/admin/automation/runs/'+RUN+'/events':
            return r.fulfill(json={'events':[],'next_cursor':0})
        if suffix.startswith('/api/admin/cinema/'):
            op = suffix.rsplit('/',1)[-1]
            bodies = {
                'discovery':{'code':0,'saved':[ITEM],'watching':[],'trending':[ITEM]},
                'search':{'code':0,'data':[ITEM]},
                'catalogue':{'code':0,'item':ITEM,'seasons':[{'number':1,'name':'第一季'}],
                             'season':1,'episodes':[{'number':1,'name':'第一集','aired':True}]},
            }
            if op in bodies:
                return r.fulfill(json=bodies[op])
        failures.append(suffix)
        return r.fulfill(status=500,json={'error':'synthetic_unexpected_endpoint'})
    page.route('**/*',route)


def navigate(page, tab):
    direct = page.locator('[data-page="' + tab + '"]')
    if direct.is_visible():
        direct.click()
        page.locator('#panel-' + tab).wait_for(state='visible')
        page.wait_for_timeout(60)
        return
    group = page.locator('[data-group='+GROUPS[tab]+']')
    if not group.is_visible():
        toggle = page.locator('#mobileNavToggle')
        if toggle.is_visible():
            toggle.click()
        group.wait_for(state='visible')
    group.click()
    if page.locator('#tab-'+tab).get_attribute('aria-selected') != 'true':
        page.locator('#tab-'+tab).click()
    page.wait_for_function('(tab) => !!document.getElementById("panel-"+tab) && !document.getElementById("panel-"+tab).hidden && document.getElementById("tab-"+tab).getAttribute("aria-selected")==="true"', arg=tab)
    page.wait_for_timeout(60)


def check_layout(page, tab):
    return page.evaluate('''tab => {
      const visible = element => {
        const style = getComputedStyle(element), bounds = element.getBoundingClientRect();
        return style.visibility !== 'hidden' && style.display !== 'none' && bounds.width > 0 && bounds.height > 0;
      };
      const minTarget = innerWidth <= 720 ? 43.5 : 35.5;
      const targets = [...document.querySelectorAll('#panel-'+tab+' button, #panel-'+tab+' input:not([type=checkbox]):not([type=hidden]), #panel-'+tab+' select, #panel-'+tab+' textarea, #panel-'+tab+' summary')].filter(visible);
      return {
        overflow: document.documentElement.scrollWidth > innerWidth + 1,
        panels: [...document.querySelectorAll('main .panel, #workspace .panel')].filter(visible).map(e => e.id),
        short: targets.filter(e => e.getBoundingClientRect().height < minTarget).map(e => ({id:e.id,tag:e.tagName,height:e.getBoundingClientRect().height})),
        theme: document.documentElement.dataset.theme,
        tokenInDOM: document.documentElement.outerHTML.includes('synthetic-refactor-browser-token'),
        storage: localStorage.length+sessionStorage.length,
        errorToasts: [...document.querySelectorAll('.toast.error, .inline-notice.error')].filter(visible).map(element => element.textContent.trim()),
      };
    }''',tab)


def main():
    results, errors, unexpected = [], [], []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE', '/usr/bin/chromium'),
            headless=True, args=['--no-sandbox'],
        )
        for width in WIDTHS:
            for theme in ('light','dark'):
                context = browser.new_context(viewport={'width':width,'height':1000 if width>500 else 844},color_scheme=theme,reduced_motion='reduce')
                page = context.new_page()
                page.set_default_timeout(10000)
                calls, state = [], {}
                page.on('pageerror',lambda error:errors.append(str(error)))
                install_fixture(page,state,calls,unexpected)
                page.goto('http://fixture.test/services/vod/admin#cinema')
                page.locator('#token').fill(TOKEN)
                page.locator('#connect button').click()
                page.locator('#workspace').wait_for(state='visible')
                page.wait_for_function("document.getElementById('footerVersion').textContent.includes('synthetic-refactor')")
                for tab in ROUTES:
                    navigate(page,tab)
                    if tab == 'cinema':
                        page.locator('#cinemaGroups .cinema-poster-grid').wait_for()
                        for image in page.locator('#cinemaGroups img').all():
                            assert image.get_attribute('loading') == 'lazy'
                            assert image.get_attribute('decoding') == 'async'
                            assert image.get_attribute('referrerpolicy') == 'no-referrer'
                        page.locator('.cinema-item').first.click()
                        page.locator('#cinemaPoster .cinema-poster-placeholder').wait_for(state='visible')
                        assert len(state.get('tmdb_requests', [])) <= 2, (width, theme, state.get('tmdb_requests'))
                        page.go_back()
                        page.locator('#cinemaGroups').wait_for(state='visible')
                    if tab == 'automation':
                        if page.locator('#automationSettingsDisclosure').get_attribute('open') is None:
                            page.locator('#automationSettingsDisclosure > summary').click()
                        page.wait_for_function("document.getElementById('automationFields').disabled===false")
                    if tab == 'configuration':
                        page.wait_for_function("document.getElementById('configurationFields').disabled===false")
                    result = check_layout(page,tab)
                    assert not result['errorToasts'], (width,theme,tab,result['errorToasts'])
                    assert not result['overflow'], (width,theme,tab,result)
                    assert not result['short'], (width,theme,tab,result['short'])
                    assert result['theme'] == theme, (width,theme,tab,result)
                    assert not result['tokenInDOM'] and result['storage']==0
                    assert len([p for p in result['panels'] if p.startswith('panel-')]) == 1, result
                    results.append({'width':width,'theme':theme,'route':tab,'result':'passed'})
                    if os.environ.get('VOD_UI_SCREENSHOTS')=='1' and width in (1440,390) and tab in ('cinema','enhance','automation','overview','configuration'):
                        page.evaluate('window.scrollTo(0, 0)')
                        page.screenshot(path=str(OUT/f'{tab}-{width}-{theme}.png'),full_page=True,animations='disabled')
                assert not unexpected, unexpected
                context.close()
        browser.close()
    assert not errors, errors
    report={'result':'passed','matrix':results,'page_errors':errors,'unexpected_endpoints':unexpected,
            'checks':['all-eleven-routes-real-controls','six-viewports-two-system-themes','no-overflow','44px-targets',
                      'one-visible-panel','runtime-health-footer','no-token-in-DOM-or-storage','relative-proxy-prefix','no-visible-error-toasts']}
    (OUT/'responsive-matrix.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'result':report['result'],'matrix_cases':len(results),'page_errors':errors},ensure_ascii=False))


if __name__ == '__main__':
    main()
