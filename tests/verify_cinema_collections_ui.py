"""Offline Chromium with the built UI, real admin API and a synthetic SQLite/CINEMA2 library."""
from contextlib import contextmanager
import datetime as dt
import os
from pathlib import Path
import secrets
from threading import Thread
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from test_cinema_collections import TITLES, add_work, catalog, config, db, main, synthetic_tmdb
from ui_navigation import cinema_section
from verify_ui_style_fixes import artwork, settle


@contextmanager
def service():
    server = uvicorn.Server(uvicorn.Config(
        main.app, host="127.0.0.1", port=8099, lifespan="off", log_level="error", access_log=False,
    ))
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        yield "http://127.0.0.1:8099/admin#cinema"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


def seed():
    db.init_db()
    add_work(12, TITLES[12], "国产剧集", 2021, saved=True)
    add_work(11, TITLES[11], "综艺", 2021)
    add_work(10, TITLES[10], "国产剧集", 2021)
    for i in range(2201):
        add_work(i + 100, "远山来信" if i == 0 else f"合成电影 {i:04d}", year=1990 + i % 35)
    today = dt.date.today()
    for ident, season, date, watching in (
        (12, 1, today.isoformat(), False),
        (11, 2, (today + dt.timedelta(days=1)).isoformat(), False),
        (13, 1, (today - dt.timedelta(days=8)).isoformat(), False),
        (14, 1, "9999-12-31", True),
        (10, 2, (today - dt.timedelta(days=20)).isoformat(), True),
    ):
        db.upsert_airing_calendar(ident, "综艺" if ident == 11 else "国产剧集",
                                  TITLES[ident] + " (2021)", season, date, is_user_watching=watching)
    for phase in ("cold", "warm"):
        start = time.perf_counter()
        page = catalog.library()
        assert page["total"] == 2204
        print(phase, "2204 works", round((time.perf_counter() - start) * 1000), "ms", flush=True)
    db.close()


