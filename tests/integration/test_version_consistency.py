"""The package, CLI and HTTP metadata must share one version source."""
import atexit
import os
from pathlib import Path
import io
import subprocess
import sys
import tempfile
import unittest
import warnings
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[2]
for key in tuple(os.environ):
    if key.startswith(("VOD_", "QUARK_", "OPENLIST_", "JELLYFIN_", "AI_PARSE_", "SELFHEAL_")):
        del os.environ[key]
_TEST_DATA_DIR = tempfile.TemporaryDirectory(prefix="vod-version-")
atexit.register(_TEST_DATA_DIR.cleanup)
os.environ.update(
    VOD_BASE_DIR=_TEST_DATA_DIR.name,
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    SELFHEAL_ENABLED="0",
    AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(ROOT / "apps/server/src"))

from contextlib import redirect_stdout
from unittest.mock import patch

from fastapi.testclient import TestClient
from quark_vod import __version__
from quark_vod.cli import main as cli_main
from quark_vod import main as api


class AdminPageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.footer_version = False
        self.footer_text = []
        self.scripts = []
        self.script_sources = []
        self._inside_footer_version = False
        self._inside_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self._inside_footer_version = tag == "span" and attrs.get("id") == "footerVersion"
        self._inside_script = tag == "script"
        if tag == "script" and attrs.get("src"):
            self.script_sources.append(attrs["src"])
        self.footer_version |= self._inside_footer_version

    def handle_endtag(self, tag):
        if tag == "span":
            self._inside_footer_version = False
        elif tag == "script":
            self._inside_script = False

    def handle_data(self, data):
        if self._inside_footer_version:
            self.footer_text.append(data)
        if self._inside_script:
            self.scripts.append(data)


