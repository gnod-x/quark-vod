"""Check task center navigation and action placement with synthetic runs only."""
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    matrix, errors = [], []
    titles = [
        '作品巡检',
        '很长的合成任务名称：穿越漫长黑夜之后寻找最后一班列车',
        'UnbrokenLongEnglishTaskTitleWithoutSpacesForMobileWrapping',
    ]
    response = {
        'runs': [{
            'id': fixture.RUN if index == 0 else f'{index:032x}',
            'run_id': fixture.RUN if index == 0 else f'{index:032x}',
            'task': 'workbench_operation',
            'operation_title': titles[index % len(titles)],
            'scope_summary': '合成剧集 · 第一季 · ' + ('范围待确认' * 8),
            'status': 'complete',
            'started_at': '2026-12-09T10:00:00+08:00',
            'finished_at': '2026-12-09T10:01:00+08:00',
            'exit_code': 0,
        } for index in range(100)],
        'worker': {'status': 'idle'},
        'max_active': 2,
    }

    with fixture.serve_fixture() as (url, backend), sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=os.environ['VOD_BROWSER_EXECUTABLE'],
            args=['--no-sandbox'],
        )
        for width in (320, 390, 720, 768, 1440):
            for theme in ('light', 'dark'):
                context = browser.new_context(
                    viewport={'width': width, 'height': 844},
                    color_scheme=theme,
                    has_touch=width <= 720,
                    reduced_motion='reduce',
                )
                page = context.new_page()
                page.set_default_timeout(12000)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append(message.text)
                        if message.type == 'error' else None)
                run_reads = []

                def runs(route):
                    assert route.request.method == 'GET'
                    assert route.request.headers.get('authorization') == 'Bearer ' + fixture.TOKEN
                    run_reads.append(route.request.method)
                    route.fulfill(json=response)

                page.route('**/api/admin/automation/runs', runs)
                page.goto(url + '#automation')
                page.locator('#token').fill(fixture.TOKEN)
                page.locator('#connect button').click()
                expect(page.locator('#automationRuns > tr')).to_have_count(100)
                tabs = page.locator('.automation-tabs')
                records = page.locator('#automationRunsTab')
                settings = page.locator('#automationSettingsTab')
                expect(records).to_have_attribute('aria-selected', 'true')
                expect(page.locator('#automationSettingsPanel')).not_to_be_visible()
                fixture.layout(page, 'automation', 'long-runs')

                if width <= 720:
                    for row in page.locator('#automationRuns > tr').all()[:3]:
                        title = row.locator('td').first.bounding_box()
                        action = row.locator('td[data-label="操作"] button').bounding_box()
                        assert action['x'] >= title['x'] + title['width'] - 1, (title, action)
                        assert action['y'] < title['y'] + title['height'], (title, action)
                        assert title['y'] < action['y'] + action['height'], (title, action)
                        assert action['height'] >= 44 and action['width'] >= 44

                if width == 390:
                    for button in page.locator('.toast button').all():
                        if button.is_visible():
                            button.click()
                    page.evaluate('window.scrollTo(0, 0)')
                    page.screenshot(path=str(out / f'chromium-390-{theme}-runs.png'),
                                    full_page=False, caret='initial')

                page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight / 2)')
                page.wait_for_function('() => scrollY > 2000')
                bar = page.locator('.topbar').bounding_box()
                bounds = tabs.bounding_box()
                assert bounds['y'] >= bar['y'] + bar['height'] - 1, (bar, bounds)
                assert bounds['y'] < 100, bounds
                page.evaluate('window.scrollTo(0, 200)')
                bounds = tabs.bounding_box()
                bar = page.locator('.topbar').bounding_box()
                assert bounds['y'] > bar['y'] + bar['height'] + 20, (bar, bounds)
                assert bounds['y'] < 744, bounds

                settings.tap() if width <= 720 else settings.click()
                expect(page.locator('#automationSettingsPanel')).to_be_visible()
                page.locator('#automationJobs article').first.wait_for(state='visible')
                tab_bounds = tabs.bounding_box()
                topbar_bounds = page.locator('.topbar').bounding_box()
                assert tab_bounds['y'] >= topbar_bounds['y'] + topbar_bounds['height'] - 1, (topbar_bounds, tab_bounds)
                assert tab_bounds['y'] < 100, tab_bounds
                assert run_reads == ['GET'], run_reads
                expect(settings).to_have_attribute('aria-selected', 'true')
                fixture.layout(page, 'automation', 'settings-selected')

                if width == 390:
                    page.screenshot(path=str(out / f'chromium-390-{theme}-settings.png'),
                                    full_page=False, caret='initial')

                page.locator('#automationReload').click()
                expect(settings).to_have_attribute('aria-selected', 'true')
                settings.focus()
                page.keyboard.press('Home')
                expect(records).to_be_focused()
                expect(records).to_have_attribute('aria-selected', 'true')
                expect(page.locator('#automationRunsPanel')).to_be_visible()
                assert run_reads == ['GET'], run_reads
                fixture.layout(page, 'automation', 'runs-restored')

                trigger = page.locator('#automationRuns td[data-label="操作"] button').first
                trigger.tap() if width <= 720 else trigger.click()
                expect(page.locator('#runDetail')).to_be_visible()
                expect(page.locator('dialog#runDetailDialog[open]')).to_be_visible()
                page.keyboard.press('Escape')
                expect(page.locator('#runDetailDialog[open]')).to_have_count(0)
                expect(page).to_have_url(url + '#automation')
                matrix.append({
                    'engine': 'chromium',
                    'width': width,
                    'theme': theme,
                    'scenario': 'aligned-actions-sticky-tabs-settings-refresh-keyboard-detail',
                })
                context.close()
        browser.close()
        assert not backend.failures, backend.failures

    assert not errors, errors
    (out / 'tasks-mobile.json').write_text(json.dumps({
        'result': 'passed',
        'matrix': matrix,
        'browser_errors': errors,
        'fixture': '100 synthetic run rows; local backend only; no task or write requests',
    }, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': 'passed', 'scenarios': len(matrix), 'browser_errors': errors}))


if __name__ == '__main__':
    main()
