"""Modern, unboxed comfort contracts (legacy executable name retained).

Use the local synthetic HTTP fixture and real Chromium. This verifies readable
spacing and accessible disclosures, without old density comparisons or captures.
"""
import json
import os

from playwright.sync_api import sync_playwright
from verify_ui_phase2 import (
    OUT, POSTER, ROUTES, TOKEN, expand_cinema, layout, navigate, serve_fixture,
)


def prepare(page, route):
    navigate(page, route)
    if route == 'cinema':
        expand_cinema(page)
    elif route == 'automation':
        page.wait_for_function("() => document.querySelectorAll('#automationJobs article').length === 4")
    elif route == 'sources':
        page.wait_for_function("() => document.querySelectorAll('#sourceList > details').length === 5")
    elif route == 'enhance':
        page.wait_for_function("() => document.querySelectorAll('#featureList button').length === 28")
    elif route == 'configuration':
        page.wait_for_function("() => !document.querySelector('#configurationFields').disabled")
    elif route == 'overview':
        page.locator('#quota').click()
        page.locator('#quotaProgress svg').wait_for()
    page.evaluate('() => document.fonts.ready')


def measure(page):
    return page.evaluate('''() => {
      const visible = node => node.checkVisibility({checkVisibilityCSS: true}) && !node.closest('[inert]');
      const borders = node => {
        const style = getComputedStyle(node);
        return ['Top', 'Right', 'Bottom', 'Left'].map(side => Number.parseFloat(style['border' + side + 'Width']));
      };
      const appearance = node => {
        const style = getComputedStyle(node);
        return {borders: borders(node), shadow: style.boxShadow, background: style.backgroundColor};
      };
      const rows = selector => [...document.querySelectorAll(selector)].map(node => ({
        height: node.getBoundingClientRect().height,
        horizontalBorders: [borders(node)[1], borders(node)[3]],
      }));
      const contentStyle = getComputedStyle(document.querySelector('.workspace-content'));
      const metrics = [...document.querySelectorAll('.panel .metrics-strip')].filter(visible).map(strip => ({
        ...appearance(strip),
        items: [...strip.children].map(node => ({
          ...appearance(node),
          figures: [...node.querySelectorAll('dd')].map(figure => ({
            text: figure.textContent.trim(),
            fontSize: Number.parseFloat(getComputedStyle(figure).fontSize),
            fontWeight: Number.parseFloat(getComputedStyle(figure).fontWeight),
            numeric: getComputedStyle(figure).fontVariantNumeric,
            textual: figure.classList.contains('kpi-text'),
          })),
        })),
      }));
      return {
        contentPadding: [contentStyle.paddingLeft, contentStyle.paddingRight, contentStyle.paddingTop].map(Number.parseFloat),
        metrics,
        outlinedSecondary: [...document.querySelectorAll('button.button-secondary, a.button-secondary')]
          .filter(visible).filter(node => borders(node).some(width => width > 0)).map(node => node.id || node.textContent.trim()),
        transfers: rows('#transfers > tr'),
        candidates: [...document.querySelectorAll('#cinemaSources .cinema-source')].map(node => ({
          height: node.getBoundingClientRect().height,
          cellPadding: [...node.cells].map(cell => Number.parseFloat(getComputedStyle(cell).paddingTop)),
        })),
        nodes: rows('#sourceList > details:not([open]) > summary'),
        plans: rows('#automationJobs > article'),
        adapterCollapsed: !document.querySelector('#spiderCapabilitiesStatus')?.open,
        transferDetails: [...document.querySelectorAll('#transfers .transfer-details')].map(detail => ({
          open: detail.open,
          fields: [...detail.querySelectorAll('dt')].map(node => node.textContent.trim()),
        })),
        mobileTransfers: [...document.querySelectorAll('#transfers > tr')].map(record => ({
          title: record.querySelector('.transfer-identity > strong')?.textContent.trim(),
          metadata: record.querySelector('.transfer-meta')?.textContent.trim(),
          actions: record.querySelector('.row-actions')?.getBoundingClientRect().height,
          visibleCells: [...record.cells].filter(visible).length,
          fieldLabels: [...record.cells].filter(visible).map(cell => {
            const before = getComputedStyle(cell, '::before');
            return {
              content: before.content, display: before.display,
              visibility: before.visibility, opacity: before.opacity,
              width: before.width, height: before.height,
              rendered: before.display !== 'none' && before.visibility === 'visible'
                && Number.parseFloat(before.opacity) > 0
                && before.width !== '0px' && before.height !== '0px',
            };
          }),
        })),
      };
    }''')


