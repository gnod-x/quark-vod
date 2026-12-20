"""Exercise the built programme picker against a loopback-only synthetic library."""
import os
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import verify_ui_phase2 as phase2
from ui_media_fixture import poster_svg
from verify_season_consistency_ui import SeasonFixture, _catalogue, _visible_layout
from verify_webui_refactor import TOKEN, WIDTHS


class ProgrammeFixture(SeasonFixture):
    def route(self, route):
        path = urlsplit(route.request.url).path
        body = route.request.post_data_json or {}
        if path.endswith('/cinema/catalogue'):
            payload = _catalogue(False)
            payload.update(season=2, seasons=[{'number': 1}, {'number': 2}],
                           programme={'status': 'ok', 'subscribed': False, 'follow': 'main',
                                      'pending': [
                                          {'kind': 'main', 'issue': 10, 'part': '上',
                                           'air_date': '2025-12-16'},
                                          {'kind': 'behind', 'label': '拍摄日记',
                                           'air_date': '2025-12-13'}]})
            payload['episodes'] = [
                {'number': 15, 'issue': 8, 'part': '上', 'kind': 'main', 'aired': True},
                {'number': 16, 'issue': 8, 'part': '下', 'kind': 'main', 'aired': True},
                {'number': 17, 'issue': 9, 'part': '上', 'kind': 'main', 'aired': True,
                 'saved': True, 'local': True, 'air_date': '2025-12-15'},
                {'number': 18, 'issue': 9, 'kind': 'bonus', 'aired': True},
            ]
            self.refreshed = body.get('refresh_variety', False)
            return route.fulfill(json=payload)
        if path.endswith('/cinema/subscribe'):
            self.subscribed = body
            return route.fulfill(json={'code': 0, 'msg': '已完成订阅'})
        return super().route(route)


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(exist_ok=True, parents=True)
    errors = []
    with patch.object(phase2, 'Fixture', ProgrammeFixture), sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ['VOD_BROWSER_EXECUTABLE'],
                                    args=['--no-sandbox'])
        with phase2.serve_fixture() as (url, fixture):
            for width in WIDTHS:
                for theme in ('light', 'dark'):
                    page = browser.new_page(viewport={'width': width, 'height': 844},
                                            color_scheme=theme, reduced_motion='reduce',
                                            has_touch=width <= 390)
                    page.set_default_timeout(12000)
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.route('https://image.tmdb.org/**', lambda route: route.fulfill(
                        body=poster_svg(route.request.url), content_type='image/svg+xml'))
                    page.goto(url + '#cinema')
                    page.locator('#token').fill(TOKEN)
                    page.locator('#connect button').click()
                    page.locator('#cinemaLibraryTable .cinema-item').first.click()
                    page.get_by_text('更新至第9期上').wait_for()
                    assert page.locator('#cinemaSeason').input_value() == '2'
                    assert page.locator('#cinemaEpisodes button[aria-pressed=true]').inner_text().startswith('上')
                    assert page.locator('#cinemaEpisodes details').count() == 2
                    _visible_layout(page)
                    page.get_by_text('网盘附加内容', exact=True).click()
                    page.get_by_text('拍摄日记', exact=False).wait_for()
                    page.locator('#cinemaEpisodes summary').last.click()
                    _visible_layout(page)
                    if width in (320, 1440) and theme == 'light':
                        page.locator('.programme').screenshot(path=out / f'programme-{width}.png')
                    page.get_by_role('button', name='第8期下', exact=False).click()
                    page.get_by_label('追更范围').select_option('all')
                    page.locator('#cinemaSubscribe').click()
                    page.get_by_text('更新追更', exact=True).wait_for()
                    assert fixture.subscribed['episode'] == 16 and fixture.subscribed['follow'] == 'all'
                    page.get_by_text('检查新一期', exact=True).click()
                    page.get_by_text('更新至第9期上').wait_for()
                    assert fixture.refreshed
                    assert page.locator('#cinemaEpisodes button[aria-pressed=true]').inner_text().startswith('下')
                    page.close()
        browser.close()
    assert not errors, errors
    print(f'Programme UI passed for {len(WIDTHS) * 2} viewport/theme pairs')


if __name__ == '__main__':
    main()
