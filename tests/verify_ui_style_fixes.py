"""Cinema layout, touch targets, theme contrast and search regressions.

Uses the production CSP/assets with loopback synthetic data and local artwork.
Default: Chromium/WebKit x 320/390/768/1440 x light/dark, including search
failure/retry, nested raw inspection, hero state, sticky surfaces and focus.
VOD_UI_EVIDENCE selects an external evidence directory; VOD_UI_CAPTURE=1
saves a small set of screenshots. Engine/width overrides are for debugging;
VOD_UI_FINE_POINTER=1 checks desktop pointer behavior at narrow breakpoints.
"""
import json
import os
from pathlib import Path
import re

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture
from ui_media_fixture import catalogue, poster_svg
from ui_navigation import cinema_section


OUT = Path(os.environ.get('VOD_UI_EVIDENCE', '/tmp/ai-work/quark-ui-style-fixes'))
LAYOUT_CHECKS = Path(__file__).with_name('mobile_layout_checks.js').read_text()


def artwork(route):
    url = route.request.url
    if url.startswith('https://image.tmdb.org/'):
        route.fulfill(body=poster_svg(url), content_type='image/svg+xml')
    elif url.startswith(('http://127.0.0.1:', 'blob:http://127.0.0.1:')):
        route.continue_()
    else:
        route.abort()


def settle(page):
    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')


def style(page, selector):
    return page.locator(selector).evaluate('''e => {
      const c = getComputedStyle(e), r = e.getBoundingClientRect();
      return {x:r.x, y:r.y, width:r.width, height:r.height, bottom:r.bottom,
        background:c.backgroundColor, color:c.color, position:c.position,
        columns:c.gridTemplateColumns, padding:c.padding};
    }''')


def contrast(foreground, background):
    def luminance(css):
        parts = css[css.index('(') + 1:css.index(')')].replace(',', ' ').split()
        linear = []
        for part in parts[:3]:
            value = float(part) / 255
            linear.append(value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4)
        return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))
    first, second = sorted((luminance(foreground), luminance(background)))
    return (second + .05) / (first + .05)


def go(page, tab):
    page.evaluate('(tab) => { location.hash = "#" + tab; }', tab)
    page.locator('#panel-' + tab).wait_for()
    page.evaluate('() => scrollTo(0, 0)')


def targets(page, selector, minimum=44):
    sizes = page.locator(selector).evaluate_all('''items => items.map(e => {
      const r = e.getBoundingClientRect();
      return {text:e.textContent, width:r.width, height:r.height};
    })''')
    assert sizes and all(row['height'] >= minimum - .1 and row['width'] >= minimum - .1 for row in sizes), sizes
    return sizes


def sticky(page, selector, *, scroll=570):
    page.evaluate('(y) => scrollTo(0, y)', scroll)
    settle(page)
    result = style(page, selector)
    assert result['position'] == 'sticky', result
    assert result['background'].startswith('rgb('), result
    expected = page.locator('.topbar').evaluate('e => e.getBoundingClientRect().bottom')
    assert abs(result['y'] - expected) < 1.1, (selector, result, expected)
    hit = page.locator(selector).evaluate('''e => {
      const b = e.querySelector('button, input');
      const r = b.getBoundingClientRect();
      return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }''')
    assert hit, (selector, result)
    return result


def focus_inside(page, selector):
    expect(page.locator(selector)).to_contain_text('全部功能' if selector == '#launcherPanel' else '功能导航')
    page.wait_for_function('(s) => document.querySelector(s).contains(document.activeElement)', arg=selector)
    for key in ['Tab'] * 30 + ['Shift+Tab'] * 30:
        page.keyboard.press(key)
        assert page.locator(selector).evaluate('e => e.contains(document.activeElement)'), key


