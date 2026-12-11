"""Drive lifecycle controls in Chromium; all application APIs are synthetic."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re

from playwright.sync_api import expect, sync_playwright
import verify_ui_phase2 as fixture


def initial():
    return {
        "revision": 0,
        "plugins": [{"id": "quark", "name": "夸克网盘", "version": "3.7.0",
                     "origin": "builtin", "state": "active", "busy": False,
                     "capabilities": ["inspect", "save", "resume", "playback", "remove"]}],
        "candidates": [{"bundle": "synthetic-demo", "digest": "a" * 64,
                        "manifest": {"id": "demo", "name": "合成扩展网盘", "version": "1.0.0"}}],
        "errors": [],
    }


def main():
    out = Path(os.environ["VOD_UI_EVIDENCE"])
    out.mkdir(parents=True, exist_ok=True)
    checks, errors = [], []
    with fixture.serve_fixture() as (url, backend), sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox"])
        for width in (1440, 390, 320):
            for theme in ("light", "dark"):
                context = browser.new_context(viewport={"width": width, "height": 900},
                                              color_scheme=theme, reduced_motion="reduce")
                page = context.new_page()
                page.set_default_timeout(12000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                def console(message):
                    if message.type == "error" and "409 (Conflict)" not in message.text:
                        errors.append(message.text)
                page.on("console", console)
                state, writes, pending = initial(), [], []
                def route_plugin(route):
                    if route.request.method == "PUT":
                        writes.append(route.request.post_data_json)
                        pending.append(route)
                    else:
                        route.fulfill(json=state)
                page.route(re.compile(r"/api/admin/drive-plugins(?:/.*)?$"), route_plugin)
                page.goto(url + "#configuration")
                page.locator("#token").fill(fixture.TOKEN)
                page.locator("#connect button").click()
                maintenance = page.locator("#drivePluginMaintenance")
                expect(maintenance).not_to_have_attribute("open", "")
                maintenance.locator("summary").click()
                expect(maintenance).to_have_attribute("open", "")
                page.locator("#drive-plugin-quarkTrigger").click()
                dialog = page.locator("#drive-plugin-quarkDialog")
                expect(dialog).to_be_visible()
                assert not writes
                dialog.get_by_role("button", name="停止接单", exact=True).click()
                expect(page.locator("#confirmDialog")).to_be_visible()
                page.locator("#confirmDialogCancel").click()
                assert not writes
                dialog.get_by_role("button", name="停止接单", exact=True).click()
                page.locator("#confirmDialogAccept").click()
                expect(dialog.get_by_role("button", name="停止接单", exact=True)).to_be_disabled()
                assert len(writes) == 1 and writes[-1] == {"revision": 0, "action": "drain"}
                state["revision"] = 1
                state["plugins"][0].update(state="draining", busy=True)
                pending.pop().fulfill(json=deepcopy(state))
                expect(dialog.get_by_role("button", name="卸载驱动", exact=True)).to_be_disabled()
                expect(dialog).to_contain_text("正在等待网盘操作完成")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                page.screenshot(path=str(out / f"{width}-{theme}-draining.png"), animations="disabled")
                state["plugins"][0]["busy"] = False
                dialog.get_by_role("button", name="刷新状态", exact=True).click()
                expect(dialog.get_by_role("button", name="卸载驱动", exact=True)).to_be_enabled()
                dialog.get_by_role("button", name="卸载驱动", exact=True).click()
                expect(page.locator("#confirmDialog")).to_contain_text("原有云端数据和凭据保留")
                page.locator("#confirmDialogCancel").click()
                assert len(writes) == 1
                dialog.get_by_role("button", name="卸载驱动", exact=True).click()
                page.locator("#confirmDialogAccept").click()
                expect(dialog.get_by_role("button", name="卸载驱动", exact=True)).to_be_disabled()
                state["revision"] = 2
                state["plugins"][0]["state"] = "unloaded"
                pending.pop().fulfill(json=deepcopy(state))
                expect(dialog.get_by_role("button", name="加载驱动", exact=True)).to_be_enabled()
                dialog.get_by_role("button", name="加载驱动", exact=True).click()
                expect(dialog.get_by_role("button", name="加载驱动", exact=True)).to_be_disabled()
                state["revision"] = 3
                state["plugins"][0]["state"] = "active"
                pending.pop().fulfill(json=deepcopy(state))
                expect(dialog.get_by_role("button", name="停止接单", exact=True)).to_be_enabled()
                page.locator("#drive-plugin-quarkClose").click()
                page.locator("#drive-plugin-candidate-0Trigger").click()
                candidate = page.locator("#drive-plugin-candidate-0Dialog")
                expect(candidate).to_contain_text("synthetic-demo")
                candidate.get_by_role("button", name="加载此版本", exact=True).click()
                expect(candidate.get_by_role("button", name="加载此版本", exact=True)).to_be_disabled()
                assert writes[-1] == {"revision": 3, "action": "load",
                                      "bundle": "synthetic-demo", "digest": "a" * 64}
                pending.pop().fulfill(status=409, json={"code": "drive_plugin_invalid"})
                expect(candidate).to_contain_text("当前清单与操作对象已保留")
                expect(candidate.get_by_role("button", name="加载此版本", exact=True)).to_be_disabled()
                candidate.get_by_role("button", name="重新发现并核对", exact=True).click()
                page.locator("#confirmDialogCancel").click()
                expect(candidate).to_contain_text("当前清单与操作对象已保留")
                candidate.get_by_role("button", name="重新发现并核对", exact=True).click()
                page.locator("#confirmDialogAccept").click()
                expect(candidate.get_by_role("button", name="加载此版本", exact=True)).to_be_enabled()
                assert len(writes) == 4
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert candidate.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                for button in candidate.locator("button:visible").all():
                    box = button.bounding_box()
                    assert box and box["height"] >= (44 if width <= 720 else 36), box
                assert page.evaluate("localStorage.length + sessionStorage.length") == 0
                assert not context.cookies()
                checks += [{"width": width, "theme": theme, "scenario": scenario} for scenario in (
                    "discovery-read-only", "drain-cancel-and-busy", "no-unload-until-idle",
                    "unload-consent-and-reload", "candidate-cas-retains-review", "layout-and-no-persistence")]
                context.close()
        browser.close()
        assert not backend.failures, backend.failures
    assert not errors, errors
    (out / "drive-plugin-ui.json").write_text(json.dumps(
        {"checks": checks, "errors": errors}, ensure_ascii=False, indent=2))
    print("PLUGIN UI", len(checks), "checks passed")


if __name__ == "__main__":
    main()
