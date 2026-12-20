"""Exercise long-list filters and mobile layout against synthetic loopback data.

The default matrix is Chromium/WebKit, four widths and both system themes,
plus a short landscape viewport. VOD_UI_ENGINES, VOD_UI_WIDTHS and VOD_UI_THEMES
may narrow a debugging run. VOD_UI_LANDSCAPE=0 skips landscape only.
VOD_UI_TEXT_SCALE=1.3 reuses the external stylesheet font scenario; it can run
separately at 390px. VOD_UI_CAPTURE=1 captures bounded Chromium screenshots.
VOD_UI_EVIDENCE must point outside the repository. No real service is used.
"""
import json
import os
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture
from mobile_browser_scenarios import scale_text
from ui_media_fixture import catalogue, poster_svg


LONG = '穿越漫长黑夜之后寻找最后一班列车与未完待续的合成旅程'
COUNTS = {'4k': 40, '2k': 0, '1080p': 40, '720p': 0, 'sd': 0, 'unknown': 0}
SUMMARY = {
    'status': 'ok', 'quality_counts': COUNTS, 'scope_quality_counts': COUNTS,
    'best_quality': {'tier': '4k'}, 'scope_best_quality': {'tier': '4k'},
    'matched_best_quality': {'tier': '4k'}, 'seasons': [], 'match_count': 40,
    'total_videos': 80, 'banned_videos': 0, 'archive_count': 0,
    'subtitle_count': 0, 'dir_count': 1, 'max_depth_seen': 1,
    'truncated': False, 'truncation_reason': '', 'checked_at': fixture.NOW,
}


def long_catalogue():
    seed = catalogue()
    return [dict(seed[index % len(seed)], id=42 + index,
                 title=f'合成影片 {index + 1} · {LONG}', overview=LONG * 3)
            for index in range(80)]


