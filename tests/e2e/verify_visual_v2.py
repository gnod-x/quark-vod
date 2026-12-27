"""Replayable dynamic V2 screenshots from the frozen, built application.

All application HTTP requests are fulfilled locally from final static assets or
synthetic fixture data. No production credential, cloud write or player is used.
Run: python tests/verify_visual_v2.py
"""
from datetime import datetime, timedelta, timezone
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'evidence/v2-visual'
os.environ['VOD_UI_EVIDENCE'] = str(OUT)
from verify_webui_refactor import install_fixture, navigate, TOKEN, RUN, ITEM

STATIC = ROOT / 'apps/server/src/quark_vod/static'
CONSENT = '我已核对作品范围、差异与警告，确认执行此次操作'
TITLE = '合成验证剧集：较长标题用于手机布局'
WORK = {
    'key': 'registered-work', 'title': TITLE, 'tmdb_id': 42,
    'media_type': 'tv', 'year': 2026, 'cat': '剧集', 'variant': 'HDR',
    'season_count': 2, 'episode_count': 3,
}


def static_hashes():
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(STATIC.glob('admin*'))
        if path.is_file()
    }


def install_visual_fixture(page, calls, unexpected, external):
    state = {}
    install_fixture(page, state, calls, unexpected)

    def route(handler):
        request = handler.request
        parsed = urlsplit(request.url)
        if parsed.hostname != 'fixture.test':
            external.append({'host': parsed.hostname, 'path': parsed.path, 'action': 'blocked'})
            return handler.abort('blockedbyclient')
        path = parsed.path.removeprefix('/services/vod')
        if path.startswith('/admin-assets/') or path in ('/admin', '/health'):
            return handler.fallback()
        assert TOKEN not in request.url
        assert request.headers.get('authorization') == 'Bearer ' + TOKEN
        assert request.method in ('GET', 'POST'), request.method
        body = request.post_data_json if request.post_data else None
        payload = None
        if path == '/api/admin/workbench/features':
            payload = {'version': 1, 'features': [
                {
                    'id': 'identity', 'title': 'NFO 身份校准', 'domain': 'metadata',
                    'scope': 'work', 'scope_mode': 'work', 'status': 'available',
                    'available': True, 'configured': True, 'enabled': True,
                    'last_verified': '仅合成 fixture 验证',
                    'description': '核对已登记作品与季集身份，先预检字段差异。',
                    'verification': '本画面仅展示合成验证数据，不代表真实媒体已修改。',
                    'operations': [{
                        'id': 'nfo_identity', 'title': '校准已登记作品',
                        'scopes': ['work', 'season', 'episode'], 'preview': True,
                        'parameters': {'type': 'object', 'properties': {}},
                    }],
                },
                {
                    'id': 'subtitle', 'title': '字幕广告清理', 'domain': 'subtitle',
                    'scope_mode': 'work', 'status': 'available',
                    'available': True, 'configured': True, 'enabled': False,
                    'last_verified': '尚无真实设备验证',
                    'operations': [{
                        'id': 'subtitle_clean', 'title': '预检字幕差异', 'preview': True,
                        'scopes': ['work', 'season', 'episode'],
                        'parameters': {'type': 'object', 'properties': {}},
                    }],
                },
                {
                    'id': 'avatar', 'title': '演员头像恢复', 'domain': 'people',
                    'scope_mode': 'work', 'status': 'unconfigured',
                    'available': True, 'configured': False, 'enabled': False,
                    'reason': '依赖尚未配置，保留只读能力说明。', 'operations': [],
                },
                {
                    'id': 'global', 'title': '全库元数据巡检', 'domain': 'metadata',
                    'scope_mode': 'global', 'status': 'disabled',
                    'available': True, 'configured': True, 'enabled': False,
                    'operations': [],
                },
            ]}
        elif path == '/api/admin/workbench/works':
            payload = {'items': [WORK], 'total': 1}
        elif path.startswith('/api/admin/workbench/works/'):
            payload = {
                'work': WORK,
                'episodes': [
                    {'season': 1, 'episode': 1},
                    {'season': 2, 'episode': 3},
                    {'season': 2, 'episode': 4},
                ],
                'diagnostics': {'summary': '仅使用服务端已登记身份；本次为合成验收范围。'},
            }
        elif path == '/api/admin/workbench/preview':
            assert request.method == 'POST'
            assert body == {
                'operation_id': 'nfo_identity',
                'scope': {'work_key': 'registered-work', 'season': 2, 'episode': 3},
                'parameters': {},
            }, body
            payload = {
                'preview_id': 'synthetic-frozen-preview-20261128',
                'operation_id': 'nfo_identity',
                'summary': {'files_checked': 3, 'files_changed': 1, 'protected_files': 0},
                'changes': [{
                    'file': 'S02E03.nfo', 'action': 'update',
                    'diff': [
                        {'field': 'title', 'before': '第三集（旧记录）', 'after': '第三集'},
                        {'field': 'season', 'before': '9', 'after': '2'},
                        {'field': 'episode', 'before': None, 'after': '3'},
                    ],
                }],
                'warnings': ['本次只读预检未修改媒体。执行前仍会重新核验身份与保护。'],
                'executable': True,
                'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
            }
        elif path == '/api/admin/automation/runs':
            payload = {
                'runs': [{
                    'id': RUN, 'task': 'workbench_operation', 'operation_id': 'nfo_identity',
                    'operation_title': '校准已登记作品', 'status': 'running',
                    'scope_summary': '合成验证剧集 · 第 2 季 · 第 3 集',
                    'started_at': '2026-11-28T12:00:00Z', 'settings_revision': 7,
                }],
                'worker': {'status': 'running', 'updated_at': datetime.now(timezone.utc).isoformat()},
                'max_active': 2,
            }
        elif path == '/api/admin/automation/runs/' + RUN:
            payload = {
                'run': {
                    'id': RUN, 'task': 'workbench_operation', 'operation_id': 'nfo_identity',
                    'operation_title': '校准已登记作品', 'status': 'running',
                    'scope_summary': '合成验证剧集 · 第 2 季 · 第 3 集',
                    'settings_revision': 7, 'started_at': '2026-11-28T12:00:00Z',
                },
                'progress': 0.64, 'cancellable': True, 'next_cursor': 3,
            }
        elif path == '/api/admin/automation/runs/' + RUN + '/events':
            payload = {
                'events': [] if 'after=3' in request.url else [
                    {'cursor': 1, 'stage': 'preview', 'message': '已核对登记身份与冻结清单。',
                     'at': '2026-11-28T12:00:00Z', 'count': 3, 'total': 3},
                    {'cursor': 2, 'stage': 'protect', 'message': '已核验收藏与观看保护。',
                     'at': '2026-11-28T12:00:02Z', 'count': 3, 'total': 3},
                    {'cursor': 3, 'stage': 'write', 'message': '合成任务正在等待安全写入边界。',
                     'at': '2026-11-28T12:00:04Z', 'count': 2, 'total': 3},
                ],
                'next_cursor': 3,
            }
        elif path == '/api/admin/overview':
            payload = {
                'stats': {'done': 18, 'failed': 2, 'playback_access_sessions': 42},
                'capability': {
                    'cookie_alive': True, 'cookie_status': '已验证（合成）',
                    'openlist_writable': True, 'openlist_reason': '合成写入权限已核验',
                    'enabled_nodes': 2, 'last_probe_at': '2026-11-28T12:00:00Z',
                },
                'strm_summary': {'registered': 36, 'active_done': 18},
                'audit_summary': {'ok': 12, 'failed': 2, 'unknown': 1},
                'recent_transfers': [{
                    'id': 1, 'title': TITLE, 'cat': '剧集', 'status': 'done',
                    'season': 2, 'episode': 3, 'updated_at': '2026-11-28T11:54:00Z',
                }],
                'recent_plays': [{
                    'id': 1, 'title': TITLE, 'season': 2, 'episode': 2,
                    'played_at': '2026-11-28T11:45:00Z',
                }],
            }
        elif path == '/api/admin/quota':
            payload = {
                'quota_scope': 'account', 'account_total_gb': 1024,
                'account_used_gb': 839.68, 'total_gb': 180,
                'quota_limit_gb': 400, 'quota_target_gb': 300, 'folder_count': 5,
                'top_folders': [
                    {'name': TITLE, 'size_gb': 80, 'modified': '2026-11-28T11:54:00Z'},
                    {'name': '合成纪录片合集', 'size_gb': 62, 'modified': '2026-11-27T10:00:00Z'},
                ],
            }
        elif path == '/api/admin/plugins/config':
            payload = {'version': 1, 'revision': 'a' * 64, 'nodes': [
                {'id': 'synthetic-primary', 'name': '合成主搜索源', 'provider': 'json',
                 'base': 'https://search.invalid', 'path': '/search', 'enabled': True, 'timeout': 4},
                {'id': 'synthetic-secondary', 'name': '合成备用搜索源', 'provider': 'json',
                 'base': 'https://backup.invalid', 'path': '/search', 'enabled': True, 'timeout': 6},
            ]}
        elif path == '/api/admin/plugins':
            payload = {'generation': 1, 'enabled_count': 2, 'providers': ['json'], 'health': [
                {'node': 'synthetic-primary', 'state': 'closed', 'attempts': 40,
                 'success_rate_24h': 0.925, 'ewma_seconds': 0.42, 'candidates': 18},
                {'node': 'synthetic-secondary', 'state': 'half_open', 'attempts': 20,
                 'success_rate_24h': 0.65, 'ewma_seconds': 1.6, 'candidates': 3},
            ]}
        elif path == '/play' or path.endswith('/run') or path.endswith('/cancel'):
            raise AssertionError('Visual evidence must never play or submit a task: ' + path)
        if payload is None:
            return handler.fallback()
        calls.append({'path': path, 'method': request.method})
        return handler.fulfill(json=payload)

    page.route('**/*', route)


