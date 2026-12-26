"""Check browser history, search focus and dirty guards with synthetic loopback data."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture
from ui_navigation import navigate, set_theme
from verify_ui_style_fixes import artwork, check_search_field, settle


def check_flow(page, url, out, engine, width, theme):
    errors, writes = [], []

    def inspect_request(request):
        path = urlsplit(request.url).path
        if request.method not in ("GET", "HEAD") and not path.endswith(('/cinema/catalogue', '/session/login')):
            writes.append((request.method, path))

    page.on('request', inspect_request)
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route('**/*', artwork)
    page.set_default_timeout(12000)
    page.goto(url + '#library')
    page.locator('#token').fill(fixture.TOKEN)
    page.locator('#connect button').click()
    expect(page.locator('#cinemaLocalFilter')).to_be_visible()
    set_theme(page, theme)
    sheet = page.locator('#cinemaSearchSheet')
    work = page.locator('#cinemaWork')

    for cycle in range(3):
        page.locator('.search-tool').click()
        metrics = check_search_field(page)
        settle(page)
        if cycle == 0 and os.environ.get('VOD_UI_CAPTURE') == '1':
            page.screenshot(path=str(out / f'{engine}-{width}-{theme}-search.png'), caret='initial')
        quick = page.locator('.search-quick-row').first
        quick.click()
        expect(page.locator('#cinemaEpisodes button').first).to_be_visible()
        settle(page)
        if cycle == 0 and os.environ.get('VOD_UI_CAPTURE') == '1':
            page.screenshot(path=str(out / f'{engine}-{width}-{theme}-detail.png'), caret='initial')
        page.go_back()
        expect(quick).to_be_focused()
        page.go_back()
        expect(sheet).to_be_hidden()
        expect(page.locator('#cinemaLocalFilter')).to_be_visible()

    # Closing a search opened from a detail must leave that work visible.
    page.locator('#cinemaLocalFilter').fill('星际')
    page.locator('#cinemaLibraryTable .cinema-item').first.click()
    expect(work).to_be_visible()
    page.locator('.search-tool').click()
    expect(sheet).to_be_visible()
    page.locator('#cinemaKeyword').fill('测试')
    page.locator('#cinemaSearch button[type=submit]').click()
    expect(page.locator('#cinemaSearchTable .cinema-item').first).to_be_visible()
    page.get_by_role('button', name='关闭搜索').click()
    expect(sheet).to_be_hidden()
    expect(work).to_be_visible()
    page.go_back()
    expect(page.locator('#cinemaLocalFilter')).to_have_value('星际')

    # Cancelling Back keeps the draft. Confirming Back restores the filtered list.
    navigate(page, 'configuration')
    page.locator('#integrationSubscriptionsTrigger').click()
    page.locator('#config-rss_url').fill('https://fixture.invalid/unsaved')
    page.locator('#integrationSubscriptionsClose').click()
    page.go_back()
    expect(page.locator('#confirmDialog')).to_be_visible()
    page.locator('#confirmDialogCancel').click()
    expect(page).to_have_url(url + '#configuration')
    expect(page.locator('#config-rss_url')).to_have_value('https://fixture.invalid/unsaved')
    page.go_back()
    page.locator('#confirmDialogAccept').click()
    expect(page.locator('#cinemaLocalFilter')).to_have_value('星际')
    expect(page.locator('#cinemaLibraryTable .cinema-item').first).to_be_visible()
    assert not errors, errors
    assert not writes, writes
    return metrics


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    results = []
    with fixture.serve_fixture() as (url, backend), sync_playwright() as pw:
        for engine in ['webkit', 'chromium']:
            browser = getattr(pw, engine).launch()
            for width, theme in [(430, 'dark'), (430, 'light'), (1440, 'dark')]:
                options = pw.devices['iPhone 15 Pro Max'] if width == 430 else {}
                options = {**options, "viewport": {"width": width, "height": 780 if width == 430 else 950}}
                options.pop('default_browser_type', None)
                context = browser.new_context(**options, locale='zh-CN', reduced_motion='reduce')
                try:
                    metrics = check_flow(context.new_page(), url, out, engine, width, theme)
                    row = dict(engine=engine, width=width, theme=theme, metrics=metrics, cycles=3, passed=True)
                    results.append(row)
                    print(json.dumps(row), flush=True)
                finally:
                    context.close()
            browser.close()
        assert not backend.failures, backend.failures
    (out / 'cinema-history.json').write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
