"""Narrow-screen geometry regression using loopback synthetic fixtures only.

VOD_UI_EVIDENCE chooses the output directory. VOD_UI_CAPTURE=1 saves bounded contact
sheets (four widths x both themes, original pixels) instead of hundreds of PNGs.
The same checks run at desktop breakpoints too. No screenshot is a golden file.
"""
from io import BytesIO
import json
import os
from pathlib import Path

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

import verify_ui_phase2 as fixture
from ui_media_fixture import catalogue, poster_svg
from ui_navigation import cinema_section, set_theme
from mobile_browser_scenarios import run_scenarios
from cinema_dialog_checks import check_cinema_dialogs


OUT = Path(os.environ.get('VOD_UI_EVIDENCE', '/tmp/ai-work/quark-mobile-ui/after'))
WIDTHS = (320, 360, 390, 430, 768, 820, 1024, 1440)
CHECKS = Path(__file__).with_name('mobile_layout_checks.js').read_text()
LONG_TITLE = '星际航线：穿越漫长黑夜之后的最后一封来信与未完待续的旅程'


def stress_catalogue():
    rows = catalogue()
    rows[0]['title'] = LONG_TITLE
    rows[2]['title'] = '无海报的长片名：寻找最后一班列车与归途的旅人'
    rows[5]['title'] = 'UnbrokenLongEnglishTitleWithoutSpacesForMobileWrapping'
    rows[8]['year'] = ''
    rows[9]['poster'] = 'https://image.tmdb.org/t/p/w500/broken-mobile.jpg'
    return rows


