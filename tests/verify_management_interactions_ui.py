"""Exercise management dialogs against synthetic loopback data and held responses.

No operator credentials, upstream services, cloud writes or real tasks are used.
"""
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture
from ui_media_fixture import poster_svg


def main():
    out = Path(os.environ['VOD_UI_EVIDENCE'])
    out.mkdir(parents=True, exist_ok=True)
    matrix, errors = [], []
    with fixture.serve_fixture() as (url, backend), sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.environ['VOD_BROWSER_EXECUTABLE'],
                                         args=['--no-sandbox'])
        for width in (1440, 390):
            for theme in ('light', 'dark'):
                context = browser.new_context(viewport={'width': width, 'height': 844},
                                              color_scheme=theme, reduced_motion='reduce')
                page = context.new_page()
                page.set_default_timeout(12000)
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('https://image.tmdb.org/**', lambda route: route.fulfill(
                    body=poster_svg(route.request.url), content_type='image/svg+xml'))
                pending, writes, saved = [], [], {}

                def config_route(route):
                    if route.request.method == 'PUT':
                        writes.append(route.request.post_data_json)
                        pending.append(route)
                    elif saved:
                        route.fulfill(json=saved)
                    else:
                        route.continue_()

                page.route('**/api/admin/plugins/config', config_route)
                page.goto(url + '#sources')
                page.locator('#token').fill(fixture.TOKEN)
                page.locator('#connect button').click()
                trigger = page.locator('#sourceEditor-0Trigger')
                trigger.wait_for()
                trigger.click()
                editor = page.locator('#sourceEditor-0Dialog')
                editor.get_by_label('显示名称', exact=True).fill('保留中的合成草稿')
                editor.get_by_label('唯一标识', exact=True).fill('renamed-synthetic-node')
                page.keyboard.press('Escape')
                expect(editor).not_to_be_visible()
                assert not writes
                trigger.click()
                expect(editor.get_by_label('显示名称', exact=True)).to_have_value('保留中的合成草稿')
                invalid = page.locator('#sourceForm').evaluate('''form => [...form.querySelectorAll('input, select, textarea')]
                  .filter(field => field.willValidate && !field.validity.valid)
                  .map(field => ({label: field.labels?.[0]?.textContent.slice(0, 100), message: field.validationMessage}))''')
                assert not invalid, invalid
                editor.get_by_role('button', name='保存搜索配置', exact=True).click()
                page.wait_for_function('() => document.querySelector("#sourceEditor-0Close") && '
                                       'document.querySelector("#sourceEditor-0Dialog input").matches(":disabled")')
                expect(page.locator('#sourceEditor-0Close')).to_be_enabled()
                page.locator('#sourceEditor-0Close').click()
                assert len(pending) == 1
                pending.pop().fulfill(status=409, json={'error': 'revision_conflict', 'detail': '合成版本冲突'})
                expect(page.locator('#sourceMessage')).to_contain_text('当前输入已保留')
                trigger.click()
                expect(editor.get_by_label('显示名称', exact=True)).to_have_value('保留中的合成草稿')
                expect(editor.get_by_label('唯一标识', exact=True)).to_have_value('renamed-synthetic-node')
                editor.get_by_role('button', name='保存搜索配置', exact=True).click()
                page.wait_for_function('() => document.querySelector("#sourceEditor-0Dialog input").matches(":disabled")')
                saved.update(version=1, revision='e' * 64, nodes=writes[-1]['nodes'])
                pending.pop().fulfill(json={'generation': 9})
                expect(editor).not_to_be_visible()
                expect(trigger).to_be_focused()
                expect(trigger).to_contain_text('保留中的合成草稿')
                assert len(writes) == 2 and writes[0]['nodes'] == writes[1]['nodes']
                matrix.append({'width': width, 'theme': theme, 'scenario': 'draft-conflict-busy-close-save-focus'})

                fixture.navigate(page, 'automation')
                page.locator('#automationAiDisclosureTrigger').click()
                page.locator('#automationPrimary').fill('')
                page.locator('#automationAiDisclosureClose').click()
                page.locator('#automationSave').click()
                expect(page.locator('#automationAiDisclosureDialog')).to_be_visible()
                expect(page.locator('#automationPrimary')).to_be_focused()
                page.locator('#automationPrimary').fill('fixture-primary')
                page.locator('#automationAiDisclosureClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'hidden-ai-validation'})

                fixture.navigate(page, 'configuration')
                page.locator('#runtimeOpenListTrigger').click()
                address = page.locator('#rt-openlist_api')
                original = address.input_value()
                address.fill('')
                page.locator('#runtimeOpenListClose').click()
                page.locator('#runtimeSave').click()
                expect(page.locator('#runtimeOpenListDialog')).to_be_visible()
                expect(address).to_be_focused()
                address.fill(original)
                page.locator('#runtimeOpenListClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'hidden-native-form-validation'})

                # A held result proves that closing the window leaves the request
                # alive, and that reopening shows the completed report.
                fixture.navigate(page, 'overview')
                quota = []
                page.route('**/api/admin/quota', lambda route: quota.append(route))
                page.locator('#quota').click()
                expect(page.locator('#quotaDialog')).to_be_visible()
                page.locator('#quotaDialogClose').click()
                assert len(quota) == 1
                quota.pop().fulfill(json={'quota_scope': 'account', 'account_total_gb': 1024,
                                         'account_used_gb': 520, 'total_gb': 180, 'folder_count': 5,
                                         'top_folders': []})
                expect(page.locator('#quota')).to_be_enabled()
                page.locator('#quotaLastResult').click()
                expect(page.locator('#quotaProgress')).to_be_visible()
                page.screenshot(path=str(out / f'{width}-{theme}-quota.png'), caret='initial')
                page.locator('#quotaDialogClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'close-pending-quota-reopen-result'})

                fixture.navigate(page, 'tools')
                search = []
                page.route('**/api/admin/search-debug?*', lambda route: search.append(route))
                page.locator('#searchTitle').fill('合成作品')
                page.locator('#searchForm button').click()
                expect(page.locator('#searchEvidenceDialog')).to_be_visible()
                page.locator('#searchEvidenceClose').click()
                assert len(search) == 1
                search.pop().fulfill(status=503, json={'error': 'search_unavailable', 'detail': '合成节点暂不可用'})
                expect(page.locator('#searchForm button')).to_be_enabled()
                page.locator('#searchLastResult').click()
                expect(page.locator('#searchState [role="alert"]')).to_be_visible()
                page.locator('#searchEvidenceClose').click()
                # Retry opens a new loading window and replaces the old error.
                page.locator('#searchForm button').click()
                expect(page.locator('#searchEvidenceDialog')).to_be_visible()
                assert len(search) == 1
                search.pop().fulfill(json={'configured': True, 'total_candidates': 0, 'candidates': []})
                expect(page.locator('#searchState')).to_contain_text('0 个候选')
                page.locator('#searchEvidenceClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'search-error-retry'})

                # Deep links remain navigable without reloading or reconnecting.
                cancellations = []
                page.route('**/api/admin/automation/runs/' + fixture.RUN, lambda route: route.fulfill(json={
                    'run': {'id': fixture.RUN, 'task': 'workbench_operation', 'status': 'running',
                            'operation_title': '合成任务', 'scope_summary': '合成作品第一季'},
                    'cancellable': True, 'events': [],
                }))
                page.route('**/api/admin/automation/runs/' + fixture.RUN + '/cancel',
                           lambda route: cancellations.append(route))
                page.evaluate('(hash) => { location.hash = hash; }', '#tasks/' + fixture.RUN)
                page.locator('#runDetail').wait_for()
                expect(page.locator('#runDetailDialog')).to_be_visible()
                cancel = page.locator('#runDetail [data-action="cancel"]')
                cancel.click()
                expect(page.locator('#confirmDialog')).to_be_visible()
                expect(page.locator('#confirmDialogCancel')).to_be_focused()
                page.keyboard.press('Escape')
                expect(page.locator('#confirmDialog')).not_to_be_visible()
                expect(cancel).to_be_focused()
                assert not cancellations
                matrix.append({'width': width, 'theme': theme, 'scenario': 'nested-danger-confirm-cancel'})
                page.locator('#runDetailClose').click()
                expect(page).to_have_url(url + '#automation')
                page.go_back()
                expect(page.locator('#runDetailDialog')).to_be_visible()
                page.locator('#runDetailClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'task-deep-link-history'})

                assert not pending and not quota and not search
                context.close()
                print(json.dumps({'width': width, 'theme': theme, 'result': 'passed'}), flush=True)
        browser.close()
        assert not backend.failures, backend.failures
    assert not errors, errors
    (out / 'management-interactions.json').write_text(json.dumps(
        {'result': 'passed', 'matrix': matrix, 'browser_errors': errors}, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': 'passed', 'scenarios': len(matrix)}))


if __name__ == '__main__':
    main()
