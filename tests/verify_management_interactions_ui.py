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
                def capture_console(message):
                    if message.type != 'error':
                        return
                    expected_http_error = message.text.startswith('Failed to load resource:') and (
                        'status of 409 (Conflict)' in message.text
                        or 'status of 503 (Service Unavailable)' in message.text
                    )
                    if not expected_http_error:
                        errors.append('console: ' + message.text)

                page.on('console', capture_console)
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

                # Closing an editor while its save is pending must preserve
                # the user's new focus location when the response arrives.
                trigger.click()
                editor.get_by_label('显示名称', exact=True).fill('保存期间关闭的合成草稿')
                editor.get_by_role('button', name='保存搜索配置', exact=True).click()
                page.wait_for_function('() => document.querySelector("#sourceEditor-0Dialog input").matches(":disabled")')
                page.locator('#sourceEditor-0Close').click()
                expect(page.locator('#sourceList')).to_be_focused()
                saved.update(version=1, revision='f' * 64, nodes=writes[-1]['nodes'])
                pending.pop().fulfill(json={'generation': 10})
                expect(editor).not_to_be_visible()
                expect(page.locator('#sourceList')).to_be_focused()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'save-close-does-not-steal-focus'})

                # Removing a node unmounts its disclosure; focus moves to the
                # neighbor occupying its former row (or the add button).
                page.locator('#sourceEditor-0Trigger').click()
                page.locator('#sourceEditor-0Dialog').get_by_role('button', name='移除此节点').click()
                expect(page.locator('#sourceEditor-0Trigger')).to_be_focused()
                assert page.evaluate('document.activeElement !== document.body')
                page.locator('#saveSources').click()
                page.wait_for_function('() => document.querySelector("#sourceEditor-0Dialog input") === null || '
                                       'document.querySelector("#sourceEditor-0Dialog input").matches(":disabled")')
                saved.update(version=1, revision='a' * 64, nodes=writes[-1]['nodes'])
                pending.pop().fulfill(json={'generation': 11})
                expect(page.locator('#saveSources')).to_be_disabled()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'remove-source-restores-focus'})

                fixture.navigate(page, 'automation')
                page.locator('#automationSettingsTab').click()
                if width in (1440, 390) and theme == 'light':
                    page.locator('#jobEditor-ai_night_workerTrigger').click()
                    expect(page.locator('#jobEditor-ai_night_workerDialog')).not_to_contain_text('已读取配置版本')
                    page.screenshot(path=str(out / f'{width}-automation-job-editor.png'), caret='initial', animations='disabled')
                    page.locator('#jobEditor-ai_night_workerClose').click()
                page.locator('#automationAiDisclosureTrigger').click()
                page.locator('#automationPrimary').fill('')
                page.locator('#automationAiDisclosureClose').click()
                page.locator('#automationSave').click()
                expect(page.locator('#automationAiDisclosureDialog')).to_be_visible()
                expect(page.locator('#automationPrimary')).to_be_focused()
                page.locator('#automationPrimary').fill('fixture-primary')
                page.locator('#automationAiDisclosureClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'hidden-ai-validation'})

                # A different open editor must be replaced by the one
                # containing the first invalid field, never stacked above it.
                page.locator('#automationAiDisclosureTrigger').click()
                page.locator('#automationPrimary').fill('')
                page.locator('#automationAiDisclosureClose').click()
                page.locator('#jobEditor-ai_night_workerTrigger').click()
                page.locator('#jobEditor-ai_night_workerDialog button[type="submit"]').click()
                expect(page.locator('#automationAiDisclosureDialog')).to_be_visible()
                expect(page.locator('dialog[open]')).to_have_count(1)
                expect(page.locator('#automationPrimary')).to_be_focused()
                page.locator('#automationPrimary').fill('fixture-primary')
                page.locator('#automationAiDisclosureClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'automation-invalid-editor-switches-without-stacking'})

                fixture.navigate(page, 'configuration')
                if width in (1440, 390) and theme == 'light':
                    page.screenshot(path=str(out / f'{width}-settings-home.png'), full_page=True, animations='disabled')
                page.locator('#runtimeCookieTrigger').click()
                expect(page.locator('#runtimeCookieMessage')).to_be_empty()
                page.locator('#runtimeCookieClose').click()
                page.locator('#quarkOfficialOAuthTrigger').click()
                expect(page.locator('#quarkOfficialOAuthMessage')).to_be_empty()
                page.locator('#quarkOfficialOAuthClose').click()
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

                # Multiple closed disclosures in one form can contain invalid
                # fields; a save switches to the first target and shows one modal.
                page.locator('#runtimeAiTrigger').click()
                page.locator('#rt-ai_enabled').check()
                page.locator('#runtimeAiClose').click()
                page.locator('#runtimeMountsTrigger').click()
                page.locator('#rt-quark_mount').fill('')
                page.locator('#runtimeMountsClose').click()
                page.locator('#runtimeOpenListTrigger').click()
                page.locator('#runtimeOpenListDialog button[type="submit"]').click()
                expect(page.locator('#runtimeMountsDialog')).to_be_visible()
                expect(page.locator('dialog[open]')).to_have_count(1)
                expect(page.locator('#rt-quark_mount')).to_be_focused()
                page.locator('#rt-quark_mount').fill('/夸克网盘')
                page.locator('#runtimeMountsClose').click()
                page.locator('#runtimeAiTrigger').click()
                page.locator('#rt-ai_enabled').uncheck()
                page.locator('#runtimeAiClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'multiple-hidden-invalid-fields-single-dialog'})

                # Hold the runtime test while dismissing it. Its disabled
                # launcher must fall back to the recent-result action.
                runtime_test = []
                page.route('**/api/admin/runtime-settings/test', lambda route: runtime_test.append(route))
                page.locator('#runtimeTest').click()
                expect(page.locator('#runtimeTestDialog')).to_be_visible()
                page.locator('#runtimeTestClose').click()
                expect(page.locator('#runtimeTestLastResult')).to_be_focused()
                assert page.evaluate('document.activeElement !== document.body')
                runtime_test.pop().fulfill(json={'ok': True,
                    'openlist': {'ok': True, 'detail': '合成通过'},
                    'quark': {'ok': True, 'detail': '合成有效'},
                    'jellyfin': {'enabled': False, 'ok': True, 'detail': '未启用'},
                    'search': {'ok': True, 'enabled_count': 1, 'detail': '合成搜索节点正常'}})
                page.locator('#runtimeTestLastResult').click()
                expect(page.locator('#runtimeTestDialog')).to_be_visible()
                page.locator('#runtimeTestClose').click()
                expect(page.locator('#runtimeTestLastResult')).to_be_focused()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'runtime-test-pending-focus-fallback-and-reopen'})

                # The page-level submit action shares a held save so its busy
                # state is directly observable and cannot be double-submitted.
                integration_save = []
                page.route('**/api/admin/workbench/settings', lambda route: integration_save.append(route)
                           if route.request.method == 'PUT' else route.continue_())
                page.locator('#integrationSubscriptionsTrigger').click()
                expect(page.locator('#integrationSubscriptionsMessage')).to_be_empty()
                rss = page.locator('#config-rss_url')
                rss.fill('https://fixture.invalid/updated-feed')
                page.locator('#integrationSubscriptionsClose').click()
                outer_save = page.locator('#configurationForm .save-bar button[type="submit"]')
                outer_save.click()
                expect(outer_save).to_be_disabled()
                assert len(integration_save) == 1
                body = integration_save[0].request.post_data_json
                integration_save[0].fulfill(json={
                    'revision': 3, 'rss_url': body['rss_url'],
                    'douban_feeds': body['douban_feeds'],
                    'telegram_allowed_chat_ids': body['telegram_allowed_chat_ids'],
                    'wecom_corp_id': body['wecom_corp_id'],
                    'integrations': body['integrations'], 'secrets': {},
                })
                integration_save.clear()
                expect(outer_save).to_be_disabled()
                expect(page.locator('#configurationMessage')).to_contain_text('已保存')
                page.locator('#integrationSubscriptionsTrigger').click()
                expect(page.locator('#integrationSubscriptionsMessage')).to_contain_text('已保存')
                page.locator('#integrationSubscriptionsClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'configuration-outer-save-disabled'})

                # A held result proves that closing the window leaves the request
                # alive, and that reopening shows the completed report.
                fixture.navigate(page, 'overview')
                quota = []
                page.route('**/api/admin/quota', lambda route: quota.append(route))
                page.locator('#quota').click()
                expect(page.locator('#quotaDialog')).to_be_visible()
                page.locator('#quotaDialogClose').click()
                expect(page.locator('#quotaLastResult')).to_be_focused()
                assert len(quota) == 1
                quota.pop().fulfill(json={'quota_scope': 'account', 'account_total_gb': 1024,
                                         'account_used_gb': 520, 'total_gb': 180, 'folder_count': 5,
                                         'top_folders': []})
                expect(page.locator('#quota')).to_be_enabled()
                page.locator('#quotaLastResult').click()
                expect(page.locator('#quotaProgress')).to_be_visible()
                if width in (1440, 390) and theme == 'light':
                    page.screenshot(path=str(out / f'{width}-overview-quota-dialog.png'), caret='initial', animations='disabled')
                page.locator('#quotaDialogClose').click()
                expect(page.locator('#quotaLastResult')).to_be_focused()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'close-pending-quota-reopen-result'})

                fixture.navigate(page, 'enhance')
                page.locator('#featureList button').first.click()
                expect(page.locator('#featureDialog')).to_be_visible()
                expect(page.locator('#featureDialog #selectedFeatureTitle')).to_be_visible()
                if width in (1440, 390) and theme == 'light':
                    page.screenshot(path=str(out / f'{width}-enhance-feature-dialog.png'), caret='initial', animations='disabled')
                page.locator('#featureDialogClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'feature-dialog-title-reused-once'})

                page.route('**/api/admin/notifications', lambda route: route.fulfill(json={
                    'revision': 5, 'source': 'server', 'viewing_enabled': False,
                    'telegram': {'enabled': True, 'configured': True,
                                 'token_configured': True, 'chat_id': '-10012'},
                }))
                fixture.navigate(page, 'notifications')
                page.locator('#notificationCredentialsTrigger').click()
                page.locator('#notificationClear').check()
                page.locator('#notificationCredentialsDialog button[type="submit"]').click()
                expect(page.locator('#notificationCredentialsDialog')).not_to_be_visible()
                expect(page.locator('#notificationEnabled')).to_be_focused()
                expect(page.locator('#notificationMessage')).to_contain_text('关闭 Telegram')
                page.locator('#notificationCredentialsTrigger').click()
                page.locator('#notificationClear').uncheck()  # clear the synthetic dirty draft
                page.locator('#notificationCredentialsClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'notification-custom-validation-closes-and-focuses-page-field'})

                fixture.navigate(page, 'lifecycle')
                page.locator('#banEditorTrigger').click()
                page.locator('#banUrl').fill('https://example.invalid/not-a-quark-share')
                page.locator('#banForm button').click()
                expect(page.locator('#banEditorMessage')).to_contain_text('有效的夸克分享链接')
                page.locator('#banEditorClose').click()
                page.locator('#pinEditorTrigger').click()
                expect(page.locator('#pinEditorMessage')).to_be_empty()
                page.locator('#pinEditorClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'lifecycle-notices-are-isolated'})

                fixture.navigate(page, 'tools')
                page.locator('#cookieEditorTrigger').click()
                expect(page.locator('#cookieEditorDialog')).to_be_visible()
                expect(page.locator('#cookieEditorMessage')).to_be_empty()
                if width in (1440, 390) and theme == 'light':
                    page.screenshot(path=str(out / f'{width}-tools-cookie-dialog.png'), caret='initial', animations='disabled')
                page.locator('#cookieEditorClose').click()
                search = []
                page.route('**/api/admin/search-debug?*', lambda route: search.append(route))
                page.locator('#searchTitle').fill('合成作品')
                page.locator('#searchForm button').click()
                expect(page.locator('#searchEvidenceDialog')).to_be_visible()
                page.locator('#searchEvidenceClose').click()
                expect(page.locator('#searchLastResult')).to_be_focused()
                assert len(search) == 1
                search.pop().fulfill(status=503, json={'error': 'search_unavailable', 'detail': '合成节点暂不可用'})
                expect(page.locator('#searchForm button')).to_be_enabled()
                page.locator('#searchLastResult').click()
                expect(page.locator('#searchState [role="alert"]')).to_be_visible()
                page.locator('#searchEvidenceClose').click()
                expect(page.locator('#searchLastResult')).to_be_focused()
                # Retry opens a new loading window and replaces the old error.
                page.locator('#searchForm button').click()
                expect(page.locator('#searchEvidenceDialog')).to_be_visible()
                assert len(search) == 1
                search.pop().fulfill(json={'configured': True, 'total_candidates': 0, 'candidates': []})
                expect(page.locator('#searchState')).to_contain_text('0 个候选')
                page.locator('#searchEvidenceClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'search-error-retry'})

                probe = []
                page.route('**/api/admin/capability/probe', lambda route: probe.append(route))
                page.locator('#probe').click()
                expect(page.locator('#confirmDialog')).to_be_visible()
                page.locator('#confirmDialogAccept').click()
                expect(page.locator('#diagnosticReportDialog')).to_be_visible()
                page.locator('#diagnosticReportClose').click()
                expect(page.locator('#diagnosticLastResult')).to_be_focused()
                assert len(probe) == 1
                probe.pop().fulfill(json={'ok': True, 'synthetic': True})
                page.locator('#diagnosticLastResult').click()
                expect(page.locator('#diagnosticReportDialog')).to_be_visible()
                page.locator('#diagnosticReportClose').click()
                expect(page.locator('#diagnosticLastResult')).to_be_focused()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'diagnostic-pending-focus-fallback-and-reopen'})
                page.locator('#cookieEditorTrigger').click()
                expect(page.locator('#cookieEditorMessage')).to_be_empty()
                page.locator('#cookieEditorClose').click()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'diagnostic-feedback-does-not-pollute-cookie-dialog'})

                # Deep links remain navigable without reloading or reconnecting.
                cancellations = []
                page.route('**/api/admin/automation/runs/' + fixture.RUN, lambda route: route.fulfill(json={
                    'run': {'id': fixture.RUN, 'task': 'workbench_operation', 'status': 'running',
                            'operation_title': '合成任务', 'scope_summary': '合成作品第一季'},
                    'cancellable': True, 'events': [],
                }))
                page.route('**/api/admin/automation/runs/' + fixture.RUN + '/cancel',
                           lambda route: cancellations.append(route))
                page.evaluate('(hash) => { location.hash = hash; }', '#automation')
                expect(page).to_have_url(url + '#automation')
                expect(page.locator('#automationRuns')).to_be_visible()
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
                page.go_back()
                expect(page).to_have_url(url + '#automation')
                expect(page.locator('#runDetailDialog')).not_to_be_visible()
                page.go_forward()
                expect(page.locator('#runDetailDialog')).to_be_visible()
                expect(page).to_have_url(url + '#tasks/' + fixture.RUN)
                expect(page.locator('#runDetail [data-action="close"]')).to_have_count(0)
                entries_before_close = page.evaluate('history.length')
                page.locator('#runDetailClose').click()
                expect(page).to_have_url(url + '#automation')
                assert page.evaluate('history.length') == entries_before_close
                expect(page.locator('#runDetailDialog')).not_to_be_visible()
                matrix.append({'width': width, 'theme': theme, 'scenario': 'task-deep-link-history'})

                assert not pending and not quota and not search and not runtime_test and not integration_save and not probe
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
