"""Browser checks for the compiled V2 shell.

Responsive route coverage lives in verify_webui_refactor; session/dialog races
live in verify_navigation_contract; queue and feedback timers are Vitest tests.
This file exercises native browser focus and first-frame behavior.
"""
import json
import os

from playwright.sync_api import sync_playwright

from verify_webui_refactor import OUT, TOKEN, install_fixture, navigate


def connect(page):
    page.locator("#token").fill(TOKEN)
    page.locator("#connect button").click()
    page.locator("#workspace").wait_for(state="visible")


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
        assert page.locator('.subtabs').is_visible()
        page.set_viewport_size({"width": 1440, "height": 900})
        assert page.locator('.subtabs').is_hidden()
        assert page.locator('#workspaceRail [data-page]:visible').count() == 11
        page.set_viewport_size({"width": 390, "height": 844})
        checks.append("desktop-single-rail-mobile-group-tabs")
        page.locator("#themeToggle").click()
        page.wait_for_function("document.documentElement.dataset.theme === 'light'")
        navigate(page, "configuration")
        page.wait_for_function("!document.getElementById('configurationFields').disabled")
        assert page.locator("html").get_attribute("data-theme") == "light"
        assert page.evaluate("localStorage.length + sessionStorage.length") == 0
        checks.append("system-theme-and-memory-only-toggle")

        page.locator("#config-rss_url").fill("https://example.invalid/dirty")
        page.locator("#mobileNavToggle").click()
        assert page.locator('[data-group="settings"]').get_attribute("data-dirty") == "true"
        assert page.locator('[data-group="settings"]').get_attribute("aria-label").endswith("有未保存的更改")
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
        rail_buttons = page.locator("#workspaceRail button")
        rail_buttons.last.focus()
        page.keyboard.press("Tab")
        assert rail_buttons.first.evaluate("e => e === document.activeElement")
        page.keyboard.press("Shift+Tab")
        assert rail_buttons.last.evaluate("e => e === document.activeElement")
        page.locator("#navigationBackdrop").click(position={"x": 370, "y": 500}, force=True)
        assert page.locator("#mobileNavToggle").get_attribute("aria-expanded") == "false"
        assert not page.locator(".topbar").evaluate("e => e.inert")
        checks.append("drawer-overlay-trap-inert-and-no-content-push")

        page.locator("#mobileNavToggle").click()
        page.locator('[data-group="cinema"]').click()
        page.locator("dialog#confirmDialog").wait_for()
        assert page.locator("#confirmDialogCancel").evaluate("e => e === document.activeElement")
        page.keyboard.press("Escape")
        page.locator("dialog#confirmDialog").wait_for(state="hidden")
        assert page.locator("#config-rss_url").input_value().endswith("/dirty")
        checks.append("native-dialog-safe-focus-escape-preserves-input")
        # A reload clears the memory-only choice and credentials.
        page.once("dialog", lambda dialog: dialog.accept())
        page.reload()
        page.wait_for_function("document.documentElement.dataset.theme === 'dark'")
        assert page.locator("#token").input_value() == ""
        checks.append("reload-restores-system-theme-and-clears-session")
        assert not errors, errors
        assert not unexpected, unexpected
        context.close()
        browser.close()
    report = {"result": "passed", "checks": checks, "page_errors": errors,
              "unexpected_endpoints": unexpected}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "shell-components.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