class FilterFixture(fixture.Fixture):
    def __init__(self):
        super().__init__()
        self.reads, self.writes = [], []
        self.movies = long_catalogue()
        self.sources = [
            {'token': f'synthetic-filter-source-{index:03}',
             'name': f'合成候选 {index + 1} · {LONG}', 'size': 1073741824,
             'quality': {'tier': '4k' if index % 2 else '1080p'},
             'share_url': f'https://pan.quark.cn/s/syntheticfilter{index}',
             'sources': ['合成搜索源']}
            for index in range(40)
        ]

    def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path.removeprefix('/services/vod')
        query = parse_qs(url.query, keep_blank_values=True)
        body = request.post_data_json or {}
        if path.startswith('/api/'):
            assert request.headers.get('authorization') == 'Bearer ' + fixture.TOKEN
            read_post = path in {
                '/api/admin/cinema/catalogue', '/api/admin/cinema/sources',
                '/api/admin/cinema/inspect-batch', '/api/admin/cinema/files',
            }
            record = {'path': path, 'method': request.method, 'query': query}
            (self.reads if request.method == 'GET' or read_post else self.writes).append(record)
        if path == '/api/admin/cinema/discovery':
            return route.fulfill(json={'code': 0, 'saved': self.movies,
                                      'watching': self.movies, 'trending': self.movies})
        if path == '/api/admin/cinema/search':
            return route.fulfill(json={'code': 0, 'data': self.movies})
        if path == '/api/admin/cinema/catalogue':
            item = next(row for row in self.movies if row['id'] == body['id'])
            television = item['media_type'] == 'tv'
            return route.fulfill(json={
                'code': 0, 'item': item, 'season': body.get('season', 1),
                'seasons': [{'number': n, 'name': f'第 {n} 季 · 合成长季名'}
                            for n in range(1, 8)] if television else [],
                'episodes': [{'number': n, 'name': f'第 {n} 集', 'aired': True}
                             for n in range(1, 25)] if television else [],
            })
        if path == '/api/admin/cinema/sources':
            return route.fulfill(json={'code': 0, 'candidates': self.sources,
                                      'batch_inspect_available': True})
        if path == '/api/admin/cinema/inspect-batch':
            return route.fulfill(json={'code': 0, 'results': [
                {'token': token, 'state': 'matched', 'match_count': 40,
                 'summary': SUMMARY, 'quality': {'tier': '4k'}}
                for token in body['tokens']]})
        if path == '/api/admin/cinema/files':
            files = [dict(self.sources[index], token=f'synthetic-file-{index:03}',
                          name=f'合成文件 {index + 1} · {LONG}.S01E01.mkv')
                     for index in range(40)]
            tree = [{'dir': '合成分享/第一季/' + LONG, 'files': [
                {'name': f'合成文件 {index + 1} · {LONG}.mkv',
                 'relative_path': f'合成目录/{index}.mkv', 'size': 1073741824,
                 'quality': {'tier': '4k'}, 'matched': index < 40}
                for index in range(80)]}]
            return route.fulfill(json={'code': 0, 'state': 'matched', 'files': files,
                                      'summary': SUMMARY, 'tree': tree})
        if path == '/api/admin/transfers':
            rows = [
                {'id': index + 1, 'title': f'合成转存 {index + 1} · {LONG}',
                 'status': 'done' if index % 2 else 'failed', 'cat': '剧集',
                 'season': 1, 'episode': 1, 'file_size': 1073741824,
                 'updated_at': fixture.NOW - index * 60}
                for index in range(90)
            ]
            status, text = query.get('status', [''])[0], query.get('q', [''])[0]
            rows = [row for row in rows if (not status or row['status'] == status)
                    and (not text or text in row['title'])]
            page, size = int(query.get('page', ['1'])[0]), 30
            return route.fulfill(json={'items': rows[(page - 1) * size:page * size],
                                      'total': len(rows), 'page': page, 'size': size})
        if path == '/api/admin/workbench/features':
            rows = [dict(row, id=f"{row['id']}-filter-{copy}",
                         title=f"{row['title']} · 合成能力 {copy + 1}")
                    for copy in range(4) for row in fixture.features()]
            return route.fulfill(json={'version': 1, 'features': rows})
        if path == '/api/admin/workbench/works':
            rows = [{'key': f'synthetic-work-{index}',
                     'title': f'合成作品 {index + 1} · {LONG}', 'media_type': 'tv',
                     'year': 2026, 'cat': '剧集', 'season_count': 2, 'episode_count': 24}
                    for index in range(40)]
            return route.fulfill(json={'items': rows, 'total': len(rows)})
        if path.startswith('/api/admin/workbench/works/synthetic-work-'):
            return route.fulfill(json={
                'work': {'key': path.rsplit('/', 1)[-1], 'title': '合成作品 · ' + LONG,
                         'media_type': 'tv', 'year': 2026},
                'episodes': [{'season': season, 'episode': number}
                             for season in (1, 2) for number in range(1, 25)],
                'diagnostics': {},
            })
        if path == '/api/admin/workbench/memory':
            assert request.method == 'GET'
            return route.fulfill(json={'revision': 'a' * 64, 'total': 50, 'items': [
                {'raw_name': f'合成记忆 {index + 1} · {LONG}.mkv',
                 'clean_title': f'合成片名 {index + 1}', 'media_type': 'tv',
                 'year': 2026, 'season': 1, 'episode': index + 1,
                 'tags': [], 'is_ad': False}
                for index in range(50)]})
        return super().route(route)


def settle(page):
    page.evaluate('''() => new Promise(resolve =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)))''')


def apply_font_scenario(page):
    factor = float(os.environ.get('VOD_UI_TEXT_SCALE', '1'))
    if factor != 1:
        scale_text(page, factor)


def capture(page, name):
    if os.environ.get('VOD_UI_CAPTURE') != '1' or page.viewport_size['width'] != 390:
        return
    engine = page.context.browser.browser_type.name
    if engine != 'chromium':
        return
    theme = page.locator('html').get_attribute('data-theme')
    scale = os.environ.get('VOD_UI_TEXT_SCALE', '1')
    destination = Path(os.environ['VOD_UI_EVIDENCE']) / f'{engine}-390-{theme}-text{scale}-{name}.png'
    page.screenshot(path=str(destination), caret='initial', animations='allow')


