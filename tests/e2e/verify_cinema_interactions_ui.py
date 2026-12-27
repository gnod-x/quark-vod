"""Offline Chromium regression. Run only in a network-isolated container.

Mount the Hub handler as ../hometheater/web/server.py and point VOD_UI_MEDIA
at a directory with silent synthetic fixture.mp4 and fixture.mkv samples.
"""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
from threading import Event, Thread
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

import test_web_media_proxy as media
from quark_vod.api.admin import cinema_api
from ui_navigation import menu, navigate
from verify_ui_phase2 import ITEM, TOKEN
from verify_ui_style_fixes import artwork, settle


class Cinema:
    """Replace only external catalogue, candidate lookup and job execution."""

    def __init__(self):
        self.sources = {}
        self.jobs = {}
        self.add_started = Event()
        self.release_add = Event()
        self.ready = False
        self.legacy = False

    def discovery(self):
        return {"saved": [ITEM], "watching": [], "trending": []}

    def catalogue(self, scope):
        return {
            "item": ITEM, "season": scope.get("season", 1),
            "seasons": [{"number": n} for n in (1, 2)],
            "episodes": [
                {"number": n, "aired": True, "local": n == 7}
                for n in range(1, 9) if n != 7 or scope["variant"] != "remux"
            ],
        }

    def source_search(self, scope):
        key = f"fixture-source-{len(self.sources):04d}"
        self.sources[key] = scope
        return {"candidates": [{"token": key, "name": "合成片源", "reuse_saved": True}]}

    def add_to_library(self, payload):
        scope = self.sources[payload["token"]]
        if scope["episode"] == 5:
            self.add_started.set()
            assert self.release_add.wait(15), "delayed submission timed out"
        key = f"fixture-cinema-job-{len(self.jobs) + 1}"
        self.jobs[key] = scope
        return {"job": key}

    def job_status(self, key):
        scope = self.jobs[key]
        if scope["episode"] == 5 and not self.ready:
            return {"state": "saving", "message": "合成任务处理中"}
        identity = ("剧集", ITEM["title"], scope["season"], scope["episode"])
        links = media.library.playback_links(identity, variant=scope["variant"])
        if self.legacy:
            links["play_url"] = links["play_url"].removesuffix("&web=1")
        return {"state": "ready", "message": "合成样本已就绪", **links}


@contextmanager
def services(case):
    with patch.dict(os.environ, HOMETHEATER_BASE_DIR=media.TMP.name,
                    HOMETHEATER_SERVER_LOG_PATH=str(Path(media.TMP.name) / "portal.log")):
        case.load_hub()
    api = uvicorn.Server(uvicorn.Config(
        media.main.app, host="127.0.0.1", port=8099, lifespan="off", access_log=False, log_level="error",
    ))
    with ThreadingHTTPServer(("127.0.0.1", 8091), case.hub.Handler) as hub:
        threads = [Thread(target=fn, daemon=True) for fn in (api.run, hub.serve_forever)]
        for thread in threads:
            thread.start()
        try:
            for _ in range(100):
                if api.started:
                    break
                time.sleep(0.05)
            assert api.started
            yield
        finally:
            api.should_exit = True
            hub.shutdown()
            for thread in threads:
                thread.join(timeout=10)
                assert not thread.is_alive()


def shot(page, name):
    if os.environ.get("VOD_UI_CAPTURE") == "1":
        settle(page)
        out = Path(os.environ["VOD_UI_EVIDENCE"])
        page.screenshot(path=out / f"{name}-{page.viewport_size['width']}.png", caret="initial")


