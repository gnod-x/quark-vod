"""Delayed-response browser regression: a frozen preview cannot outlive its UI scope.

Only synthetic intercepted HTTP is used; no API/worker or external service is started.
Run after node web/build.mjs with a Python environment containing Playwright.
"""
import json
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "apps/server/src/quark_vod/static"
TOKEN = "preview-race-synthetic-fixture"
CONSENT = "我已核对作品范围、差异与警告，确认执行此次操作"
results = []

with sync_playwright() as p:
    browser = p.chromium.launch(executable_path="/usr/bin/chromium", headless=True, args=["--no-sandbox"])
    for case in ("episode", "season", "parameter", "scope", "clear-work", "close", "replace-operation", "second-preview", "late-error", "revision-await", "disconnect"):
        context = browser.new_context(viewport={"width": 1440, "height": 950}, reduced_motion="reduce")
        page = context.new_page()
        errors, pending, revision_pending, run_calls = [], [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route(r):
            path = urlsplit(r.request.url).path
            if path == "/services/vod/admin":
                return r.fulfill(body=(STATIC / "admin.html").read_text(), content_type="text/html")
            suffix = path.removeprefix("/services/vod")
            if suffix.startswith("/admin-assets/"):
                asset = STATIC / suffix.rsplit("/", 1)[-1]
                return r.fulfill(body=asset.read_text(), content_type="text/css" if asset.suffix == ".css" else "text/javascript")
            if suffix == "/health":
                return r.fulfill(json={"version": "synthetic-preview-races"})
            assert r.request.headers.get("authorization") == "Bearer " + TOKEN
            assert TOKEN not in r.request.url
            if suffix == "/api/admin/overview":
                return r.fulfill(json={})
            if suffix == "/api/admin/workbench/features":
                return r.fulfill(json={"features": [{"id": "synthetic", "title": "合成维护", "status": "available", "operations": [{"id": "subtitle_clean", "title": "合成只读预检", "preview": True, "scopes": ["episode", "season", "work"], "parameters": {"properties": {"limit": {"type": "integer", "default": 2}}}}]}]})
            if suffix.startswith("/api/admin/workbench/works"):
                work = {"key": "synthetic-work", "title": "合成剧集", "media_type": "tv", "season": 1}
                data = {"items": [work]} if suffix == "/api/admin/workbench/works" else {"work": work, "episodes": [{"season": 1, "episode": 1}, {"season": 1, "episode": 2}, {"season": 2, "episode": 1}]}
                return r.fulfill(json=data)
            if suffix == "/api/admin/workbench/preview":
                pending.append(r)
                return
            if suffix == "/api/admin/automation":
                revision_pending.append(r)
                return
            if suffix == "/api/admin/automation/jobs":
                return r.fulfill(json={"jobs": []})
            if suffix == "/api/admin/automation/runs":
                return r.fulfill(json={"runs": [], "worker": {}})
            if suffix == "/api/admin/workbench/run":
                run_calls.append(r.request.post_data_json)
                return r.fulfill(status=500, json={"error": "unexpected_execute"})
            raise AssertionError(suffix)

        def finish_preview(index=0, error=False):
            r = pending.pop(index)
            if error:
                r.fulfill(status=503, json={"detail": "synthetic stale failure"})
            else:
                r.fulfill(json={"preview_id": "synthetic-frozen-preview", "summary": "合成冻结第1集", "changes": [], "warnings": [], "executable": True})

        page.route("**/*", route)
        page.goto("http://fixture.test/services/vod/admin#enhance")
        page.locator("#token").fill(TOKEN)
        page.locator("#connect button").click()
        page.locator(".feature").wait_for()
        page.get_by_role("button", name="合成维护", exact=True).click()
        page.locator("#workQuery").fill("合成")
        page.locator("#workSearch button").click()
        page.locator(".work-result").click()
        page.get_by_role("button", name="合成只读预检", exact=True).click()
        page.locator("#workEpisode").select_option("1")
        page.locator("#operationPreview").click()
        page.wait_for_timeout(80)
        assert len(pending) == 1, (case, page.locator("#previewResult").inner_text())

        if case == "revision-await":
            finish_preview()
            page.get_by_label(CONSENT).check()
            page.get_by_role("button", name="确认执行", exact=True).click()
            page.wait_for_timeout(50)
            assert len(revision_pending) == 1
            page.locator("#workEpisode").select_option("2")
            revision_pending.pop().fulfill(json={"revision": 1, "enabled": False, "timezone": "Asia/Shanghai", "ai": {"enabled": False, "reasoning": {}}, "tasks": {}})
        elif case == "second-preview":
            page.locator("#operationForm").evaluate("form => form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}))")
            page.wait_for_timeout(50)
            assert len(pending) == 2
            finish_preview()
            page.wait_for_timeout(50)
            assert page.get_by_label(CONSENT).count() == 0
            finish_preview()
            page.get_by_label(CONSENT).wait_for()
            assert page.get_by_role("button", name="确认执行", exact=True).is_disabled()
        else:
            if case in ("episode", "late-error"):
                page.locator("#workEpisode").select_option("2")
            elif case == "season":
                page.locator("#workSeason").select_option("2")
            elif case == "parameter":
                page.locator("[name=limit]").fill("3")
            elif case == "scope":
                page.locator("#operationScopeType").select_option("work")
            elif case == "clear-work":
                page.locator("#workClear").click()
            elif case == "close":
                page.locator("#operationClose").click()
            elif case == "replace-operation":
                page.get_by_role("button", name="合成只读预检", exact=True).click()
            elif case == "disconnect":
                page.locator("#disconnect").click()
            finish_preview(error=case == "late-error")

        page.wait_for_timeout(100)
        if case != "second-preview":
            assert page.get_by_label(CONSENT).count() == 0, case
            assert page.get_by_text("合成冻结第1集", exact=True).count() == 0, case
        if case == "late-error":
            assert not page.locator("#notice").evaluate("n => n.classList.contains('error')"), "stale failure should not replace current feedback"
        assert run_calls == [], (case, run_calls)
        assert not errors, (case, errors)
        assert page.evaluate("localStorage.length===0&&sessionStorage.length===0")
        results.append({"case": case, "stale_execute_calls": len(run_calls), "errors": errors})
        context.close()
    browser.close()

print(json.dumps({"status": "passed", "synthetic": True, "cases": results}, ensure_ascii=False, indent=2))

