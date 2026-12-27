"""Browser acceptance for the season-consistency cinema workflow.

The fixture is loopback-only and synthetic.  It serves the production static
assets through ``verify_ui_phase2`` and exercises the season lock strip, the
three episode states, populate-season, and the TV replacement checkbox across
the required viewport/theme matrix.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import verify_ui_phase2 as phase2
from quark_vod.api.admin.admin_assets import ADMIN_HEADERS
from ui_media_fixture import poster_svg
from verify_webui_refactor import TOKEN, WIDTHS


OUT = Path(os.environ["VOD_UI_EVIDENCE"])
ITEM = {
    "id": 42,
    "media_type": "tv",
    "title": "星际航线",
    "year": "2026",
    "overview": "一次驶向未知星域的远征，让两代航行者重新理解归途与选择。",
    "poster": "https://image.tmdb.org/t/p/w342/synthetic-orbit.svg",
}
SOURCE = {
    "token": "s" * 24,
    "name": "星际航线第一季 · 1080P 合集",
    "share_url": "https://pan.quark.cn/s/season-consistency",
    "quality": {"level": "1080p", "tier": "1080p", "label": "1080P"},
    "sources": ["PanSou", "本季锁源"],
    "season_locked": True,
}


def _catalogue(populated: bool):
    episodes = [
        {
            "number": 1,
            "name": "第一集",
            "aired": True,
            "saved": True,
            "in_library": True,
            "strm_state": "live",
            "locked_tier": "1080p",
        },
        {
            "number": 2,
            "name": "第二集",
            "aired": True,
            "saved": False,
            "in_library": True,
            "strm_state": "pending",
            "locked_tier": "1080p",
        },
        {
            "number": 3,
            "name": "第三集",
            "aired": True,
            "saved": False,
            "in_library": populated,
            "strm_state": "pending" if populated else "none",
            "locked_tier": "1080p",
        },
        {"number": 4, "name": "第四集", "aired": False, "saved": False,
         "in_library": False, "strm_state": "none", "locked_tier": ""},
    ]
    return {
        "code": 0,
        "item": ITEM,
        "season": 1,
        "seasons": [{"number": 1, "name": "第一季"}],
        "episodes": episodes,
        "season_lock": {
            "has_lock": True,
            "share_title": "星际航线第一季 · 1080P 合集 · " + "LongSeasonCollection" * 8,
            "share_url": SOURCE["share_url"],
            "preferred_tier": "1080p",
            "quality_label": "1080P（目录轨道）",
            "dir_prefix": "星际航线/S01/1080P/" + "LongUnbrokenTrack" * 8,
            "source": "manual",
            "locked_episodes": 2 if not populated else 3,
            "library_episodes": 3 if populated else 2,
            "saved_episodes": 1,
            "aired_episodes": 3,
            "updated_at": 1796443200,
        },
    }


class SeasonFixture(phase2.Fixture):
    """Production API surface with deterministic season state transitions."""

    def __init__(self):
        super().__init__()
        self.populated = False
        self.catalogue_calls = 0
        self.populate_calls = []
        self.replace_calls = []

    def route(self, route):
        path = urlsplit(route.request.url).path.removeprefix("/services/vod")
        body = route.request.post_data_json or {}
        if path == "/api/admin/cinema/discovery":
            return route.fulfill(json={"code": 0, "saved": [ITEM], "watching": [], "trending": [ITEM]})
        if path == "/api/admin/cinema/catalogue":
            self.catalogue_calls += 1
            return route.fulfill(json=_catalogue(self.populated))
        if path == "/api/admin/cinema/sources":
            return route.fulfill(json={"code": 0, "candidates": [SOURCE], "partial": False,
                                       "batch_inspect_available": False})
        if path == "/api/admin/cinema/populate-season":
            assert set(body) == {"token"} and body["token"] == SOURCE["token"]
            self.populate_calls.append(dict(body))
            populated_count = int(not self.populated)
            self.populated = True
            return route.fulfill(json={"code": 0, "populated_count": populated_count, "locked_count": 3,
                                       "preferred_tier": "1080p"})
        if path == "/api/admin/cinema/files":
            assert set(body) == {"token"} and body["token"] == SOURCE["token"]
            return route.fulfill(json={"code": 0, "state": "matched", "files": [{
                "token": "f" * 24, "name": "星际航线.S01E01.1080P.mkv",
                "path": "星际航线/S01/1080P/星际航线.S01E01.mkv", "size": 1073741824,
                "quality": {"tier": "1080p"},
            }]})
        if path == "/api/admin/cinema/replace":
            assert set(body) == {"token", "reason", "apply_season"}
            assert body["token"] == SOURCE["token"]
            assert isinstance(body["apply_season"], bool)
            self.replace_calls.append(dict(body))
            return route.fulfill(json={"code": 0, "job": "r" * 24, "msg": "已开始校验新片源"})
        if path == "/api/admin/cinema/job":
            return route.fulfill(json={"code": 0, "state": "ready",
                                       "message": "合成文件已保存，播放入口检查通过。",
                                       "play_url": "/services/vod/play?fixture=1"})
        return super().route(route)


def _visible_layout(page):
    result = page.evaluate("""() => {
      const visible = e => e.checkVisibility({checkVisibilityCSS: true}) && !e.closest('[inert]');
      const minimum = innerWidth <= 720 ? 44 : 36;
      const controls = [...document.querySelectorAll(
        'button, a.button, summary, input:not([type=hidden]):not([type=checkbox]):not([type=radio]), select, textarea'
      )].filter(visible);
      return {
        clientWidth: document.documentElement.clientWidth,
        scrollWidth: document.documentElement.scrollWidth,
        short: controls.filter(e => {
          const b = e.getBoundingClientRect();
          return b.height < minimum || b.width < minimum;
        }).map(e => ({id: e.id, text: e.textContent.trim().slice(0, 40),
          width: e.getBoundingClientRect().width, height: e.getBoundingClientRect().height})),
        inline: document.querySelectorAll('[style], style, script:not([src])').length,
        storage: localStorage.length + sessionStorage.length,
        tokenInDOM: document.documentElement.outerHTML.includes('synthetic-refactor-browser-token'),
      };
    }""")
    assert result["scrollWidth"] <= result["clientWidth"] + 1, result
    assert not result["short"], result
    assert result["inline"] == 0, result
    assert result["storage"] == 0 and not result["tokenInDOM"], result
    return result


def _assert_reachable(control):
    control.scroll_into_view_if_needed()
    result = control.evaluate("""element => {
      const box = element.getBoundingClientRect();
      const point = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
      return {width: box.width, height: box.height,
        reachable: point === element || element.contains(point)};
    }""")
    assert result["reachable"], result
    return result


def _assert_dialog_layout(page):
    dialog = page.locator("dialog[open]").last
    geometry = dialog.evaluate("""element => {
      const box = element.getBoundingClientRect();
      return {left: box.left, right: box.right, top: box.top, bottom: box.bottom,
        scroll: element.scrollWidth, client: element.clientWidth, width: innerWidth, height: innerHeight};
    }""")
    assert geometry["left"] >= -1 and geometry["right"] <= geometry["width"] + 1, geometry
    assert geometry["top"] >= -1 and geometry["bottom"] <= geometry["height"] + 1, geometry
    assert geometry["scroll"] <= geometry["client"] + 1, geometry
    for control in dialog.locator("button:not([disabled]), select, label.checkbox-field").all():
        if control.is_visible():
            _assert_reachable(control)
    return geometry


def _capture(page, name):
    OUT.mkdir(parents=True, exist_ok=True)
    modal_open = bool(page.locator("dialog[open]").count())
    if not modal_open:
        for close in page.locator(".toast button").all():
            if close.is_visible():
                close.click()
        page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(OUT / name), full_page=not modal_open,
                    animations="disabled", caret="initial")


def _open_more(page):
    details = page.locator("#cinemaSources .source-more").first
    if details.get_attribute("open") is None:
        details.locator(":scope > summary").click()
    return details


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    errors, console_errors, http_errors, matrix = [], [], [], []
    with patch.object(phase2, "Fixture", SeasonFixture), sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("VOD_BROWSER_EXECUTABLE", "/usr/bin/chromium"),
            headless=True,
            args=["--no-sandbox"],
        )
        for width in WIDTHS:
            for theme in ("light", "dark"):
                # A fresh loopback fixture keeps the initial three-state data
                # independent across the twelve viewport/theme combinations.
                with phase2.serve_fixture() as (url, fixture):
                    context = browser.new_context(
                        viewport={"width": width, "height": 900 if width > 500 else 844},
                        color_scheme=theme,
                        reduced_motion="reduce",
                        has_touch=width <= 390,
                    )
                    page = context.new_page()
                    page.set_default_timeout(12000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("console", lambda message: console_errors.append(message.text)
                            if message.type == "error" else None)
                    page.on("response", lambda response: http_errors.append(
                        {"url": response.url, "status": response.status})
                        if response.status >= 400 else None)
                    page.on("requestfailed", lambda request: http_errors.append(
                        {"url": request.url, "failure": request.failure}))
                    page.route("https://image.tmdb.org/**", lambda route: route.fulfill(
                        body=poster_svg(route.request.url), content_type="image/svg+xml"))
                    response = page.goto(url + "#cinema")
                    assert response and response.headers["content-security-policy"] == \
                        ADMIN_HEADERS["Content-Security-Policy"]
                    page.locator("#token").fill(TOKEN)
                    page.locator("#connect button").click()
                    page.locator("#cinemaLibraryTable .cinema-item").first.click()
                    page.locator("#cinemaEpisodes button").first.wait_for()
                    assert page.locator("#cinemaSeasonLock").is_visible()
                    lock_text = page.locator("#cinemaSeasonLock").inner_text()
                    assert "1080P" in lock_text and "已入库 2/3 集" in lock_text
                    assert page.locator("#cinemaEpisodes .episode-saved").count() == 1
                    assert page.locator("#cinemaEpisodes .episode-in-library").count() == 1
                    assert page.locator("#cinemaEpisodes button[title*='未入库']").count() == 1
                    assert page.locator(".cinema-episode-legend").inner_text().count("已入库占位") == 1
                    states = {"detail": _visible_layout(page)}
                    if width in (320, 390):
                        first = page.locator("#cinemaEpisodes button").first.bounding_box()
                        nav = page.locator(".mobile-bottom").bounding_box()
                        assert first["y"] + first["height"] <= nav["y"], (first, nav)
                    for episode in page.locator("#cinemaEpisodes button:not([disabled])").all():
                        geometry = _assert_reachable(episode)
                        assert geometry["width"] >= 44 and geometry["height"] >= 44
                    if width in (1440, 390):
                        _capture(page, f"season-{width}-{theme}-detail.png")

                    page.locator("#cinemaSourcesButton").click()
                    page.locator("#cinemaSourcesTable").wait_for()
                    assert page.locator("#cinemaSources .source-node", has_text="本季锁源").count() == 1
                    assert page.locator("#cinemaSources .source-more").count() == 1
                    states["candidates"] = _visible_layout(page)
                    details = _open_more(page)
                    populate = details.get_by_role("button", name="仅入库本季占位", exact=True)
                    _assert_reachable(populate)
                    populate.click()
                    page.wait_for_function("() => document.querySelector('#cinemaSeasonLock')?.textContent.includes('已入库 3/3 集')")
                    assert fixture.populate_calls == [{"token": SOURCE["token"]}]
                    assert fixture.catalogue_calls == 2
                    assert page.locator("#cinemaEpisodes .episode-in-library").count() == 2
                    states["populated"] = _visible_layout(page)
                    details.locator(":scope > summary").click()
                    files_trigger = page.locator('#cinemaSources [aria-label="检查包内文件"]').first
                    files_trigger.click()
                    files_populate = page.locator("#cinemaFiles .cinema-season-actions button")
                    files_populate.wait_for(state="visible")
                    page.locator("#cinemaFilesTable .source-play").wait_for()
                    states["files"] = _assert_dialog_layout(page)
                    files_populate.click()
                    page.wait_for_function("() => !document.querySelector('#cinemaFiles .cinema-season-actions button')?.disabled")
                    assert len(fixture.populate_calls) == 2 and fixture.catalogue_calls == 3
                    page.keyboard.press("Escape")
                    page.locator("#cinemaFiles").wait_for(state="detached")
                    assert files_trigger.evaluate("element => element === document.activeElement")

                    details = _open_more(page)
                    details.get_by_role("button", name="换用此源", exact=True).click()
                    page.locator("#cinemaReplacement").wait_for(state="visible")
                    checkbox = page.locator("#cinemaApplySeason")
                    assert checkbox.is_checked()
                    states["replacement"] = _assert_dialog_layout(page)
                    if width in (1440, 390):
                        _capture(page, f"season-{width}-{theme}-replacement.png")
                    trigger = details.get_by_role("button", name="换用此源", exact=True)
                    page.locator("#cinemaReplacementClose").click()
                    page.wait_for_function("(element) => document.activeElement === element", arg=trigger.element_handle())

                    details = _open_more(page)
                    details.get_by_role("button", name="换用此源", exact=True).click()
                    assert page.locator("#cinemaApplySeason").is_checked()
                    page.locator("label.cinema-apply-season span").click()
                    assert not page.locator("#cinemaApplySeason").is_checked()
                    page.locator("#cinemaReplace").click()
                    page.locator("#confirmDialogAccept").click()
                    page.wait_for_function("() => document.querySelector('#cinemaPlaybackStatus')?.textContent.includes('播放入口已就绪')")
                    page.wait_for_function("() => !document.querySelector('#cinemaReplacement')")
                    assert fixture.replace_calls == [{"token": SOURCE["token"], "reason": "corrupted", "apply_season": False}]
                    page.wait_for_timeout(50)
                    assert fixture.catalogue_calls == 4
                    assert page.locator("#cinemaTask").is_visible()
                    states["ready"] = _visible_layout(page)
                    assert not fixture.failures, fixture.failures
                    matrix.append({"width": width, "theme": theme, "states": states,
                                   "catalogue_calls": fixture.catalogue_calls,
                                   "populate_calls": len(fixture.populate_calls),
                                   "replace_calls": len(fixture.replace_calls)})
                    context.close()
        browser.close()
    report = {"status": "passed", "matrix": matrix, "page_errors": errors,
              "console_errors": console_errors, "http_errors": http_errors,
              "screenshots": sorted(path.name for path in OUT.glob("season-*.png"))}
    (OUT / "season-consistency-ui.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    assert not errors and not console_errors and not http_errors, report
    assert len(matrix) == len(WIDTHS) * 2, len(matrix)
    print(json.dumps({"status": "passed", "matrix_cases": len(matrix),
                      "states": sum(len(row["states"]) for row in matrix),
                      "screenshots": len(report["screenshots"]),
                      "page_errors": errors, "console_errors": console_errors,
                      "http_errors": http_errors}, ensure_ascii=False))


if __name__ == "__main__":
    main()