def preview(page, case, base, extension, episode):
    payload = (Path(os.environ["VOD_UI_MEDIA"]) / f"fixture.{extension}").read_bytes()
    target = "/media/7" if extension == "mp4" or media.config.VOD_MKV_RANGE_CACHE else "/clean"
    video = page.locator("#cinemaPlayer")
    expect(video).to_be_hidden()
    with case.sample(payload, extension):
        with page.expect_response(lambda r: r.url.startswith(base + target + "?")) as response:
            page.locator("#cinemaPreview").click()
        assert response.value.status == 206
        assert response.value.headers["content-type"] == case.mime
        src = video.get_attribute("src")
        assert src.startswith(urlsplit(base).path + "/play?")
        query = parse_qs(urlsplit(src).query)
        assert query == {"cat": ["剧集"], "t": [ITEM["title"]], "s": ["2"], "e": [str(episode)],
                         "variant": ["hdr"], "web": ["1"]}
        page.wait_for_function("""() => {
            const video = document.getElementById('cinemaPlayer');
            return video.error || (video.currentTime > 0.15 && video.videoWidth > 0);
        }""")
        assert video.evaluate("v => !v.error && v.readyState >= 2 && v.videoHeight > 0 && v.played.length > 0")
        video.scroll_into_view_if_needed()
        shot(page, extension)


def assert_job(page, key, number):
    expect(page.locator("#cinemaTask")).to_contain_text(key)
    expect(page.locator("#cinemaSeason")).to_have_value("2")
    expect(page.locator("#cinemaVariant")).to_have_value("hdr")
    expect(page.locator('#cinemaEpisodes [aria-pressed="true"]')).to_have_text(str(number))
    expect(page.locator("#cinemaPlaybackStatus")).to_be_focused()