def activate(locator, touch):
    locator.tap() if touch else locator.click()


def navigate(page, tab):
    for _ in range(3):
        if not page.locator('dialog[open]').count():
            break
        page.keyboard.press('Escape')
    direct = page.locator('.rail-page[data-page="' + tab + '"]')
    if tab == 'cinema' and page.locator('#panel-cinema').is_visible():
        return
    if direct.is_visible():
        direct.click()
        page.locator('#panel-' + tab).wait_for(state='visible')
        page.wait_for_timeout(90)
        return
    if tab != 'cinema':
        admin = page.locator('.admin-tool')
        if admin.is_visible():
            admin.click()
            page.locator('#panel-overview').wait_for(state='visible')
            direct = page.locator('.rail-page[data-page="' + tab + '"]')
        if direct.is_visible():
            direct.click()
            page.locator('#panel-' + tab).wait_for(state='visible')
            page.wait_for_timeout(90)
            return
    toggle = page.locator('#mobileNavToggle')
    if toggle.is_visible():
        if toggle.get_attribute('aria-expanded') != 'true':
            page.locator('#workspaceRail').wait_for(state='hidden')
            toggle.click()
        page.locator('[data-group=' + fixture.GROUPS[tab] + ']').click()
        page.locator('#workspaceRail').wait_for(state='hidden')
    else:
        if tab == 'cinema' and page.locator('.back-to-cinema').is_visible():
            page.locator('.back-to-cinema').click()
            page.locator('#panel-cinema').wait_for(state='visible')
            page.wait_for_timeout(90)
            return
        page.locator('[data-group=' + fixture.GROUPS[tab] + ']').click()
    if page.locator('#tab-' + tab).get_attribute('aria-selected') != 'true':
        page.locator('#tab-' + tab).click()
    page.locator('#panel-' + tab).wait_for(state='visible')
    page.wait_for_timeout(90)


def reveal(page, locator):
    locator.evaluate('element => element.scrollIntoView({block:"center", behavior:"instant"})')
    settle(page)


def assert_hit(locator):
    result = locator.evaluate('''element => {
      const r = element.getBoundingClientRect();
      const x = r.left + r.width / 2, y = r.top + r.height / 2;
      const hit = document.elementFromPoint(x, y);
      return {id:element.id, x, y, width:r.width, height:r.height,
        within:x >= 0 && x <= innerWidth && y >= 0 && y <= innerHeight,
        hit:element === hit || element.contains(hit)};
    }''')
    assert result['within'] and result['hit'], result
    assert result['height'] >= 36 and result['width'] >= 36, result
    return result


def geometry(page, label):
    result = page.evaluate('''() => {
      const visible = e => e.checkVisibility({checkVisibilityCSS:true});
      const touch = matchMedia('(pointer:coarse)').matches || innerWidth <= 720;
      const inputs = [...document.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]), select, textarea')]
        .filter(visible);
      const dialogs = [...document.querySelectorAll('dialog[open]')].map(e => {
        const r = e.getBoundingClientRect();
        return {id:e.id, left:r.left, right:r.right, scroll:e.scrollWidth, client:e.clientWidth};
      });
      return {client:document.documentElement.clientWidth,
        scroll:document.documentElement.scrollWidth, viewport:innerWidth, dialogs,
        smallInputs:touch ? inputs.filter(e => parseFloat(getComputedStyle(e).fontSize) < 16)
          .map(e => ({id:e.id,size:getComputedStyle(e).fontSize})) : [],
        storage:localStorage.length + sessionStorage.length,
        tokenInDOM:document.documentElement.outerHTML.includes('synthetic-refactor-browser-token')};
    }''')
    assert result['scroll'] <= result['client'] + 1, (label, result)
    assert not result['smallInputs'], (label, result)
    assert not result['storage'] and not result['tokenInDOM'], (label, result)
    for dialog in result['dialogs']:
        assert dialog['left'] >= -1 and dialog['right'] <= result['viewport'] + 1, (label, dialog)
        assert dialog['scroll'] <= dialog['client'] + 1, (label, dialog)
    return {'state': label, **result}


