"""Real Chromium acceptance against a loopback-only synthetic HTTP backend.

Run with packaged static assets and Playwright 1.56. No production app, account,
cloud API, persistent browser storage or external network is used. The HTML uses
the production CSP. Fixture values describe this test, never device health.
"""
import ast
from contextlib import contextmanager
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from quark_vod.admin_assets import ADMIN_HEADERS
from ui_media_fixture import catalogue, poster_svg
from verify_webui_refactor import (
    GROUPS, ROOT, ROUTES, RUN, TOKEN, WIDTHS, install_fixture,
)

OUT = Path(os.environ.get('VOD_UI_EVIDENCE', ROOT / 'evidence/ui-phase2'))
NOW = 1796443200
ITEM = {
    'id': 42, 'media_type': 'tv', 'title': '星际航线', 'year': '2026',
    'overview': '一次驶向未知星域的远征，让两代航行者重新理解归途与选择。',
    'poster': 'https://image.tmdb.org/t/p/w342/synthetic-orbit.svg',
    'next_air_date': '2026-12-06',
}
POSTER = '''<svg xmlns="http://www.w3.org/2000/svg" width="342" height="513" viewBox="0 0 342 513">
<defs><linearGradient id="sky" x2=".7" y2="1"><stop stop-color="#0c1e37"/>
<stop offset="1" stop-color="#2c525b"/></linearGradient>
<radialGradient id="planet"><stop stop-color="#bfd9cf"/><stop offset="1" stop-color="#507a80"/></radialGradient></defs>
<path fill="url(#sky)" d="M0 0h342v513H0z"/>
<g fill="#d0ebe3"><circle cx="58" cy="85" r="1.5"/><circle cx="271" cy="64" r="1"/>
<circle cx="249" cy="174" r="2"/><circle cx="96" cy="211" r="1"/><circle cx="290" cy="308" r="1"/></g>
<circle cx="194" cy="247" r="96" fill="url(#planet)"/>
<ellipse cx="171" cy="250" rx="170" ry="26" fill="none" stroke="#bfdbd5" stroke-opacity=".65" stroke-width="3" transform="rotate(-31 171 250)"/>
<path d="m139 166 34-19 27 19-27-5z" fill="#fff6d9"/>
<text x="30" y="405" fill="#e8f1ef" font-family="sans-serif" font-size="31" letter-spacing="8">星际航线</text>
<text x="32" y="435" fill="#a7c6c3" font-family="sans-serif" font-size="12" letter-spacing="5">ORBIT / 2026</text>
<text x="32" y="478" fill="#a7c6c3" font-family="sans-serif" font-size="10">SYNTHETIC ACCEPTANCE ARTWORK</text></svg>'''


@lru_cache(maxsize=1)
def features():
    """Use real catalog names/domains, with explicitly synthetic availability."""
    tree = ast.parse((ROOT / 'app/quark_vod/workbench_features.py').read_text())
    domain_map = next(ast.literal_eval(node.value) for node in tree.body
                      if isinstance(node, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == 'FEATURE_DOMAINS' for t in node.targets))
    result = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id != 'add':
            continue
        if len(node.args) < 3 or not all(isinstance(v, ast.Constant) for v in node.args[:3]):
            continue
        key, title, group = [v.value for v in node.args[:3]]
        status = 'retired' if key == 'auto_sync' else 'unconfigured' if key in ('danmaku', 'iptv') else 'disabled' if key == 'people' else 'available'
        result.append({'id': key, 'title': title, 'group': group,
                       'domain': domain_map.get(key, group), 'status': status,
                       'available': status != 'retired', 'configured': status != 'unconfigured',
                       'enabled': status == 'available', 'scope': 'work', 'scope_mode': 'work',
                       'reason': '合成验收状态；执行前仍需冻结预检。',
                       'operations': [{'id': 'nfo_identity', 'title': '校准已登记作品',
                                       'scopes': ['work', 'season', 'episode'], 'preview': True,
                                       'parameters': {'type': 'object', 'properties': {}}}] if key == 'identity' else []})
    result.append({'id': 'operation_metadata_orphan_cleanup', 'title': '孤立元数据与图片清理',
                   'domain': 'metadata', 'status': 'available', 'scope': 'global',
                   'scope_mode': 'global', 'operations': []})
    assert len(result) == 28
    return result


