"""Browser checks for the compiled cinema and management shell.

Responsive route coverage lives in verify_webui_refactor; session/dialog races
live in verify_navigation_contract; queue and feedback timers are Vitest tests.
This file exercises native browser focus and first-frame behavior.
"""
import json
import os

from playwright.sync_api import expect, sync_playwright

from ui_navigation import navigate, set_theme
from verify_webui_refactor import OUT, TOKEN, install_fixture


def connect(page):
    page.locator("#token").fill(TOKEN)
    page.locator("#connect button").click()
    page.locator("#workspace").wait_for(state="visible")


def drawer_focus_matrix(browser, calls, unexpected, errors):
    matrix = []
    for motion in ("reduce", "no-preference"):
        for width in (320, 390, 960):
            for theme in ("light", "dark"):
                context = browser.new_context(
                    viewport={"width": width, "height": 844}, has_touch=True,
                    color_scheme=theme, reduced_motion=motion,
                )
                page = context.new_page()
                page.set_default_timeout(8000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                install_fixture(page, {}, calls, unexpected)
                page.goto("http://fixture.test/services/vod/admin#configuration")
                connect(page)
                expect(page.locator('#configurationFields')).to_be_enabled()
                set_theme(page, theme)
                expect(page.locator('#workspaceRail')).to_be_hidden()
                page.evaluate("window.scrollTo(0, 240)")
                before = page.evaluate("scrollY")
                toggle = page.locator("#mobileNavToggle")
                bounds = toggle.bounding_box()
                assert bounds
                # Tap the on-screen sticky header directly. Locator.tap()
                # scrolls its logical layout box into view before input.
                page.touchscreen.tap(bounds["x"] + bounds["width"] / 2,
                                     bounds["y"] + bounds["height"] / 2)
                page.wait_for_function("""() => document.querySelector(
                  '#workspaceRail [aria-current=page]') === document.activeElement""")
                rail = page.locator("#workspaceRail")
                assert rail.get_attribute("aria-modal") == "true"
                assert page.locator(".topbar").evaluate("element => element.inert")
                after_open = page.evaluate("scrollY")
                assert abs(after_open - before) <= 1, {
                    "width": width, "theme": theme, "motion": motion,
                    "before": before, "after_open": after_open,
                }
                controls = rail.locator('a[href]:visible, button:visible:not([disabled]):not([tabindex="-1"])')
                expect(controls.first).to_have_id('mobileNavClose')
                expect(controls.last).to_have_id('disconnect')
                controls.first.focus()
                page.keyboard.press("Shift+Tab")
                assert controls.last.evaluate("element => element === document.activeElement")
                page.keyboard.press("Tab")
                assert controls.first.evaluate("element => element === document.activeElement")
                # A pointer blur can place focus outside the drawer. Tab must
                # re-enter at the correct edge in either keyboard direction.
                for key, target in (("Tab", controls.first), ("Shift+Tab", controls.last)):
                    page.evaluate("document.activeElement.blur()")
                    assert not rail.evaluate("element => element.contains(document.activeElement)")
                    page.keyboard.press(key)
                    assert target.evaluate("element => element === document.activeElement")
                page.keyboard.press("Escape")
                page.wait_for_function("""() => document.querySelector('#mobileNavToggle')
                  === document.activeElement""")
                assert toggle.get_attribute("aria-expanded") == "false"
                assert abs(page.evaluate("scrollY") - before) <= 1
                assert not page.locator(".topbar").evaluate("element => element.inert")
                matrix.append({"width": width, "theme": theme, "motion": motion,
                               "initial_focus": "current_page", "tab_cycle": True,
                               "outside_focus_reentry": True, "close_focus": True,
                               "scroll_preserved": True})
                context.close()
    return matrix


def main():
    checks, errors, unexpected, calls = [], [], [], []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("VOD_BROWSER_EXECUTABLE", "/usr/bin/chromium"), headless=True,
            args=["--no-sandbox"],
        )
        no_js = browser.new_context(java_script_enabled=False)
        page = no_js.new_page()
        install_fixture(page, {}, calls, unexpected)
        page.goto("http://fixture.test/services/vod/admin")
        assert page.locator("#workspace").count() == 0
        assert page.locator(".panel").count() == 0
        assert page.locator("#footerVersion").inner_text() == "Quark VOD"
        no_js.close()
        checks.append("no-javascript-first-frame-has-no-business-panel")

        context = browser.new_context(
            viewport={"width": 390, "height": 844},
            color_scheme="dark", reduced_motion="reduce",
        )
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        state = {}
        install_fixture(page, state, calls, unexpected)
        page.goto("http://fixture.test/services/vod/admin#cinema")
        page.wait_for_function("document.documentElement.dataset.theme === 'dark'")
        connect(page)
        expect(page.locator('.mobile-bottom button:visible')).to_have_count(4)
        expect(page.locator('.mobile-bottom [aria-current="page"]')).to_have_text('首页')
        expect(page.locator('#workspaceRail')).to_be_hidden()
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(page.locator('.mobile-bottom')).to_be_hidden()
        expect(page.locator('.topbar .cinema-nav button:visible')).to_have_count(4)
        expect(page.locator('#workspaceRail')).to_be_hidden()
        page.locator('.admin-tool').click()
        expect(page.locator('#panel-admin')).to_be_visible()
        expect(page.locator('#workspaceRail [data-page]:visible')).to_have_count(11)
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator('#workspaceRail')).to_be_hidden()
        expect(page.locator('.mobile-bottom [aria-current="page"]')).to_have_text('管理')
        checks.append("cinema-mobile-bottom-and-desktop-admin-rail")
        set_theme(page, 'light')
        navigate(page, "configuration")
        expect(page.locator('#configurationFields')).to_be_enabled()
        assert page.locator("html").get_attribute("data-theme") == "light"
        assert page.evaluate("localStorage.length + sessionStorage.length") == 0
        checks.append("default-dark-and-memory-only-toggle")

        page.locator("#integrationSubscriptionsTrigger").click()
        page.locator("#config-rss_url").fill("https://example.invalid/dirty")
        page.keyboard.press("Escape")
        page.locator("#integrationSubscriptionsDialog").wait_for(state="hidden")
        page.locator("#mobileNavToggle").click()
        group = page.locator('[data-group="access"]')
        expect(group).to_have_attribute('data-dirty', 'true')
        assert group.get_attribute('aria-label').endswith('有未保存的更改')
        page.keyboard.press("Escape")
        page.locator("#workspaceRail").wait_for(state="hidden")
        assert page.locator("#mobileNavToggle").evaluate("e => e === document.activeElement")
        checks.append("dirty-group-indicator-and-drawer-escape-focus")

        before = page.locator(".workspace-content").bounding_box()
        page.locator("#mobileNavToggle").click()
        during = page.locator(".workspace-content").bounding_box()
        assert before and during and abs(before["x"] - during["x"]) < 0.5
        assert page.locator(".workspace-content").evaluate("e => e.inert")
        assert page.locator(".topbar").evaluate("e => e.inert")
        page.locator("#config-rss_url").evaluate("e => e.focus()")
        assert not page.locator("#config-rss_url").evaluate("e => e === document.activeElement")
        rail_controls = page.locator('#workspaceRail button:visible:not([disabled]):not([tabindex="-1"])')
        rail_controls.last.focus()
        page.keyboard.press("Tab")
        assert rail_controls.first.evaluate("e => e === document.activeElement")
        page.keyboard.press("Shift+Tab")
        assert rail_controls.last.evaluate("e => e === document.activeElement")
        page.locator("#navigationBackdrop").click(position={"x": 370, "y": 500})
        assert page.locator("#mobileNavToggle").get_attribute("aria-expanded") == "false"
        assert not page.locator(".topbar").evaluate("e => e.inert")
        checks.append("drawer-overlay-trap-inert-and-no-content-push")

        page.locator("#mobileNavToggle").click()
        page.locator('#workspaceRail .rail-back-cinema').click()
        page.locator("dialog#confirmDialog").wait_for()
        assert page.locator("#confirmDialogCancel").evaluate("e => e === document.activeElement")
        page.keyboard.press("Escape")
        page.locator("dialog#confirmDialog").wait_for(state="hidden")
        assert page.locator("#config-rss_url").input_value().endswith("/dirty")
        checks.append("native-dialog-safe-focus-escape-preserves-input")
        # A reload restores the server-issued browser session without a token.
        page.once("dialog", lambda dialog: dialog.accept())
        page.reload()
        page.wait_for_function("document.documentElement.dataset.theme === 'dark'")
        page.locator("#workspace").wait_for(state="visible")
        assert page.locator("#token").count() == 0
        checks.append("reload-restores-default-theme-and-browser-session")
        assert not errors, errors
        assert not unexpected, unexpected
        context.close()
        drawer_matrix = drawer_focus_matrix(browser, calls, unexpected, errors)
        assert not errors, errors
        assert not unexpected, unexpected
        browser.close()
    report = {"result": "passed", "checks": checks, "page_errors": errors,
              "unexpected_endpoints": unexpected, "drawer_focus_matrix": drawer_matrix}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "shell-components.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
