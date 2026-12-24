"""Synthetic share-profile UI matrix using production assets and strict CSP.

Uses the existing loopback fixture. No real account, upstream API or media write.
Set VOD_UI_EVIDENCE outside the repository and VOD_BROWSER_EXECUTABLE explicitly.
"""
import json
import os
from pathlib import Path
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

import verify_ui_phase2 as phase2
from ui_media_fixture import poster_svg
from verify_webui_refactor import TOKEN, WIDTHS

COUNTS = {'4k': 12, '2k': 2, '1080p': 31, '720p': 5, 'sd': 1, 'unknown': 3}
SUMMARY = {
    'status': 'truncated', 'quality_counts': COUNTS, 'scope_quality_counts': COUNTS,
    'can_auto_select': False, 'pending_count': 1,
    'reasons': [{'code': 'unknown_platform', 'count': 1}],
    'best_quality': {'tier': '4k'}, 'scope_best_quality': {'tier': '4k'},
    'matched_best_quality': {'tier': '4k'}, 'match_count': 1,
    'seasons': [{'season': s, 'videos': s + 7, 'episodes': 8, 'quality_counts': COUNTS} for s in (1, 2, 5)],
    'total_videos': 54, 'banned_videos': 1, 'archive_count': 2, 'subtitle_count': 3,
    'dir_count': 8, 'max_depth_seen': 4, 'truncated': True, 'truncation_reason': 'max_dirs', 'checked_at': 1,
}
LONG = 'LongUnbrokenReleaseName' * 8
DIRECTORY = '合成合集/星际航线/S01/1080P官中/' + LONG
TREE = [{'dir': DIRECTORY, 'files': [
    {'name': LONG + '.S01E01.mkv', 'relative_path': DIRECTORY + '/' + LONG + '.mkv',
     'size': 1073741824, 'duration': 5996, 'quality': {'tier': '1080p', 'label': '1080P (1920×1080)·夸克信息'}, 'matched': True},
    {'name': '其他季文件.S02E02.mkv', 'relative_path': DIRECTORY + '/其他季文件.mkv',
     'size': 2147483648, 'quality': {'tier': '4k'}, 'filter_reason': '季号不符'},
    {'name': '繁体字幕.ass', 'relative_path': DIRECTORY + '/繁体字幕.ass',
     'size': 1024, 'quality': {'tier': 'unknown'}, 'filter_reason': '字幕文件'},
]}]
SOURCES = [{'token': f'synthetic_profile_source_{index:02}', 'name': f'合成候选 {index} · {LONG}',
            'share_url': f'https://pan.quark.cn/s/synthetic{index}', 'quality': {'level': 'hd'},
            'sources': ['合成搜索节点']} for index in range(12)]


