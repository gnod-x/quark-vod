"""Run the shipped Compose stack with fresh volumes, no host ports or credentials."""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess


ROOT = Path(__file__).resolve().parents[2]

# Executed only in a disposable tmpfs. Exercise both installed module names
# with isolated Python, including the preflight error before any owner change.
INIT_PROBE = r"""
import os
from pathlib import Path
import subprocess
import sys

roots = (Path("/init/openlist"), Path("/init/cinema"))
for root in roots:
    root.mkdir(mode=0o755)

def run(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    owners = [(root.stat().st_uid, root.stat().st_gid) for root in roots]
    return result.returncode, result.stdout, result.stderr, owners

commands = (
    (sys.executable, "-IB", "-m", "quark_vod.init_volumes"),
    (sys.executable, "-IB", "-m", "quark_vod.infrastructure.database.init_volumes"),
)
marker = roots[1] / "existing"
marker.write_text("preserve")
first, second = map(run, commands)
assert first == second and first[0] == 1 and first[3] == [(0, 0), (0, 0)], (first, second)
assert "needs review" in first[2] and marker.read_text() == "preserve"
marker.unlink()
for command in commands:
    for root in roots:
        os.chown(root, 0, 0)
    fresh = run(command)
    assert fresh == (0, "", "", [(1001, 1001), (10001, 10001)]), fresh
    assert run(command) == fresh
print("OK installed volume entry points: preflight, fresh, reused")
"""


def verify_initializers(image, sudo=False):
    subprocess.run([
        *(["sudo"] if sudo else []), "docker", "run", "--rm", "--pull=never", "--network", "none",
        "--read-only", "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CHOWN",
        "--security-opt", "no-new-privileges:true", "--memory", "48m", "--pids-limit", "8",
        "--tmpfs", "/init:rw,size=1m,mode=0755", "--entrypoint", "python", image, "-IBc", INIT_PROBE,
    ], check=True, timeout=90)


PROBE = r"""
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import sys
import urllib.error
import urllib.request

from quark_vod import __version__
from quark_vod.infrastructure.http import download_http
from quark_vod.infrastructure.config import config

base = "http://127.0.0.1:8099"
client = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
)

def read(url, body=None):
    request = urllib.request.Request(
        url, headers={"Origin": base, "Content-Type": "application/json"},
        data=None if body is None else json.dumps(body).encode(),
    )
    with client.open(request, timeout=5) as response:
        assert response.status == 200
        return response.read()

assert os.getuid() == 10001
assert json.loads(read(base + "/health"))["version"] == __version__
assert b"admin-assets/" in read(base + "/admin")
first = sys.argv[1] == "new"
assert json.loads(read(base + "/api/setup/status"))["needs_setup"] is first
keyfile = Path("/data/data/admin-token")
if first:
    read(base + "/api/setup/admin-token", {"token": secrets.token_hex(24)})
else:
    read(base + "/api/session/login", {"token": keyfile.read_text().strip()})
assert keyfile.stat().st_mode & 0o777 == 0o600
read(base + "/api/admin/overview")
settings = json.loads(read(base + "/api/admin/runtime-settings"))
assert settings["quark_mount"] == settings["quark_play_mount"] == "/夸克网盘"
assert settings["openlist_public"] == "http://127.0.0.1:5244"
assert settings["pending_base_url"] == base
assert json.loads(read(base + "/api/admin/cinema/library"))["total"] == 0
nodes = json.loads(Path(config._value("VOD_SEARCH_CONFIG")).read_text())["nodes"]
assert any(n["enabled"] and n["base"] == "http://pansou:8888" for n in nodes)
read("http://pansou:8888/api/health")
assert json.loads(read(config.OPENLIST_API + "/api/public/settings"))["code"] == 200
url = config.OPENLIST_PUBLIC + "/d/empty-setup-check"
assert download_http._server_request(url, url) == "http://openlist:5244/d/empty-setup-check"
# No storage is connected. The file may be missing but the service must answer HTTP.
try:
    with download_http.urlopen(url, timeout=6) as response:
        assert response.status == 200
except urllib.error.HTTPError as exc:
    assert exc.code in (400, 401, 403, 404, 500), exc.code
    exc.close()
marker = Path("/data/cinema2/.qv-setup-check")
if first:
    with marker.open("x") as handle:
        handle.write("fresh")
assert marker.read_text() == "fresh"
print("OK", __version__, sys.argv[1], "WebUI, login, settings, library, OpenList, PanSou, volume")
"""

