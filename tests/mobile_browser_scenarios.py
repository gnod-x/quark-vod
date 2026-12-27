"""Browser/font variants for the synthetic mobile regression (never production).

Chromium's profile preference enforces the actual minimum font size. Text scale
is simulated with an external same-origin stylesheet: no inline product styles,
page zoom, or claim that a desktop CDP call reproduces Android font inflation.
"""
from io import BytesIO
from itertools import count
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from PIL import Image, ImageDraw
from cinema_dialog_checks import check_cinema_dialogs
from ui_media_fixture import library_page
from ui_navigation import cinema_section, set_theme

FONT_SCENARIO_IDS = count(1)


def shape_discovery(catalogue):
    seed = catalogue()

    def rows(count, missing=False):
        result = []
        for index in range(count):
            row = dict(seed[index % len(seed)])
            row['id'] = 42 + index
            if index >= len(seed):
                row['title'] = f'合成续篇 {index + 1}：多语言旅程 / Voyage / 旅路'
            if missing:
                row.update(year='', rating=None, media_type='tv')
            result.append(row)
        return result

    return {'code': 0, 'saved': rows(16), 'watching': rows(30, True), 'trending': rows(20)}


def artwork(url, poster_svg):
    """Mix natural ratios observed in public poster metadata, not real artwork."""
    text = poster_svg(url)
    suffix = url.rsplit('/', 1)[-1]
    index = int(suffix.removeprefix('synthetic-media-').removesuffix('.svg')) if suffix.startswith('synthetic-media-') else 0
    height = (667, 700, 750, 751)[index % 4]
    return text.replace('width="500" height="750"', f'width="500" height="{height}"')


def scale_text(page, factor):
    """Apply each element's computed font size once, preserving normal line-height."""
    if factor == 1:
        return
    page.evaluate('''() => new Promise(resolve => {
      document.querySelector('#mobileFontScenario')?.remove();
      for (const e of document.querySelectorAll('[class*="mobile-font-"]')) {
        for (const name of [...e.classList]) if (name.startsWith('mobile-font-')) e.classList.remove(name);
      }
      requestAnimationFrame(() => requestAnimationFrame(resolve));
    })''')
    css = page.evaluate('''factor => {
      const baseline = window.__mobileFontBaseline || (window.__mobileFontBaseline = new WeakMap());
      const sizes = new Map();
      for (const e of document.querySelectorAll('body, body *')) {
        if (e.children.length || !e.textContent.trim()
            || e.matches('html, body, button, input, select, textarea, svg, path, img, '
              + '.cinema-poster-visual, .cinema-artwork, .cinema-poster-card')) continue;
        const style = getComputedStyle(e);
        const base = baseline.get(e) || {
          size: style.fontSize,
          line: style.lineHeight === 'normal' ? '' : style.lineHeight,
        };
        baseline.set(e, base);
        const {size, line} = base;
        const key = size + '|' + line;
        if (!sizes.has(key)) sizes.set(key, sizes.size);
        e.classList.add('mobile-font-' + sizes.get(key));
      }
      return [...sizes].map(([key, index]) => {
        const [size, line] = key.split('|');
        return '.mobile-font-' + index + '{font-size:' + parseFloat(size) * factor + 'px!important'
          + (line ? ';line-height:' + parseFloat(line) * factor + 'px!important' : '') + '}';
      }).join(String.fromCharCode(10));
    }''', factor)
    # Isolate each measurement's stylesheet in persistent contexts.
    stylesheet = 'mobile-font-scenario.css?revision=' + str(next(FONT_SCENARIO_IDS))
    page.route('**/' + stylesheet, lambda route: route.fulfill(
        body=css, content_type='text/css', headers={'cache-control': 'no-store'}), times=1)
    page.evaluate('''stylesheet => new Promise((resolve, reject) => {
      const link = document.createElement('link');
      link.id = 'mobileFontScenario'; link.rel = 'stylesheet';
      link.href = new URL(stylesheet, location.href).href;
      link.onload = resolve; link.onerror = reject; document.head.append(link);
    })''', stylesheet)
    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    measure = '''factor => {
      const baseline = window.__mobileFontBaseline;
      const elements = [...document.querySelectorAll('[class*="mobile-font-"]')];
      const measured = elements.map(element => {
        const base = baseline.get(element);
        const style = getComputedStyle(element);
        return {
          element: element.className,
          expectedSize: parseFloat(base.size) * factor,
          actualSize: parseFloat(style.fontSize),
          expectedLine: base.line ? parseFloat(base.line) * factor : null,
          actualLine: parseFloat(style.lineHeight),
        };
      });
      return {checked: measured.length, mismatches: measured.filter(row =>
        Math.abs(row.actualSize - row.expectedSize) > .02
        || row.expectedLine !== null && Math.abs(row.actualLine - row.expectedLine) > .02)};
    }'''
    page.wait_for_function('factor => { const audit = (' + measure + ')(factor); '
                           'return audit.checked > 0 && audit.mismatches.length === 0; }', arg=factor)
    audit = page.evaluate(measure, factor)
    assert audit['checked'] > 0 and not audit['mismatches'], audit
    return audit


