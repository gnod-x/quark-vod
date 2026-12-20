"""Exercise read-only ownership and replacement dialogs against a synthetic backend."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    errors, calls = [], []
    with fixture.serve_fixture() as (url, backend), sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE'), args=['--no-sandbox']
        )
        for width in (320, 390, 1440):
            for theme in ('light', 'dark'):
                context = browser.new_context(
                    viewport={'width': width, 'height': 844},
                    color_scheme=theme,
                    has_touch=width < 720,
                    reduced_motion='reduce',
                )
                page = context.new_page()
                page.set_default_timeout(9000)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
                page.on('request', lambda req: calls.append(req.method) if '/api/admin/lifecycle' in req.url else None)
                page.goto(url + '#lifecycle')
                page.locator('#token').fill(fixture.TOKEN)
                page.locator('#connect button').click()
                expect(page.locator('#expiryRows > tr')).to_have_count(80)
                expect(page.locator('.lifecycle-page')).to_contain_text('100 GiB')
                for key, message in (
                    ('registrationProtection', '缺少归属记录'),
                    ('unresolvedSaves', '后继任务 #91'),
                ):
                    trigger = page.locator(f'#{key}Trigger')
                    trigger.click()
                    dialog = page.locator(f'#{key}Dialog[open]')
                    expect(dialog).to_be_visible()
                    expect(dialog).to_contain_text(message)
                    fixture.layout(page, 'lifecycle', key)
                    if (width, theme) in ((320, 'dark'), (1440, 'light')):
                        page.screenshot(path=str(out / f'{width}-{key}.png'), caret='initial')
                    page.keyboard.press('Escape')
                    expect(trigger).to_be_focused()
                context.close()
        browser.close()
        assert not backend.failures, backend.failures
    assert calls == ['GET'] * 6, calls
    assert not errors, errors
    print('PASS 12 lifecycle dialog checks including protected records, successor, focus and no writes')


if __name__ == '__main__':
    main()