def overview_service_geometry(page):
    return page.evaluate('''() => {
        const band = document.querySelector('#overviewCapabilities');
        const strip = band?.querySelector(':scope > .obi-strip');
        const button = band?.querySelector(':scope > button');
        if (!band || !strip || !button) return null;
        const bounds = node => {
            const box = node.getBoundingClientRect(), style = getComputedStyle(node);
            return {x: box.x, y: box.y, width: box.width, height: box.height,
                right: box.right, bottom: box.bottom, display: style.display,
                visibility: style.visibility, text: node.textContent.trim()};
        };
        const style = getComputedStyle(band);
        return {band: bounds(band), band_flex_direction: style.flexDirection,
            available_width: band.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
            strip: bounds(strip), slots: [...strip.children].map(bounds), button: bounds(button)};
    }''')


def assert_overview_service_mobile(obi):
    assert obi and len(obi['slots']) == 4, obi
    assert abs(obi['strip']['width'] - obi['available_width']) <= 2, obi
    assert obi['button']['y'] >= obi['strip']['bottom'] - 1, obi
    assert obi['band_flex_direction'] == 'column', obi
    slots = obi['slots']
    assert abs(slots[0]['x'] - slots[2]['x']) <= 1, obi
    assert abs(slots[1]['x'] - slots[3]['x']) <= 1, obi
    center = lambda slot: slot['y'] + slot['height'] / 2
    assert abs(center(slots[0]) - center(slots[1])) <= 1, obi
    assert abs(center(slots[2]) - center(slots[3])) <= 1, obi
    assert center(slots[2]) > center(slots[0]) and slots[1]['x'] > slots[0]['x'], obi
    assert min(slot['width'] for slot in slots) >= 110, obi
    obi['asserted_layout'] = 'full available band width, two by two slots, diagnostic button below'