class VersionConsistency(unittest.TestCase):
    def test_release_compose_is_standalone(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = subprocess.run(
                ["sh", str(ROOT / "deploy/scripts/release-compose.sh")],
                cwd=directory, capture_output=True, text=True, check=True,
            ).stdout
        self.assertNotIn("build:", bundle)
        self.assertNotIn("context:", bundle)
        self.assertNotIn("../../", bundle)
        self.assertEqual(bundle.count("- path: .env"), 2)
        self.assertIn("${QUARK_VOD_IMAGE_VERSION:-" + __version__ + "}", bundle)
        self.assert_all_in_one_defaults(bundle)

    def assert_all_in_one_defaults(self, bundle):
        # The released v4.0.0 image only has this top-level module. Checking
        # the source build alone would let its newer private path slip in.
        self.assertIn('x-vod-image: &vod-image "${QUARK_VOD_IMAGE:-ghcr.io/gnod-x/quark-vod}:'
                      '${QUARK_VOD_IMAGE_VERSION:-' + __version__ + '}"', bundle)
        for service in ("init-volumes", "quark-vod", "quark-vod-worker"):
            section = bundle.split(f"\n  {service}:\n", 1)[1].split("\n\n", 1)[0]
            self.assertIn("    image: *vod-image", section.splitlines())
        init = bundle.split("\n  init-volumes:\n", 1)[1].split("\n\n", 1)[0]
        for line in (
            'entrypoint: ["python", "-IB", "-m", "quark_vod.init_volumes"]',
            'user: "0:0"', "network_mode: none", "read_only: true",
            "cap_drop: [ALL]", "cap_add: [CHOWN]", 'security_opt: ["no-new-privileges:true"]',
            "mem_limit: 48m", "pids_limit: 8",
        ):
            self.assertIn("    " + line, init.splitlines())

    def test_fastapi_and_health_use_package_version(self):
        self.assertEqual(api.create_app().version, __version__)
        with warnings.catch_warnings():
            warnings.filterwarnings("error", message="Duplicate Operation ID", category=UserWarning)
            schema = api.create_app().openapi()
        self.assertEqual(schema["info"]["version"], __version__)
        methods = schema["paths"]
        for path in ("/admin", "/play", "/pending", "/media/{transfer_id}", "/clean", "/preheat"):
            self.assertEqual(set(methods[path]), {"get", "post" if path == "/preheat" else "head"})
        ids = [op["operationId"] for route in methods.values() for op in route.values()]
        self.assertEqual(len(ids), len(set(ids)))
        with TestClient(api.create_app()) as client:
            self.assertEqual(client.get("/health").json()["version"], __version__)
            with patch.object(api.config, "get_admin_token", return_value="fixture"):
                for path in ("/admin", "/play", "/pending", "/media/1", "/clean", "/preheat"):
                    response = client.put(path, headers={"Authorization": "Bearer " + "fixture"})
                    self.assertEqual(response.status_code, 405, path)
                    self.assertEqual(set(response.headers["allow"].split(", ")),
                                     {"GET", "POST" if path == "/preheat" else "HEAD"})

    def test_admin_footer_displays_health_version(self):
        with TestClient(api.create_app()) as client:
            health_version = client.get("/health").json()["version"]
            response = client.get("/admin")
        self.assertEqual(response.status_code, 200)
        page = AdminPageParser()
        page.feed(response.text)
        self.assertTrue(page.footer_version, "admin page should provide a footer version target")
        self.assertEqual("".join(page.footer_text).strip(), "Quark VOD")
        self.assertNotRegex(response.text, r"Quark VOD\s+\d+\.\d+\.\d+")
        from quark_vod.api.admin import admin_assets
        manifest = admin_assets.manifest()
        self.assertTrue(page.script_sources, "admin controller must be built separately")
        self.assertTrue(all(source.startswith("admin-assets/") and source.split("/")[-1] in manifest["assets"] for source in page.script_sources))
        script = "\n".join((admin_assets.STATIC_DIR / name).read_text() for name in manifest["assets"] if name.endswith(".js"))
        # The browser regression verifies the footer after the health response.
        # This packaging check verifies the version target and public health source,
        # rather than a whitespace-sensitive implementation expression.
        self.assertRegex(script, r"['\"\x60]/health['\"\x60]")
        self.assertIn('footerVersion', script)
        self.assertEqual(health_version, __version__)

    def test_cli_uses_package_version(self):
        output = io.StringIO()
        with patch.object(sys, "argv", ["quark-vod", "--version"]), redirect_stdout(output):
            with self.assertRaises(SystemExit) as stopped:
                cli_main()
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(output.getvalue().strip(), f"Quark VOD {__version__}")

    def test_pyproject_declares_dynamic_version(self):
        pyproject = (ROOT / "apps/server/pyproject.toml").read_text()
        self.assertIn('dynamic = ["version"]', pyproject)
        self.assertIn('version = {attr = "quark_vod.__version__"}', pyproject)
        self.assertNotIn('version = "3.0.0"', pyproject)

    def test_container_and_compose_version_defaults_match_package(self):
        dockerfile = (ROOT / "deploy/docker/Dockerfile").read_text()
        compose = (ROOT / "deploy/compose/docker-compose.yml").read_text()
        self.assertIn(f"ARG VOD_VERSION={__version__}", dockerfile.splitlines())
        self.assertIn('COPY apps/server/src/ ./src/', dockerfile)
        self.assertIn('COPY --from=builder /wheels /wheels', dockerfile)
        self.assertRegex(dockerfile, r'test .*quark_vod.*__version__.* = "\$VOD_VERSION"')
        image = "quark-vod:${QUARK_VOD_IMAGE_VERSION:-" + __version__ + "}"
        self.assertEqual(compose.splitlines().count("    image: " + image), 2)
        self.assertIn("org.opencontainers.image.version=", dockerfile)
        bundle = (ROOT / "deploy/compose/compose.all-in-one.yml").read_text()
        installer = (ROOT / "deploy/scripts/install-compose.sh").read_text()
        for spec in (compose, bundle):
            self.assertIn("      dockerfile: deploy/docker/Dockerfile", spec.splitlines())
            self.assertIn('        VOD_VERSION: "${QUARK_VOD_IMAGE_VERSION:-' + __version__ + '}"',
                          spec.splitlines())
        self.assert_all_in_one_defaults(bundle)
        self.assertIn(f"\nversion={__version__}\n", installer)
        self.assertIn('image="ghcr.io/gnod-x/quark-vod:$version"', installer)
        self.assertIn('verified_download compose.all-in-one.yml', installer)


if __name__ == "__main__":
    unittest.main()