def save_sheets(shots):
    groups = [('片库',), ('发现',), ('作品搜索',), ('详情',), ('文字封面详情',), ('抽屉',),
              ('staging', 'enhance'), ('automation', 'overview'),
              ('transfers', 'lifecycle'), ('configuration', 'sources'),
              ('notifications', 'tools')]
    for names in groups:
        heights = [max(Image.open(BytesIO(shots[(name, width, theme)])).height for width in WIDTHS[:4]) + 26
                   for name in names for theme in ('light', 'dark')]
        sheet = Image.new('RGB', (1500, sum(heights)), '#64748b')
        draw = ImageDraw.Draw(sheet)
        y = 0
        for state_index, name in enumerate(names):
            for theme_index, theme in enumerate(('light', 'dark')):
                x = 0
                for width in WIDTHS[:4]:
                    draw.text((x + 6, y + 5), f'{name.encode("ascii", "replace").decode()} / {width} / {theme}', fill='white')
                    sheet.paste(Image.open(BytesIO(shots[(name, width, theme)])), (x, y + 26))
                    x += width
                y += heights[state_index * 2 + theme_index]
        sheet.save(OUT / f'{"-".join(names)}_320-360-390-430_light-dark.png')


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    fixture.catalogue = stress_catalogue
    fixture.ITEM.update(title=LONG_TITLE)
    failures, matrix, shots, errors = [], [], {}, []
    capture = os.environ.get('VOD_UI_CAPTURE') == '1'
    widths = tuple(map(int, os.environ['VOD_UI_WIDTHS'].split(','))) if os.environ.get('VOD_UI_WIDTHS') else WIDTHS
    with fixture.serve_fixture() as (url, backend), sync_playwright() as playwright:
        executable = os.environ.get('VOD_BROWSER_EXECUTABLE') or playwright.chromium.executable_path
        browser = playwright.chromium.launch(executable_path=executable, args=['--no-sandbox'])
        for width in (() if os.environ.get('VOD_UI_SCENARIOS_ONLY') == '1' else widths):
            for theme in ('light', 'dark'):
                context = browser.new_context(viewport={'width': width, 'height': 844},
                                              color_scheme=theme, reduced_motion='reduce', has_touch=width <= 430)
                page = context.new_page()
                page.set_default_timeout(12000)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)

                def artwork(route):
                    if 'broken-mobile' in route.request.url:
                        return route.fulfill(status=200, body='not an image', content_type='image/jpeg')
                    return route.fulfill(body=poster_svg(route.request.url), content_type='image/svg+xml')

                page.route('https://image.tmdb.org/**', artwork)

                def qualities(route):
                    response = route.fetch()
                    data = response.json()
                    if 'item' in data:
                        selected_id = (route.request.post_data_json or {}).get('id')
                        data['item'] = next(row for row in stress_catalogue() if row['id'] == selected_id)
                    if 'candidates' in data:
                        seed = data['candidates']
                        data['candidates'] = [dict(seed[index % len(seed)], token=f'synthetic-{index}') for index in range(80)]
                    for index, row in enumerate(data.get('candidates', data.get('files', []))):
                        row['quality'] = [
                            {'level': '4k', 'label': '2160p HDR 国英双语'},
                            {'level': 'hd', 'label': '1920×1080 中文字幕与多音轨完整修复版本'},
                            {'level': 'unknown', 'label': '分辨率未标注'},
                        ][index % 3]
                    route.fulfill(response=response, json=data)

                page.route('**/api/admin/cinema/sources', qualities)
                page.route('**/api/admin/cinema/files', qualities)
                page.route('**/api/admin/cinema/catalogue', qualities)

                def inspect(state):
                    for close in page.locator('.toast button').all():
                        if close.is_visible():
                            close.click()
                    page.evaluate('window.scrollTo(0, 0)')
                    page.evaluate('document.fonts.ready')
                    page.wait_for_timeout(80)
                    issues = page.evaluate(CHECKS)
                    try:
                        fixture.layout(page, state)
                    except AssertionError as error:
                        issues.append({'kind': 'shared-layout', 'detail': str(error)})
                    matrix.append({'page': state, 'width': width, 'theme': theme, 'issues': issues})
                    failures.extend(dict(page=state, width=width, theme=theme, **issue) for issue in issues)
                    if capture and width <= 430:
                        shots[(state, width, theme)] = page.screenshot(
                            animations='disabled', caret='initial', full_page=state in ('详情', '文字封面详情'))

                page.goto(url + '#cinema')
                page.locator('#token').fill(fixture.TOKEN)
                page.locator('#connect button').click()
                page.locator('#workspace').wait_for(state='visible')
                set_theme(page, theme)
                for section, state in [('library', '片库'), ('discover', '发现')]:
                    cinema_section(page, section)
                    page.locator('#cinemaLibraryTable .cinema-item').first.wait_for()
                    inspect(state)
                page.locator('.search-tool').click()
                page.locator('#cinemaKeyword').fill('星际')
                page.locator('#cinemaSearch .button-primary').click()
                page.locator('#cinemaSearchTable .cinema-item').first.wait_for()
                inspect('作品搜索')
                page.locator('#cinemaSearchTable .cinema-item').first.click()
                page.locator('#cinemaEpisodes button').first.wait_for()
                page.locator('#cinemaSourcesButton').click()
                page.locator('#cinemaSources .quality-chip').first.wait_for()
                page.locator('#cinemaSources').get_by_role('button', name='检查包内文件', exact=True).first.click()
                page.wait_for_function("() => document.querySelector('#cinemaSources').textContent.includes('找到 1 个文件')")
                check_cinema_dialogs(page, inspect, width=width, theme=theme)
                inspect('详情')
                page.go_back()
                page.locator('#cinemaSearchSheet[open]').wait_for()
                assert page.locator('#cinemaKeyword').input_value() == '星际'
                page.go_back()
                page.locator('#cinemaSearchSheet').wait_for(state='hidden')
                page.locator('#cinemaLibraryTable .cinema-item[data-id="44"]').click()
                page.locator('#cinemaEpisodes button').first.wait_for()
                page.locator('#cinemaPoster .cinema-cover-type').wait_for()
                inspect('文字封面详情')
                for tab in fixture.ROUTES[1:]:
                    fixture.navigate(page, tab)
                    if tab == 'automation':
                        page.locator('#automationSettingsTab').click()
                        page.locator('#automationJobs article').first.wait_for(state='visible')
                        page.locator('#automationRunsTab').click()
                    elif tab == 'sources':
                        page.locator('#sourceList > .source').first.wait_for()
                    elif tab == 'enhance':
                        page.locator('#featureList button').first.wait_for()
                    inspect(tab)
                if width <= 430:
                    page.locator('#mobileNavToggle').click()
                    page.wait_for_timeout(100)
                    inspect('抽屉')
                    page.keyboard.press('Escape')
                    page.locator('#workspaceRail').wait_for(state='hidden')
                    assert page.locator('#mobileNavToggle').evaluate('(e) => e === document.activeElement')
                context.close()
                print(json.dumps({'width': width, 'theme': theme, 'checked': True}), flush=True)
        browser.close()
        extra_matrix, extra_failures, extra_errors = run_scenarios(
            playwright, url, fixture, stress_catalogue, CHECKS, OUT, capture)
        matrix.extend(extra_matrix)
        failures.extend(extra_failures)
        errors.extend(extra_errors)
        assert not backend.failures, backend.failures
    if capture and widths == WIDTHS and os.environ.get('VOD_UI_SCENARIOS_ONLY') != '1':
        save_sheets(shots)
    report = {'result': 'failed' if failures or errors else 'passed', 'matrix': matrix,
              'failures': failures, 'browser_errors': errors}
    (OUT / 'mobile-layout.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': report['result'], 'states': len(matrix), 'failures': len(failures),
                      'examples': failures[:8], 'browser_errors': errors}, ensure_ascii=False))
    assert not failures and not errors, f'{len(failures)} layout failures; see {OUT / "mobile-layout.json"}'


if __name__ == '__main__':
    main()
