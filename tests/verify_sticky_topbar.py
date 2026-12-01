"""Exercise sticky navigation against compiled assets and synthetic API data."""
import json
import os

from playwright.sync_api import sync_playwright

from verify_webui_refactor import OUT, TOKEN, install_fixture, navigate


def settle_scroll(page, position):
    page.evaluate("position => window.scrollTo(0, position)", position)
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def geometry(page):
    return page.evaluate("""() => {
        const header = document.querySelector('.topbar').getBoundingClientRect();
        const rail = document.querySelector('#workspaceRail').getBoundingClientRect();
        const desktopNav = document.querySelector('.desktop-navigation');
        const navigation = document.querySelector('#workbenchNav');
        const first = navigation.querySelector('button').getBoundingClientRect();
        const desktop = innerWidth > 900;
        return {
            scroll: scrollY, headerTop: header.top, headerBottom: header.bottom,
            railTop: rail.top, firstNavTop: first.top,
            firstNavBottom: first.bottom,
            desktopNavigationVisible: Boolean(desktopNav && getComputedStyle(desktopNav).display !== 'none'),
            navigationInTopbar: Boolean(desktopNav && desktopNav.contains(navigation)),
            navigationGroupCount: navigation.querySelectorAll('.rail-group').length,
            railDisplay: getComputedStyle(document.querySelector('#workspaceRail')).display,
            desktop,
            overflow: document.documentElement.scrollWidth > innerWidth + 1,
        };
    }""")


def click_in_viewport(page, selector, touch):
    bounds = page.locator(selector).bounding_box()
    assert bounds
    x, y = bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2
    if touch:
        page.touchscreen.tap(x, y)
    else:
        page.mouse.click(x, y)


def main():
    results, errors, unexpected, calls = [], [], [], []
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE', '/usr/bin/chromium'),
            headless=True, args=['--no-sandbox'],
        )
        for width in (1440, 1024, 901, 900, 820, 720, 390, 320):
            for touch in (False, True):
                for theme in ('light', 'dark'):
                    context = browser.new_context(
                        viewport={'width': width, 'height': 844}, has_touch=touch,
                        color_scheme=theme, reduced_motion='reduce',
                    )
                    page = context.new_page()
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    install_fixture(page, {}, calls, unexpected)
                    page.goto('http://fixture.test/services/vod/admin#configuration')
                    page.locator('#token').fill(TOKEN)
                    page.locator('#connect button').click()
                    page.locator('#workspace').wait_for()
                    page.wait_for_function("!document.getElementById('configurationFields').disabled")
                    maximum = page.evaluate('document.documentElement.scrollHeight - innerHeight')
                    assert maximum > 200, (width, 'fixture must exercise real document scrolling')
                    samples = []
                    for position in (0, 240, maximum / 2, maximum):
                        settle_scroll(page, position)
                        state = geometry(page)
                        assert abs(state['headerTop']) < 1, (width, touch, theme, state)
                        assert not state['overflow'], (width, touch, theme, state)
                        if width > 900:
                            assert state['desktopNavigationVisible'], (width, touch, theme, state)
                            assert state['navigationInTopbar'], (width, touch, theme, state)
                            assert state['navigationGroupCount'] == 5, (width, touch, theme, state)
                            assert state['railDisplay'] == 'none', (width, touch, theme, state)
                            assert state['firstNavTop'] >= state['headerTop'] - 1, (width, touch, theme, state)
                            assert state['firstNavBottom'] <= state['headerBottom'] + 1, (width, touch, theme, state)
                        else:
                            assert not state['desktopNavigationVisible'], (width, touch, theme, state)
                            assert state['navigationGroupCount'] == 5, (width, touch, theme, state)
                            assert state['railDisplay'] != 'none', (width, touch, theme, state)
                        samples.append(state)

                    settle_scroll(page, 240)
                    if (width, touch, theme) in ((1440, False, 'dark'), (390, True, 'light')):
                        page.screenshot(path=str(OUT / f'sticky-{width}-{theme}.png'))
                    if width <= 900:
                        before = page.evaluate('scrollY')
                        click_in_viewport(page, '#mobileNavToggle', touch)
                        page.wait_for_function("document.getElementById('mobileNavToggle').getAttribute('aria-expanded') === 'true'")
                        assert page.locator('.topbar').evaluate('element => element.inert')
                        assert page.evaluate("document.elementFromPoint(20, 20).closest('#workspaceRail') !== null")
                        during = page.evaluate('scrollY')
                        page.keyboard.press('Escape')
                        page.locator('#workspaceRail').wait_for(state='hidden')
                        after = page.evaluate('scrollY')
                        assert abs(after - before) < 1, (width, touch, theme, 'drawer scroll', before, during, after)
                        assert page.locator('#mobileNavToggle').evaluate('element => element === document.activeElement')

                    page.locator('#config-rss_url').fill('https://example.invalid/sticky-dirty')
                    if width <= 900:
                        click_in_viewport(page, '#mobileNavToggle', touch)
                    page.locator('[data-group="cinema"]').click()
                    page.locator('#confirmDialog').wait_for()
                    assert page.locator('#confirmDialogCancel').evaluate('element => element === document.activeElement')
                    assert page.locator('#confirmDialog').evaluate("""element => {
                        const bounds = element.getBoundingClientRect();
                        return element.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2));
                    }""")
                    page.keyboard.press('Escape')
                    page.locator('#confirmDialog').wait_for(state='hidden')
                    if width <= 900:
                        page.keyboard.press('Escape')
                    assert page.locator('#config-rss_url').input_value().endswith('/sticky-dirty')
                    assert page.evaluate('localStorage.length + sessionStorage.length') == 0
                    assert not errors, errors
                    assert not unexpected, unexpected
                    results.append({'width': width, 'touch': touch, 'theme': theme, 'samples': samples})
                    context.close()
        browser.close()
    report = {
        'result': 'passed', 'cases': len(results), 'results': results,
        'page_errors': errors, 'unexpected_endpoints': unexpected,
        'checks': ['header-visible-through-document-scroll', 'desktop-navigation-contained-in-sticky-header',
                   'five-group-navigation-switches-at-drawer-breakpoint',
                   'drawer-layer-focus-and-scroll-preserved', 'native-dialog-above-header',
                   'no-horizontal-overflow', 'no-browser-storage'],
    }
    (OUT / 'sticky-topbar.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': 'passed', 'cases': len(results), 'checks': report['checks']}))


if __name__ == '__main__':
    main()
