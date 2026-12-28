"""Offline end-to-end media Range and five-second decode smoke test."""
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory(prefix="vod-playback-decode-")
BASE = Path(TMP.name)
SEARCH = BASE / "search.json"
SEARCH.write_text('{"version":1,"nodes":[]}')
os.environ.update(
    VOD_BASE_DIR=str(BASE),
    VOD_DATA_DIR=str(BASE / "data"),
    VOD_SEARCH_CONFIG=str(SEARCH),
    VOD_STARTUP_SCAN="0",
    VOD_STARTUP_WRITE_PROBE="0",
    VOD_JELLYFIN_ENABLED="0",
    VOD_MAINTENANCE_ENABLED="0",
    AI_PARSE_ENABLED="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient
from quark_vod.application.playback import media as media_links
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.cache import media_cache
from quark_vod.domain.identity import Work
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod import main


class RangeFixture(BaseHTTPRequestHandler):
    body = b""
    requests = []
    requests_lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/d/fixture.mp4":
            self.send_error(404)
            return

        with self.requests_lock:
            self.requests.append(self.headers.get("Range", ""))

        match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if not match:
            self.send_error(416)
            return
        start = int(match[1])
        end = min(int(match[2]) if match[2] else len(self.body) - 1, len(self.body) - 1)
        if start >= len(self.body) or end < start:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(self.body)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        payload = self.body[start : end + 1]
        self.send_response(206)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.body)}")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class PlaybackDecodeSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            raise unittest.SkipTest("ffmpeg and ffprobe are required for the decode smoke test")

        cls.ffmpeg = ffmpeg
        cls.ffprobe = ffprobe
        cls.fixture_path = BASE / "six-second-fixture.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=160x90:rate=24",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
                "-t",
                "6",
                "-c:v",
                "mpeg4",
                "-q:v",
                "5",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                "-y",
                str(cls.fixture_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=45,
        )

        RangeFixture.body = cls.fixture_path.read_bytes()
        RangeFixture.requests = []
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), RangeFixture)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.http.server_port}/d/fixture.mp4"
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "http"):
            cls.http.shutdown()
            cls.http.server_close()
            cls.thread.join()

    def setUp(self):
        self.cache = media_cache.RangeCache(
            block_size=32 * 1024,
            max_bytes=256 * 1024,
            prefetch_blocks=0,
        )
        self.openlist_patch = patch.object(
            config,
            "OPENLIST_PUBLIC",
            f"http://127.0.0.1:{self.http.server_port}",
        )
        self.client = self.enterContext(TestClient(main.create_app()))
        self.cache_patch = patch.object(self.client.app.state.playback.media, "cache", self.cache)
        self.direct_url_patch = patch.object(TransferService, "playback_url", return_value=self.origin)
        self.openlist_patch.start()
        self.cache_patch.start()
        self.direct_url_patch.start()
        self.addCleanup(self.direct_url_patch.stop)
        self.addCleanup(self.cache_patch.stop)
        self.addCleanup(self.openlist_patch.stop)
        self.addCleanup(self.cache.close)

    def test_media_route_preserves_fixture_and_decodes_first_five_seconds(self):
        work = Work("电影", "五秒解码验收样例 (2026)")
        remote_path = config.QUARK_VOD_ROOT + "/sample/six-second-fixture.mp4"
        transfer_id = history.seed(*work.args, status="done", remote_path=remote_path)
        row = db.get_transfer_by_id(transfer_id)
        response = self.client.get(
            f"/media/{transfer_id}",
            params={"v": media_links.version(row), "skip": 0},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, RangeFixture.body)
        self.assertTrue(RangeFixture.requests)
        self.assertTrue(all(value.startswith("bytes=") for value in RangeFixture.requests))

        output = BASE / "media-route-output.mp4"
        output.write_bytes(response.content)
        duration_result = subprocess.run(
            [
                self.ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(output),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertGreaterEqual(float(duration_result.stdout.strip()), 5.0)

        decoded = subprocess.run(
            [
                self.ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-xerror",
                "-progress",
                "pipe:1",
                "-nostats",
                "-i",
                str(output),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-t",
                "5",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(decoded.returncode, 0, decoded.stderr)
        times = re.findall(r"^out_time=(\d+):(\d+):(\d+(?:\.\d+)?)$", decoded.stdout, re.MULTILINE)
        self.assertTrue(times, decoded.stdout)
        hours, minutes, seconds = times[-1]
        decoded_seconds = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        self.assertGreaterEqual(decoded_seconds, 4.95, decoded.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