def stick(page, selector):
    apply_font_scenario(page)
    bar = page.locator(selector)
    bar.wait_for()
    bar.evaluate('''element => {
      const top = document.querySelector('.topbar').getBoundingClientRect().bottom;
      window.scrollTo({top:scrollY + element.getBoundingClientRect().top - top + 400,
        behavior:'instant'});
    }''')
    settle(page)
    result = bar.evaluate('''element => {
      const r = element.getBoundingClientRect();
      const top = document.querySelector('.topbar').getBoundingClientRect().bottom;
      return {top:r.top,bottom:r.bottom,height:r.height,headerBottom:top,scroll:scrollY};
    }''')
    assert result['scroll'] > 0, (selector, result)
    assert result['top'] >= result['headerBottom'] - 1, (selector, result)
    assert result['top'] <= result['headerBottom'] + 4, (selector, result)
    assert result['bottom'] < page.viewport_size['height'] - 80, (selector, result)
    for control in bar.locator('button:not(:disabled), input:not(:disabled), select:not(:disabled)').all():
        if control.is_visible():
            assert_hit(control)
    names = {'#cinemaBrowseControls.list-filter-bar': 'cinema',
             '.transfer-toolbar.list-filter-bar': 'transfers',
             '.feature-filter-bar.list-filter-bar': 'enhance'}
    if selector in names:
        capture(page, names[selector])
    return result


def dialog_stick(page, dialog_id, selector):
    apply_font_scenario(page)
    dialog = page.locator('#' + dialog_id)
    body = dialog.locator('.cinema-dialog-body')
    before = page.evaluate('scrollY')
    body.evaluate('''element => {
      const bar = element.querySelector('.dialog-filter-bar');
      element.scrollTop = element.scrollTop + bar.getBoundingClientRect().top
        - element.getBoundingClientRect().top + 400;
    }''')
    settle(page)
    result = page.locator(selector).evaluate('''element => {
      const body = element.closest('.cinema-dialog-body');
      const r = element.getBoundingClientRect(), b = body.getBoundingClientRect();
      const contentTop = b.top + parseFloat(getComputedStyle(body).paddingTop);
      return {top:r.top,bottom:r.bottom,bodyTop:b.top,contentTop,
        bodyBottom:b.bottom,scroll:body.scrollTop};
    }''')
    assert result['scroll'] > 0, (selector, result)
    assert result['top'] >= result['bodyTop'] - 1, (selector, result)
    assert result['top'] <= result['contentTop'] + 4, (selector, result)
    assert result['bottom'] < result['bodyBottom'] - 40, (selector, result)
    for control in page.locator(selector).locator('button:not(:disabled), input:not(:disabled)').all():
        assert_hit(control)
    capture(page, 'memory' if dialog_id == 'memoryDisclosureDialog' else 'files')
    box = body.bounding_box()
    body.evaluate('element => { element.scrollTop = element.scrollHeight; }')
    page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] - 20)
    page.mouse.wheel(0, 800)
    settle(page)
    page.mouse.move(2, 2)
    page.mouse.wheel(0, 800)
    settle(page)
    assert abs(page.evaluate('scrollY') - before) <= 1, (dialog_id, 'background scroll changed')
    return result