WORKER = r"""
from pathlib import Path
import json, os, time
from quark_vod.infrastructure.config import config
assert os.getuid() == 10001
assert config.OPENLIST_API == "http://openlist:5244"
assert config.QUARK_PLAY_MOUNT == config.QUARK_MOUNT
assert config.VOD_OPENLIST_INTERNAL_DOWNLOADS
assert Path("/data/cinema2/.qv-setup-check").read_text() == "fresh"
history = Path("/data/data/automation-runs.json")
for _ in range(20):
    if history.exists() and json.loads(history.read_text()).get("worker", {}).get("status") == "running":
        break
    time.sleep(0.5)
else:
    raise SystemExit("missing worker heartbeat")
print("OK shared worker")
"""


def verify(image, sudo=False):
    project = "qvcheck" + secrets.token_hex(8)
    base = (["sudo"] if sudo else []) + ["docker", "compose", "-p", project,
                                          "--env-file", os.devnull, "--profile", "automation", "-f", "-"]
    # Never read an operator .env. Only the public compose defaults participate.
    template = (ROOT / "deploy/compose/compose.all-in-one.yml").read_text().replace("path: ../../.env", "path: /dev/null")
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG")}

    def compose(*args, spec=None, timeout=150):
        return subprocess.run(
            [*base, *args], input=spec or template, cwd=ROOT, env=env, text=True,
            stdout=subprocess.PIPE, check=True, timeout=timeout,
        ).stdout.strip()

    config = json.loads(compose("config", "--format", "json"))
    assert all(v["name"].startswith(project + "_") and not v.get("external")
               for v in config["volumes"].values())
    assert list(config["networks"]) == ["default"]
    assert config["networks"]["default"]["name"] == project + "_default"
    config["networks"]["default"]["internal"] = True
    services = config["services"]
    init = services["init-volumes"]
    assert init["image"] == services["quark-vod"]["image"] == services["quark-vod-worker"]["image"]
    assert init["entrypoint"] == ["python", "-IB", "-m", "quark_vod.init_volumes"]
    assert init["user"] == "0:0" and init["network_mode"] == "none" and init["read_only"]
    assert init["cap_drop"] == ["ALL"] and init["cap_add"] == ["CHOWN"]
    assert int(init["mem_limit"]) == 48 * 1024**2 and init["pids_limit"] == 8
    assert init["security_opt"] == ["no-new-privileges:true"]
    verify_initializers(image, sudo)
    for name, service in services.items():
        assert all(v["type"] == "volume" and v["source"] in config["volumes"]
                   for v in service.get("volumes", []))
        if name in ("quark-vod", "quark-vod-worker", "init-volumes"):
            service.pop("build", None)
            service["image"] = image
        service.pop("ports", None)
        service["logging"] = {"driver": "none"}
        service["restart"] = "no"
    spec = json.dumps(config)

    def run(*args):
        return compose(*args, spec=spec)

    print("Testing", project, flush=True)
    try:
        for phase in ("new", "reused"):
            run("up", "-d", "--pull", "never", "--no-build", "--wait", "--wait-timeout", "105")
            print(run("exec", "-T", "quark-vod", "python", "-IBc", PROBE, phase), flush=True)
            print(run("exec", "-T", "quark-vod-worker", "python", "-IBc", WORKER), flush=True)
            if phase == "new":
                run("down", "-t", "4")
    finally:
        run("down", "--volumes", "-t", "4")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--init-only", action="store_true", help="Offline checks of both init modules in a source build")
    parser.add_argument("--sudo", action="store_true", help="Use sudo for Docker only")
    args = parser.parse_args()
    if args.init_only:
        verify_initializers(args.image, args.sudo)
    else:
        verify(args.image, args.sudo)
