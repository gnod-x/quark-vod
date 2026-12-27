"""Integrated browser checks for history, dirty guards, dialogs and session isolation."""
import json
import os
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from verify_webui_refactor import OUT, TOKEN, RUN, install_fixture
from ui_navigation import navigate

def wait_route(page, route):
  page.wait_for_function("hash => location.hash === hash", arg=route)
  page.wait_for_timeout(180)


def login(page):
  page.locator("#token").fill(TOKEN)
  page.locator("#connect button").click()
  page.locator("#workspace").wait_for(state="visible")


def main():
  checks, calls, errors, unexpected, held = [], [], [], [], []
  state = {"health_version": "synthetic-refactor-version-3.4.0a1-long-build-20261128"}
  with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
      executable_path=os.environ.get("VOD_BROWSER_EXECUTABLE", "/usr/bin/chromium"),
      headless=True,
      args=["--no-sandbox"],
    )
    context = browser.new_context(
      viewport={"width": 1440, "height": 1000},
      reduced_motion="reduce",
    )
    page = context.new_page()
    page.set_default_timeout(8000)
    page.add_init_script("""(() => {
      const original = window.fetch;
      window.requestAudit = [];
      window.fetch = function(input, options = {}) {
        if (window.holdOldSettings && String(input).split('?')[0].endsWith('/api/admin/workbench/settings')) {
          window.holdOldSettings = false;
          return new Promise(resolve => window.releaseOldResponse = () => {
            window.oldResponseReleased = true;
            resolve(new Response(JSON.stringify({error:'unauthorized'}), {
              status:401, headers:{'Content-Type':'application/json'}
            }));
          });
        }
        const audit = {path: String(input).split('?')[0], aborted: false};
        window.requestAudit.push(audit);
        options.signal?.addEventListener('abort', () => audit.aborted = true, {once:true});
        return original.apply(this, arguments);
      };
    })();""")
    page.on("pageerror", lambda error: errors.append(str(error)))
    install_fixture(page, state, calls, unexpected)
    interception = {"hold": "", "running": False}

    def intercept(route):
      path = urlsplit(route.request.url).path.removeprefix("/services/vod")
      if interception["hold"] == path:
        held.append(route)
        return
      if interception["running"] and path == "/api/admin/automation/runs":
        calls.append({"path": path, "method": route.request.method})
        return route.fulfill(json={
          "runs": [{"id": RUN, "task": "workbench_operation", "status": "running"}],
          "worker": {"status": "running"},
        })
      if interception["running"] and path == "/api/admin/automation/runs/" + RUN:
        calls.append({"path": path, "method": route.request.method})
        return route.fulfill(json={
          "run": {"id": RUN, "task": "workbench_operation", "status": "running"},
          "cancellable": True,
        })
      route.fallback()

    page.route("**/*", intercept)
    page.goto("http://fixture.test/services/vod/admin#cinema")
    login(page)
    assert page.locator('.subtabs').is_hidden()
    assert page.locator('#workspaceRail [data-page]').count() == 11
    assert page.locator('#workspaceRail').is_hidden()
    navigate(page, "configuration")
    assert page.locator('#workspaceRail [data-page]:visible').count() == 11
    checks.append("desktop-single-navigation-eleven-direct-pages")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    page.locator("#integrationSubscriptionsTrigger").click()
    page.locator("#config-rss_url").fill("https://example.invalid/unsaved")
    page.locator("#integrationSubscriptionsClose").click()
    page.evaluate("history.back()")
    page.locator("#confirmDialog[open]").wait_for()
    page.wait_for_timeout(180)
    page.get_by_role("button", name="继续编辑", exact=True).click()
    page.wait_for_timeout(250)
    assert page.locator("dialog[open]").count() == 0, "duplicate confirmation after one back"
    assert page.locator("#config-rss_url").input_value().endswith("/unsaved")
    assert page.evaluate("location.hash") == "#configuration"
    checks.append("dirty-back-cancel-preserves-input")
    page.evaluate("history.back()")
    page.locator("#confirmDialog[open]").wait_for()
    page.get_by_role("button", name="放弃更改并离开", exact=True).click()
    wait_route(page, "#cinema")
    assert page.locator("dialog[open]").count() == 0
    page.evaluate("history.forward()")
    wait_route(page, "#configuration")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    assert page.locator("#config-rss_url").input_value() == ""
    assert page.locator("#tab-configuration.is-dirty").count() == 0
    checks.append("dirty-back-confirm-discards-and-forward-restores-server")
    navigate(page, "automation")
    page.evaluate("history.back()")
    wait_route(page, "#configuration")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    page.locator("#integrationSubscriptionsTrigger").click()
    page.locator("#config-rss_url").fill("https://example.invalid/forward-unsaved")
    page.locator("#integrationSubscriptionsClose").click()
    page.evaluate("history.forward()")
    page.locator("#confirmDialog[open]").wait_for()
    page.get_by_role("button", name="继续编辑", exact=True).click()
    wait_route(page, "#configuration")
    assert page.locator("#config-rss_url").input_value().endswith("/forward-unsaved")
    page.evaluate("history.forward()")
    page.locator("#confirmDialog[open]").wait_for()
    page.get_by_role("button", name="放弃更改并离开", exact=True).click()
    wait_route(page, "#automation")
    page.evaluate("history.back()")
    wait_route(page, "#configuration")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    assert page.locator("#config-rss_url").input_value() == ""
    checks.append("dirty-forward-cancel-restores-cursor-confirm-discards")

    navigate(page, "automation")
    page.locator("#automationRuns button").first.wait_for()
    page.locator("#automationRuns button").first.click()
    wait_route(page, "#tasks/" + RUN)
    page.locator("#runDetail").wait_for(state="visible")
    detail_path = "/api/admin/automation/runs/" + RUN
    before = sum(call["path"] == detail_path for call in calls)
    list_before = sum(call["path"] == "/api/admin/automation/runs" for call in calls)
    page.evaluate("history.back()")
    wait_route(page, "#automation")
    page.locator("#runDetail").wait_for(state="hidden")
    page.evaluate("history.forward()")
    wait_route(page, "#tasks/" + RUN)
    page.locator("#runDetail").wait_for(state="visible")
    after = sum(call["path"] == detail_path for call in calls)
    assert after - before == 1, ("duplicate same-tab detail requests", before, after)
    list_after = sum(call["path"] == "/api/admin/automation/runs" for call in calls)
    assert list_after - list_before == 0, ("same-tab deep link must not refetch list", list_before, list_after)
    page.locator("#runDetailClose").click()
    wait_route(page, "#automation")
    checks.append("same-tab-deep-link-back-forward-open-close-once")

    navigate(page, "configuration")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    page.locator("#integrationSubscriptionsTrigger").click()
    page.locator("#config-wecom_corp_id").fill("unsaved-corp")
    page.locator("#integrationSubscriptionsClose").click()
    page.locator('[data-page="cinema"]').click()
    page.locator("#confirmDialog[open]").wait_for()
    page.get_by_role("button", name="继续编辑", exact=True).click()
    assert page.locator("#config-wecom_corp_id").input_value() == "unsaved-corp"
    assert page.evaluate("location.hash") == "#configuration"
    page.locator('[data-page="cinema"]').click()
    page.get_by_role("button", name="放弃更改并离开", exact=True).click()
    wait_route(page, "#cinema")
    navigate(page, "configuration")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    assert page.locator("#config-wecom_corp_id").input_value() == ""
    checks.append("dirty-click-cancel-preserves-confirm-discards")

    topbar_stress = []
    for width in [390, 320]:
      page.set_viewport_size({"width": width, "height": 844})
      page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
      assert page.locator('.mobile-bottom').is_visible()
      health = "服务在线 · " + state["health_version"]
      page.wait_for_function("text => document.getElementById('health').getAttribute('aria-label') === text", arg=health)
      geometry = page.evaluate("""() => {
        const targets = ['.mast .brand', '.search-tool', '.admin-tool', '#themeToggle', '#mobileNavToggle']
          .filter(selector => document.querySelector(selector).getClientRects().length)
          .map(selector => {
            const element = document.querySelector(selector), rect = element.getBoundingClientRect();
            return {selector,tag:element.tagName,x:rect.x,y:rect.y,right:rect.right,
              bottom:rect.bottom,width:rect.width,height:rect.height};
          });
        const overlaps = [];
        targets.forEach((first,index) => targets.slice(index+1).forEach(second => {
          if (Math.min(first.right,second.right)-Math.max(first.x,second.x)>0.5 &&
              Math.min(first.bottom,second.bottom)-Math.max(first.y,second.y)>0.5)
            overlaps.push([first.selector,second.selector]);
        }));
        return {overlaps,targets,small:targets.filter(rect => rect.tag==='BUTTON' &&
          (rect.width<43.5 || rect.height<43.5))};
      }""")
      assert not geometry["overlaps"], (width, geometry)
      assert not geometry["small"], (width, geometry)
      assert all(rect["x"] >= 0 and rect["right"] <= width for rect in geometry["targets"]), (width, geometry)
      page.locator('#mobileNavToggle').click()
      page.locator('#workspaceRail.is-open').wait_for(state='visible')
      page.wait_for_function("document.querySelector('#workspaceRail').getBoundingClientRect().left >= -0.5")
      for selector in ('#health', '#disconnect', '.rail-theme-btn'):
        page.locator(selector).scroll_into_view_if_needed()
        box = page.locator(selector).bounding_box()
        assert box and box['x'] + box['width'] <= width + 0.5 and box['x'] >= -0.5, (selector, box)
        if selector != '#health':
          assert min(box['width'], box['height']) >= 43.5
      page.locator('#mobileNavClose').click()
      page.locator('#workspaceRail').wait_for(state='hidden')
      topbar_stress.append({"width": width, "result": "passed", "targets": geometry["targets"]})
      OUT.mkdir(parents=True, exist_ok=True)
      page.screenshot(path=str(OUT / f"navigation-topbar-{width}-long-version.png"))
    checks.append("mobile-long-version-no-overlap-44px-width-and-height")
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#mobileNavToggle").click()
    assert page.evaluate("document.querySelector('.workspace-content').inert")
    page.evaluate("document.getElementById('config-rss_url').focus()")
    assert page.evaluate("document.activeElement.id") != "config-rss_url"
    page.mouse.click(365, 300)
    assert page.locator("#mobileNavToggle").get_attribute("aria-expanded") == "false"
    assert page.locator("#config-rss_url").input_value() == ""
    checks.append("mobile-drawer-blocks-background-keyboard-and-click")
    page.set_viewport_size({"width": 1440, "height": 1000})

    interception["hold"] = "/api/admin/transfers"
    navigate(page, "transfers")
    page.wait_for_function("window.requestAudit.some(item => item.path.endsWith('/api/admin/transfers'))")
    page.wait_for_timeout(100)
    assert held
    navigate(page, "configuration")
    assert page.evaluate("window.requestAudit.filter(item => item.path.endsWith('/api/admin/transfers')).at(-1).aborted")
    interception["hold"] = ""
    held.pop(0).fulfill(status=401, json={"error": "unauthorized"})
    page.wait_for_timeout(150)
    assert page.locator("#workspace").is_visible()
    checks.append("page-leave-aborts-network-and-late-401-cannot-disconnect")

    interception["running"] = True
    navigate(page, "automation")
    page.locator("#automationRuns button").first.click()
    wait_route(page, "#tasks/" + RUN)
    page.get_by_role("button", name="请求安全取消", exact=True).wait_for()
    cancel_trigger = page.get_by_role("button", name="请求安全取消", exact=True)
    cancel_trigger.focus()
    cancel_trigger.click()
    page.locator("#confirmDialog[open]").wait_for()
    page.get_by_role("button", name="取消", exact=True).click()
    page.wait_for_function("document.activeElement?.dataset.action === 'cancel'")
    assert cancel_trigger.evaluate("element => element === document.activeElement")
    page.locator("#runDetailClose").click()
    wait_route(page, "#automation")
    checks.append("integrated-busy-action-dialog-restores-trigger-focus")
    navigate(page, "configuration")
    counts = {
      endpoint: sum(call["path"] == endpoint for call in calls)
      for endpoint in ["/api/admin/automation/runs", detail_path]
    }
    page.wait_for_timeout(5400)
    assert all(sum(call["path"] == endpoint for call in calls) == count for endpoint, count in counts.items())
    interception["running"] = False
    checks.append("page-leave-stops-list-and-detail-polling")

    # Exercise real requests and native dialogs without production test exports.
    # Dialog queue internals are covered by ConfirmDialog component tests.
    interception["running"] = True
    navigate(page, "automation")
    page.locator("#automationRuns button").first.click()
    page.get_by_role("button", name="请求安全取消", exact=True).wait_for()
    interception["hold"] = "/api/admin/automation/runs"
    page.wait_for_timeout(5400)
    assert held, "active task poll was not held"
    page.get_by_role("button", name="请求安全取消", exact=True).click()
    page.locator("#confirmDialog[open]").wait_for()
    interception["hold"] = ""
    held.pop(0).fulfill(status=401, json={"error": "unauthorized"})
    page.locator("#connection").wait_for(state="visible")
    assert page.locator("dialog[open]").count() == 0
    assert page.locator("#token").input_value() == ""
    checks.append("real-401-disconnect-closes-active-dialog")
    interception["running"] = False

    login(page)
    # Reconnecting restores the task route, including its modal.
    page.locator("#runDetailClose").click()
    wait_route(page, "#automation")
    navigate(page, "configuration")
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    page.evaluate("window.holdOldSettings = true; window.oldResponseReleased = false")
    page.locator("#configurationReload").click()
    page.wait_for_function("typeof window.releaseOldResponse === 'function'")
    page.locator("#disconnect").click()
    login(page)
    page.wait_for_function("!document.getElementById('configurationFields').disabled")
    page.evaluate("window.releaseOldResponse()")
    page.wait_for_timeout(250)
    assert page.evaluate("window.oldResponseReleased")
    assert page.locator("#workspace").is_visible()
    assert page.locator("#config-rss_url").input_value() == ""
    checks.append("late-401-ignoring-abort-does-not-affect-new-session")
    assert not errors, errors
    assert not unexpected, unexpected
    context.close()
    browser.close()
  report = {"result": "passed", "checks": checks, "page_errors": errors, "unexpected_endpoints": unexpected, "topbar_stress": topbar_stress}
  OUT.mkdir(parents=True, exist_ok=True)
  (OUT / "navigation-contract.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
  print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
  main()
