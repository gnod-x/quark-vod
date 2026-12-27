"""Synthetic browser regressions for session, identity, memory revisions and scope.

All HTTP is intercepted locally. No screenshots, external services or credentials.
"""
import json
import os
from time import monotonic
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect
from verify_webui_refactor import SESSION_COOKIE

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / 'apps/server/src/quark_vod/static'
TOKEN = 'synthetic-state-races-only'
results = []


def wait_pending(page, pending, size=1):
    deadline = monotonic() + 5
    while len(pending) < size and monotonic() < deadline:
        page.wait_for_timeout(20)
    assert len(pending) == size, len(pending)


def work(key):
    return {'key': key, 'title': '合成作品 ' + key, 'media_type': 'movie', 'year': 2026}


def memory(name):
    return {'raw_name': name, 'clean_title': '合成识别 ' + name, 'media_type': 'movie', 'year': 2026, 'tags': []}


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE'), headless=True, args=['--no-sandbox'])
    for case in ('memory-search-order', 'memory-search-stale-error', 'memory-edit-revision', 'memory-select-list-revision', 'memory-disconnect', 'session-late-success', 'session-late-401', 'show-run-disconnect-reconnect', 'work-selection-order', 'mixed-scope'):
        context = browser.new_context(viewport={'width': 1440, 'height': 950}, reduced_motion='reduce')
        page = context.new_page()
        errors, pending, writes, previews = [], [], [], []
        state = {'hold_memory': False, 'memory_revision': 'a'*64, 'hold_overview': False, 'hold_work': False, 'hold_next_automation': False, 'run_reads': []}
        page.on('pageerror', lambda error: errors.append(str(error)))

        def route(route):
            request = route.request
            path = urlsplit(request.url).path
            if path == '/services/vod/admin':
                return route.fulfill(body=(STATIC/'admin.html').read_text(), content_type='text/html')
            suffix = path.removeprefix('/services/vod')
            if suffix.startswith('/admin-assets/'):
                asset = STATIC/suffix.rsplit('/', 1)[-1]
                body = asset.read_text()
                return route.fulfill(body=body, content_type='text/css' if asset.suffix == '.css' else 'text/javascript')
            if suffix == '/health':
                return route.fulfill(json={'version': 'synthetic-state-races'})
            assert TOKEN not in request.url
            headers = request.all_headers()
            authenticated = SESSION_COOKIE in (part.strip() for part in headers.get('cookie', '').split(';'))
            assert 'authorization' not in headers
            if suffix == '/api/session/status':
                return route.fulfill(json={'authenticated': authenticated, 'needs_setup': False})
            if suffix == '/api/session/login':
                assert request.method == 'POST' and request.post_data_json == {'token': TOKEN}
                return route.fulfill(json={'ok': True}, headers={
                    'Set-Cookie': SESSION_COOKIE + '; Path=/services/vod; HttpOnly; SameSite=Strict',
                })
            assert authenticated, suffix
            if suffix == '/api/session/logout':
                assert request.method == 'POST'
                return route.fulfill(json={'ok': True}, headers={
                    'Set-Cookie': SESSION_COOKIE.partition('=')[0] + '=; Max-Age=0; Path=/services/vod; HttpOnly; SameSite=Strict',
                })
            if suffix == '/api/admin/overview':
                if state['hold_overview']:
                    pending.append(route)
                    return
                return route.fulfill(json={'stats': {}, 'capability': {}, 'strm_summary': {}})
            if suffix == '/api/admin/quota':
                return route.fulfill(json={})
            if suffix == '/api/admin/automation':
                if state['hold_next_automation']:
                    state['hold_next_automation'] = False
                    pending.append(route)
                    return
                return route.fulfill(json={'revision': 2, 'enabled': False, 'source': 'server', 'timezone': 'UTC', 'ai': {'enabled': False, 'reasoning': {}}, 'tasks': {}})
            if suffix == '/api/admin/automation/jobs':
                return route.fulfill(json={'jobs': []})
            if suffix == '/api/admin/automation/runs':
                return route.fulfill(json={'runs': [], 'worker': {'status': 'idle'}})
            if suffix.startswith('/api/admin/automation/runs/'):
                state['run_reads'].append(suffix)
                return route.fulfill(json={'run': {'id': suffix.rsplit('/', 1)[-1], 'status': 'complete'}, 'events': [], 'next_cursor': 0})
            if suffix == '/api/admin/workbench/features':
                return route.fulfill(json={'features': [{'id': 'mixed', 'title': '合成混合范围', 'status': 'available', 'operations': [{'id': 'audit', 'title': '合成范围预检', 'scopes': ['work', 'global'], 'preview': True}]}]})
            if suffix == '/api/admin/workbench/memory':
                if request.method == 'PUT':
                    writes.append(request.post_data_json)
                    return route.fulfill(status=409, json={'error': 'memory_revision_conflict'})
                if state['hold_memory']:
                    pending.append(route)
                    return
                return route.fulfill(json={'revision': state['memory_revision'], 'items': [memory('initial')], 'total': 1})
            if suffix == '/api/admin/workbench/works':
                return route.fulfill(json={'items': [work('first'), work('second')], 'total': 2})
            if suffix.startswith('/api/admin/workbench/works/'):
                if state['hold_work']:
                    pending.append(route)
                    return
                return route.fulfill(json={'work': work(suffix.rsplit('/', 1)[-1]), 'episodes': [], 'diagnostics': {}})
            if suffix == '/api/admin/workbench/preview':
                previews.append(request.post_data_json)
                return route.fulfill(json={'preview_id': 'synthetic', 'summary': '合成只读结果', 'changes': [], 'warnings': [], 'executable': False})
            raise AssertionError(suffix)

        page.route('**/*', route)
        page.goto('http://fixture.test/services/vod/admin#' + ('overview' if case.startswith('session-') else 'enhance'))
        page.locator('#token').fill(TOKEN)
        page.locator('#connect button').click()
        page.locator('#workspace').wait_for(state='visible')
        if case.startswith('session-'):
            page.locator('#metrics dd').first.wait_for()
            expect(page.locator('#refreshOverview')).to_be_enabled()
            state['hold_overview'] = True
            page.locator('#refreshOverview').click()
            wait_pending(page, pending)
            page.locator('#disconnect').click()
            state['hold_overview'] = False
            page.locator('#token').fill(TOKEN)
            page.locator('#connect button').click()
            page.locator('#workspace').wait_for(state='visible')
            page.wait_for_timeout(60)
            if case.endswith('401'):
                pending.pop().fulfill(status=401, json={'error': 'unauthorized'})
            else:
                pending.pop().fulfill(json={'stats': {'total': 987654321}, 'capability': {}, 'strm_summary': {}})
            page.wait_for_timeout(100)
            assert page.locator('#workspace').is_visible()
            assert page.locator('#connection').is_hidden()
            assert '987654321' not in page.locator('#metrics').inner_text()
        elif case == 'show-run-disconnect-reconnect':
            state['hold_next_automation'] = True
            page.evaluate("location.hash = '#tasks/stale-run'")
            wait_pending(page, pending)
            # End the session while its modal is still open; closing it first
            # would navigate away and weaken the stale-run regression.
            page.locator('#disconnect').evaluate('button => button.click()')
            page.locator('#connection').wait_for(state='visible')
            initial_run_reads = len(state['run_reads'])
            page.evaluate("location.hash = '#automation'")
            page.locator('#token').fill(TOKEN)
            page.locator('#connect button').click()
            page.wait_for_function('document.querySelector("#automationFields")?.disabled === false')
            pending.pop().fulfill(json={'revision': 2, 'enabled': False, 'source': 'server', 'timezone': 'UTC', 'ai': {'enabled': False, 'reasoning': {}}, 'tasks': {}})
            page.wait_for_timeout(100)
            assert page.evaluate('location.hash') == '#automation'
            assert len(state['run_reads']) == initial_run_reads, state['run_reads']
        elif case.startswith('memory-'):
            page.locator('.feature').first.wait_for()
            page.locator('#memoryDisclosureTrigger').click()
            page.locator('#memoryList button').wait_for()
            if case == 'memory-edit-revision':
                page.locator('#memoryList button').click()
                page.locator('#memory-clean_title').fill('未保存编辑')
                state['memory_revision'] = 'b'*64
                page.locator('#memorySearch button[type=submit]').click()
                page.wait_for_timeout(100)
                page.locator('#memoryForm button[type=submit]').click()
                page.locator('#memoryMessage').filter(has_text='当前输入已保留').wait_for()
                assert writes[-1]['revision'] == 'a'*64
                assert page.locator('#memory-clean_title').input_value() == '未保存编辑'
            elif case == 'memory-select-list-revision':
                state['hold_memory'] = True
                page.locator('#memoryQuery').fill('new')
                page.locator('#memorySearch').evaluate("form => form.requestSubmit()")
                wait_pending(page, pending)
                page.locator('#memoryList button').click()
                pending.pop().fulfill(json={'revision': 'b'*64, 'items': [memory('new')], 'total': 1})
                page.wait_for_timeout(60)
                page.locator('#memory-clean_title').fill('原记录编辑')
                page.locator('#memoryForm button[type=submit]').click()
                page.wait_for_timeout(60)
                assert writes[-1]['revision'] == 'a'*64
            else:
                state['hold_memory'] = True
                page.locator('#memoryQuery').fill('first')
                page.locator('#memorySearch').evaluate("form => form.requestSubmit()")
                wait_pending(page, pending)
                if case == 'memory-disconnect':
                    page.locator('#memoryDisclosureClose').click()
                    page.locator('#disconnect').click()
                    pending.pop().fulfill(json={'revision': 'b'*64, 'items': [memory('late')], 'total': 1})
                    page.wait_for_timeout(60)
                    assert page.locator('#memoryList button').count() == 0
                    assert page.locator('#workspace').is_hidden()
                else:
                    page.locator('#memoryQuery').fill('second')
                    page.locator('#memorySearch').evaluate("form => form.requestSubmit()")
                    wait_pending(page, pending, 2)
                    pending.pop().fulfill(json={'revision': 'c'*64, 'items': [memory('newest')], 'total': 1})
                    page.get_by_role('button', name='newest → 合成识别 newest', exact=True).wait_for()
                    if case.endswith('stale-error'):
                        pending.pop().fulfill(status=503, json={'detail': 'old-search-failure'})
                    else:
                        pending.pop().fulfill(json={'revision': 'b'*64, 'items': [memory('stale')], 'total': 1})
                    page.wait_for_timeout(60)
                    assert 'newest' in page.locator('#memoryList').inner_text()
                    assert 'stale' not in page.locator('#memoryList').inner_text()
                    assert 'old-search-failure' not in page.locator('#notice').inner_text()
                    assert 'old-search-failure' not in page.locator('#memoryMessage').inner_text()
        else:
            page.locator('.feature').first.wait_for()
            page.locator('#workSearch button').click()
            page.locator('.work-result').first.wait_for()
            if case == 'work-selection-order':
                state['hold_work'] = True
                page.locator('.work-result').nth(0).click()
                page.locator('.work-result').nth(1).click()
                wait_pending(page, pending, 2)
                pending.pop().fulfill(json={'work': work('second'), 'episodes': [], 'diagnostics': {}})
                page.wait_for_timeout(60)
                pending.pop().fulfill(json={'work': work('first'), 'episodes': [], 'diagnostics': {}})
                page.wait_for_timeout(60)
                assert page.locator('#workTitle').inner_text() == '合成作品 second'
            else:
                page.locator('.work-result').first.click()
                page.locator('#workTitle').wait_for(state='visible')
                page.get_by_role('button', name='合成混合范围', exact=True).click()
                page.get_by_role('button', name='合成范围预检', exact=True).click()
                page.locator('#operationPreview').click()
                page.wait_for_timeout(60)
                assert previews[-1]['scope'] == {'work_key': 'first'}
                page.locator('#operationScopeType').select_option('global')
                page.locator('#operationPreview').click()
                page.wait_for_timeout(60)
                assert previews[-1]['scope'] == {'kind': 'global'}
        assert not errors, (case, errors)
        assert page.evaluate('localStorage.length===0&&sessionStorage.length===0')
        results.append({'case': case, 'errors': errors, 'writes': len(writes), 'previews': len(previews)})
        context.close()
    browser.close()
print(json.dumps({'status': 'passed', 'synthetic': True, 'cases': results}, ensure_ascii=False, indent=2))