def check_hero(page, movie=False):
    apply_font_scenario(page)
    result = page.evaluate('''movie => {
      const visible = e => e.checkVisibility({checkVisibilityCSS:true});
      const hero = document.querySelector('.cinema-detail-header');
      const selectors = ['#cinemaPoster','#cinemaTitle','#cinemaMeta','#cinemaOverview',
        '.cinema-primary-action','.cinema-secondary-actions'];
      const boxes = selectors.map(selector => hero.querySelector(selector)).filter(visible)
        .map(e => { const r=e.getBoundingClientRect(); return {id:e.id || e.className,
          left:r.left,right:r.right,top:r.top,bottom:r.bottom}; });
      const overlaps = [];
      boxes.forEach((a,i) => boxes.slice(i+1).forEach(b => {
        if (Math.min(a.right,b.right)-Math.max(a.left,b.left)>1
          && Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1) overlaps.push([a.id,b.id]);
      }));
      const variant = document.querySelector('#cinemaVariant').getBoundingClientRect();
      const scope = document.querySelector('.cinema-scope').getBoundingClientRect();
      return {overlaps,variantWidth:variant.width,scopeWidth:scope.width,
        seasonVisible:visible(document.querySelector('#cinemaSeasonLabel'))};
    }''', movie)
    assert not result['overlaps'], result
    if movie:
        assert not result['seasonVisible'], result
        assert result['variantWidth'] >= result['scopeWidth'] - 2, result
    return result


def cinema_checks(page, touch):
    navigate(page, 'cinema')
    expect(page.locator('#cinemaLibraryTable .cinema-item')).to_have_count(80)
    trending = page.locator('#cinemaTab-trending')
    if not trending.is_visible():
        page.locator('header.topbar .cinema-nav button', has_text='片库').first.click()
        trending.wait_for(state='visible')
    stick(page, '#cinemaBrowseControls.list-filter-bar')
    activate(trending, touch)
    expect(page.locator('#cinemaTab-trending')).to_have_attribute('aria-selected', 'true')
    page.locator('#cinemaKeyword').fill('合成影片')
    activate(page.locator('#cinemaSearch button[type=submit], #cinemaSearch button:not([type])').first, touch)
    expect(page.locator('#cinemaSearchTable .cinema-item')).to_have_count(80)
    stick(page, '#cinemaBrowseControls.list-filter-bar')
    activate(page.locator('#cinemaTab-saved'), touch)
    first = page.locator('#cinemaLibraryTable .cinema-item').first
    reveal(page, first)
    activate(first, touch)
    expect(page.locator('#cinemaSeason')).to_be_enabled()
    check_hero(page)
    reveal(page, page.locator('#cinemaSourcesButton'))
    activate(page.locator('#cinemaSourcesButton'), touch)
    expect(page.locator('#cinemaSourcesTable > tr')).to_have_count(40)
    expect(page.locator('.cinema-inspect-bar')).to_contain_text('已预检 5/40')
    stick(page, '.cinema-inspect-bar.list-filter-bar')
    activate(page.get_by_role('button', name='仅看有匹配', exact=True), touch)
    expect(page.locator('#cinemaSourcesTable > tr')).to_have_count(5)
    activate(page.get_by_role('button', name='仅看有匹配', exact=True), touch)
    expect(page.locator('#cinemaSourcesTable > tr')).to_have_count(40)
    activate(page.get_by_role('button', name='按画质排序', exact=True), touch)
    inspect = page.locator('#cinemaSources [aria-label="检查包内文件"]').first
    reveal(page, inspect)
    activate(inspect, touch)
    expect(page.locator('#cinemaFilesTable > tr')).to_have_count(40)
    dialog_stick(page, 'cinemaFiles', '#cinemaFiles .cinema-files-tabs.dialog-filter-bar')
    activate(page.locator('#cinemaFilesTab-tree'), touch)
    expect(page.locator('#cinemaTreePanel li')).to_have_count(80)
    dialog_stick(page, 'cinemaFiles', '#cinemaFiles .cinema-files-tabs.dialog-filter-bar')
    result = geometry(page, 'cinema-files-tree')
    activate(page.locator('#cinemaFilesClose'), touch)
    reveal(page, page.locator('#cinemaBackToLibrary'))
    activate(page.locator('#cinemaBackToLibrary'), touch)
    movie = page.locator('#cinemaLibraryTable .cinema-item').nth(1)
    reveal(page, movie)
    activate(movie, touch)
    expect(page.locator('#cinemaSeasonLabel')).to_be_hidden()
    expect(page.locator('#cinemaVariant')).to_be_enabled()
    check_hero(page, movie=True)
    geometry(page, 'cinema-movie')
    return result