def check_search_field(page):
    field = page.locator('#cinemaKeyword')
    expect(field).to_be_focused()
    field.evaluate('e => Promise.all(e.closest("dialog").getAnimations().map(a => a.finished))')
    expect(page.locator('.cinema-search-field')).to_have_css('outline-width', '2px')
    expect(field).to_be_focused()
    metrics = field.evaluate('''input => {
      const box = input.closest('label'), icon = box.querySelector('svg');
      const button = input.form.querySelector('button[type=submit]');
      const css = getComputedStyle(box), inner = getComputedStyle(input);
      const row = box.getBoundingClientRect(), submit = button.getBoundingClientRect();
      const center = e => { const r = e.getBoundingClientRect(); return r.y + r.height / 2 };
      return {
        border: css.borderTopWidth, outline: css.outlineWidth, offset: css.outlineOffset,
        inputShadow: inner.boxShadow, inputOutline: inner.outlineStyle, inputBorder: inner.borderTopWidth,
        gap: submit.left - row.right, height: row.height, buttonHeight: submit.height,
        iconOffset: center(icon) - center(input), textSize: inner.fontSize
      };
    }''')
    assert metrics['border'] == '0px' and metrics['outline'] == '2px' and metrics['offset'] == '-2px', metrics
    assert metrics['inputShadow'] == metrics['inputOutline'] == 'none' and metrics['inputBorder'] == '0px', metrics
    assert metrics['gap'] >= 8 and metrics['height'] == metrics['buttonHeight'] >= 44, metrics
    assert abs(metrics['iconOffset']) < 1 and metrics['textSize'] == '16px', metrics
    return metrics


def check_history(page):
    sheet = page.locator('#cinemaSearchSheet')
    work = page.locator('#cinemaWork')
    poster = page.locator('#cinemaSearchTable .cinema-item').last
    poster.scroll_into_view_if_needed()
    scroll = sheet.evaluate('e => e.scrollTop')
    poster.click()
    expect(work).to_be_visible()
    expect(sheet).to_be_hidden()
    expect(page.locator('#cinemaBackToLibrary, .cinema-detail-toolbar')).to_have_count(0)
    page.go_back()
    expect(sheet).to_be_visible()
    expect(poster).to_be_focused()
    expect(page.locator('#cinemaKeyword')).to_have_value('样式回归合成查询')
    assert abs(sheet.evaluate('e => e.scrollTop') - scroll) < 2
    assert page.evaluate("() => !JSON.stringify(history.state).includes('样式回归合成查询')")
    page.go_forward()
    expect(work).to_be_visible()
    expect(sheet).to_be_hidden()
    page.go_back()
    expect(poster).to_be_focused()
    page.go_back()
    expect(sheet).to_be_hidden()
    expect(page.locator('.cinema-hero')).to_be_visible()
    page.go_forward()
    expect(poster).to_be_focused()
    page.get_by_role('button', name='关闭搜索').click()
    expect(sheet).to_be_hidden()
    for section in ('library', 'discover', 'following'):
        cinema_section(page, section)
        if section == 'following':
            trigger = page.locator('#cinemaLibraryTable').get_by_role('button', name='查看季集').last
        else:
            page.locator('#cinemaTab-tv').click()
            page.locator('#cinemaLocalFilter').fill('星')
            page.get_by_label('排序方式').select_option('title')
            trigger = page.locator('#cinemaLibraryTable .cinema-item').first
        trigger.click()
        expect(work).to_be_visible()
        page.go_back()
        expect(work).to_be_hidden()
        expect(trigger).to_be_focused()
        if section != 'following':
            expect(page.locator('#cinemaTab-tv')).to_have_attribute('aria-selected', 'true')
            expect(page.locator('#cinemaLocalFilter')).to_have_value('星')
            expect(page.get_by_label('排序方式')).to_have_value('title')
    cinema_section(page, 'today')
    page.locator('.search-tool').click()
    expect(sheet).to_be_visible()
    expect(page.locator('#cinemaSearchTable .cinema-item').last).to_be_visible()