def snapshot(page, name, width, theme, errors, calls, external, target, expect_texts, save_image=True):
    anchor = page.locator(target).first
    anchor.wait_for(state='visible')
    for text in expect_texts:
        assert text in anchor.inner_text(), (name, text, anchor.inner_text())
    if name == 'danger-dialog':
        assert page.locator('#confirmDialog').get_attribute('open') is not None
    elif name == 'mobile-drawer':
        assert page.locator('#mobileNavToggle').get_attribute('aria-expanded') == 'true'
    elif name.startswith('global-'):
        page.evaluate('window.scrollTo({top: 0, behavior: "instant"})')
    else:
        anchor.evaluate("""node => {
            const top = node.getBoundingClientRect().top + window.scrollY;
            window.scrollTo({top: Math.max(0, top - 116), behavior: 'instant'});
        }""")
    page.evaluate("""() => {
        window.getSelection()?.removeAllRanges();
        if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    }""")
    page.wait_for_timeout(100)
    geometry = page.evaluate("""() => {
        const visible = element => {
            const box = element.getBoundingClientRect(), style = getComputedStyle(element);
            return box.width > 0 && box.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
        };
        const metrics = node => {
            const box = node.getBoundingClientRect(), style = getComputedStyle(node);
            return {text: node.textContent.trim(), display: style.display, visibility: style.visibility,
                opacity: style.opacity, x: box.x, y: box.y, width: box.width, height: box.height,
                right: box.right, bottom: box.bottom, visible: visible(node),
                viewport_intersection: box.right > 0 && box.left < innerWidth && box.bottom > 0 && box.top < innerHeight};
        };
        return {
            width: innerWidth, height: innerHeight,
            scroll_width: document.documentElement.scrollWidth,
            overflow: document.documentElement.scrollWidth > innerWidth + 1,
            scroll_y: scrollY, theme: document.documentElement.dataset.theme,
            token_in_dom: document.documentElement.outerHTML.includes('synthetic-refactor-browser-token'),
            storage_entries: localStorage.length + sessionStorage.length,
            open_dialogs: [...document.querySelectorAll('dialog[open]')].length,
            rail: {
                container: metrics(document.getElementById('workspaceRail')),
                mobile_toggle: metrics(document.getElementById('mobileNavToggle')),
                groups: [...document.querySelectorAll('#workbenchNav [data-group]')].map(node => ({
                    group: node.dataset.group, text: metrics(node),
                    icons: [...node.querySelectorAll('svg')].map(metrics),
                })),
            },
            meters: [...document.querySelectorAll('[role=meter]')].filter(visible).map(node => ({
                label: node.getAttribute('aria-label'), value: node.getAttribute('aria-valuenow'),
                bounds: {x: node.getBoundingClientRect().x, width: node.getBoundingClientRect().width},
            })),
            gauge_label_bounds: [...document.querySelectorAll('.calibrated-gauge')].filter(visible).map(gauge => ({
                label: gauge.getAttribute('aria-label'),
                labels: [...gauge.querySelectorAll('.gauge-mark text')].map(node => {
                    const box = node.getBoundingClientRect();
                    return {text: node.textContent, x: box.x, y: box.y,
                        width: box.width, height: box.height, right: box.right, bottom: box.bottom};
                }),
            })),
            obi_strips: [...document.querySelectorAll('.obi-strip')].filter(visible).map(node => node.innerText),
            run_obi: (() => {
                const strip = document.querySelector('#runDetail .run-summary > .obi-strip');
                if (!strip) return null;
                return {wrapper: metrics(strip.parentElement), role: strip.parentElement.getAttribute('role'),
                    strip: metrics(strip), grid_template_columns: getComputedStyle(strip).gridTemplateColumns,
                    slots: [...strip.children].map(node => ({...metrics(node),
                        label: node.querySelector('dt')?.textContent,
                        value: node.querySelector('dd')?.textContent}))};
            })(),
            task_title_cells: [...document.querySelectorAll('#automationRuns > tr > td[data-label="任务"]')].map(cell => {
                const value = cell.querySelector(':scope > .cell-value');
                const title = value?.querySelector('strong');
                const scope = value?.querySelector('small');
                const style = getComputedStyle(cell);
                return {cell: metrics(cell), grid_template_columns: style.gridTemplateColumns,
                    flex_direction: style.flexDirection,
                    available_width: cell.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
                    content_left: cell.getBoundingClientRect().left + parseFloat(style.borderLeftWidth) + parseFloat(style.paddingLeft),
                    gap: style.columnGap, label_width: getComputedStyle(cell, '::before').width,
                    value: value ? metrics(value) : null,
                    title: title ? metrics(title) : null, scope: scope ? metrics(scope) : null};
            }),
            clipped_controls: [...document.querySelectorAll('main button, main input, main select, dialog button')]
                .filter(visible).filter(node => {
                    const box = node.getBoundingClientRect();
                    return box.left < -1 || box.right > innerWidth + 1;
                }).map(node => ({id: node.id, text: node.textContent.trim().slice(0, 80)})),
        };
    }""")
    assert not geometry['overflow'], (name, width, theme, geometry)
    assert not geometry['clipped_controls'], (name, width, theme, geometry)
    label_overlaps = []
    for gauge in geometry['gauge_label_bounds']:
        for index, first in enumerate(gauge['labels']):
            for second in gauge['labels'][index + 1:]:
                horizontal = min(first['right'], second['right']) - max(first['x'], second['x'])
                vertical = min(first['bottom'], second['bottom']) - max(first['y'], second['y'])
                if horizontal > 1 and vertical > 1:
                    label_overlaps.append({'gauge': gauge['label'], 'first': first['text'],
                                           'second': second['text'], 'x_overlap': horizontal,
                                           'y_overlap': vertical})
    geometry['gauge_label_overlaps'] = label_overlaps
    assert not label_overlaps, (name, width, theme, label_overlaps)
    assert geometry['theme'] == theme
    if name in ('global-overview', 'overview-quota'):
        geometry['overview_service_obi'] = overview_service_geometry(page)
        if width <= 720:
            assert_overview_service_mobile(geometry['overview_service_obi'])
    if width <= 720 and name in ('automation-running', 'global-automation'):
        assert geometry['task_title_cells'], (name, width, 'Expected a populated synthetic task row')
        for cell in geometry['task_title_cells']:
            assert cell['value'] and cell['title'] and cell['scope'], cell
            assert cell['cell']['display'] == 'flex' and cell['flex_direction'] == 'column', cell
            assert abs(cell['value']['width'] - cell['available_width']) <= 2, cell
            assert abs(cell['value']['x'] - cell['content_left']) <= 1, cell
            assert abs(cell['title']['x'] - cell['scope']['x']) <= 1, cell
            assert abs(cell['title']['x'] - cell['value']['x']) <= 1, cell
            assert cell['scope']['y'] >= cell['title']['bottom'] - 1, cell
            assert cell['scope']['x'] >= cell['value']['x'] - 1, cell
            assert cell['scope']['right'] <= cell['value']['right'] + 1, cell
            assert cell['scope']['bottom'] <= cell['value']['bottom'] + 1, cell
            assert cell['value']['x'] >= cell['cell']['x'] - 1 and cell['value']['right'] <= cell['cell']['right'] + 1, cell
            cell['asserted_layout'] = 'full-width flex column; title and scope share the left edge without overlap or clipping'
    if name == 'automation-running':
        obi = geometry['run_obi']
        assert obi and obi['role'] == 'status' and obi['wrapper']['display'] == 'block', obi
        slots = obi['slots']
        assert [slot['label'] for slot in slots] == ['任务', '状态', '冻结范围', '配置快照'], obi
        assert len(slots) == 4 and all(slot['visible'] for slot in slots), obi
        assert abs(obi['strip']['width'] - obi['wrapper']['width']) <= 2, obi
        assert all(slot['x'] >= obi['strip']['x'] - 1 and slot['right'] <= obi['strip']['right'] + 1 for slot in slots), obi
        assert max(slot['width'] for slot in slots) - min(slot['width'] for slot in slots) <= 1, obi
        if width > 720:
            assert max(slot['y'] for slot in slots) - min(slot['y'] for slot in slots) <= 1, obi
            assert all(slots[index + 1]['x'] > slots[index]['x'] for index in range(3)), obi
            assert min(slot['width'] for slot in slots) >= 120, obi
            geometry['run_obi']['asserted_layout'] = 'four equal slots in one desktop row'
        else:
            assert abs(slots[0]['x'] - slots[2]['x']) <= 1, obi
            assert abs(slots[1]['x'] - slots[3]['x']) <= 1, obi
            assert abs(slots[0]['y'] - slots[1]['y']) <= 1, obi
            assert abs(slots[2]['y'] - slots[3]['y']) <= 1, obi
            assert slots[2]['y'] > slots[0]['y'] and slots[1]['x'] > slots[0]['x'], obi
            geometry['run_obi']['asserted_layout'] = 'two equal columns across two mobile rows'
    if name.startswith('global-'):
        assert geometry['scroll_y'] == 0
        if width > 900:
            for group in geometry['rail']['groups']:
                assert group['text']['visible'] and group['text']['viewport_intersection'], group
                assert group['icons'] and all(icon['visible'] and icon['viewport_intersection'] for icon in group['icons']), group
        else:
            assert geometry['rail']['mobile_toggle']['visible']
    assert not geometry['token_in_dom'] and geometry['storage_entries'] == 0
    assert not errors, errors
    filename = f'{name}-{width}-{theme}.png' if save_image else None
    path = OUT / filename if filename else None
    if path:
        page.screenshot(path=str(path), full_page=False, animations='disabled')
    return {
        'state': name, 'width': width, 'theme': theme, 'file': filename,
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest() if path else None,
        'capture': 'viewport, actual frozen built UI, synthetic intercepted HTTP',
        'target': target, 'expected_texts': expect_texts, 'geometry': geometry,
        'page_errors': list(errors), 'api_calls_so_far': len(calls),
        'external_requests': list(external),
        'static_sha256': static_hashes(),
    }


