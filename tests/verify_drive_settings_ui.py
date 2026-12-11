"""Multi-drive configuration in Chromium with synthetic HTTP data only."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import verify_ui_phase2 as fixture


def document():
    common = {
        "account_id": "synthetic-owner", "root_id": "synthetic-root",
        "write_mount": "/合成写入", "write_root": "/合成写入/点播",
        "play_mount": "/合成播放", "play_root": "/合成播放/点播",
    }
    labels = {
        "account_id": "稳定账号 ID", "root_id": "原生点播目录 ID",
        "write_mount": "OpenList 写入挂载", "write_root": "写入点播根路径",
        "play_mount": "OpenList 播放挂载", "play_root": "播放点播根路径",
        "refresh_token": "刷新令牌", "drive_id": "原生 drive_id",
        "access_token": "Open API 访问令牌", "cookie": "网页登录 Cookie",
    }
    drives = []
    for ident, name, secrets in (
        ("alipan", "阿里云盘", ["refresh_token"]),
        ("p115", "115 网盘", ["access_token", "cookie"]),
        ("cloud189", "天翼云盘", ["cookie"]),
        ("baidu", "百度网盘", ["cookie"]),
    ):
        values = dict(common)
        if ident == "baidu":
            values["root_id"] = "/点播"
        if ident == "alipan":
            values["drive_id"] = "synthetic-drive"
        fields = [{"key": key, "label": labels[key], "secret": False,
                   "help": "已有目录与挂载需要对应同一账号。"} for key in values]
        fields += [{"key": key, "label": labels[key], "secret": True,
                    "help": "只写凭据，留空保留。"} for key in secrets]
        drives.append({"id": ident, "name": name, "enabled": False,
                       "values": values, "secrets": {key: True for key in secrets}, "fields": fields})
    return {"revision": 2, "drives": drives}


def geometry(page, dialog, width):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), width
    for field in dialog.locator('input[type="text"], input[type="password"]').all():
        box = field.bounding_box()
        assert box and box["width"] > 100, box
        assert box["height"] >= (44 if width <= 720 else 36), box


def main():
    out = Path(os.environ["VOD_UI_EVIDENCE"])
    out.mkdir(parents=True, exist_ok=True)
    matrix, errors = [], []
    with fixture.serve_fixture() as (url, _backend), sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=os.environ.get("VOD_BROWSER_EXECUTABLE", "/usr/bin/chromium"),
            args=["--no-sandbox"])
        for width in (1440, 390, 320):
            for theme in ("light", "dark"):
                context = browser.new_context(
                    viewport={"width": width, "height": 900}, color_scheme=theme,
                    reduced_motion="reduce")
                page = context.new_page()
                page.set_default_timeout(12000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                def console(message):
                    if message.type == "error" and "status of 409 (Conflict)" not in message.text:
                        errors.append("console: " + message.text)
                page.on("console", console)
                state, pending, writes, checks = document(), [], [], []
                plugin_state = {
                    "revision": 1,
                    "plugins": [{"id": item["id"], "name": item["name"], "version": "3.7.0",
                                 "origin": "builtin", "state": "active", "busy": False,
                                 "capabilities": ["inspect", "save", "playback"]}
                                for item in state["drives"]],
                    "candidates": [], "errors": [],
                }
                plugin_writes = []
                def route_plugins(route):
                    if route.request.method != "GET":
                        plugin_writes.append(route.request.method)
                    route.fulfill(json=plugin_state)
                page.route(re.compile(r"/api/admin/drive-plugins(?:/.*)?$"), route_plugins)
                def route_drives(route):
                    path = urlsplit(route.request.url).path
                    if route.request.method == "PUT":
                        writes.append(route.request.post_data_json)
                        pending.append(route)
                    elif path.endswith("/test"):
                        checks.append(path)
                        route.fulfill(json={"ok": True, "detail": "合成账号与目录核验通过。"})
                    else:
                        route.fulfill(json=state)
                page.route(re.compile(r"/api/admin/drives(?:/.*)?$"), route_drives)
                page.goto(url + "#configuration")
                page.locator("#token").fill(fixture.TOKEN)
                page.locator("#connect button").click()
                page.locator("#drive-alipanTrigger").wait_for()
                expect(page.locator("#drivePluginMaintenance")).not_to_have_attribute("open", "")
                assert page.evaluate("""() => Boolean(document.querySelector('#driveAccounts')
                    .compareDocumentPosition(document.querySelector('#drivePluginMaintenance')) & Node.DOCUMENT_POSITION_FOLLOWING)""")
                for ident in ("alipan", "p115", "cloud189", "baidu"):
                    expect(page.locator("#drive-" + ident + "Trigger")).to_contain_text("账号未启用")
                    expect(page.locator("#drive-" + ident + "Trigger")).to_contain_text("驱动可接单")
                    page.locator("#drive-" + ident + "Trigger").click()
                    dialog = page.locator("#drive-" + ident + "Dialog")
                    expect(dialog).to_be_visible()
                    expect(dialog.get_by_role("button", name="只读检测", exact=True)).to_be_disabled()
                    expect(dialog).to_contain_text("请先启用并保存此网盘")
                    for field in dialog.locator('input[type="text"], input[type="password"]').all():
                        help_id = field.get_attribute("aria-describedby").split()[0]
                        assert page.locator("#" + help_id).count() == 1
                    geometry(page, dialog, width)
                    for secret in dialog.locator('input[type="password"]').all():
                        expect(secret).to_have_value("")
                    if ident == "alipan":
                        page.screenshot(path=str(out / f"{width}-{theme}-drive-editor.png"),
                                        animations="disabled")
                    page.keyboard.press("Escape")
                    expect(dialog).not_to_be_visible()
                    matrix.append({"width": width, "theme": theme, "drive": ident,
                                   "scenario": "layout-and-secret-not-prefilled"})
                page.locator("#drive-baiduTrigger").click()
                dialog = page.locator("#drive-baiduDialog")
                owner = page.locator("#drive-baidu-account_id")
                secret = page.locator("#drive-baidu-cookie")
                owner.fill("synthetic-draft")
                secret.fill("synthetic-new-cookie")
                dialog.get_by_label("启用此网盘", exact=True).check()
                dialog.get_by_role("button", name="保存百度网盘配置", exact=True).click()
                expect(secret).to_have_value("")
                expect(secret).to_be_disabled()
                expect(page.locator("#drive-baiduClose")).to_be_enabled()
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("正在保存")
                page.locator("#drive-baiduClose").click()
                assert writes[-1]["revision"] == 2
                assert writes[-1]["values"]["cookie"] == "synthetic-new-cookie"
                pending.pop().fulfill(status=409, json={"error": "revision_conflict", "detail": "合成冲突"})
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("版本冲突")
                page.locator("#drive-baiduTrigger").click()
                expect(owner).to_have_value("synthetic-draft")
                expect(secret).to_have_value("")
                expect(page.locator("#drive-baidu-message")).to_contain_text("非凭据输入已保留")
                page.locator("#drive-baiduClose").click()
                page.get_by_role("button", name="重新读取网盘配置", exact=True).click()
                expect(page.locator("#confirmDialog")).to_be_visible()
                page.locator("#confirmDialogCancel").click()
                page.locator("#drive-baiduTrigger").click()
                expect(owner).to_have_value("synthetic-draft")
                expect(dialog.get_by_role("button", name="保存百度网盘配置", exact=True)).to_be_disabled()
                state["revision"] = 3
                state["drives"][-1]["values"]["root_id"] = "/服务器新点播"
                dialog.get_by_role("button", name="读取最新配置并保留草稿", exact=True).click()
                expect(page.locator("#drive-baidu-message")).to_contain_text("已读取最新版本 3")
                expect(owner).to_have_value("synthetic-draft")
                expect(page.locator("#drive-baidu-root_id")).to_have_value("/点播")
                expect(dialog).to_contain_text("/服务器新点播")
                page.locator("#drive-baidu-root_id").fill("/人工合并点播")
                secret.fill("synthetic-retry-cookie")
                dialog.get_by_role("button", name="保存百度网盘配置", exact=True).click()
                assert writes[-1]["revision"] == 3
                assert writes[-1]["values"]["root_id"] == "/人工合并点播"
                expect(secret).to_have_value("")
                state["revision"] = 4
                baidu = state["drives"][-1]
                baidu["enabled"] = True
                baidu["values"]["account_id"] = "synthetic-draft"
                baidu["values"]["root_id"] = "/人工合并点播"
                pending.pop().fulfill(json=deepcopy(state))
                expect(page.locator("#drive-baidu-message")).to_contain_text("配置已保存")
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("尚未检测")
                dialog.get_by_role("button", name="只读检测", exact=True).click()
                expect(page.locator("#drive-baidu-message")).to_contain_text("合成账号与目录核验通过")
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("最近只读检测通过")
                owner.fill("synthetic-later-draft")
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("草稿待保存")
                expect(dialog).not_to_contain_text("合成账号与目录核验通过")
                expect(dialog.get_by_role("button", name="只读检测", exact=True)).to_be_disabled()
                owner.fill("synthetic-draft")
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("尚未检测")
                dialog.get_by_role("button", name="查看百度网盘驱动状态", exact=True).click()
                plugin_dialog = page.locator("#drive-plugin-baiduDialog")
                expect(plugin_dialog).to_be_visible()
                expect(page.locator("dialog[open]")).to_have_count(1)
                expect(page.locator("#drivePluginMaintenance")).to_have_attribute("open", "")
                plugin_dialog.get_by_role("button", name="配置百度网盘账号", exact=True).click()
                expect(dialog).to_be_visible()
                expect(page.locator("dialog[open]")).to_have_count(1)
                expect(owner).to_have_value("synthetic-draft")
                page.locator("#drive-baiduClose").click()
                plugin_state["plugins"][-1]["state"] = "unloaded"
                page.locator("#drivePluginsRefresh").click()
                expect(page.locator("#drive-baiduTrigger")).to_contain_text("驱动已卸载")
                page.locator("#drive-baiduTrigger").click()
                expect(dialog.get_by_role("button", name="只读检测", exact=True)).to_be_disabled()
                expect(dialog).to_contain_text("驱动尚未接收新操作")
                assert len(writes) == 2 and len(checks) == 1
                assert not plugin_writes
                assert page.evaluate("localStorage.length + sessionStorage.length") == 0
                assert not context.cookies()
                geometry(page, dialog, width)
                matrix.append({"width": width, "theme": theme,
                               "scenario": "secret-clear-conflict-draft-reload-cancel-explicit-rebase-save-readonly"})
                matrix.append({"width": width, "theme": theme,
                               "scenario": "account-summary-two-gates-handoff-stale-test-cleared"})
                context.close()
        browser.close()
    assert not errors, errors
    (out / "drive-ui-results.json").write_text(
        json.dumps({"checks": matrix, "errors": errors}, ensure_ascii=False, indent=2))
    print("DRIVE UI", len(matrix), "checks; no pageerror, unexpected console error or overflow")


if __name__ == "__main__":
    main()