def check_cinema_home(page, width, output):
    page.locator('.cinema-hero .button-primary').wait_for()
    page.locator('#cinemaLibraryTable .cinema-item').first.wait_for()
    page.evaluate('() => document.fonts.ready.then(() => true)')
    home = page.evaluate("""() => {
      const cards = [...document.querySelectorAll('#cinemaLibraryTable .cinema-item')];
      const actions = [...document.querySelectorAll('.cinema-hero-actions button')];
      return {
        actionCenters: actions.map(button => {
          const box = button.getBoundingClientRect();
          return box.top + box.height / 2;
        }),
        badMetadata: cards.filter(card => {
          const meta = card.querySelector('.cinema-item-meta').innerText;
          const visual = card.querySelector('.cinema-tile-visual').innerText;
          return !meta.includes(' · ') || meta.split(' · ').some(part => visual.includes(part));
        }).length,
        firstRowBottom: cards[0].getBoundingClientRect().bottom
      };
    }""")
    output['home'] = home
    centers = home['actionCenters']
    assert len(centers) == 3 and max(centers) - min(centers) <= 1, home
    assert not home['badMetadata'], home
    expect(page.locator('#cinemaRefresh')).to_have_accessible_name('刷新片库')
    targets(page, '.cinema-hero-actions button')
    if width == 1440:
        assert home['firstRowBottom'] <= page.viewport_size['height'], home
    if width <= 730:
        current = style(page, '.mobile-bottom button[aria-current="page"]')
        output['bottom_contrast'] = contrast(current['color'], style(page, 'body')['background'])
        assert output['bottom_contrast'] >= 4.5, current


def check_thumbnail(page):
    letters = page.locator('.search-quick-row .record-thumb .cinema-cover-letter')
    letters.first.wait_for()
    offsets = letters.evaluate_all("""letters => letters.map(el => {
      const box = el.getBoundingClientRect();
      const frame = el.closest('.record-thumb').getBoundingClientRect();
      return [box.top - frame.top, frame.bottom - box.bottom];
    })""")
    assert offsets and all(min(top, bottom) >= 0 and abs(top - bottom) <= 1 for top, bottom in offsets), offsets
    return offsets


