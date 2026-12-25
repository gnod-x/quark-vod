"""Browser coverage for explicit recovery; every request is intercepted."""
import json
import os
import time
from playwright.sync_api import sync_playwright
from verify_webui_refactor import OUT, TOKEN, install_fixture


def check_list_layout(page):
    metrics = page.evaluate("""() => {
      const box = selector => document.querySelector(selector).getBoundingClientRect();
      const row = box('#transfers tr');
      const bottom = document.querySelector('.mobile-bottom')?.getBoundingClientRect();
      const table = document.querySelector('.transfers-page .table-wrap');
      const labels = [...table.querySelectorAll('th')].filter(th => th.offsetWidth);
      const keys = [...document.querySelectorAll('#transferStatusFilters button')];
      return {
        firstBottom: row.bottom,
        visibleBottom: bottom?.height ? bottom.top : innerHeight,
        excess: table.scrollWidth - table.clientWidth,
        wrapped: labels.filter(th => {
          const range = document.createRange();
          range.selectNodeContents(th);
          return range.getBoundingClientRect().height > parseFloat(getComputedStyle(th).lineHeight) + 1;
        }).map(th => th.textContent),
        statusLines: new Set(keys.map(key => Math.round(key.getBoundingClientRect().top))).size,
        actions: [...table.querySelectorAll('.row-actions')].map(actions =>
          [...actions.querySelectorAll(':scope > button, .disclosure-trigger, summary')]
            .map(el => Math.round(el.getBoundingClientRect().top))),
      };
    }""")
    assert metrics['firstBottom'] <= metrics['visibleBottom'], metrics
    assert metrics['excess'] <= 1 and not metrics['wrapped'], metrics
    assert metrics['statusLines'] == 1, metrics
    assert all(len(set(tops)) == 1 for tops in metrics['actions']), metrics


def main():
    checks = []
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE'), headless=True,
                                              args=['--no-sandbox', '--disable-dev-shm-usage'])
        for width in (1440, 1024, 820, 768, 390, 320):
            for theme in ('light', 'dark'):
                height = 640 if width == 320 else 844 if width == 390 else 900
                context = browser.new_context(viewport={'width': width, 'height': height},
                                              has_touch=width <= 820, color_scheme=theme)
                page = context.new_page()
                page.on('pageerror', lambda error: errors.append(str(error)))
                calls, unexpected, writes = [], [], []
                install_fixture(page, {}, calls, unexpected)
                page.route('**/api/admin/transfers?*', lambda route: route.fulfill(json={
                    'items': [{'id': 17, 'title': '合成恢复剧集', 'cat': '欧美剧集', 'season': 1, 'episode': 1,
                               'status': 'failed', 'recovery_available': True,
                               'audit': {'at': 1777777777, 'phase': 'query_task', 'outcome': 'unknown'}},
                              {'id': 19, 'title': '历史记录', 'cat': '电影', 'season': 0, 'episode': 0,
                               'status': 'failed', 'manual_review': True, 'recovery_available': False}],
                    'total': 2, 'page': 1, 'size': 30}))
                def recover(route):
                    if route.request.method == 'GET':
                        return route.fulfill(json={'preview_id': 'synthetic-preview', 'revision': 'a' * 64,
                            'expires_at': time.time() + 600, 'action': 'restart', 'duplicate_risk': True,
                            'summary': '保留原任务，在独立目录转存。旧任务迟到完成可能产生重复文件。'})
                    payload = route.request.post_data_json
                    assert payload['preview_id'] == 'synthetic-preview'
                    assert payload['revision'] == 'a' * 64 and payload['accept_duplicate_risk'] is True
                    assert len(payload['idempotency_key']) >= 8
                    writes.append(payload)
                    return route.fulfill(json={'ok': True, 'state': 'ready', 'transfer_id': 18, 'preserved_transfer_id': 17})
                page.route('**/api/admin/transfer/17/recovery', recover)
                page.goto('http://fixture.test/services/vod/admin#transfers')
                page.locator('#token').fill(TOKEN)
                page.locator('#connect button').click()
                button = page.get_by_role('button', name='核验并恢复', exact=True)
                button.wait_for()
                check_list_layout(page)
                for ident, text in [(17, '查询保存进度 · 结果待确认'), (19, '请人工核对原网盘')]:
                    page.locator(f'#transferDetail-{ident}Trigger').click()
                    dialog = page.locator(f'#transferDetail-{ident}Dialog[open]')
                    dialog.wait_for()
                    assert text in dialog.inner_text()
                    page.keyboard.press('Escape')
                    dialog.wait_for(state='hidden')
                manual = page.locator('.transfer-record').filter(has_text='历史记录')
                assert manual.get_by_role('button', name='预热', exact=True).is_disabled()
                positions = manual.locator('.row-actions > button, .disclosure-trigger, summary')
                centers = 'els => els.map(el => {const r = el.getBoundingClientRect(); return r.x + r.width / 2})'
                before = positions.evaluate_all(centers)
                manual.locator('summary').click()
                after = positions.evaluate_all(centers)
                assert all(abs(x - y) <= 1 for x, y in zip(before, after)), (before, after)
                for label in ('重置', '核查并强制重置'):
                    assert manual.get_by_role('button', name=label, exact=True).is_disabled()
                assert manual.get_by_role('button', name='置顶', exact=True).is_enabled()
                manual.locator('summary').click()
                assert not writes
                button.click()
                page.locator('#confirmDialog').wait_for(state='visible')
                assert '合成恢复剧集' in page.locator('#confirmDialog').inner_text()
                assert '17' in page.locator('#confirmDialog').inner_text()
                assert not writes
                if (width, theme) in ((1440, 'light'), (390, 'dark')):
                    page.screenshot(path=str(OUT / f'recovery-{width}-{theme}.png'), full_page=True)
                page.keyboard.press('Escape')
                page.locator('#confirmDialog').wait_for(state='hidden')
                assert not writes
                button.click()
                page.locator('#confirmDialogAccept').click()
                page.get_by_text('转存 #18 已核验并接续播放。 原任务 #17 继续保留，未自动删除云文件。', exact=True).wait_for()
                assert len(writes) == 1
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                assert page.evaluate('localStorage.length + sessionStorage.length') == 0
                assert not unexpected
                checks.append({'width': width, 'theme': theme, 'writes': len(writes)})
                context.close()
        browser.close()
    assert not errors, errors
    (OUT / 'recovery-ui.json').write_text(json.dumps({'checks': checks, 'page_errors': errors}, indent=2))
    print('Recovery UI: 12 viewport/theme checks, cancel/Escape, frozen consent, one write, no overflow or page errors.')


if __name__ == '__main__':
    main()