def assert_comfort(page, width, route, row):
    if width > 960:
        assert all(20 <= value <= 24 for value in row['contentPadding']), (route, row['contentPadding'])
        assert page.locator('.subtabs').is_hidden(), route
    else:
        assert page.locator('.subtabs').is_visible(), route
    assert not row['outlinedSecondary'], (route, row['outlinedSecondary'])
    for strip in row['metrics']:
        assert strip['borders'] == [0, 0, 0, 0] and strip['shadow'] == 'none', (route, strip)
        for item in strip['items']:
            assert item['borders'] == [0, 0, 0, 0] and item['shadow'] == 'none', (route, item)
            for figure in item['figures']:
                assert (18 <= figure['fontSize'] <= 24 if figure['textual'] else figure['fontSize'] == 24), (route, figure)
                assert figure['fontWeight'] >= 600 and 'tabular-nums' in figure['numeric'], (route, figure)
    if route == 'sources':
        assert len(row['nodes']) == 5 and row['adapterCollapsed'], row
        if width > 960:
            assert all(56 <= node['height'] <= 72 for node in row['nodes']), row['nodes']
        assert all(node['horizontalBorders'] == [0, 0] for node in row['nodes']), row['nodes']
    if route == 'cinema':
        assert len(row['candidates']) == 3, row['candidates']
        if width > 960:
            assert all(56 <= candidate['height'] <= 112 for candidate in row['candidates']), row['candidates']
            assert all(min(candidate['cellPadding']) >= 12 for candidate in row['candidates']), row['candidates']
        else:
            assert all(100 <= candidate['height'] <= 180 for candidate in row['candidates']), row['candidates']
    if route == 'transfers':
        assert len(row['transfers']) == len(row['transferDetails']) == 4, row
        fields = {'任务 ID', '完整片名', '季集与版本', '文件大小', '更新时间', '保护'}
        assert all(not detail['open'] and fields <= set(detail['fields']) for detail in row['transferDetails']), row['transferDetails']
        if width <= 720:
            assert sum(record['height'] for record in row['transfers']) <= 640, row['transfers']
            for record in row['mobileTransfers']:
                assert record['title'] and record['metadata'] and record['actions'] >= 44, record
                assert record['visibleCells'] == 3, record
                assert all(not label['rendered'] or label['content'] in ('none', 'normal', '""')
                           for label in record['fieldLabels']), record
        # Expanded metadata keeps complete identity and the security, overflow
        # and target-size contracts enforced by the main browser matrix.
        detail = page.locator('#transfers .transfer-details').first
        detail.locator('summary').click()
        assert detail.get_attribute('open') is not None
        assert detail.locator('dd').first.inner_text() == '#1'
        layout(page, route, 'metadata-expanded')
        detail.locator('summary').click()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    results, page_errors, console_errors, http_errors = [], [], [], []
    with serve_fixture() as (url, fixture), sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE', '/usr/bin/chromium'),
            headless=True, args=['--no-sandbox'],
        )
        for width in (1440, 1024, 390, 320):
            for theme in ('light', 'dark'):
                context = browser.new_context(
                    viewport={'width': width, 'height': 900 if width > 720 else 844},
                    color_scheme=theme, reduced_motion='reduce',
                )
                page = context.new_page()
                page.on('pageerror', lambda error: page_errors.append(str(error)))
                page.on('console', lambda message: console_errors.append(message.text) if message.type == 'error' else None)
                page.on('response', lambda response: http_errors.append({'url': response.url, 'status': response.status}) if response.status >= 400 else None)
                page.route('https://image.tmdb.org/**', lambda route: route.fulfill(body=POSTER, content_type='image/svg+xml'))
                page.goto(url + '#cinema')
                page.locator('#token').fill(TOKEN)
                page.locator('#connect button').click()
                page.locator('#workspace').wait_for(state='visible')
                for route in ROUTES:
                    prepare(page, route)
                    layout(page, route)
                    row = {'width': width, 'theme': theme, 'route': route, **measure(page)}
                    assert_comfort(page, width, route, row)
                    results.append(row)
                context.close()
        browser.close()
        assert not fixture.failures, fixture.failures
    assert not page_errors and not console_errors and not http_errors, (page_errors, console_errors, http_errors)
    report = {
        'result': 'passed', 'fixture': 'local synthetic data; no production mutations',
        'measurements': results, 'page_errors': page_errors,
        'console_errors': console_errors, 'http_errors': http_errors,
    }
    (OUT / 'media-comfort.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': 'passed', 'measurements': len(results),
                      'checks': 'unboxed-24px-metrics,20-24px-desktop-padding,comfortable-rows,mobile-three-line-transfers,full-metadata-disclosure,original-security-layout'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
