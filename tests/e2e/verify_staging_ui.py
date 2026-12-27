"""Verify direct calendar access and record actions with synthetic data only."""
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    matrix, errors = [], []
    titles = ['七根心简', '很长的合成作品标题：穿越漫长黑夜之后寻找最后一班列车',
              'UnbrokenLongEnglishTitleWithoutSpacesForMobileWrapping']
    response = {
        'schedule': {'eligible': 49, 'watching': 50, 'delivery': 0, 'series': 50,
                     'discovery': 0, 'pending': 100, 'waiting': 1, 'retired': 0},
        'items': [{'id': index, 'title': titles[index % 3], 'cat': '国产剧集', 'year': 2026,
                   'status': 'pending', 'retry_count': index, 'next_check_at': 1796760000}
                  for index in range(100)],
        'calendar': [{'id': index, 'title': titles[index % 3], 'next_air_date': '2026-12-09',
                      'typical_air_hour': 18, 'season': 1, 'lane': 'watching' if index % 2 == 0 else 'series',
                      'last_issue': 'source_inventory_partial' if index == 0 else None,
                      'retry_at': 2100000000 if index == 0 else 0, 'is_user_watching': index % 2 == 0}
                     for index in range(100)],
    }
    with fixture.serve_fixture() as (url, backend), sync_playwright() as driver:
        for engine in ('chromium', 'webkit'):
            browser_type = getattr(driver, engine)
            options = {'args': ['--no-sandbox']} if engine == 'chromium' else {}
            if engine == 'chromium' and os.environ.get('VOD_BROWSER_EXECUTABLE'):
                options['executable_path'] = os.environ['VOD_BROWSER_EXECUTABLE']
            browser = browser_type.launch(**options)
            widths = (320, 390, 720, 768, 1440) if engine == 'chromium' else (320, 390, 768)
            for width in widths:
                for theme in ('light', 'dark'):
                    context = browser.new_context(viewport={'width': width, 'height': 844},
                                                  color_scheme=theme, has_touch=width <= 720,
                                                  reduced_motion='reduce')
                    page = context.new_page()
                    page.set_default_timeout(12000)
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text)
                            if message.type == 'error' else None)
                    reads = []

                    def staging(route):
                        assert route.request.method == 'GET'
                        assert route.request.headers.get('authorization') == 'Bearer ' + fixture.TOKEN
                        reads.append(route.request.method)
                        route.fulfill(json=response)

                    page.route('**/api/admin/staging', staging)
                    page.goto(url + '#staging')
                    page.locator('#token').fill(fixture.TOKEN)
                    page.locator('#connect button').click()
                    expect(page.locator('#stagingRows > tr')).to_have_count(100)
                    tabs = page.locator('.staging-tabs')
                    pool = page.locator('#stagingPoolTab')
                    calendar = page.locator('#stagingCalendarTab')
                    assert tabs.bounding_box()['y'] < 650
                    expect(pool).to_have_attribute('aria-selected', 'true')
                    expect(page.locator('#stagingCalendarPanel')).not_to_be_visible()
                    for list_id in ('stagingRows', 'calendarRows'):
                        if list_id == 'calendarRows':
                            calendar.tap() if width <= 720 else calendar.click()
                        panel = 'stagingPoolPanel' if list_id == 'stagingRows' else 'stagingCalendarPanel'
                        expect(page.locator('#' + panel)).to_be_visible()
                        fixture.layout(page, 'staging', list_id)
                        if width <= 720:
                            for row in page.locator('#' + list_id + ' > tr').all()[:3]:
                                title = row.locator('td').first.bounding_box()
                                action = row.locator('.disclosure-trigger').bounding_box()
                                assert action['x'] >= title['x'] + title['width'] - 1, (title, action)
                                assert action['y'] < title['y'] + title['height'], (title, action)
                                assert title['y'] < action['y'] + action['height'], (title, action)
                                assert action['height'] >= 44 and action['width'] >= 44
                        trigger = page.locator('#' + list_id + ' .disclosure-trigger').first
                        trigger.tap() if width <= 720 else trigger.click()
                        dialog = page.locator('dialog.cinema-dialog[open]')
                        expect(dialog).to_be_visible()
                        expect(dialog.locator('h2')).to_contain_text(titles[0])
                        if list_id == 'calendarRows':
                            expect(dialog).to_contain_text('分享目录未完整读取')
                            expect(dialog).to_contain_text('失败退避')
                        bounds = dialog.bounding_box()
                        if width <= 720:
                            assert abs(bounds['y'] + bounds['height'] - 844) <= 2, bounds
                        page.keyboard.press('Escape')
                        expect(trigger).to_be_focused()
                        matrix.append({'engine': engine, 'width': width, 'theme': theme,
                                       'scenario': list_id + '-layout-dialog-focus'})
                        # WebKit's screenshot helper injects an inline body{}
                        # stylesheet, which the production CSP correctly blocks.
                        # Capture Chromium and verify WebKit without injecting it.
                        if engine == 'chromium' and width == 390:
                            page.evaluate('window.scrollTo(0, 0)')
                            for close in page.locator('.toast button').all():
                                if close.is_visible():
                                    close.click()
                            page.screenshot(path=str(out / f'{engine}-{width}-{theme}-{list_id}.png'),
                                            animations='allow', caret='initial')

                    # A long list must not force a trip to its end or back to
                    # the page header before the other list can be opened.
                    page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight / 2)')
                    page.wait_for_function('() => scrollY > 2000')
                    bar = page.locator('.topbar').bounding_box()
                    bounds = tabs.bounding_box()
                    assert bounds['y'] >= bar['y'] + bar['height'] - 1, (bar, bounds)
                    assert bounds['y'] < 100, bounds
                    pool.tap() if width <= 720 else pool.click()
                    page.wait_for_function('''() => {
                        const row = document.querySelector('#stagingRows > tr').getBoundingClientRect();
                        const tabs = document.querySelector('.staging-tabs').getBoundingClientRect();
                        return row.top >= tabs.bottom - 1 && row.top < innerHeight;
                    }''')
                    expect(page.locator('#stagingCalendarPanel')).not_to_be_visible()
                    assert reads == ['GET'], reads
                    pool.focus()
                    page.keyboard.press('ArrowRight')
                    expect(calendar).to_be_focused()
                    expect(calendar).to_have_attribute('aria-selected', 'true')
                    page.keyboard.press('Home')
                    expect(pool).to_be_focused()
                    page.keyboard.press('End')
                    expect(calendar).to_be_focused()
                    expect(calendar).to_have_attribute('tabindex', '0')
                    expect(pool).to_have_attribute('tabindex', '-1')
                    page.locator('#refreshStaging').click()
                    expect(page.locator('#refreshStaging')).to_be_enabled()
                    assert reads == ['GET', 'GET'], reads
                    expect(calendar).to_have_attribute('aria-selected', 'true')
                    fixture.layout(page, 'staging', 'switched-refreshed')
                    matrix.append({'engine': engine, 'width': width, 'theme': theme,
                                   'scenario': 'sticky-switch-keyboard-refresh-readonly'})
                    context.close()
            browser.close()
        assert not backend.failures, backend.failures
    assert not errors, errors
    (out / 'staging-ui.json').write_text(json.dumps(
        {'result': 'passed', 'matrix': matrix, 'browser_errors': errors,
         'fixture': '100 staging + 100 calendar records; no production data'},
        ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': 'passed', 'scenarios': len(matrix), 'browser_errors': errors}))


if __name__ == '__main__':
    main()