def check(page, width, theme, engine, output):
    check_cinema_home(page, width, output)
    minimum = page.evaluate("() => innerWidth <= 730 || matchMedia('(pointer: coarse)').matches ? 44 : 36")
    # UI-04/05: names survive hidden labels; the header follows actual hero.
    expect(page.locator('.admin-tool')).to_have_accessible_name('管理')
    expect(page.locator('.topbar')).to_have_class(re.compile(r'.*\bover-hero\b.*'))
    if width > 730:
        page.locator('#themeToggle').hover()
        page.locator('#themeToggle').evaluate('e => Promise.all(e.getAnimations().map(a => a.finished))')
        hover = style(page, '#themeToggle')
        assert hover['background'] == 'rgba(247, 248, 251, 0.12)', hover
        assert hover['color'] == 'rgb(247, 248, 251)', hover
        output['hero_theme_hover'] = hover
        if os.environ.get('VOD_UI_CAPTURE') == '1' and engine == 'chromium' and width == 1440 and theme == 'light':
            page.screenshot(path=str(OUT / '1440-light-hero-theme-hover.png'), scale='css')
        page.mouse.move(0, 0)
    page.locator('.cinema-hero .button-primary').click()
    page.locator('#cinemaEpisodes [aria-pressed=true]').wait_for()
    page.wait_for_function("() => !document.querySelector('.topbar').classList.contains('over-hero')")
    selected = style(page, '#cinemaEpisodes [aria-pressed=true]')
    if width <= 730:
        smart, sources = (style(page, selector) for selector in ('#cinemaSmart', '#cinemaSourcesButton'))
        assert smart['y'] >= style(page, '#cinemaPoster')['bottom'], smart
        assert abs(smart['y'] - sources['y']) <= 1, (smart, sources)
        targets(page, '#cinemaSmart, #cinemaSourcesButton')
    output['episode_contrast'] = contrast(selected['color'], selected['background'])
    assert output['episode_contrast'] >= 4.5, selected
    page.locator('#cinemaSmart').click()
    page.locator('#cinemaPreview').wait_for()
    output['dock_close_target'] = targets(page, '.dock-close', minimum)
    page.go_back()
    page.wait_for_function("() => document.querySelector('.topbar').classList.contains('over-hero')")
    if width <= 960:
        page.locator('#mobileNavToggle').click()
        assert page.locator('main').evaluate('e => e.inert')
        rail = page.locator('#workspaceRail')
        rail_layout = rail.evaluate('''e => ({direction:getComputedStyle(e).flexDirection,
          overflow:getComputedStyle(e).overflowY})''')
        assert rail_layout == {'direction': 'column', 'overflow': 'auto'}, rail_layout
        focus_inside(page, '#workspaceRail')
        page.locator('#mobileNavClose').click()
        expect(page.locator('#mobileNavToggle')).to_be_focused()
        output['cinema_navigation_focus'] = True

    # UI-03: all three search modes own loading/error/empty feedback.
    page.locator('.search-tool').click()
    output['search_field'] = check_search_field(page)
    output['thumbnail_room'] = check_thumbnail(page)
    page.locator('#cinemaKeyword').fill('样式回归合成查询')
    failures = {'enabled': True}
    rows = catalogue()
    rows[1].update(poster='', title='寻找最后一封来信的漫长旅程与未完成的合成故事')

    def search_response(route):
        if failures['enabled']:
            return route.fulfill(status=503, json={'detail': 'synthetic_service_unavailable'})
        return route.fulfill(json={'code': 0, 'data': rows})

    page.route('**/api/admin/cinema/search?*', search_response)
    page.route('**/api/admin/cinema/raw-search?*', search_response)
    recovery = []

    def search_error(selector):
        page.locator(selector).click()
        expect(page.locator('#cinemaSearchSheet #cinemaSearchMessage .error')).to_be_visible()
        expect(page.locator('#cinemaKeyword')).to_have_value('样式回归合成查询')
        assert not page.locator('.search-quick-list').count()
        assert page.locator('#cinemaSearchSheet').evaluate("e => e.matches(':modal')")

    def reopen_search():
        page.locator('.search-tool').click()
        page.wait_for_function("() => document.querySelector('#cinemaSearchSheet').matches(':modal')")

    def expect_reset(heading):
        expect(page.locator('#cinemaSearchMessage')).to_be_hidden()
        expect(page.locator('.search-sheet-results h3')).to_have_text(heading)
        expect(page.locator('#cinemaSearch button[type=submit]')).to_be_enabled()
        assert not page.locator('#cinemaSearchTable, #cinemaRawResults, #cinemaCorrectionNotice').count()

    for selector in ['#cinemaSearch button[type=submit]', '#cinemaSmartSearch', '#cinemaRawSearch']:
        search_error(selector)
        page.locator('#cinemaKeyword').fill('星际')
        expect_reset('站内匹配作品')
        expect(page.locator('.search-quick-row').first).to_be_visible()
        page.locator('#cinemaKeyword').fill('样式回归合成查询')
        search_error(selector)
        page.locator('#cinemaKeyword').fill('')
        expect_reset('最近片目')
        expect(page.locator('.search-quick-row').first).to_be_visible()
        expect(page.locator('#cinemaClearSearch')).to_have_count(0)
        page.locator('#cinemaKeyword').fill('样式回归合成查询')
        search_error(selector)
        page.keyboard.press('Escape')
        expect(page.locator('#cinemaSearchSheet')).not_to_be_visible()
        reopen_search()
        expect_reset('站内匹配作品')
        expect(page.locator('#cinemaKeyword')).to_have_value('样式回归合成查询')
        search_error(selector)
        page.keyboard.press('Escape')
        page.locator('#cinemaRefresh').click()
        expect(page.locator('#cinemaRefresh')).to_be_enabled()
        expect(page.locator('#cinemaSearchMessage')).to_be_hidden()
        reopen_search()
        expect_reset('站内匹配作品')
        search_error(selector)
        page.locator('#cinemaClearSearch').click()
        expect(page.locator('#cinemaSearchSheet')).not_to_be_visible()
        reopen_search()
        expect_reset('最近片目')
        expect(page.locator('#cinemaKeyword')).to_have_value('')
        page.locator('#cinemaKeyword').fill('样式回归合成查询')
        recovery.append(selector)
    output['search_error_recovery'] = recovery
    output['error_inside_sheet'] = True
    failures['enabled'] = False
    page.locator('#cinemaSearch button[type=submit]').click()
    page.locator('#cinemaSearchTable .cinema-item').first.wait_for()
    expect(page.locator('#cinemaSearchMessage')).to_be_hidden()
    expect(page.locator('#cinemaSearchSheet h3')).to_have_text(f'搜索结果（{len(rows)}）')
    page.mouse.move(0, 0)
    page.locator('#cinemaSearchTable .cinema-poster-visual').evaluate_all('''items => Promise.all(
      items.flatMap(e => e.getAnimations()).map(a => a.finished.catch(() => {})))''')
    settle(page)

    # UI-07: sheet width, rather than viewport, chooses grid density.
    grid = style(page, '#cinemaSearchTable')
    assert len(grid['columns'].split()) == (3 if grid['width'] >= 440 else 2), grid
    poster_issues = page.evaluate(LAYOUT_CHECKS)
    assert not poster_issues, poster_issues
    output['search_grid'] = grid
    if os.environ.get('VOD_UI_CAPTURE') == '1' and engine == 'chromium' and width in (390, 1440) and theme == 'light':
        page.screenshot(path=str(OUT / f'{width}-light-search.png'), scale='css', caret='initial')

    check_history(page)
    output['cinema_history'] = True

    # UI-06: a nested raw-inspection dialog keeps its component width/padding.
    page.route('**/api/admin/cinema/raw-search?*', lambda route: route.fulfill(json={
        'code': 0, 'items': [{'name': '合成分享', 'share_url': 'https://pan.quark.cn/s/synthetic-style',
                             'token': 'synthetic-style-source'}]}))
    page.route('**/api/admin/cinema/raw-files', lambda route: route.fulfill(json={
        'code': 0, 'state': 'matched', 'tree': [{'dir': '合成目录', 'files': [
            {'relative_path': f'合成目录/样例.S01E{index:02}.mkv', 'name': f'样例.S01E{index:02}.mkv',
             'size': 1073741824, 'matched': True} for index in range(1, 17)]}]}))
    page.locator('#cinemaRawSearch').click()
    raw_trigger = page.locator('#cinemaRawTable').get_by_role('button', name='检查网盘分享包内文件')
    raw_trigger.click()
    page.locator('#cinemaRawFiles[open]').wait_for()
    raw = style(page, '#cinemaRawFiles')
    assert raw['width'] <= min(width, 760) + 1, raw
    assert raw['padding'] == '0px', raw
    output['raw_dialog'] = raw
    page.keyboard.press('Escape')
    page.locator('#cinemaRawFiles').wait_for(state='detached')
    expect(raw_trigger).to_be_focused()
    page.keyboard.press('Escape')

    # UI-08/09: category/transfer targets and sticky position, using long data.
    if width <= 730:
        page.locator('.mobile-bottom').get_by_role('button', name='片库', exact=True).click()
    else:
        page.locator('.cinema-nav').get_by_role('button', name='片库', exact=True).click()
    output['category_targets'] = targets(page, '.cinema-library-tabs button', minimum)
    output['menu_target'] = targets(page, '#mobileNavToggle', minimum)
    output['library_filter'] = sticky(page, '#cinemaBrowseControls', scroll=230)
    if width > 730:
        page.locator('#themeToggle').hover()
        page.locator('#themeToggle').evaluate('e => Promise.all(e.getAnimations().map(a => a.finished))')
        normal_hover = style(page, '#themeToggle')
        assert normal_hover['background'] == ('rgb(237, 241, 246)' if theme == 'light' else 'rgb(38, 54, 75)'), normal_hover
        assert normal_hover['color'] == ('rgb(16, 25, 37)' if theme == 'light' else 'rgb(247, 248, 251)'), normal_hover
        output['normal_theme_hover'] = normal_hover
        page.mouse.move(0, 0)

    go(page, 'transfers')
    page.locator('#transferStatusFilters button').first.wait_for()
    output['transfer_targets'] = targets(page, '#transferStatusFilters button', minimum)
    selected = style(page, '#transferStatusFilters [aria-pressed=true]')
    output['transfer_contrast'] = contrast(selected['color'], selected['background'])
    assert output['transfer_contrast'] >= 4.5, selected

    # UI-10: the visible navigation panel owns focus, with the actual ID linked.
    page.locator('#mobileNavToggle').click()
    panel = '#launcherPanel' if width > 960 else '#workspaceRail'
    expect(page.locator('#mobileNavToggle')).to_have_attribute('aria-controls', panel[1:])
    expect(page.locator(panel)).to_have_attribute('aria-modal', 'true')
    assert page.locator('main').evaluate('e => e.inert')
    if width > 960:
        assert page.locator('#workspaceRail').evaluate('e => e.inert')
    focus_inside(page, panel)
    page.keyboard.press('Escape')
    expect(page.locator('#mobileNavToggle')).to_be_focused()
    assert not page.locator('main').evaluate('e => e.inert')
    if width > 960:
        assert not page.locator('#workspaceRail').evaluate('e => e.inert')
    output['navigation_focus'] = True

    # UI-01: all sticky tab surfaces remain opaque after scrolling.
    go(page, 'configuration')
    page.locator('.configuration-jumps').wait_for()
    output['configuration_tabs'] = sticky(page, '.configuration-jumps')
    if os.environ.get('VOD_UI_CAPTURE') == '1' and engine == 'chromium' and width == 390 and theme == 'dark':
        page.screenshot(path=str(OUT / '390-dark-configuration-scroll.png'), scale='css', caret='initial')
    for tab, selector in [('staging', '.staging-tabs'), ('automation', '.automation-tabs')]:
        go(page, tab)
        page.locator(selector).wait_for()
        value = style(page, selector)
        assert value['position'] == 'sticky' and value['background'].startswith('rgb('), value
        output[tab + '_tabs'] = value
    assert page.evaluate('() => document.documentElement.scrollWidth <= innerWidth'), 'root overflow'


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    results, failures = [], []
    engines = os.environ.get('VOD_UI_ENGINES', 'chromium,webkit').split(',')
    widths = tuple(map(int, os.environ.get('VOD_UI_WIDTHS', '320,390,768,1440').split(',')))
    with fixture.serve_fixture() as (url, backend), sync_playwright() as playwright:
        for engine in engines:
            browser = getattr(playwright, engine).launch(headless=True)
            try:
                for width in widths:
                    for theme in ('dark', 'light'):
                        context = browser.new_context(viewport={'width': width, 'height': 900},
                                                      color_scheme=theme, has_touch=width <= 768 and os.environ.get('VOD_UI_FINE_POINTER') != '1',
                                                      reduced_motion=os.environ.get('VOD_UI_MOTION', 'reduce'), locale='zh-CN')
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.route('**/*', artwork)
                        page.on('pageerror', lambda error: failures.append(str(error)))
                        result = {'engine': engine, 'width': width, 'theme': theme}
                        try:
                            page.goto(url + '#cinema')
                            page.locator('#token').fill(fixture.TOKEN)
                            page.locator('#connect button[type=submit]').click()
                            page.locator('.cinema-hero-title').wait_for()
                            if page.locator('html').get_attribute('data-theme') != theme:
                                if width <= 730:
                                    page.locator('#mobileNavToggle').click()
                                    page.locator('.rail-theme-btn').click()
                                    page.locator('#mobileNavClose').click()
                                else:
                                    page.locator('#themeToggle').click()
                            check(page, width, theme, engine, result)
                            result['passed'] = True
                        except Exception as error:
                            result.update(passed=False, error=str(error))
                            failures.append({**result})
                        finally:
                            results.append(result)
                            context.close()
                        print(json.dumps({k: result[k] for k in ('engine', 'width', 'theme', 'passed')}, ensure_ascii=False), flush=True)
            finally:
                browser.close()
        failures.extend(backend.failures)
    (OUT / 'matrix.json').write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')
    (OUT / 'failures.json').write_text(json.dumps(failures, ensure_ascii=False, indent=2) + '\n')
    assert not failures, failures
    print(f'UI style regression passed: {len(results)} browser/viewport/theme cases.', flush=True)


if __name__ == '__main__':
    main()