def transfer_checks(page, touch):
    navigate(page, 'transfers')
    expect(page.locator('#transfers > tr')).to_have_count(30)
    stick(page, '.transfer-toolbar.list-filter-bar')
    activate(page.locator('#transferStatusFilters [data-status=failed]'), touch)
    expect(page.locator('#transfers .chip.failed')).to_have_count(30)
    activate(page.locator('#transferStatusFilters [data-status=""]'), touch)
    expect(page.locator('#pageInfo')).to_contain_text('90')
    page.locator('#taskStatus').select_option('done')
    page.locator('#taskQuery').fill('合成转存')
    activate(page.locator('#transferFilters button[type=submit]'), touch)
    expect(page.locator('#transfers .chip.done')).to_have_count(30)
    page.locator('#taskStatus').select_option('')
    activate(page.locator('#transferFilters button[type=submit]'), touch)
    expect(page.locator('#pageInfo')).to_contain_text('90')
    reveal(page, page.locator('#nextPage'))
    activate(page.locator('#nextPage'), touch)
    expect(page.locator('#pageInfo')).to_contain_text('第 2 / 3 页')
    expect(page.locator('#transfers > tr').first).to_contain_text('合成转存 31')
    settle(page)
    first = page.locator('#transfers > tr').first.bounding_box()
    header = page.locator('.topbar').bounding_box()
    assert first['y'] >= header['y'] + header['height'] - 1, (first, header)
    assert first['y'] < page.viewport_size['height'] - 80, first
    stick(page, '.transfer-toolbar.list-filter-bar')
    return geometry(page, 'transfers-page-2')


def enhance_checks(page, touch):
    navigate(page, 'enhance')
    expect(page.locator('#featureList .feature')).to_have_count(112)
    page.locator('#workQuery').fill('合成作品')
    activate(page.locator('#workSearch button[type=submit]'), touch)
    expect(page.locator('#workResults .work-result')).to_have_count(40)
    stick(page, '#workSearch.list-filter-bar')
    page.locator('#workQuery').fill('合成作品 1')
    activate(page.locator('#workSearch button[type=submit]'), touch)
    expect(page.locator('#workResults .work-result')).to_have_count(40)
    stick(page, '.feature-filter-bar.list-filter-bar')
    page.locator('#featureMode').select_option('work')
    page.locator('#featureDomain').select_option('metadata')
    page.locator('#featureFilter').select_option('available')
    page.locator('#featureSearch').fill('合成能力 1')
    expect(page.locator('#featureList .feature').first).to_be_visible()
    count = page.locator('#featureList .feature').count()
    assert 0 < count < 112, count
    for selector, value in (('#featureSearch', ''), ('#featureMode', 'all'),
                            ('#featureDomain', 'all'), ('#featureFilter', 'all')):
        control = page.locator(selector)
        control.fill(value) if selector == '#featureSearch' else control.select_option(value)
    expect(page.locator('#featureList .feature')).to_have_count(112)
    stick(page, '.feature-filter-bar.list-filter-bar')
    result = geometry(page, 'maintenance-filters')
    trigger = page.locator('#memoryDisclosureTrigger')
    reveal(page, trigger)
    activate(trigger, touch)
    expect(page.locator('#memoryList .work-result')).to_have_count(50)
    dialog_stick(page, 'memoryDisclosureDialog', '#memorySearch.dialog-filter-bar')
    page.locator('#memoryQuery').fill('合成记忆')
    activate(page.locator('#memorySearch button[type=submit]'), touch)
    expect(page.locator('#memoryList .work-result')).to_have_count(50)
    dialog_stick(page, 'memoryDisclosureDialog', '#memorySearch.dialog-filter-bar')
    geometry(page, 'memory-search')
    activate(page.locator('#memoryDisclosureClose'), touch)
    return result


