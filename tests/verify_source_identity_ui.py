"""Browser acceptance for naming ambiguity, explicit confirmation and revocation."""
import json
import os
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
import verify_ui_phase2 as phase2
from ui_media_fixture import poster_svg

TOKEN = phase2.TOKEN
LONG = '未知分享／长目录与双语文件名用于确认映射的布局验收'
OPTIONS = [{'token': 'directory-option-synthetic', 'directory': LONG, 'files': 76, 'bound': False, 'stale': False}]


class IdentityFixture(phase2.Fixture):
    def __init__(self):
        super().__init__()
        self.bound = False
        self.identity_calls = []

    def route(self, route):
        path = urlsplit(route.request.url).path
        data = route.request.post_data_json or {}
        if '/api/' in path:
            assert route.request.headers.get('authorization') == 'Bearer '+TOKEN
        if path.endswith('/sources'):
            return route.fulfill(json={'code': 0, 'candidates': [{'token': 'source-synthetic',
                'name': '待确认的合成作品目录 · 原始分享', 'sources': ['合成验收'],
                'inspection_state': 'needs_resolution', 'match_count': 0}]})
        if path.endswith('/files'):
            options = [dict(OPTIONS[0], bound=self.bound)]
            return route.fulfill(json={'code': 0, 'state': 'matched' if self.bound else 'needs_resolution',
                'identity_options': options,
                'files': [{'token': 'leaf-synthetic', 'name': LONG+'.E01.mp4', 'size': 1024**3}] if self.bound else [],
                'tree': [{'dir': LONG, 'files': [{'name': 'E01.mp4', 'relative_path': LONG+'/E01.mp4',
                    'size': 1024**3, 'duration': 3600, 'matched': self.bound,
                    'filter_reason': '' if self.bound else '作品身份尚待确认', 'episode_hint': 1}]}]})
        if '/identity-' in path:
            assert set(data) == {'token'}
            self.identity_calls.append(path.rsplit('/', 1)[-1])
            if path.endswith('/identity-preview'):
                return route.fulfill(json={'code': 0, 'preview_token': 'preview-synthetic',
                    'title': '星际航线', 'year': '2026', 'season': 1, 'directory': LONG,
                    'files': [{'name': f'{LONG}.Example.2026.E{n:02}.WEB-DL.4K.mp4',
                        'episode': n, 'size': 1024**3} for n in range(1, 77)], 'excluded': [], 'expires_in': 300})
            if path.endswith('/identity-confirm'):
                assert data['token'] == 'preview-synthetic'
                self.bound = True
                return route.fulfill(json={'code': 0, 'binding_saved': True})
            if path.endswith('/identity-revoke'):
                self.bound = False
                return route.fulfill(json={'code': 0})
            return route.fulfill(json={'code': 0, 'state': 'complete', 'message': '集数已能直接识别，请核对映射'})
        if path.endswith(('/add', '/replace', '/populate-season')):
            raise AssertionError('browser confirmation must not save media')
        return super().route(route)


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    results, errors = [], []
    with patch.object(phase2, 'Fixture', IdentityFixture), phase2.serve_fixture() as (url, fixture), sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.environ['VOD_BROWSER_EXECUTABLE'],
            headless=True, args=['--no-sandbox'])
        for width in (1440, 390, 320):
            for theme in ('light', 'dark'):
                fixture.bound = False
                context = browser.new_context(viewport={'width': width, 'height': 900 if width > 500 else 844},
                    color_scheme=theme, reduced_motion='reduce')
                page = context.new_page()
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('https://image.tmdb.org/**', lambda route: route.fulfill(
                    body=poster_svg(route.request.url), content_type='image/svg+xml'))
                page.goto(url+'#cinema')
                page.locator('#token').fill(TOKEN)
                page.locator('#connect button').click()
                page.locator('#cinemaLibraryTable .cinema-item').first.click()
                page.locator('#cinemaEpisodes button').first.wait_for()
                page.locator('#cinemaSourcesButton').click()
                page.locator('#cinemaSources [aria-label="检查包内文件"]').first.click()
                page.locator('#cinemaIdentityPreview').wait_for()
                assert page.locator('#cinemaFiles .source-play').count() == 0
                page.locator('#cinemaIdentityPreview').click()
                page.locator('#cinemaIdentityConfirm').wait_for()
                assert page.locator('.source-identity-mapping li').count() == 76
                measurement = page.evaluate('''() => {
                    const dialog = document.querySelector('#cinemaFiles');
                    const box = dialog.getBoundingClientRect();
                    const panel = document.querySelector('.source-identity-panel');
                    return {pageOverflow: document.documentElement.scrollWidth > innerWidth + 1,
                      panelOverflow: panel.scrollWidth > panel.clientWidth + 1,
                      dialogFits: box.left >= -1 && box.right <= innerWidth + 1,
                      confirmHeight: document.querySelector('#cinemaIdentityConfirm').getBoundingClientRect().height};
                }''')
                assert not measurement['pageOverflow'] and not measurement['panelOverflow'] and measurement['dialogFits'], measurement
                if width < 500:
                    assert measurement['confirmHeight'] >= 44
                if width in (1440, 390):
                    page.locator('#cinemaIdentityPreview').scroll_into_view_if_needed()
                    page.screenshot(path=str(out/f'identity-{width}-{theme}.png'))
                    page.locator('#cinemaIdentityConfirm').scroll_into_view_if_needed()
                    page.screenshot(path=str(out/f'identity-confirm-{width}-{theme}.png'))
                page.locator('#cinemaIdentityConfirm').click()
                page.locator('#cinemaFiles .source-play').wait_for()
                page.get_by_role('button', name='撤销目录确认', exact=True).click()
                page.locator('#cinemaFiles .source-play').wait_for(state='detached')
                page.locator('#cinemaIdentityPreview').wait_for()
                assert page.locator('#cinemaFiles .source-play').count() == 0
                page.keyboard.press('Escape')
                page.locator('#cinemaFiles').wait_for(state='detached')
                assert page.locator('#cinemaSources [aria-label="检查包内文件"]').first.evaluate('(el) => el === document.activeElement')
                assert page.evaluate('localStorage.length + sessionStorage.length') == 0
                results.append({'width': width, 'theme': theme, 'mapping_rows': 76,
                                'confirm_revoke': True, **measurement})
                context.close()
        browser.close()
        assert not fixture.failures, fixture.failures
        assert not errors, errors
        assert len(fixture.identity_calls) == 18
    receipt = {'result': 'passed', 'matrix': results, 'browser_errors': errors,
               'cloud_write_requests': 0, 'identity_calls': 18}
    (out/'source-identity-browser.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps({'result': 'passed', 'cases': len(results), 'cloud_write_requests': 0}))


if __name__ == '__main__':
    main()
