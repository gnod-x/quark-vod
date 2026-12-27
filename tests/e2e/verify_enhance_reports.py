"""Focused maintenance contract: registered scope, structured diffs and expiry.

All requests are intercepted with synthetic identities. No media or cloud service
is contacted, and no credentials are persisted.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / 'apps/server/src/quark_vod/static'
TOKEN = 'enhance-report-synthetic-fixture'
CONSENT = '我已核对作品范围、差异与警告，确认执行此次操作'
results = []


def operation(identifier, scopes=None, properties=None):
    return {
        'id': identifier, 'title': identifier + ' 操作', 'preview': True,
        'scopes': scopes or ['work', 'season', 'episode'],
        'parameters': {'properties': properties or {}}
    }


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
        executable_path='/usr/bin/chromium', headless=True, args=['--no-sandbox']
    )
    for width, theme in ((1440, 'dark'), (390, 'light')):
        context = browser.new_context(
            viewport={'width': width, 'height': 950}, color_scheme=theme,
            reduced_motion='reduce'
        )
        page = context.new_page()
        errors, previews, runs = [], [], []
        state = {'expiry': 900}
        page.on('pageerror', lambda error: errors.append(str(error)))
        features = [
            {'id': 'identity', 'title': '登记身份', 'domain': 'identity', 'status': 'available',
             'operations': [operation('nfo_identity')]},
            {'id': 'subtitle_clean', 'title': '字幕行级清理', 'status': 'available',
             'operations': [operation('subtitle_clean')]},
            {'id': 'people', 'title': '演员头像恢复', 'status': 'available',
             'operations': [operation('people_avatar_recover', properties={'person_id': {'type': 'string'}})]},
            {'id': 'global', 'title': '全库受控维护', 'status': 'available',
             'operations': [operation('night_plot', ['global'])]},
            {'id': 'auto_sync', 'title': '旧同步已退役', 'status': 'retired', 'operations': []}
        ]
        features += [
            {'id': 'fixture-' + str(index), 'title': '受控操作 ' + str(index), 'status': 'disabled',
             'operations': [operation('work_audit')]}
            for index in range(12)
        ]

        def route(handler):
            request = handler.request
            path = urlsplit(request.url).path
            if path == '/services/vod/admin':
                return handler.fulfill(body=(STATIC / 'admin.html').read_text(), content_type='text/html')
            suffix = path.removeprefix('/services/vod')
            if suffix.startswith('/admin-assets/'):
                asset = STATIC / suffix.rsplit('/', 1)[-1]
                return handler.fulfill(body=asset.read_text(), content_type=(
                    'text/css' if asset.suffix == '.css' else 'text/javascript'
                ))
            if suffix == '/health':
                return handler.fulfill(json={'version': 'synthetic-report'})
            assert request.headers.get('authorization') == 'Bearer ' + TOKEN
            assert TOKEN not in request.url
            if suffix == '/api/admin/overview':
                return handler.fulfill(json={})
            if suffix == '/api/admin/workbench/features':
                return handler.fulfill(json={'features': features})
            if suffix.startswith('/api/admin/workbench/works'):
                work = {'key': 'registered', 'title': '合成已登记剧集', 'media_type': 'tv', 'season': 1}
                return handler.fulfill(json={'items': [work]} if suffix.endswith('/works') else {
                    'work': work, 'episodes': [
                        {'season': 1, 'episode': 1}, {'season': 1, 'episode': 2},
                        {'season': 2, 'episode': 7}
                    ]
                })
            if suffix == '/api/admin/workbench/preview':
                body = request.post_data_json
                previews.append(body)
                identifier = body['operation_id']
                changes = []
                if identifier == 'nfo_identity':
                    changes = [{'file': 'episode.nfo', 'action': 'update', 'diff': [
                        {'field': 'season', 'before': '9', 'after': '2'},
                        {'field': 'episode', 'before': None, 'after': '7'}
                    ]}]
                elif identifier == 'subtitle_clean':
                    changes = [{'file': 'episode.zh.srt', 'action': 'update', 'changes': 201,
                                'diff': [{'line': 42, 'before': '合成广告', 'action': 'blank_ad_dialogue'}],
                                'diff_truncated': True}]
                elif identifier == 'people_avatar_recover':
                    changes = [
                        {'person_id': 'person-1', 'name': '合成演员一', 'action': 'create'},
                        {'person_id': 'person-2', 'name': '合成演员二', 'action': 'create'}
                    ]
                return handler.fulfill(json={
                    'preview_id': 'frozen-' + str(len(previews)), 'operation_id': identifier,
                    'summary': {'files_checked': 3, 'files_changed': len(changes)},
                    'changes': changes, 'warnings': [], 'executable': True,
                    'expires_at': (datetime.now(timezone.utc) + timedelta(seconds=state['expiry'])).isoformat()
                })
            if suffix == '/api/admin/automation':
                return handler.fulfill(json={'revision': 2, 'enabled': False, 'tasks': {}, 'timezone': 'Asia/Shanghai', 'ai': {'enabled': False, 'base_url': '', 'primary_model': '', 'fallback_models': [], 'reasoning': {}}})
            if suffix == '/api/admin/automation/jobs':
                return handler.fulfill(json={'jobs': []})
            if suffix == '/api/admin/automation/runs':
                return handler.fulfill(json={'runs': [], 'worker': {}})
            if suffix == '/api/admin/workbench/run':
                runs.append(request.post_data_json)
                return handler.fulfill(status=202, json={'run_id': 'synthetic-run'})
            if suffix == '/api/admin/automation/runs/synthetic-run':
                return handler.fulfill(json={
                    'run': {'id': 'synthetic-run', 'operation_id': 'subtitle_clean', 'status': 'partial',
                            'scope_label': '合成已登记剧集 · 第 2 季第 7 集'},
                    'progress': 0.75, 'result': {'changes': [{'file': 'episode.nfo', 'diff': [
                        {'field': 'season', 'before': '9', 'after': '2'}
                    ]}]}
                })
            if suffix.endswith('/synthetic-run/events'):
                return handler.fulfill(json={
                    'events': [{'stage': 'write', 'message': '合成修改已保存',
                                'at': '2026-11-28T12:00:00Z', 'count': 1, 'total': 2}],
                    'next_cursor': 1
                })
            raise AssertionError(suffix)

        page.route('**/*', route)
        page.goto('http://fixture.test/services/vod/admin#enhance')
        page.locator('#token').fill(TOKEN)
        page.locator('#connect button').click()
        page.locator('.feature').first.wait_for()
        assert page.locator('html').get_attribute('data-theme') == theme

        # Selection updates only row state, retaining the existing DOM node/focus/scroll.
        retained = page.evaluate("""() => {
          const list = document.querySelector('#featureList');
          const row = list.querySelector('[data-feature="people"]');
          window.retainedFeature = row;
          row.focus({preventScroll: true});
          list.scrollTop = 90;
          const before = list.scrollTop;
          row.click();
          return {same: window.retainedFeature === list.querySelector('[data-feature="people"]'),
                  focused: document.activeElement === row, before, after: list.scrollTop};
        }""")
        assert retained['same'] and retained['focused'] and retained['before'] == retained['after'], retained

        page.locator('#workSearch button').click()
        page.locator('.work-result').click()
        page.locator('#workTitle').wait_for(state='visible')
        page.locator('[data-feature=identity]').click()
        page.get_by_role('button', name='nfo_identity 操作', exact=True).click()
        page.locator('#operationScopeType').select_option('episode')
        page.locator('#workEpisode').select_option('2')
        assert page.locator('#operationSeason').count() == 0
        assert page.get_by_label('操作登记季号', exact=True).input_value() == '1'
        page.locator('#operationPreview').click()
        page.locator('#previewResult .report-diff').wait_for()
        assert previews[-1]['scope'] == {'work_key': 'registered', 'season': 1, 'episode': 2}
        assert page.locator('#previewResult .report-diff th').all_text_contents() == ['字段', '变更前', '变更后']
        assert '（空）' in page.locator('#previewResult .report-diff').inner_text()

        page.locator('#workSeason').select_option('2')
        assert page.get_by_label(CONSENT).count() == 0
        assert page.locator('#workEpisode').input_value() == ''
        before = len(previews)
        page.locator('#workEpisode').evaluate("node => node.append(new Option('过时的第 2 集', '2'))")
        page.locator('#workEpisode').select_option('2')
        assert page.locator('#operationPreview').is_disabled()
        assert len(previews) == before
        page.get_by_text('请在当前季选择服务端已登记集数。', exact=True).wait_for()
        assert page.get_by_label('操作登记季号', exact=True).input_value() == '2'
        page.locator('#workEpisode').select_option('7')
        page.locator('#operationPreview').click()
        page.locator('#previewResult .report-diff').wait_for()
        assert previews[-1]['scope'] == {'work_key': 'registered', 'season': 2, 'episode': 7}

        page.locator('[data-feature=subtitle_clean]').click()
        page.get_by_role('button', name='subtitle_clean 操作', exact=True).click()
        state['expiry'] = 1
        page.locator('#operationPreview').click()
        page.locator('#previewResult .report-subtitle-diff').wait_for()
        assert '42' in page.locator('#previewResult .report-subtitle-diff').inner_text()
        assert '清空广告对白，保留时间轴' in page.locator('#previewResult').inner_text()
        assert '差异已截断' in page.locator('#previewResult').inner_text()
        page.get_by_label(CONSENT).check()
        page.locator('#previewResult[data-state=expired]').wait_for()
        assert page.get_by_role('button', name='确认执行', exact=True).is_disabled()
        assert runs == []
        state['expiry'] = 900

        page.locator('[data-feature=people]').click()
        page.get_by_role('button', name='people_avatar_recover 操作', exact=True).click()
        page.locator('#operationPreview').click()
        page.locator('#peopleSelection').wait_for()
        page.locator('#peopleSelection').get_by_label('合成演员二 · person-2', exact=True).check()
        assert page.get_by_label(CONSENT).count() == 0
        page.get_by_role('button', name='按所选演员重新预检', exact=True).click()
        page.get_by_label(CONSENT).wait_for()
        assert previews[-1]['parameters'] == {'person_id': 'person-2'}

        page.locator('#featureMode').select_option('global')
        assert page.locator('#workScopeContent').is_hidden()
        page.locator('[data-feature=global]').click()
        page.get_by_role('button', name='night_plot 操作', exact=True).click()
        page.locator('#operationPreview').click()
        page.get_by_label(CONSENT).wait_for()
        assert previews[-1]['scope'] == {'kind': 'global'}
        page.locator('#featureMode').select_option('all')
        page.locator('[data-feature=auto_sync]').click()
        assert '已退役' in page.locator('#selectedFeatureStatus').inner_text()
        assert page.locator('#featureOperations button').count() == 0

        page.locator('[data-feature=subtitle_clean]').click()
        page.get_by_role('button', name='subtitle_clean 操作', exact=True).click()
        page.locator('#operationPreview').click()
        page.get_by_label(CONSENT).check()
        page.get_by_role('button', name='确认执行', exact=True).click()
        page.locator('#runDetail .task-timeline').wait_for()
        assert len(runs) == 1 and runs[0]['revision'] == 2 and runs[0]['idempotency_key']
        assert '部分完成' in page.locator('#runDetail').inner_text()
        assert page.locator('#runDetail .report-diff').count() == 1
        assert page.locator('#runDetail [role=meter]').get_attribute('aria-valuenow') == '75'
        assert page.locator('#runDetail time').count() == 1
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert page.evaluate('localStorage.length === 0 && sessionStorage.length === 0')
        assert not errors, errors
        results.append({'width': width, 'theme': theme, 'previews': len(previews), 'runs': len(runs), 'errors': errors})
        context.close()
    browser.close()

print(json.dumps({'status': 'passed', 'synthetic': True, 'cases': results}, ensure_ascii=False, indent=2))