def run_scenarios(playwright, url, fixture, catalogue, checks, out, capture):
    failures, matrix, errors, shots = [], [], [], {}
    original = fixture.Fixture.route

    def route(self, request):
        path = urlsplit(request.request.url).path
        if path.endswith('/cinema/discovery'):
            return request.fulfill(json=shape_discovery(catalogue))
        if path.endswith('/cinema/library'):
            return request.fulfill(json=library_page(request.request.url, shape_discovery(catalogue)['saved']))
        return original(self, request)

    fixture.Fixture.route = route
    scenarios = [('chromium-min12', 'chromium', 12, 1),
                 ('chromium-text115', 'chromium', 0, 1.15),
                 ('chromium-text130', 'chromium', 0, 1.3),
                 ('webkit-iphone', 'webkit', 0, 1)]
    wanted = os.environ.get('VOD_UI_SCENARIOS')
    if wanted:
        scenarios = [row for row in scenarios if row[0] in wanted.split(',')]
    widths = tuple(map(int, os.environ.get('VOD_UI_SCENARIO_WIDTHS', '320,360,390,430').split(',')))
    try:
        for name, engine, minimum, scale in scenarios:
            for theme in ('light', 'dark'):
                with tempfile.TemporaryDirectory(prefix='quark-mobile-browser-') as profile:
                    browser = None
                    if engine == 'chromium':
                        default = Path(profile) / 'Default'
                        default.mkdir()
                        (default / 'Preferences').write_text(json.dumps({'webkit': {'webprefs': {
                            'minimum_font_size': minimum, 'minimum_logical_font_size': minimum}}}))
                        context = playwright.chromium.launch_persistent_context(
                            profile, executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE') or playwright.chromium.executable_path,
                            args=['--no-sandbox'], locale='zh-CN', has_touch=True,
                            color_scheme=theme, reduced_motion='reduce')
                        selected_widths = widths
                    else:
                        # WebKit's persistent context applies the iPhone device
                        # viewport twice in this container, producing a 675px
                        # layout viewport and false child-overflow reports.
                        # Use an ordinary device context so the meta viewport is
                        # handled once, while retaining the iPhone UA/touch
                        # characteristics.
                        browser = playwright.webkit.launch()
                        device = dict(playwright.devices['iPhone 14 Pro Max'])
                        device.pop('default_browser_type', None)
                        device['viewport'] = {'width': 390, 'height': 844}
                        device['screen'] = {'width': 390, 'height': 844}
                        context = browser.new_context(
                            **device, locale='zh-CN', color_scheme=theme,
                            reduced_motion='reduce')
                        selected_widths = tuple(width for width in widths if width in (390, 430))
                    page = context.new_page()
                    page.set_default_timeout(15000)
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
                    page.route('https://image.tmdb.org/**', lambda request: request.fulfill(
                        body=artwork(request.request.url, fixture.poster_svg), content_type='image/svg+xml'))

                    def detail(request):
                        response = request.fetch()
                        data = response.json()
                        selected_id = request.request.post_data_json['id']
                        data['item'] = next(row for row in catalogue() if row['id'] == selected_id)
                        data['seasons'] = [{'number': n, 'name': f'第 {n} 季 · 合成加长季名'} for n in range(1, 37)]
                        request.fulfill(response=response, json=data)

                    page.route('**/api/admin/cinema/catalogue', detail)
                    for width in selected_widths:
                        page.set_viewport_size({'width': width, 'height': 844})
                        # A new document alone restores the login cookie from the last width.
                        context.clear_cookies()
                        page.goto(url + '?mobile-width=' + str(width) + '#cinema')
                        page.locator('#token').fill(fixture.TOKEN)
                        page.locator('#connect button').click()
                        page.locator('#cinemaLibraryTable .cinema-item').first.wait_for()
                        set_theme(page, theme)

                        def inspect(state):
                            # Cleanup only: WebKit can still be scrolling after a tab tap.
                            # Native dialog controls below retain real pointer/keyboard checks.
                            page.locator('.toast button').evaluate_all('buttons => buttons.forEach(button => button.click())')
                            font_audit = scale_text(page, scale)
                            # Check after every lazy image has occupied its natural size.
                            # Test-only eager decoding exposes every intrinsic ratio;
                            # the original lazy attribute is checked by phase2 instead.
                            page.locator('.cinema-poster-grid:visible img').evaluate_all('''images => Promise.all(images.map(image => {
                              image.loading = 'eager'; return image.decode().catch(() => {});
                            }))''')
                            page.evaluate('window.scrollTo(0, 0)')
                            page.wait_for_timeout(60)
                            issues = page.evaluate(checks)
                            try:
                                fixture.layout(page, state)
                            except AssertionError as error:
                                issues.append({'kind': 'shared-layout', 'detail': str(error)})
                            row = {'scenario': name, 'page': state, 'width': width, 'theme': theme,
                                   'font_audit': font_audit, 'issues': issues}
                            matrix.append(row)
                            failures.extend(dict(scenario=name, page=state, width=width, theme=theme, **issue) for issue in issues)
                            (out / 'font-scenarios-progress.json').write_text(json.dumps({
                                'matrix': matrix, 'failures': failures, 'browser_errors': errors}, ensure_ascii=False, indent=2))
                            # WebKit's screenshot helper injects inline CSS blocked by our CSP.
                            # Keep its real page and console checks without the screenshot hook.
                            if capture and name == 'chromium-text130' and state in (
                                    '片库', '追更', '详情', '文字封面详情'):
                                shots[(name, state, width, theme)] = page.screenshot(
                                    # Capture the existing reduced-motion state.
                                    # Keep caret styling untouched under strict CSP.
                                    animations='allow', caret='initial', scale='css',
                                    full_page=state in ('详情', '文字封面详情'))

                        for section, state in [('library', '片库'), ('following', '追更'), ('discover', '发现')]:
                            cinema_section(page, section)
                            inspect(state)
                        page.locator('.cinema-item[data-id="42"]:visible').click()
                        page.locator('#cinemaEpisodes button').first.wait_for()
                        page.locator('#cinemaSourcesButton').click()
                        page.locator('#cinemaSources').get_by_role('button', name='检查包内文件', exact=True).first.click()
                        page.wait_for_function("() => document.querySelector('#cinemaSources').textContent.includes('找到 1 个文件')")
                        check_cinema_dialogs(page, inspect, width=width, theme=theme, scenario=name)
                        inspect('详情')
                        page.go_back()
                        page.locator('.cinema-item[data-id="44"]:visible').click()
                        page.locator('#cinemaPoster .cinema-cover-type').wait_for()
                        inspect('文字封面详情')
                        print(json.dumps({'scenario': name, 'width': width, 'theme': theme,
                                          'failures': sum(len(row['issues']) for row in matrix if row['scenario'] == name)}), flush=True)
                    context.close()
                    if browser:
                        browser.close()
    finally:
        fixture.Fixture.route = original
    if capture and shots:
        for name, _, _, _ in scenarios:
            if name != 'chromium-text130':
                continue
            for state in ('片库', '追更', '详情', '文字封面详情'):
                selected = [width for width in widths if (name, state, width, 'light') in shots]
                if not selected:
                    continue
                heights = [max(Image.open(BytesIO(shots[(name, state, width, theme)])).height
                               for width in selected) + 26 for theme in ('light', 'dark')]
                sheet = Image.new('RGB', (sum(selected), sum(heights)), '#64748b')
                draw = ImageDraw.Draw(sheet)
                y = 0
                for theme, height in zip(('light', 'dark'), heights):
                    x = 0
                    for width in selected:
                        draw.text((x + 6, y + 5), f'{name} / {width} / {theme}', fill='white')
                        sheet.paste(Image.open(BytesIO(shots[(name, state, width, theme)])), (x, y + 26))
                        x += width
                    y += height
                sheet.save(out / f'{name}_{state}_{"-".join(map(str, selected))}_light-dark.png')
    return matrix, failures, errors