class Fixture:
    def __init__(self):
        # Parse once on the server owner thread. Python 3.11 AST parsing is not
        # safe under overlapping ThreadingHTTPServer requests on every route.
        features()
        self.calls, self.failures = [], []
        receiver = SimpleNamespace(route=lambda pattern, callback: setattr(self, 'fallback', callback))
        install_fixture(receiver, {}, self.calls, self.failures)

    def route(self, route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix('/services/vod')
        if path.startswith('/api/'):
            assert request.headers.get('authorization') == 'Bearer ' + TOKEN
            assert TOKEN not in request.url
        body = request.post_data_json or {}
        sources = [{'token': char * 24, 'name': name, 'size': size,
                    'quality': {'level': quality}, 'sources': [source],
                    'share_url': 'https://pan.quark.cn/s/synthetic-' + char}
                   for char, name, size, quality, source in [
                       ('a', '星际航线 S01 · 2160p HDR 国英双语', 8589934592, '4k', 'PanSou'),
                       ('b', '星际航线 第一季 · 1080p 中文字幕', 3221225472, '1080p', 'Spider'),
                       ('c', '星际航线 S01 · WEB-DL 无水印', 4294967296, '1080p', 'DSL')]]
        nodes = [
            {'id': 'pansou', 'name': 'PanSou 聚合搜索', 'provider': 'pansou', 'base': 'http://pansou.fixture', 'enabled': True},
            {'id': 'spider', 'name': '影视索引 Spider', 'provider': 'spider', 'spider': 'cms_json', 'base': 'https://spider.invalid', 'enabled': True},
            {'id': 'dsl', 'name': '规则搜索 DSL', 'provider': 'spider', 'spider': 'dsl_html', 'spider_rule': 'fixture-rule', 'spider_rule_version': 1, 'base': 'https://dsl.invalid', 'enabled': True},
            {'id': 'html', 'name': '网页搜索 HTML', 'provider': 'html', 'base': 'https://html.invalid', 'enabled': False},
            {'id': 'tg', 'name': '公开频道 TG', 'provider': 'tg_web', 'channels': ['fixture_public'], 'base': 'https://t.me', 'enabled': True},
        ]
        for node in nodes:
            node.update(timeout=6, path='/search')
        transfers = [dict(id=i, title=title, status=status, cat='剧集' if i != 2 else '电影',
                          season=1 if i != 2 else 0, episode=7 if i == 1 else 3,
                          file_size=size, updated_at=NOW - i * 1800,
                          recovery_available=i == 4, protected=i == 1,
                          protection_reason='手动保留' if i == 1 else '',
                          error='云端保存结果待核验，原任务仍保留。' if i == 4 else '')
                     for i, title, status, size in [
                         (1, '星际航线', 'done', 8589934592), (2, '远山来信', 'done', 4294967296),
                         (3, '雨夜调查', 'saving', 0), (4, '无声海岸', 'failed', 3221225472)]]
        settings = {'revision': 12, 'source': 'server', 'enabled': True, 'timezone': 'Asia/Shanghai',
                    'ai': {'enabled': True, 'base_url': 'https://model.fixture.invalid/v1',
                           'primary_model': 'fixture-primary', 'fallback_models': ['fixture-fallback'],
                           'reasoning': {'probe': 'none', 'subtitle': 'low', 'people': 'low', 'plot': 'high', 'filename': 'low'}},
                    'tasks': {'ai_night_worker': {'enabled': True, 'schedules': ['0 23 * * *'], 'timeout_seconds': 16200},
                              'airing_chase': {'enabled': True, 'schedules': ['0 */4 * * *'], 'timeout_seconds': 900},
                              'rss_subscriber': {'enabled': False, 'schedules': ['30 8 * * *'], 'timeout_seconds': 300},
                              'quality_upgrade': {'enabled': True, 'schedules': ['0 3 * * 0'], 'timeout_seconds': 1200}}}
        jobs = [{'id': key, 'label': label, 'description': desc} for key, label, desc in [
            ('ai_night_worker', '夜间资料维护', '巡检已登记作品，补全资料与字幕。'),
            ('airing_chase', '连载自动追更', '按登记季集寻找新近播出的内容。'),
            ('rss_subscriber', 'RSS 推荐订阅', '读取已配置片单，生成待查候选。'),
            ('quality_upgrade', '画质升级', '预检符合策略的更高画质候选。')]]
        replies = {
            '/api/admin/overview': {'stats': {'done': 48, 'failed': 2, 'playback_access_sessions': 126},
                'server_time': NOW, 'strm_summary': {'registered': 54, 'active_done': 48},
                'capability': {'cookie_alive': True, 'cookie_status': '已验证', 'openlist_writable': True,
                               'openlist_reason': '已核验写入权限', 'search_enabled_nodes': 4, 'last_probe_at': NOW - 300},
                'audit_summary': {'ok': 46, 'failed': 2, 'unknown': 6},
                'recent_transfers': [dict(row, size_gb=row['file_size'] / 1073741824) for row in transfers[:2]],
                'recent_plays': [{'id': 1, 'title': '星际航线', 'season': 1, 'episode': 7, 'played_at': NOW - 1800}]},
            '/api/admin/quota': {'quota_scope': 'account', 'account_total_gb': 1024, 'account_used_gb': 520,
                'total_gb': 180, 'quota_limit_gb': 400, 'quota_target_gb': 300, 'folder_count': 5,
                'top_folders': [{'name': '星际航线', 'size_gb': 80, 'modified': NOW - 1800}, {'name': '远山来信', 'size_gb': 36, 'modified': NOW - 7200}]},
            '/api/admin/cinema/discovery': {'code': 0, 'saved': catalogue()[:8],
                'watching': [row for row in catalogue() if row['media_type'] == 'tv'], 'trending': catalogue()},
            '/api/admin/cinema/search': {'code': 0, 'data': catalogue()},
            '/api/admin/cinema/catalogue': {'code': 0, 'item': ITEM, 'season': body.get('season', 1),
                                           'seasons': [{'number': n, 'name': f'第 {n} 季'} for n in (1, 2)],
                                           'episodes': [{'number': n, 'name': f'第 {n} 集', 'aired': n <= 20} for n in range(1, 25)]},
            '/api/admin/cinema/sources': {'code': 0, 'candidates': sources, 'partial': False},
            '/api/admin/cinema/files': {'code': 0, 'files': [{**sources[0], 'token': 'f' * 24, 'name': '星际航线.S01E01.2160p.mkv'}]},
            '/api/admin/cinema/add': {'code': 0, 'job': 'j' * 24, 'msg': '已提交合成任务'},
            '/api/admin/cinema/job': {'code': 0, 'state': 'ready', 'message': '合成文件已保存，播放入口检查通过。', 'play_url': '/services/vod/play?fixture=1', 'item': ITEM},
            '/api/admin/transfers': {'items': transfers, 'total': len(transfers), 'page': 1, 'size': 30},
            '/api/admin/plugins/config': {'version': 1, 'revision': 'd45f78c01a' + 'b' * 54, 'nodes': nodes},
            '/api/admin/plugins': {'generation': 8, 'enabled_count': 4,
                'spiders': ['cms_json', 'dsl_html'], 'spider_rules': [{'name': 'fixture-rule', 'version': 1, 'adapter': 'dsl_html'}],
                'spider_capabilities': [{'adapter': 'cms_json', 'search': True, 'detail': True, 'home': True, 'category': True, 'local_search': True, 'play_resolution': False}],
                'health': [{'node': node['id'], 'state': 'closed', 'attempts': 120 + i * 10, 'success_rate_24h': .97 - i * .03, 'p95_seconds': .42 + i * .17,
                            'ewma_seconds': .21, 'latency_samples': 120, 'candidates': 16, 'last_http_status': 200} for i, node in enumerate(nodes)],
                'sidecars': [{'node': 'pansou', 'name': 'PanSou', 'provider': 'pansou', 'reachable': True, 'status': 'ok', 'plugin_total': 12, 'active_plugins': 10,
                              'failing_plugins': 0, 'zero_yield_plugins': 2, 'channel_total': 5, 'ok_channels': 5, 'zero_yield_channels': 0, 'tg_reachable': True}]},
            '/api/admin/automation': settings,
            '/api/admin/automation/jobs': {'jobs': jobs},
            '/api/admin/automation/runs': {'runs': [
                {'id': RUN, 'task': 'workbench_operation', 'operation_title': '校准作品季集', 'scope_summary': '星际航线 · 第一季', 'status': 'complete', 'started_at': '2026-12-05T14:00:00+08:00', 'finished_at': '2026-12-05T14:02:00+08:00'},
                {'id': 'b' * 32, 'task': 'airing_chase', 'operation_title': '连载自动追更', 'scope_summary': '全部追更作品', 'status': 'queued', 'queued_at': '2026-12-05T15:00:00+08:00'}],
                'worker': {'status': 'idle'}, 'max_active': 2},
            '/api/admin/staging': {'items': [{'id': 1, 'title': '极昼之后', 'cat': '电影', 'year': 2026, 'status': 'pending', 'retry_count': 2, 'next_check_at': NOW + 7200}],
                                   'calendar': [{**ITEM, 'is_user_watching': True, 'typical_air_hour': 20}, {'id': 44, 'title': '雨夜调查', 'next_air_date': '2026-12-07', 'is_user_watching': True}]},
            '/api/admin/lifecycle': {
                'summary': {'saved': 80, 'saved_bytes': 107374182400, 'queued': 80, 'due': 0,
                            'queued_bytes': 107374182400, 'checked': 80, 'protected': 1,
                            'unresolved': 1, 'replaced': 1, 'owners': {'missing': 1}},
                'unresolved': [{'id': 90, 'title': '合成记录', 'successor': 91, 'save_started_at': NOW}],
                'protected': [{'transfer_id': 1, 'title': '合成记录', 'protections': ['missing']}],
                'queue': [{'id': i, 'transfer_id': i, 'title': f'到期作品 {i}', 'cat': '电影',
                           'due_at': NOW + i * 86400} for i in range(1, 81)],
                'pins': [{'cat': '剧集', 'title': f'保护作品 {i}', 'reason': 'manual',
                          'pinned_at': NOW - i * 86400} for i in range(1, 81)],
                'bans': [{'source_url': f'https://pan.quark.cn/s/synthetic-blocked-{i}',
                          'reason': '季集不符', 'expires_at': NOW + i * 604800} for i in range(1, 81)],
            },
            '/api/admin/workbench/features': {'version': 1, 'features': features()},
            '/api/admin/workbench/works': {'items': [{'key': 'registered-work', 'title': ITEM['title'], 'media_type': 'tv', 'year': 2026, 'cat': '剧集', 'season_count': 2, 'episode_count': 24}], 'total': 1},
            '/api/admin/workbench/works/registered-work': {'work': {'key': 'registered-work', 'title': ITEM['title'], 'media_type': 'tv', 'year': 2026},
                                                         'episodes': [{'season': season, 'episode': n} for season in (1, 2) for n in range(1, 25)], 'diagnostics': {}},
            '/api/admin/workbench/preview': {'preview_id': 'synthetic-preview', 'operation_id': 'nfo_identity', 'summary': {'作品': '星际航线', '范围': '第一季', '待校准文件': 2},
                                             'changes': [{'文件': 'S01E01.nfo', '操作': '校准登记季集'}], 'warnings': [], 'executable': True,
                                             'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()},
        }
        if path in replies:
            return route.fulfill(json=replies[path])
        return self.fallback(route)


@contextmanager
def serve_fixture():
    fixture = Fixture()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.dispatch()

        def do_POST(self):
            self.dispatch()

        def dispatch(self):
            data = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            request = SimpleNamespace(url='http://127.0.0.1' + self.path,
                                      headers={k.lower(): v for k, v in self.headers.items()},
                                      method=self.command, post_data_json=json.loads(data) if data else None)

            def fulfill(*, status=200, body=None, json=None, content_type=None, headers=None):
                import json as json_module
                if json is not None:
                    body, content_type = json_module.dumps(json, ensure_ascii=False), 'application/json'
                payload = (body or '').encode() if isinstance(body or '', str) else body
                self.send_response(status)
                for key, value in {**ADMIN_HEADERS, **(headers or {})}.items():
                    self.send_header(key, value)
                self.send_header('Content-Type', content_type or 'text/plain')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            try:
                if self.path == '/favicon.ico':
                    return fulfill(status=204)
                fixture.route(SimpleNamespace(request=request, fulfill=fulfill))
            except Exception as exc:
                fixture.failures.append(type(exc).__name__ + ': ' + str(exc))
                fulfill(status=500, json={'error': 'fixture_failure'})

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/services/vod/admin', fixture
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def layout(page, route, variant='default'):
    result = page.evaluate('''() => {
      const visible = e => e.checkVisibility({checkVisibilityCSS:true}) && !e.closest('[inert]');
      const minimum = innerWidth <= 720 ? 44 : 36;
      const controls = [...document.querySelectorAll('button, a.button, summary, input:not([type=hidden]):not([type=checkbox]):not([type=radio]), select, textarea')].filter(visible);
      return {
        clientWidth: document.documentElement.clientWidth,
        scrollWidth: document.documentElement.scrollWidth,
        short: controls.filter(e => { const b = e.getBoundingClientRect(); return b.height < minimum || b.width < minimum; })
          .map(e => ({id:e.id,tag:e.tagName,text:e.textContent.slice(0,45),width:e.getBoundingClientRect().width,height:e.getBoundingClientRect().height})),
        storage: localStorage.length + sessionStorage.length,
        tokenInDOM: document.documentElement.outerHTML.includes('synthetic-refactor-browser-token'),
        inlineStyles: document.querySelectorAll('[style], style, script:not([src])').length,
        inlineNodes: [...document.querySelectorAll('[style], style, script:not([src])')].map(e => e.outerHTML.slice(0, 240)),
        theme: document.documentElement.dataset.theme,
      };
    }''')
    assert result['scrollWidth'] <= result['clientWidth'], (route, variant, result)
    assert not result['short'], (route, variant, result['short'])
    assert result['storage'] == 0 and not result['tokenInDOM'], (route, result)
    assert result['inlineStyles'] == 0, (route, result)
    return {'route': route, 'variant': variant, **result}


def capture(page, name, full_page=True):
    for close in page.locator('.toast button').all():
        if close.is_visible() and close.evaluate('(e) => !document.querySelector("dialog:modal") || e.closest("dialog:modal")'):
            close.click()
    page.evaluate('window.scrollTo(0, 0)')
    # Keeping the caret avoids Playwright adding/restoring empty style attributes
    # on every input, so the strict no-inline-style assertion measures product DOM.
    page.screenshot(path=str(OUT / name), full_page=full_page, animations='disabled', caret='initial')


def navigate(page, tab):
    direct = page.locator('[data-page="' + tab + '"]')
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
            page.locator('#panel-admin').wait_for(state='visible')
            direct = page.locator('[data-page="' + tab + '"]')
        if direct.is_visible():
            direct.click()
            page.locator('#panel-' + tab).wait_for(state='visible')
            page.wait_for_timeout(90)
            return
    toggle = page.locator('#mobileNavToggle')
    if toggle.is_visible():
        # Follow the drawer's explicit state instead of racing its closing
        # visibility transition after Escape or a same-page navigation.
        if toggle.get_attribute('aria-expanded') != 'true':
            page.locator('#workspaceRail').wait_for(state='hidden')
            toggle.click()
        page.locator('[data-group=' + GROUPS[tab] + ']').click()
        page.locator('#workspaceRail').wait_for(state='hidden')
    else:
        if tab == 'cinema' and page.locator('.back-to-cinema').is_visible():
            page.locator('.back-to-cinema').click()
            page.locator('#panel-cinema').wait_for(state='visible')
            page.wait_for_timeout(90)
            return
        page.locator('[data-group=' + GROUPS[tab] + ']').click()
    if page.locator('#tab-' + tab).get_attribute('aria-selected') != 'true':
        page.locator('#tab-' + tab).click()
    page.locator('#panel-' + tab).wait_for(state='visible')
    page.wait_for_timeout(90)


def expand_cinema(page):
    page.locator('#cinemaGroups .cinema-item').first.click()
    page.locator('#cinemaEpisodes button').first.wait_for()
    page.locator('#cinemaSmart').click()
    page.locator('#cinemaPreview').wait_for(state='visible')
    page.locator('#cinemaSources').get_by_role('button', name='检查包内文件', exact=True).first.click()
    page.wait_for_function("() => document.querySelector('#cinemaSources').textContent.includes('找到 1 个文件')")
    assert page.locator('#cinemaFiles').evaluate('(e) => e instanceof HTMLDialogElement && e.open')
    page.locator('#cinemaFilesClose').click()
    page.locator('#cinemaFiles').wait_for(state='detached')
    page.locator('#cinemaPoster img').evaluate('(e) => e.decode()')


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    errors, console_errors, http_errors, failed_requests, matrix, screenshots = [], [], [], [], [], []
    quick = os.environ.get('VOD_UI_QUICK') == '1'
    widths = tuple(map(int, os.environ['VOD_UI_WIDTHS'].split(','))) if os.environ.get('VOD_UI_WIDTHS') else WIDTHS
    with serve_fixture() as (url, fixture), sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get('VOD_BROWSER_EXECUTABLE', '/ms-playwright/chromium-1194/chrome-linux/chrome'),
            headless=True, args=['--no-sandbox'])
        for width in ((1440, 390) if quick else widths):
            for theme in (('light',) if quick else ('light', 'dark')):
                context = browser.new_context(viewport={'width': width, 'height': 900 if width > 500 else 844},
                                              color_scheme=theme, reduced_motion='reduce')
                page = context.new_page()
                page.set_default_timeout(12000)
                page.on('pageerror', lambda e: errors.append(e.stack or str(e)))
                page.on('console', lambda msg: console_errors.append(msg.text) if msg.type == 'error' else None)
                page.on('response', lambda response: http_errors.append({'url': response.url, 'status': response.status}) if response.status >= 400 else None)
                page.on('requestfailed', lambda request: failed_requests.append({'url': request.url, 'failure': request.failure}))
                page.route('https://image.tmdb.org/**', lambda route: route.fulfill(
                    body=poster_svg(route.request.url), content_type='image/svg+xml'))
                response = page.goto(url + '#cinema')
                assert response.headers['content-security-policy'] == ADMIN_HEADERS['Content-Security-Policy']
                page.locator('#token').wait_for()
                matrix.append({'width': width, 'theme': theme, **layout(page, 'connect')})
                if width == 1440 and theme == 'light':
                    name = 'pc-1440-light-connect.png'
                    capture(page, name)
                    screenshots.append(name)
                page.locator('#token').fill(TOKEN)
                page.locator('#connect button').click()
                page.locator('#workspace').wait_for(state='visible')
                for tab in ROUTES:
                    navigate(page, tab)
                    if tab == 'cinema':
                        discover_nav = page.locator('header.topbar .cinema-nav button').filter(
                            has_text='发现')
                        if discover_nav.is_visible():
                            discover_nav.click()
                        else:
                            page.locator('.mobile-bottom button').filter(has_text='片库').click()
                        page.wait_for_function("document.querySelectorAll('#cinemaLibraryTable .cinema-item').length === 12")
                        matrix.append({'width': width, 'theme': theme, **layout(page, 'cinema', 'poster-home')})
                        cards = page.locator('#cinemaLibraryTable .cinema-item')
                        assert cards.count() == 12
                        assert page.locator('#cinemaLibraryTable img').count() == 8
                        assert page.locator('#cinemaLibraryTable .cinema-poster-placeholder').count() == 4
                        poster_layout = cards.evaluate_all('''items => {
                          const boxes = items.map(item => item.querySelector('.cinema-poster-visual').getBoundingClientRect());
                          return {
                            firstRow: boxes.filter(box => Math.abs(box.top - boxes[0].top) < 1).length,
                            visible: boxes.filter(box => box.top >= 0 && box.bottom <= innerHeight).length,
                            overlaps: items.filter(item => {
                              const title = item.querySelector('.cinema-cover-title');
                              const badge = item.querySelector('.cinema-poster-saved');
                              return title && badge && title.getBoundingClientRect().bottom > badge.getBoundingClientRect().top;
                            }).map(item => item.textContent),
                          };
                        }''')
                        assert not poster_layout['overlaps'], (width, theme, poster_layout)
                        if width == 1440:
                            assert 5 <= poster_layout['firstRow'] <= 6, poster_layout
                        if width == 390:
                            assert poster_layout['firstRow'] in (2, 3) and poster_layout['visible'] >= 4, poster_layout
                        for image in page.locator('#cinemaLibraryTable img').all():
                            assert image.get_attribute('loading') == 'lazy'
                            assert image.get_attribute('decoding') == 'async'
                            assert image.get_attribute('referrerpolicy') == 'no-referrer'
                        if width in (1440, 390):
                            page.locator('#cinemaLibraryTable img').evaluate_all(
                                'images => Promise.all(images.map(image => image.decode()))')
                            name = f'{"pc-1440" if width == 1440 else "mobile-390"}-{theme}-cinema-home.png'
                            capture(page, name)
                            screenshots.append(name)
                        expand_cinema(page)
                        assert page.locator('#cinemaSeason:visible').count() == 1
                        assert page.locator('.season-pills:visible').count() == 0
                        matrix.append({'width': width, 'theme': theme, **layout(page, 'cinema', 'single-season-selector')})
                    elif tab == 'automation':
                        page.wait_for_function("() => document.querySelectorAll('#automationJobs article').length === 4")
                    elif tab == 'sources':
                        page.wait_for_function("() => document.querySelectorAll('#sourceList > .source').length === 5")
                    elif tab == 'enhance':
                        page.wait_for_function("() => document.querySelectorAll('#featureList button').length === 28")
                        page.locator('#workSearch button').click()
                        page.locator('#workResults button').first.click()
                        page.locator('#workTitle').wait_for(state='visible')
                    elif tab == 'overview':
                        page.locator('#quota').click()
                        page.locator('#quotaProgress svg').wait_for()
                        matrix.append({'width': width, 'theme': theme, **layout(page, tab, 'space-dialog')})
                        page.locator('#quotaDialogClose').click()
                        if width <= 960:
                            page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
                            page.locator('#tab-lifecycle').click()
                            page.locator('#panel-lifecycle').wait_for(state='visible')
                            page.wait_for_timeout(80)
                            assert page.evaluate('window.scrollY') <= 1
                            page.locator('#tab-overview').click()
                            page.locator('#panel-overview').wait_for(state='visible')
                            page.wait_for_timeout(80)
                    elif tab == 'lifecycle':
                        assert page.locator('#expiryRows > tr').count() == 80
                        assert page.locator('#pinRows > tr').count() == 80
                        assert page.locator('#banRows > tr').count() == 80
                        if width == 390:
                            capture(page, 'mobile-390-' + theme + '-lifecycle-top.png', full_page=False)
                        page.locator('#lifecycleAnchors').get_by_role('button', name='作品保护').click()
                        section_top = page.locator('#lifecyclePins').evaluate('(e) => e.getBoundingClientRect().top')
                        anchors_bottom = page.locator('#lifecycleAnchors').evaluate('(e) => e.getBoundingClientRect().bottom')
                        assert abs(section_top - anchors_bottom - 12) <= 2, (section_top, anchors_bottom)
                        page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
                        page.wait_for_timeout(80)
                        geometry = page.evaluate('''() => {
                          const rect = element => {
                            const box = element.getBoundingClientRect();
                            return {top: box.top, bottom: box.bottom, left: box.left, right: box.right};
                          };
                          const topbar = document.querySelector('.topbar');
                          const groupTabs = document.querySelector('#storageGroupTabs');
                          const anchors = document.querySelector('#lifecycleAnchors');
                          const rows = ['#expiryRows', '#pinRows', '#banRows'].map(selector => {
                            const row = document.querySelector(selector + ' > tr:not(:has(.empty-cell))');
                            if (!row) return null;
                            return {
                              title: rect(row.querySelector('td:first-child')),
                              action: rect(row.querySelector('td[data-label="操作"]')),
                            };
                          });
                          return {
                            topbar: rect(topbar),
                            groupTabs: groupTabs && getComputedStyle(groupTabs).display !== 'none' ? rect(groupTabs) : null,
                            anchors: rect(anchors),
                            rows,
                          };
                        }''')
                        assert geometry['anchors']['top'] >= geometry['topbar']['bottom'] - 1, geometry
                        if geometry['groupTabs']:
                            assert abs(geometry['groupTabs']['top'] - geometry['topbar']['bottom']) <= 2, geometry
                            assert abs(geometry['anchors']['top'] - geometry['groupTabs']['bottom']) <= 2, geometry
                        else:
                            assert abs(geometry['anchors']['top'] - geometry['topbar']['bottom']) <= 2, geometry
                        if width <= 720:
                            for row in geometry['rows']:
                                assert row is not None and abs(row['title']['top'] - row['action']['top']) <= 2, geometry
                        if width == 390:
                            page.screenshot(path=str(OUT / ('mobile-390-' + theme + '-lifecycle-bottom.png')),
                                            full_page=False, animations='disabled', caret='initial')
                        before = len(fixture.calls)
                        page.locator('#lifecycleAnchors').get_by_role('button', name='作品保护').click()
                        section_top = page.locator('#lifecyclePins').evaluate('(e) => e.getBoundingClientRect().top')
                        anchors_bottom = page.locator('#lifecycleAnchors').evaluate('(e) => e.getBoundingClientRect().bottom')
                        assert section_top >= anchors_bottom + 8, {'section_top': section_top, 'anchors_bottom': anchors_bottom}
                        assert len(fixture.calls) == before, fixture.calls[before:]
                        page.locator('#pinRows > tr').first.get_by_role('button', name='取消标记').click()
                        page.locator('#confirmDialog').wait_for(state='visible')
                        page.locator('#confirmDialogCancel').click()
                        page.locator('#confirmDialog').wait_for(state='hidden')
                        assert len(fixture.calls) == before, fixture.calls[before:]
                        page.locator('#lifecycleAnchors').get_by_role('button', name='坏源黑名单').click()
                        page.locator('#banRows > tr').first.get_by_role('button', name='解除拉黑').click()
                        page.locator('#confirmDialog').wait_for(state='visible')
                        page.locator('#confirmDialogCancel').click()
                        page.locator('#confirmDialog').wait_for(state='hidden')
                        assert len(fixture.calls) == before, fixture.calls[before:]
                    elif tab == 'configuration':
                        page.wait_for_function("() => !document.querySelector('#configurationFields').disabled")
                    page.wait_for_timeout(90)
                    matrix.append({'width': width, 'theme': theme, **layout(page, tab)})
                    selected = (width == 1440 and (theme == 'light' and tab in ('cinema', 'transfers', 'automation', 'sources', 'enhance', 'overview', 'configuration')
                                or theme == 'dark' and tab in ('cinema', 'sources', 'automation'))
                                or width == 390 and theme == 'light' and tab in ('cinema', 'transfers'))
                    if selected:
                        screen = 'cinema-detail' if tab == 'cinema' else 'settings' if tab == 'configuration' else tab
                        name = f'{"pc-1440" if width == 1440 else "mobile-390"}-{theme}-{screen}.png'
                        capture(page, name)
                        screenshots.append(name)
                    disclosures = {'sources': ['#sourceList > .source > .disclosure-trigger'],
                                   'automation': ['#automationAiDisclosureTrigger', '.job-edit > .disclosure-trigger'],
                                   'enhance': ['#memoryDisclosureTrigger', '#skipDisclosureTrigger'],
                                   'configuration': ['#runtimeOpenListTrigger', '#runtimeMountsTrigger', '#runtimeCinemaTrigger',
                                                     '#runtimeAiTrigger', '#runtimeCookieTrigger', '#quarkOfficialOAuthTrigger',
                                                     '#integrationSubscriptionsTrigger', '#integrationLinksTrigger'],
                                   'notifications': ['#notificationCredentialsTrigger', '#notificationGuideTrigger'],
                                   'transfers': ['.transfer-details > .disclosure-trigger'],
                                   'lifecycle': ['#pinEditorTrigger', '#banEditorTrigger'],
                                   'staging': ['#stagingRows .disclosure-trigger', '#calendarRows .disclosure-trigger']}
                    if tab in disclosures:
                        if tab == 'automation':
                            page.locator('#automationSettingsTab').click()
                        for selector in disclosures[tab]:
                            if tab == 'staging':
                                page.locator('#stagingCalendarTab' if selector.startswith('#calendarRows') else '#stagingPoolTab').click()
                            trigger = page.locator('#panel-' + tab).locator(selector).first
                            trigger.click()
                            page.wait_for_timeout(90)
                            dialog = page.locator('dialog.cinema-dialog[open]')
                            assert dialog.count() == 1, (tab, selector)
                            assert dialog.evaluate('(e) => e.matches(":modal") && e.contains(document.activeElement)')
                            bounds = dialog.bounding_box()
                            assert bounds and bounds['x'] >= 0 and bounds['width'] <= width
                            if width <= 720:
                                viewport_height = 900 if width > 500 else 844
                                assert abs(bounds['y'] + bounds['height'] - viewport_height) <= 2, bounds
                            matrix.append({'width': width, 'theme': theme, **layout(page, tab, selector)})
                            if width in (1440, 390) and theme == 'light':
                                name = f'{width}-{tab}-{selector.split()[0].replace("#", "").replace(".", "")}.png'
                                capture(page, name, full_page=False)
                                screenshots.append(name)
                            page.keyboard.press('Escape')
                            assert dialog.count() == 0
                            assert trigger.evaluate('(e) => e === document.activeElement')
                    if tab == 'enhance':
                        page.locator('[data-feature=identity]').click()
                        page.wait_for_function("() => document.querySelector('#operationPanel').getBoundingClientRect().top < innerHeight")
                        page.locator('#featureOperations button').first.click()
                        page.locator('#operationPreview').click()
                        page.locator('#previewResult[data-state=ready]').wait_for()
                        assert page.get_by_role('button', name='确认执行', exact=True).is_disabled()
                        matrix.append({'width': width, 'theme': theme, **layout(page, tab, 'frozen-preview-unconfirmed')})
                        page.locator('#featureDialogClose').click()
                    if tab == 'automation':
                        page.evaluate('(run) => { location.hash = "#tasks/" + run; }', RUN)
                        page.locator('#runDetail').wait_for()
                        matrix.append({'width': width, 'theme': theme, **layout(page, tab, 'run-deep-link')})
                        page.locator('#runDetailClose').click()
                    if width == 390 and theme == 'light' and tab == 'cinema':
                        page.locator('#mobileNavToggle').click()
                        matrix.append({'width': width, 'theme': theme, **layout(page, 'drawer')})
                        name = 'mobile-390-light-drawer.png'
                        capture(page, name, full_page=False)
                        screenshots.append(name)
                        page.keyboard.press('Escape')
                        page.locator('#workspaceRail').wait_for(state='hidden')
                context.close()
                print(json.dumps({'width': width, 'theme': theme, 'routes': len(ROUTES), 'result': 'passed'}), flush=True)
        browser.close()
        assert not fixture.failures, fixture.failures
    assert not errors, errors
    assert not console_errors, console_errors
    assert not http_errors, http_errors
    assert not failed_requests, failed_requests
    report = {'result': 'passed', 'backend': 'loopback ThreadingHTTPServer, production CSP, synthetic data',
              'matrix': matrix, 'screenshots': screenshots, 'page_errors': errors,
              'console_errors': console_errors, 'http_errors': http_errors, 'failed_requests': failed_requests}
    checks = OUT / 'checks'
    checks.mkdir(exist_ok=True)
    (checks / 'ui-phase2-matrix.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': 'passed', 'matrix_checks': len(matrix), 'screenshots': len(screenshots)}))


if __name__ == '__main__':
    main()