def landscape_checks(page):
    result = []
    for tab, selector, item in (
        ('cinema', '#cinemaBrowseControls.list-filter-bar', '#cinemaLibraryTable .cinema-item'),
        ('transfers', '.transfer-toolbar.list-filter-bar', '#transfers > tr'),
        ('enhance', '.feature-filter-bar.list-filter-bar', '#featureList .feature'),
    ):
        navigate(page, tab)
        target = page.locator(item).nth(12)
        target.wait_for()
        reveal(page, target)
        box = target.bounding_box()
        assert 0 <= box['y'] < 390, (tab, box)
        state = page.locator(selector).evaluate('''element => {
          const r=element.getBoundingClientRect();
          const top=document.querySelector('.topbar').getBoundingClientRect().bottom;
          return {top:r.top,bottom:r.bottom,headerBottom:top,height:r.height,
            pinned:Math.abs(r.top-top)<3};
        }''')
        assert not state['pinned'] or state['bottom'] < 300, (tab, state)
        result.append(geometry(page, tab + '-landscape'))
    return result


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    widths = tuple(map(int, os.environ.get('VOD_UI_WIDTHS', '320,390,768,1440').split(',')))
    engines = os.environ.get('VOD_UI_ENGINES', 'chromium,webkit').split(',')
    themes = os.environ.get('VOD_UI_THEMES', 'light,dark').split(',')
    matrix, failures, errors = [], [], []
    with patch.object(fixture, 'Fixture', FilterFixture), fixture.serve_fixture() as (url, backend), sync_playwright() as driver:
        for engine in engines:
            options = {'args': ['--no-sandbox']} if engine == 'chromium' else {}
            if engine == 'chromium' and os.environ.get('VOD_BROWSER_EXECUTABLE'):
                options['executable_path'] = os.environ['VOD_BROWSER_EXECUTABLE']
            browser = getattr(driver, engine).launch(**options)
            for width in widths:
                for theme in themes:
                    context = browser.new_context(viewport={'width': width, 'height': 844},
                                                  color_scheme=theme, has_touch=width <= 768,
                                                  reduced_motion='reduce', locale='zh-CN')
                    page = context.new_page()
                    page.set_default_timeout(12000)
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text)
                            if message.type == 'error' else None)
                    page.route('https://image.tmdb.org/**', lambda route: route.fulfill(
                        body=poster_svg(route.request.url), content_type='image/svg+xml'))
                    page.goto(url + '#cinema')
                    page.locator('#token').fill(fixture.TOKEN)
                    page.locator('#connect button').click()
                    page.locator('#workspace').wait_for()
                    for check in (cinema_checks, transfer_checks, enhance_checks):
                        label = {'engine': engine, 'width': width, 'theme': theme, 'check': check.__name__,
                                 'text_scale': float(os.environ.get('VOD_UI_TEXT_SCALE', '1'))}
                        try:
                            result = check(page, width <= 768)
                            matrix.append({**label, 'result': result})
                        except Exception as error:
                            failures.append({**label, 'error': str(error)})
                            if engine == 'chromium':
                                page.screenshot(path=str(out / f'{engine}-{width}-{theme}-{check.__name__}-failed.png'),
                                                caret='initial')
                    if width == widths[0] and os.environ.get('VOD_UI_LANDSCAPE', '1') != '0':
                        page.set_viewport_size({'width': 844, 'height': 390})
                        try:
                            matrix.append({'engine': engine, 'width': 844, 'height': 390,
                                           'theme': theme, 'result': landscape_checks(page)})
                        except Exception as error:
                            failures.append({'engine': engine, 'width': 844, 'theme': theme,
                                             'check': 'landscape', 'error': str(error)})
                    context.close()
            browser.close()
        assert not backend.failures, backend.failures
        assert not backend.writes, backend.writes
    report = {'matrix': matrix, 'failures': failures, 'page_errors': errors,
              'scope': 'synthetic fixtures; viewport emulation, tap input and wheel scroll; no physical device'}
    (out / 'filter-bars-ui.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    assert not failures and not errors, report
    print(f'PASS {len(matrix)} filter-bar states; zero overflow, hidden controls, background scroll or writes.')


if __name__ == '__main__':
    main()