def check(page, url, secret):
    width = page.viewport_size["width"]
    minimum = 44 if width <= 730 else 36
    errors = []
    page.set_default_timeout(8000)
    page.route("**/*", artwork)
    page.route("**/api/admin/overview", lambda route: route.fulfill(json={}))
    page.on("pageerror", lambda exc: errors.append(type(exc).__name__))
    page.on("console", lambda msg: errors.append(msg.type) if msg.type == "error" else None)
    page.on("response", lambda r: errors.append((urlsplit(r.url).path, r.status)) if r.status >= 400 else None)
    page.add_init_script("""
        window.violations = [];
        document.addEventListener('securitypolicyviolation', e => window.violations.push(e.violatedDirective));
    """)

    def inspect(name):
        settle(page)
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        too_small = page.evaluate("""minimum => [...document.querySelectorAll(
            '.following-entry, .following-modes button, #cinemaBrowseControls button, #cinemaBrowseControls select, ' +
            '#cinemaLocalFilter, #cinemaSubscribe, #cinemaUnsubscribe, .library-more button'
          )].filter(e => e.checkVisibility() && e.getBoundingClientRect().height < minimum)
            .map(e => [e.id, e.getBoundingClientRect().height])""", minimum)
        assert not too_small, (name, too_small)
        if os.environ.get("VOD_UI_CAPTURE") == "1":
            out = Path(os.environ["VOD_UI_EVIDENCE"])
            page.screenshot(path=out / f"collections-{width}-{name}.png", caret="initial")

    page.goto(url)
    page.locator("#token").fill(secret)
    page.locator("#connect button").click()
    home = page.locator("#cinemaLibraryTable .cinema-item")
    trending = page.locator("#cinemaTrendingTable .cinema-item")
    expect(home).to_have_count(2)
    trending.first.click()
    expect(page.locator("#cinemaSeason")).to_have_value("1")
    page.locator("#cinemaSubscribe").click()
    expect(page.locator("#cinemaUnsubscribe")).to_be_enabled()
    expect(page.get_by_text("已订阅", exact=True)).to_be_visible()
    inspect("subscribed")
    page.go_back()
    expect(home).to_have_count(3)
    expect(trending).to_have_count(1)
    cinema_section(page, "following")
    series = page.locator(".following-work")
    expect(series).to_have_count(2)
    expect(page.locator("#followingSeries")).not_to_contain_text(TITLES[12])
    expect(page.locator("#followingSeries")).not_to_contain_text(TITLES[14])
    inspect("watching")
    series.filter(has_text="第 1 季").click()
    page.locator("#cinemaUnsubscribe").click()
    expect(page.locator("#cinemaSubscribe")).to_have_text("加入追更")
    page.go_back()
    expect(series).to_have_count(1)
    expect(series).to_contain_text("第 2 季")
    page.go_back()
    expect(home).to_have_count(2)
    expect(trending).to_have_count(1)

    cinema_section(page, "following")
    page.locator("#following-calendar").click()
    calendar = page.locator("#followingCalendar")
    expect(calendar.locator("button.following-entry")).to_have_count(4)
    expect(calendar).not_to_contain_text(TITLES[13])
    expect(calendar).not_to_contain_text(TITLES[14])
    expect(calendar).to_contain_text("第 2 季")
    inspect("calendar")
    calendar.get_by_role("button", name="全部日历").click()
    expect(calendar.get_by_role("heading", name="已完结").locator("..")).to_contain_text(TITLES[14])
    expect(calendar).to_contain_text(TITLES[13])
    expect(calendar).not_to_contain_text("日期待确认")
    calendar.get_by_role("button", name="有效排期").click()
    calendar.locator("button.following-entry").filter(has_text=TITLES[11]).click()
    expect(page.locator("#cinemaSeason")).to_have_value("2")
    expect(page.locator("#cinemaEpisodes button").first).to_be_visible()
    page.locator("#cinemaSubscribe").click()
    expect(page.locator("#cinemaSubscribe")).to_have_text("更新追更")
    page.get_by_label("追更范围").select_option("bonus")
    page.locator("#cinemaSubscribe").click()
    expect(page.locator("#cinemaUnsubscribe")).to_be_enabled()
    inspect("variety")
    page.locator("#cinemaUnsubscribe").click()
    expect(page.locator("#cinemaSubscribe")).to_have_text("加入追更")
    page.go_back()
    expect(calendar.locator("button.following-entry")).to_have_count(4)
    expect(calendar.locator("#calendar-work-11-2")).to_be_focused()
    cinema_section(page, "library")
    count = page.locator(".cinema-browse-header p")
    expect(count).to_have_text("已显示 60 / 共 2204 部作品")
    expect(home).to_have_count(60)
    inspect("library")
    page.get_by_role("button", name="加载更多").click()
    expect(count).to_have_text("已显示 120 / 共 2204 部作品")
    expect(home).to_have_count(120)
    query = page.locator("#cinemaLocalFilter")
    query.fill("远山")
    expect(count).to_have_text("已显示 1 / 共 1 部作品")
    expect(home).to_contain_text("远山来信")
    query.clear()
    page.locator("#cinemaTab-tv").click()
    expect(count).to_have_text("已显示 2 / 共 2 部作品")
    page.get_by_role("button", name="仅看已转存").click()
    expect(count).to_have_text("已显示 1 / 共 1 部作品")
    expect(home).to_contain_text(TITLES[12])
    expect(home.locator(".cinema-poster-saved")).to_be_visible()
    inspect("saved")
    page.get_by_role("button", name="仅看已转存").click()
    page.locator("#cinemaTab-variety").click()
    expect(home).to_contain_text(TITLES[11])
    page.locator("#cinemaTab-movie").click()
    expect(count).to_have_text("已显示 60 / 共 2201 部作品")
    page.get_by_label("排序方式").select_option("year")
    expect(home.first).to_contain_text("2024")
    page.get_by_label("排序方式").select_option("title")
    expect(home.first).to_contain_text("合成电影 0001")
    assert not errors, errors
    assert not page.evaluate("window.violations")
    print(width, "subscription, cancellation, seasons, calendar, library passed", flush=True)


def run():
    secret = secrets.token_hex(24)
    with patch.object(config, "get_admin_token", return_value=secret), \
            patch.object(catalog, "_tmdb", side_effect=synthetic_tmdb), \
            patch.object(catalog.variety, "scan", return_value={"status": "ok", "pending": []}):
        seed()
        with service() as url, sync_playwright() as pw:
            browser = pw.chromium.launch()
            for width, height in ((390, 844), (1440, 900)):
                context = browser.new_context(viewport={"width": width, "height": height},
                                              has_touch=width <= 730, reduced_motion="reduce")
                try:
                    check(context.new_page(), url, secret)
                finally:
                    context.close()
            browser.close()


if __name__ == "__main__":
    run()