def check(page, case, cinema, preheat, base):
    errors, media_urls = [], []
    origin = base.removesuffix("/services/vod")
    transfer = {"id": 7, "cat": "剧集", "title": ITEM["title"], "season": 2,
                "episode": 7, "variant": "hdr", "status": "failed"}
    page.set_default_timeout(9000)
    page.route("**/*", artwork)
    page.route("**/health", lambda route: route.fulfill(json={"version": "fixture"}))
    page.route("**/api/admin/overview", lambda route: route.fulfill(json={}))
    page.route("**/api/admin/transfers?*", lambda route: route.fulfill(json={
        "items": [transfer], "total": 1, "page": 1, "size": 30,
    }))
    page.on("pageerror", lambda e: errors.append(type(e).__name__))
    page.on("console", lambda m: errors.append(m.type) if m.type == "error" else None)
    page.on("response", lambda r: errors.append((urlsplit(r.url).path, r.status)) if r.status >= 400 else None)
    page.on("request", lambda r: media_urls.append(r.url) if r.resource_type == "media" else None)
    page.add_init_script("""(() => {
        window.violations = [];
        document.addEventListener('securitypolicyviolation', event => window.violations.push(event.violatedDirective));
    })()""")
    page.goto(base + "/admin#cinema")
    page.locator("#token").fill(TOKEN)
    page.locator("#connect button").click()
    page.locator(".cinema-hero .button-primary").click()
    season = page.locator("#cinemaSeason")
    variant = page.locator("#cinemaVariant")
    episodes = page.locator("#cinemaEpisodes button")
    selected = page.locator('#cinemaEpisodes [aria-pressed="true"]')
    season.select_option("2")
    episodes.nth(6).click()
    variant.select_option("remux")
    expect(selected).to_have_text("1")
    expect(page.locator("#cinemaSourceMessage")).to_have_text("当前版本暂无第 7 集，已切换到第 1 集")
    page.locator("#cinemaSourceMessage").scroll_into_view_if_needed()
    shot(page, "fallback")
    variant.select_option("")
    episodes.nth(6).click()
    variant.select_option("hdr")
    expect(selected).to_have_text("7")
    page.locator("#cinemaSmart").click()
    expect(page.locator("#cinemaPreview")).to_be_visible()
    expected = {
        "id": ITEM["id"], "media_type": "tv", "season": 2, "episode": 7, "variant": "hdr",
        "prefer_saved": True,
    }
    assert list(cinema.jobs.values()) == [expected]
    preview(page, case, base, "mp4", 7)

    episodes.nth(4).click()
    page.locator("#cinemaSmart").click()
    try:
        expect(page.locator("#cinemaSourceMessage")).to_contain_text("正在提交点播任务")
        assert cinema.add_started.wait(2)
        expect(season).to_be_disabled()
        expect(variant).to_be_disabled()
        expect(page.locator("#cinemaEpisodes button:disabled")).to_have_count(8)
        expect(selected).to_have_text("5")
        shot(page, "pending")
    finally:
        cinema.release_add.set()
    expect(page.locator("#cinemaTaskMessage")).to_contain_text("合成任务处理中")
    key = list(cinema.jobs)[-1]
    assert cinema.jobs[key] == {**expected, "episode": 5}
    expect(season).to_be_enabled()
    expect(variant).to_be_enabled()
    episodes.nth(5).click()
    expect(selected).to_have_text("6")
    resume = page.locator("#cinemaBackgroundTask button").first
    resume.click()
    assert_job(page, key, 5)
    variant.select_option("sdr")
    expect(selected).to_have_text("5")
    resume.click()
    assert_job(page, key, 5)
    season.select_option("1")
    expect(selected).to_have_text("1")
    resume.click()
    assert_job(page, key, 5)
    page.go_back()
    expect(page.locator(".cinema-hero-title")).to_be_visible()
    shot(page, "home")
    resume.click()
    assert_job(page, key, 5)
    shot(page, "restored")

    if base.endswith("/services/vod"):
        episodes.nth(5).click()
        expect(resume).to_be_visible()
    navigate(page, "transfers")
    with page.expect_response(base + "/preheat") as submission:
        page.get_by_role("button", name="预热", exact=True).click()
    response = submission.value
    request = response.request
    headers = request.all_headers()
    assert request.method == "POST" and headers["origin"] == origin and response.status == 202
    assert "authorization" not in headers and "cookie" in headers
    preheat.assert_called_once_with(
        "剧集", ITEM["title"], 2, 7,
        variant="hdr", season_explicit=True, episode_explicit=True,
    )
    expect(page.locator("#notice .toast").filter(has_text="预热已提交")).to_be_visible()
    shot(page, "preheat")
    cinema.ready = True
    cinema.legacy = base.endswith("/services/vod")
    page.locator(".task-shortcut .dock-expand").click()
    page.get_by_role("button", name="返回任务").click()
    assert_job(page, key, 5)
    expect(page.locator("#cinemaPreview")).to_be_visible()
    preview(page, case, base, "mkv", 5)
    assert len(cinema.jobs) == len(cinema.sources) == 2
    assert media_urls and all(url.startswith(base + "/") for url in media_urls)
    panel = menu(page)
    with page.expect_response(base + "/api/session/logout") as logout:
        panel.get_by_role("button", name="退出管理", exact=True).click()
    assert logout.value.status == 200 and logout.value.json()["ok"] is True
    expect(page.locator("#connection")).to_be_visible()
    expect(page.locator("#notice")).to_contain_text("已退出管理")
    with page.expect_response(base + "/api/session/status") as restored:
        page.reload()
    assert restored.value.status == 200 and restored.value.json()["authenticated"] is False
    expect(page.locator("#workspace")).to_have_count(0)
    assert not page.evaluate("window.violations"), "CSP violation"
    assert not errors, errors


def main():
    case = media.WebMediaTests()
    try:
        case.setUp()
        with services(case), patch.object(media.config, "get_admin_token", return_value=TOKEN), sync_playwright() as pw:
            browser = pw.chromium.launch()
            for width, height in ((390, 844), (1440, 900)):
                for suffix in ("8099", "8091/services/vod"):
                    base = "http://127.0.0.1:" + suffix
                    cinema = Cinema()
                    page = browser.new_page(viewport={"width": width, "height": height}, has_touch=width == 390,
                                            locale="zh-CN", reduced_motion="reduce")
                    try:
                        with patch.object(media.config, "VOD_MKV_RANGE_CACHE", width == 1440), \
                                patch.object(cinema_api, "_integration", return_value=cinema), \
                                patch.object(media.server, "trigger_preheat_task", return_value=(True, "started")) as preheat:
                            check(page, case, cinema, preheat, base)
                        print(width, suffix, "HDR E7, delayed E5, resume, POST 202, MP4 + MKV, CSP OK", flush=True)
                    finally:
                        cinema.release_add.set()
                        page.close()
            browser.close()
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
