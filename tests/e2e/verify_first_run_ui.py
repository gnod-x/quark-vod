"""Real first-use flow, with no external accounts. Run in an isolated browser."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright


@contextmanager
def fresh_service():
    with tempfile.TemporaryDirectory() as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = {
            "PATH": os.environ["PATH"], "HOME": tmp, "VOD_BASE_DIR": tmp,
            "VOD_SEARCH_CONFIG": tmp + "/data/search.json",
            "VOD_DEFAULT_PANSOU_URL": "http://pansou:8888",
            "OPENLIST_API": "http://openlist:5244", "OPENLIST_PUBLIC": "http://127.0.0.1:5244",
            "VOD_OPENLIST_INTERNAL_DOWNLOADS": "true", "QUARK_PLAY_MOUNT": "/夸克网盘",
        }
        if os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        command = [sys.executable, "-B", "-m", "uvicorn", "quark_vod.main:create_app", "--factory", "--host", "127.0.0.1",
                   "--port", str(port), "--no-access-log", "--log-level", "warning"]
        with subprocess.Popen(command, env=env, cwd=Path(__file__).resolve().parents[2] / "apps/server/src") as server:
            try:
                for _ in range(80):
                    try:
                        with urllib.request.urlopen(base + "/health", timeout=1):
                            break
                    except OSError:
                        if server.poll() is not None:
                            raise RuntimeError("test service stopped") from None
                        time.sleep(.2)
                else:
                    raise RuntimeError("test service unavailable")
                yield base
            finally:
                server.terminate()


def run():
    output = Path(os.environ["VOD_UI_EVIDENCE"])
    output.mkdir(parents=True, exist_ok=True)
    with fresh_service() as base, sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        errors = []
        context = browser.new_context(reduced_motion="reduce")
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda exc: errors.append(type(exc).__name__))
        page.on("console", lambda msg: errors.append(msg.type) if msg.type == "error" else None)
        page.on("response", lambda res: errors.append(res.status) if res.status >= 400 else None)
        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/")
                   else route.abort())
        page.goto(base + "/admin")
        page.locator("#setupGenerateToken").wait_for()
        page.screenshot(path=str(output / "setup.png"))
        value = secrets.token_hex(16)
        page.fill("#token", value)
        page.fill("#tokenConfirm", value)
        page.click("#connect button[type=submit]")
        page.wait_for_url("**#configuration")
        page.wait_for_selector("#runtimeNextStep")
        for width in (1440, 1024, 820, 768, 390, 320):
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                if page.locator("html").get_attribute("data-theme") != scheme:
                    page.set_viewport_size({"width": 1440, "height": 844})
                    page.click("#themeToggle")
                page.wait_for_selector(f'html[data-theme="{scheme}"]')
                page.set_viewport_size({"width": width, "height": 844})
                for view, trigger, dialog in (
                    ("guide", None, None),
                    ("openlist", "runtimeNextStep", "runtimeOpenList"),
                    ("mount", "runtimeMountsTrigger", "runtimeMounts"),
                    ("cinema", "runtimeCinemaTrigger", "runtimeCinema"),
                ):
                    if trigger:
                        page.click("#" + trigger)
                        page.wait_for_selector("#" + dialog + "Dialog[open]")
                    else:
                        page.evaluate("window.scrollTo(0, 0)")
                        page.locator("#runtimeNextStep").scroll_into_view_if_needed()
                    page.evaluate("document.fonts.ready")
                    page.wait_for_timeout(150)
                    assert page.evaluate("""() => [document.documentElement, ...document.querySelectorAll('dialog[open]')]
                        .every(element => element.scrollWidth <= element.clientWidth + 1)"""), (width, scheme, view)
                    if width in (1440, 390, 320):
                        page.screenshot(path=str(output / f"{width}-{scheme}-{view}.png"))
                    if dialog:
                        page.keyboard.press("Escape")
                        page.wait_for_selector("#" + dialog + "Dialog[open]", state="hidden")
        page.click("#runtimeMountsTrigger")
        page.fill("#rt-quark_mount", "/新挂载")
        page.fill("#rt-quark_vod_root", "/新挂载/点播")
        page.click("#runtimeSameMount")
        assert page.input_value("#rt-quark_play_root") == "/新挂载/点播"
        with page.expect_response("**/api/admin/runtime-settings") as saved:
            page.click("#runtimeMountsDialog button[type=submit]")
        assert saved.value.status == 200
        page.reload()
        page.click("#runtimeMountsTrigger")
        assert page.input_value("#rt-quark_play_mount") == "/新挂载"
        assert page.evaluate("localStorage.length + sessionStorage.length") == 0
        assert not errors, errors
        print("Chromium", browser.version, "6 widths x 2 themes x 4 views, bootstrap and save OK")
        browser.close()


if __name__ == "__main__":
    run()