class ProfileFixture(phase2.Fixture):
    def route(self, route):
        path = urlsplit(route.request.url).path.removeprefix('/services/vod')
        body = route.request.post_data_json or {}
        if path in {'/api/admin/cinema/sources', '/api/admin/cinema/inspect-batch', '/api/admin/cinema/files',
                    '/api/admin/cinema/raw-search', '/api/admin/cinema/raw-files'}:
            assert route.request.headers.get('authorization') == 'Bearer ' + TOKEN
            self.calls.append({'path': path, 'body': body})
            if path.endswith('/sources'):
                return route.fulfill(json={'code': 0, 'candidates': SOURCES, 'batch_inspect_available': True})
            if path.endswith('/inspect-batch'):
                assert set(body) == {'tokens'} and 1 <= len(body['tokens']) <= 5
                time.sleep(0.1)
                states = ['matched', 'dead', 'zip_only', 'empty_media', 'missing']
                return route.fulfill(json={'code': 0, 'results': [
                    {'token': token, 'state': states[i], 'match_count': int(i == 0),
                     'summary': SUMMARY, 'quality': {'tier': '4k' if i == 0 else '1080p'}}
                    for i, token in enumerate(body['tokens'])]})
            if path.endswith('/files'):
                assert set(body) == {'token'}
                return route.fulfill(json={'code': 0, 'state': 'matched', 'summary': SUMMARY, 'tree': TREE,
                    'files': [{'token': 'synthetic_exact_leaf_token', 'name': LONG + '.S01E01.mkv',
                               'path': DIRECTORY + '/当前集.mkv', 'duration': 5996, 'size': 1073741824,
                               'quality': {'tier': '1080p'}}]})
            if path.endswith('/raw-search'):
                return route.fulfill(json={'code': 0, 'query': '合成分享', 'items': [SOURCES[0]]})
            assert set(body) == {'token'}
            return route.fulfill(json={'code': 0, 'state': 'matched', 'summary': SUMMARY, 'tree': TREE,
                                       'name': SOURCES[0]['name'], 'share_url': SOURCES[0]['share_url'], 'quality': {'tier': '4k'}})
        return super().route(route)


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    matrix, errors, console, http = [], [], [], []
    with patch.object(phase2, 'Fixture', ProfileFixture), phase2.serve_fixture() as (url, fixture), sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.environ['VOD_BROWSER_EXECUTABLE'],
                                         headless=True, args=['--no-sandbox'])
        for width in WIDTHS:
            for theme in ('light', 'dark'):
                context = browser.new_context(viewport={'width': width, 'height': 900 if width > 500 else 844},
                                              color_scheme=theme, reduced_motion='reduce')
                page = context.new_page()
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.on('console', lambda message: console.append(message.text) if message.type == 'error' else None)
                page.on('response', lambda response: http.append((response.status, response.url)) if response.status >= 400 else None)
                page.route('https://image.tmdb.org/**', lambda route: route.fulfill(body=poster_svg(route.request.url), content_type='image/svg+xml'))
                response = page.goto(url + '#cinema')
                assert response.headers['content-security-policy'] == phase2.ADMIN_HEADERS['Content-Security-Policy']
                page.locator('#token').fill(TOKEN)
                page.locator('#connect button').click()
                page.locator('#cinemaLibraryTable .cinema-item').first.click()
                page.locator('#cinemaEpisodes button').first.wait_for()
                page.locator('#cinemaSourcesButton').click()
                page.wait_for_function("() => document.querySelector('.cinema-inspect-bar')?.textContent.includes('已预检 5/12')")
                for variant in ('candidates', 'matches', 'tree', 'raw'):
                    if variant == 'matches':
                        page.locator('#cinemaSources [aria-label="检查包内文件"]').first.click()
                        page.locator('#cinemaFilesTable .source-play').wait_for()
                        assert '发行平台尚未识别' in page.locator('#cinemaFiles').inner_text()
                    elif variant == 'tree':
                        page.get_by_role('tab', name='全部文件树（3）', exact=True).click()
                        assert page.locator('#cinemaTreePanel button, #cinemaTreePanel a').count() == 0
                        page.locator('#cinemaTreePanel').scroll_into_view_if_needed()
                    elif variant == 'raw':
                        page.keyboard.press('Escape')
                        page.locator('#cinemaFiles').wait_for(state='detached')
                        assert page.locator('#cinemaSources [aria-label="检查包内文件"]').first.evaluate('(e) => e === document.activeElement')
                        page.go_back()
                        page.locator('#cinemaLibraryTable').wait_for()
                        page.locator('.search-tool').click()
                        page.locator('#cinemaKeyword').fill('合成分享')
                        page.locator('#cinemaRawSearch').click()
                        page.locator('[aria-label="检查网盘分享包内文件"]').click()
                        page.locator('#cinemaRawFiles .cinema-file-tree').wait_for()
                        assert page.locator('#cinemaRawFiles .cinema-file-tree button, #cinemaRawFiles .cinema-file-tree a').count() == 0
                        page.locator('#cinemaRawFiles .cinema-file-tree').scroll_into_view_if_needed()
                    result = phase2.layout(page, 'cinema', variant)
                    dialog = page.locator('dialog[open]').last
                    if dialog.count():
                        sizes = dialog.evaluate('(e) => ({scroll: e.scrollWidth, client: e.clientWidth})')
                        assert sizes['scroll'] <= sizes['client'] + 1, (width, theme, variant, sizes)
                        result['dialog'] = sizes
                    matrix.append({'width': width, 'theme': theme, **result})
                    if width in (1440, 390) and variant in ('tree', 'raw'):
                        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                        page.screenshot(path=str(out/f'{width}-{theme}-{variant}.png'), caret='initial')
                page.keyboard.press('Escape')
                page.locator('#cinemaRawFiles').wait_for(state='detached')
                assert page.locator('[aria-label="检查网盘分享包内文件"]').evaluate('(e) => e === document.activeElement')
                context.close()
        browser.close()
        assert not fixture.failures, fixture.failures
        assert not any(row.get('path', '').endswith(('/add', '/replace')) for row in fixture.calls)
    report = {'matrix': matrix, 'page_errors': errors, 'console_errors': console, 'http_errors': http}
    (out/'share-profile-ui.json').write_text(json.dumps(report, indent=2, ensure_ascii=False)+'\n')
    assert not errors and not console and not http, report
    print(f'PASS {len(matrix)} share-profile UI states; zero overflow, short controls, CSP/HTTP/console errors; focus restored.')


if __name__ == '__main__':
    main()