def verify_task_320():
    hashes_before = static_hashes()
    results = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path='/usr/bin/chromium', headless=True, args=['--no-sandbox'],
        )
        for theme in ('light', 'dark'):
            context = browser.new_context(
                viewport={'width': 320, 'height': 1000}, color_scheme=theme,
                reduced_motion='reduce',
            )
            page = context.new_page()
            errors, calls, unexpected, external = [], [], [], []
            page.on('pageerror', lambda error: errors.append(str(error)))
            install_visual_fixture(page, calls, unexpected, external)
            page.goto('http://fixture.test/services/vod/admin#tasks/' + RUN)
            page.locator('#token').fill(TOKEN)
            page.locator('#connect button').click()
            page.locator('#runDetail .task-timeline').wait_for(state='visible')
            results.append(snapshot(
                page, 'automation-running', 320, theme, errors, calls, external,
                '#runDetail', ['运行中', '冻结范围', '任务进度'], save_image=False,
            ))
            assert not errors and not unexpected and not external
            context.close()
        browser.close()
    assert hashes_before == static_hashes()
    report = {
        'status': 'passed', 'synthetic': True,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'command': sys.executable + ' tests/verify_visual_v2.py --task-320-only',
        'source': 'Final built static with local intercepted synthetic HTTP; no screenshots',
        'static_sha256': hashes_before, 'static_unchanged': True, 'results': results,
    }
    path = OUT / 'task-320-check.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'status': 'passed', 'manifest': str(path), 'cases': len(results)}, ensure_ascii=False))


