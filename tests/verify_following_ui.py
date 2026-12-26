"""Check the cinema following list and schedule against local synthetic data."""
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from ui_media_fixture import catalogue, poster_svg
from ui_navigation import cinema_section, set_theme
from verify_ui_phase2 import TOKEN, serve_fixture


def check_series(page):
    metrics = page.evaluate("""() => {
      const rect = node => node.getBoundingClientRect();
      const rows = [...document.querySelectorAll('#cinemaLibraryTable [role=listitem]')];
      const covers = rows.map(row => rect(row.querySelector('.record-thumb')));
      const bar = rect(document.querySelector('.mobile-bottom'));
      const limit = bar.height ? bar.top : innerHeight;
      const heading = rect(document.querySelector('.cinema-browse-header'));
      return {
        first: Math.round(rect(rows[0]).top),
        columns: rows.filter(row => Math.abs(rect(row).top - rect(rows[0]).top) < 1).length,
        visible: rows.filter(row => rect(row).bottom <= limit).length,
        banner: Math.round(heading.height),
        badCovers: covers.filter(r => !r.width || Math.abs(r.width * 1.5 - r.height) > 1).length,
        actions: rows.map(row => row.querySelectorAll('button').length),
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    }""")
    width = page.viewport_size['width']
    assert metrics['overflow'] <= 1 and metrics['badCovers'] == 0, metrics
    assert metrics['banner'] < 105 and metrics['actions'] == [1] * len(metrics['actions']), metrics
    assert metrics['columns'] == (2 if width >= 961 else 1), metrics
    if width in (320, 390):
        assert metrics['visible'] >= (3 if width == 320 else 5), metrics
    return metrics


def follow(page, url, width, theme):
    items = [dict(row, season=1, next_air_date='2026-12-27')
             for row in catalogue() if row['media_type'] == 'tv']
    items[1].update(title='雨夜调查：消失的列车与走失的旅人', cat='综艺')
    items[2].update(title='WithoutSpaces' * 6, poster='https://image.tmdb.org/t/p/w500/broken.jpg')
    items += [dict(row, id=row['id'] + batch * 100) for batch in range(1, 7) for row in items]
    days = [dict(row, tmdb_id=row['id'], typical_air_hour=0 if i % 2 else None, is_user_watching=i == 0,
                 next_air_date='2098-12-27' if i % 2 else '2098-12-28') for i, row in enumerate(items)]
    calls = []

    def calendar(route):
        assert route.request.method == 'GET'
        calls.append('read')
        route.fulfill(json={'calendar': days, 'items': []})

    def poster(route):
        if route.request.url.endswith('broken.jpg'):
            return route.fulfill(body=b'broken', content_type='image/jpeg')
        route.fulfill(body=poster_svg(route.request.url), content_type='image/svg+xml')

    page.route('https://image.tmdb.org/**', poster)
    page.route('**/api/admin/cinema/discovery', lambda r: r.fulfill(json={
        'watching': items, 'saved': items[:1], 'trending': [], 'code': 0}))
    page.route('**/api/admin/staging?include_retired=1', calendar)
    page.goto(url + '#cinema')
    page.locator('#token').fill(TOKEN)
    page.locator('#connect button').click()
    page.locator('.cinema-hero .button-primary').wait_for()
    set_theme(page, theme)
    cinema_section(page, 'following')
    rows = page.locator('#cinemaLibraryTable [role=listitem]')
    expect(rows).to_have_count(len(items))
    page.evaluate('document.fonts.ready')
    metrics = check_series(page)
    expect(rows.nth(2).locator('.cinema-cover-letter')).to_be_visible()
    expect(page.get_by_text('自动检查已开启')).to_have_count(0)
    assert not calls
    tabs = page.locator('.cinema-following-tabs')
    page.evaluate('window.scrollTo(0, 900)')
    assert page.evaluate('scrollY') > 500
    assert abs(tabs.bounding_box()['y'] - page.locator('.topbar').bounding_box()['height']) < 2
    tabs.get_by_role('tab').last.click()
    schedule = page.locator('#followingCalendar')
    expect(schedule.get_by_role('heading')).to_have_count(2)
    expect(schedule.get_by_role('listitem')).to_have_count(len(days))
    expect(schedule.get_by_text('常见 00:00').first).to_be_visible()
    expect(schedule.get_by_role('button', name='有效排期')).to_have_attribute('aria-pressed', 'true')
    expect(schedule.locator('button.following-entry')).to_have_count(len(days))
    assert schedule.get_by_role('heading').first.bounding_box()['y'] >= tabs.bounding_box()['y']
    assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
    assert len(calls) == 1
    page.locator('#cinemaRefresh').click()
    expect(page.locator('#cinemaRefresh')).to_be_enabled()
    assert len(calls) == 2
    tabs.get_by_role('tab').last.press('ArrowLeft')
    expect(tabs.get_by_role('tab').first).to_be_focused()
    expect(rows.first).to_be_visible()
    rows.last.locator('button').click()
    expect(page.locator('#cinemaWork')).to_be_visible()
    page.go_back()
    expect(rows.last.locator('button')).to_be_focused()
    expect(rows.last).to_be_in_viewport()
    return metrics


def main():
    results = []
    with serve_fixture() as (url, backend), sync_playwright() as pw:
        for engine in ('chromium', 'webkit'):
            browser = getattr(pw, engine).launch()
            for width in (390, 320, 720, 960, 961, 1024, 1440):
                for theme in ('dark', 'light'):
                    height = 640 if width == 320 else 844 if width == 390 else 900
                    page = browser.new_page(viewport={'width': width, 'height': height},
                                            has_touch=width <= 960, color_scheme=theme,
                                            reduced_motion='reduce')
                    page.set_default_timeout(7000)
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
                    result = follow(page, url, width, theme)
                    assert not errors, errors
                    results.append(dict(engine=engine, width=width, theme=theme, **result))
                    page.close()
            browser.close()
        assert not backend.failures, backend.failures
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    (out / 'following.json').write_text(json.dumps(results, indent=2))
    print(f'Passed {len(results)} following layouts, schedule refreshes and return paths.')


if __name__ == '__main__':
    main()