def verify_quota_320():
    results = []
    hashes_before = static_hashes()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path='/usr/bin/chromium', headless=True, args=['--no-sandbox'],
        )
        for theme in ('light', 'dark'):
            context = browser.new_context(
                viewport={'width': 320, 'height': 1000}, color_scheme=theme,
                reduced_motion='reduce',
            )
            page = context.new_page()
            errors, calls, unexpected, external = [], [], [], []
            page.on('pageerror', lambda error: errors.append(str(error)))
            install_visual_fixture(page, calls, unexpected, external)
            page.goto('http://fixture.test/services/vod/admin#overview')
            page.locator('#token').fill(TOKEN)
            page.locator('#connect button').click()
            page.locator('#quota').click()
            page.locator('#quotaData').wait_for(state='visible')
            bounds = page.locator('#quotaProgress .gauge-mark text').evaluate_all('''nodes => nodes.map(node => {
                const box = node.getBoundingClientRect();
                return {text: node.textContent, x: box.x, y: box.y, width: box.width,
                    height: box.height, right: box.right, bottom: box.bottom};
            })''')
            assert len(bounds) == 2
            first, second = bounds
            horizontal = min(first['right'], second['right']) - max(first['x'], second['x'])
            vertical = min(first['bottom'], second['bottom']) - max(first['y'], second['y'])
            geometry = page.evaluate('''() => ({
                overflow: document.documentElement.scrollWidth > innerWidth + 1,
                scroll_width: document.documentElement.scrollWidth,
                theme: document.documentElement.dataset.theme,
                storage_entries: localStorage.length + sessionStorage.length,
            })''')
            assert not (horizontal > 1 and vertical > 1), bounds
            assert all(item['x'] >= 0 and item['right'] <= 320 for item in bounds), bounds
            assert not geometry['overflow'] and geometry['theme'] == theme and geometry['storage_entries'] == 0
            geometry['overview_service_obi'] = overview_service_geometry(page)
            assert_overview_service_mobile(geometry['overview_service_obi'])
            assert not errors and not unexpected and not external
            results.append({
                'width': 320, 'theme': theme, 'selector': '#quotaProgress .gauge-mark text',
                'label_bounds': bounds, 'horizontal_gap_px': -horizontal, 'overlap': False,
                'geometry': geometry, 'page_errors': errors,
                'external_requests': external, 'unexpected_endpoints': unexpected,
            })
            context.close()
        browser.close()
    assert hashes_before == static_hashes()
    report = {
        'status': 'passed', 'synthetic': True,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'command': sys.executable + ' tests/verify_visual_v2.py --quota-320-only',
        'source': 'Final built static with local intercepted synthetic HTTP',
        'static_sha256': hashes_before, 'static_unchanged': True, 'results': results,
    }
    path = OUT / 'quota-320-check.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'status': 'passed', 'manifest': str(path), 'cases': len(results)}, ensure_ascii=False))


def verify_one_preview(origin):
    parsed = urlsplit(origin)
    assert parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')
    assert not parsed.username and not parsed.password and parsed.path in ('', '/')
    assert not parsed.query and not parsed.fragment
    global OUT
    OUT = ROOT / 'evidence/ui-rebuild/preview-visual'
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    synthetic_token = 'jellyfin2-one-synthetic-acceptance'
    from playwright.sync_api import expect
    expect.set_options(timeout=15000)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path='/usr/bin/chromium', headless=True, args=['--no-sandbox'])
        for width in (1440, 390):
            for theme in ('light', 'dark'):
                context = browser.new_context(viewport={'width': width, 'height': 1000 if width > 500 else 844},
                    color_scheme=theme, reduced_motion='reduce')
                page = context.new_page()
                page.set_default_timeout(15000)
                errors, calls, external = [], [], []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('request', lambda request: calls.append({'path': urlsplit(request.url).path}))
                page.goto(origin + '/admin#cinema')
                assert 'one 合成预览' in page.locator('body').inner_text()
                page.locator('#token').fill(synthetic_token)
                page.locator('#connect button').click()
                page.locator('.cinema-item').first.wait_for()
                def record(name, target, texts):
                    assert synthetic_token not in page.content()
                    rows.append(snapshot(page, name, width, theme, errors, calls, external, target, texts))
                record('global-preview-library', '#panel-cinema', ['群山回响'])
                page.locator('.cinema-item').first.click()
                expect(page.locator('#cinemaSmart')).to_be_enabled()
                record('global-preview-detail', '#cinemaWork', ['选择季集', '一键智能点播'])
                if width == 390:
                    for selector in ('#cinemaTitle', '#cinemaSeason', '#cinemaVariant',
                                     '#cinemaEpisodes [aria-pressed="true"]', '#cinemaSmart'):
                        bounds = page.locator(selector).bounding_box()
                        assert bounds and bounds['y'] >= 0 and bounds['y'] + bounds['height'] <= 844, (selector, bounds)
                    assert page.locator('#cinemaSmart').bounding_box()['height'] >= 44
                page.locator('#cinemaSmart').click()
                expect(page.locator('#cinemaSmart')).to_have_attribute('aria-busy', 'true')
                record('cinema-searching', '#cinemaPlaybackStatus', ['正在检索片源'])
                expect(page.locator('#cinemaTaskMessage')).to_contain_text('入口已就绪')
                record('cinema-ready', '#cinemaPlaybackStatus', ['播放入口已就绪', '静音样本'])
                page.locator('#cinemaPreview').click()
                for attempt in range(50):
                    if page.evaluate("() => document.getElementById('cinemaPlayer').currentTime > 0"):
                        break
                    page.wait_for_timeout(100)
                else:
                    raise AssertionError('Synthetic browser sample did not start')
                record('cinema-playing', '#cinemaPlaybackStatus', ['浏览器已开始播放'])
                page.get_by_role('button', name='第 2 集 保留原入口', exact=True).click()
                page.locator('#cinemaSmart').click()
                expect(page.locator('#cinemaTaskMessage')).to_contain_text('已保持原入口')
                record('cinema-preserved', '#cinemaPlaybackStatus', ['保留原有播放入口', '没有重新验证入口可读性'])
                page.get_by_role('button', name='第 3 集 失败与恢复', exact=True).click()
                page.locator('#cinemaSmart').click()
                expect(page.locator('#cinemaTaskMessage')).to_contain_text('转存结果需要核实')
                record('cinema-failed', '#cinemaPlaybackStatus', ['点播未完成', '查看转存记录'])
                assert len([call for call in calls if call['path'].endswith('/add')]) == 3
                assert not errors
                context.close()
        browser.close()
    report = {'status': 'passed', 'synthetic': True, 'cloud_write': False, 'real_movie_playback': False,
              'browser_silent_sample_played': True, 'screenshots': rows}
    (OUT / 'manifest.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'status': 'passed', 'preview_visual_cases': len(rows), 'browser_silent_sample_played': True}))


def main():
    global OUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--one-preview', help='Exercise an explicitly synthetic private preview origin.')
    parser.add_argument('--quota-only', action='store_true',
                        help='Recapture only four quota states and preserve other evidence.')
    parser.add_argument('--global-only', action='store_true',
                        help='Capture twenty top-of-page viewport overviews with rail geometry.')
    parser.add_argument('--quota-320-only', action='store_true',
                        help='Verify two 320px quota label geometries without screenshots.')
    parser.add_argument('--task-320-only', action='store_true',
                        help='Verify 320px task value-column and two-column Obi geometry without screenshots.')
    arguments = parser.parse_args()
    if arguments.one_preview:
        verify_one_preview(arguments.one_preview)
        return
    assert sum((arguments.quota_only, arguments.global_only, arguments.quota_320_only,
                arguments.task_320_only)) <= 1, 'Choose one focused capture scope'
    if arguments.task_320_only:
        verify_task_320()
        return
    if arguments.quota_320_only:
        verify_quota_320()
        return
    if arguments.global_only:
        OUT = OUT / 'global'
    OUT.mkdir(parents=True, exist_ok=True)
    hashes_before = static_hashes()
    previous = json.loads((OUT / 'manifest.json').read_text()) if arguments.quota_only else None
    screenshots = [item for item in previous['screenshots'] if item['state'] != 'overview-quota'] if previous else []
    if previous:
        for item in screenshots:
            item.setdefault('static_sha256', previous['static_sha256'])
    manifest = {
        'schema': 1, 'status': 'running', 'synthetic': True,
        'source_root': str(ROOT), 'created_at': datetime.now(timezone.utc).isoformat(),
        'script': 'tests/verify_visual_v2.py',
        'command': sys.executable + ' tests/verify_visual_v2.py' + (
            ' --quota-only' if arguments.quota_only else ' --global-only' if arguments.global_only else ''),
        'browser': '/usr/bin/chromium',
        'network_policy': 'All requests intercepted. Non-fixture hosts blocked. No real cloud write or playback.',
        'production_credentials': False, 'static_sha256': hashes_before, 'screenshots': screenshots,
        'resource_provenance': 'Each screenshot records its static resource hashes; full recapture uses one unchanged build.',
        'recapture_scope': 'overview-quota only; other screenshot rows preserved' if arguments.quota_only else (
            'five route overviews, viewport only, scroll zero and original rail' if arguments.global_only else 'all states'),
    }
    manifest_path = OUT / 'manifest.json'
    errors, unexpected, external = [], [], []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path='/usr/bin/chromium', headless=True,
                args=['--no-sandbox'],
            )
            for width in (1440, 390):
                for theme in ('light', 'dark'):
                    context = browser.new_context(
                        viewport={'width': width, 'height': 1100 if width > 500 else 1000},
                        color_scheme=theme, reduced_motion='reduce',
                    )
                    page = context.new_page()
                    page.set_default_timeout(12000)
                    case_errors, calls, case_external = [], [], []
                    page.on('pageerror', lambda error: case_errors.append(str(error)))
                    install_visual_fixture(page, calls, unexpected, case_external)
                    page.goto('http://fixture.test/services/vod/admin#' + ('overview' if arguments.quota_only else 'cinema'))
                    page.locator('#token').fill(TOKEN)
                    page.locator('#connect button').click()
                    page.locator('#workspace').wait_for(state='visible')
                    if arguments.global_only:
                        for tab in ('cinema', 'enhance', 'automation', 'overview', 'configuration'):
                            navigate(page, tab)
                            if tab == 'automation':
                                page.locator('#automationSettingsDisclosure > summary').click()
                                page.wait_for_function("document.getElementById('automationFields').disabled === false")
                            if tab == 'configuration':
                                page.wait_for_function("document.getElementById('configurationFields').disabled === false")
                            manifest['screenshots'].append(snapshot(
                                page, 'global-' + tab, width, theme, case_errors, calls,
                                case_external, '#panel-' + tab, [],
                            ))
                            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
                        errors.extend(case_errors)
                        external.extend(case_external)
                        assert not unexpected, unexpected
                        context.close()
                        continue
                    if arguments.quota_only:
                        page.locator('#quota').click()
                        page.locator('#quotaData').wait_for(state='visible')
                        assert page.locator('#quotaProgress').get_attribute('aria-valuenow') == '82'
                        manifest['screenshots'].append(snapshot(
                            page, 'overview-quota', width, theme, case_errors, calls,
                            case_external, '#quotaData',
                            ['70% 回落参考', '85% 触发参考', '整盘使用率', '82'],
                        ))
                        errors.extend(case_errors)
                        external.extend(case_external)
                        assert not unexpected, unexpected
                        context.close()
                        continue
                    page.locator('.cinema-item').first.click()
                    page.locator('#cinemaWork').wait_for(state='visible')
                    page.wait_for_function("document.getElementById('cinemaSourcesButton').disabled === false")

                    def capture(name, target, expected):
                        manifest['screenshots'].append(snapshot(
                            page, name, width, theme, case_errors, calls,
                            case_external, target, expected,
                        ))
                        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')

                    capture('cinema-detail', '#cinemaWork', [TITLE, '第一季'])
                    navigate(page, 'enhance')
                    page.locator('#workQuery').fill('合成')
                    page.locator('#workSearch button').click()
                    page.locator('.work-result').click()
                    page.locator('#workTitle').wait_for(state='visible')
                    page.locator('[data-feature=identity]').click()
                    capture('enhance-feature', '#operationPanel', [
                        '代码支持', '依赖配置', '当前开启', '最近验证', '仅合成 fixture 验证',
                    ])
                    page.get_by_role('button', name='校准已登记作品', exact=True).click()
                    page.locator('#operationScopeType').select_option('episode')
                    page.locator('#workSeason').select_option('2')
                    page.locator('#workEpisode').select_option('3')
                    page.locator('#operationPreview').click()
                    page.locator('#previewResult .report-diff').wait_for(state='visible')
                    assert page.locator('#previewResult .report-diff th').all_text_contents() == [
                        '字段', '变更前', '变更后',
                    ]
                    assert page.get_by_role('button', name='确认执行', exact=True).is_disabled()
                    capture('enhance-preview', '#previewResult', [
                        '冻结范围', '第 2 季', '第 3 集', '第三集（旧记录）', '（空）', 'S02E03.nfo',
                    ])
                    navigate(page, 'automation')
                    page.locator('#automationRuns').get_by_role('button', name='查看详情', exact=True).click()
                    page.locator('#runDetail .task-timeline').wait_for(state='visible')
                    assert page.locator('#runDetail [role=meter]').get_attribute('aria-valuenow') == '64'
                    capture('automation-running', '#runDetail', [
                        '运行中', '冻结范围', '任务进度', '合成任务正在等待安全写入边界',
                    ])
                    page.locator('#runDetail').get_by_role('button', name='请求安全取消', exact=True).click()
                    capture('danger-dialog', '#confirmDialog', [
                        '请求安全取消此任务', '已完成的修改不会回滚', '任务 ID',
                        '合成验证剧集 · 第 2 季 · 第 3 集',
                    ])
                    page.locator('#confirmDialogCancel').click()
                    navigate(page, 'overview')
                    page.locator('#quota').click()
                    page.locator('#quotaData').wait_for(state='visible')
                    assert page.locator('#quotaProgress').get_attribute('aria-valuenow') == '82'
                    capture('overview-quota', '#quotaData', [
                        '70% 回落参考', '85% 触发参考', '整盘使用率', '82',
                    ])
                    navigate(page, 'sources')
                    page.locator('#healthRows [role=meter]').first.wait_for(state='visible')
                    health_meters = page.locator('#healthRows [role=meter]')
                    assert health_meters.count() == 2
                    for index, (value, label) in enumerate((
                        ('92.5', '92.5% · 40 次采样'),
                        ('65', '65% · 20 次采样'),
                    )):
                        meter = health_meters.nth(index)
                        assert meter.get_attribute('aria-valuenow') == value
                        assert meter.get_attribute('aria-valuemin') == '0'
                        assert meter.get_attribute('aria-valuemax') == '100'
                        assert meter.get_attribute('aria-label') == label
                    capture('sources-health', '#healthRows', [
                        '92.5', '65', '40 次采样', '20 次采样',
                    ])
                    if width == 390:
                        page.evaluate('window.scrollTo({top: 0, behavior: "instant"})')
                        page.locator('#mobileNavToggle').click()
                        page.locator('#workspaceRail.is-open [data-group="cinema"]').wait_for(state='visible')
                        capture('mobile-drawer', '#workspaceRail', ['影视', '任务中心', '设置'])
                        assert page.locator('#workspaceHeading').get_attribute('inert') is not None
                        page.keyboard.press('Escape')
                        assert page.locator('#mobileNavToggle').get_attribute('aria-expanded') == 'false'
                    errors.extend(case_errors)
                    external.extend(case_external)
                    assert not unexpected, unexpected
                    context.close()
            browser.close()
        assert len(manifest['screenshots']) == (20 if arguments.global_only else 30)
        assert hashes_before == static_hashes(), 'Static assets changed during screenshot capture'
        assert not errors and not unexpected
        manifest.update(
            status='passed', screenshots_count=len(manifest['screenshots']),
            page_errors=errors, unexpected_endpoints=unexpected,
            external_requests=external, static_unchanged=True,
        )
    except Exception as error:
        manifest.update(status='failed', error=str(error), page_errors=errors,
                        unexpected_endpoints=unexpected, external_requests=external)
        raise
    finally:
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({
        'status': manifest['status'], 'screenshots': len(manifest['screenshots']),
        'manifest': str(manifest_path), 'page_errors': errors,
        'static_unchanged': manifest.get('static_unchanged', False),
        'unexpected_endpoints': unexpected, 'external_requests': external,
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()

