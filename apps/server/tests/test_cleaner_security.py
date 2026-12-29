"""Security regressions for the public stream cleaner."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


TMP = tempfile.TemporaryDirectory(prefix="vod-cleaner-security-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_ENV_FILE="", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.infrastructure.http import cleaner
from quark_vod.infrastructure.http import download_http


class Response(io.BytesIO):
    def __init__(self, body, status, headers):
        super().__init__(body)
        self.status = status
        self.headers = headers


class CleanerSecurityTests(unittest.TestCase):
    def setUp(self):
        self.probes = cleaner.StreamProbes()

    def test_invalid_http_authorities_are_rejected_before_open(self):
        for url in (
            None, "file:///fixture", "http:///no-host", " http://fixture.invalid/",
            "https://user@fixture.invalid/", "https://fixture.invalid:0/",
            "https://[::1]unexpected/", "https://fixture.invalid/one\ntwo",
            "https://fixture.invalid/path#fragment",
        ):
            with self.subTest(url=url), patch.object(download_http, "urlopen") as opened:
                with self.assertRaises(cleaner.CleanStreamError) as error:
                    cleaner.open_clean_stream(url, 0)
                self.assertEqual(error.exception.status, 400)
                opened.assert_not_called()

    def test_range_limits_before_open(self):
        with patch.object(download_http, "urlopen") as opened:
            for value in ("bytes=" + "9"*5000 + "-", "bytes=-0", "bytes=9-1",
                          "bytes=７-9", f"bytes={cleaner.MAX_POSITION}-"):
                with self.assertRaises(cleaner.CleanStreamError) as error:
                    cleaner.open_clean_stream("http://fixture.invalid/d/video", 8, value)
                self.assertEqual(error.exception.status, 416)
            opened.assert_not_called()

    def test_invalid_lengths_and_unbounded_discard_close_response(self):
        for status, headers, selected in (
            (206, {"Content-Range": "bytes 0-3/4", "Content-Length": "5"}, ""),
            (206, {"Content-Range": "bytes 0-3/" + "9"*5000}, "bytes=0-2"),
            (200, {"Content-Length": "-1"}, ""),
            (200, {"Content-Length": "9"*5000}, ""),
            (200, {}, "bytes=0-1"),
            (200, {"Content-Length": "9000000"}, "bytes=8000000-"),
        ):
            response = Response(b"", status, headers)
            with self.assertRaises(cleaner.CleanStreamError) as error:
                cleaner.open_clean_stream("http://fixture.invalid/d/video", 0, selected,
                                          opener=lambda *args, **kwargs: response)
            self.assertEqual(error.exception.status, 502)
            self.assertTrue(response.closed)

    def test_response_headers_expose_only_media_metadata(self):
        response = Response(b"data", 200, {
            "Content-Length": "4", "Content-Type": "text/html; fixture=private",
            "Content-Disposition": "inline; filename=private", "Set-Cookie": "private",
        })
        stream = cleaner.open_clean_stream("http://fixture.invalid/d/video", 0,
                                           opener=lambda *args, **kwargs: response)
        self.assertEqual(b"".join(stream.chunks()), b"data")
        self.assertEqual(stream.headers["Content-Type"], "application/octet-stream")
        self.assertNotIn("private", str({k: v for k, v in stream.headers.items() if k != "Cache-Control"}))

    def test_stream_open_uses_configured_download_transport_by_default(self):
        public = "https://media.example.invalid/list"
        response = Response(b"video", 206, {
            "Content-Range": "bytes 0-4/5", "Content-Length": "5",
        })
        with patch.object(cleaner.config, "OPENLIST_PUBLIC", public), \
             patch.object(download_http, "urlopen", return_value=response) as opened:
            stream = cleaner.open_clean_stream(public + "/d/video.mkv", 0, "bytes=0-4")
            self.assertEqual(b"".join(stream.chunks()), b"video")
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.args[0].full_url, public + "/d/video.mkv")

    def test_obfuscation_probe_uses_configured_download_transport(self):
        public = "https://media.example.invalid/list"
        body = bytes.fromhex(cleaner.MKV_MAGIC_HEX) + b"synthetic-media-data" * 3
        response = Response(body, 206, {"Content-Range": f"bytes 0-{len(body)-1}/{len(body)}"})
        with patch.object(cleaner.config, "OPENLIST_PUBLIC", public), \
             patch.object(download_http, "urlopen", return_value=response) as opened:
            self.assertEqual(self.probes.detect_stream_obfuscation(public + "/d/video.mkv"),
                             (False, 0, "matroska"))
        opened.assert_called_once()

    def test_obfuscation_probe_does_not_fall_back_to_unrestricted_urlopen(self):
        with patch("urllib.request.urlopen") as raw:
            self.assertEqual(self.probes.detect_stream_obfuscation("http://127.0.0.1:9/d/video"),
                             (False, 0, ""))
        raw.assert_not_called()

    def test_obfuscated_direct_url_is_not_written_to_logs(self):
        direct_url = "https://media.example.invalid/d/video.mkv?sign=synthetic-secret"
        output = io.StringIO()
        with patch.object(self.probes, "detect_stream_obfuscation", return_value=(True, 8, "png")), \
             contextlib.redirect_stdout(output):
            result = self.probes.clean_url_if_obfuscated(direct_url)

        self.assertIn("/clean?", result)
        self.assertNotIn(direct_url, output.getvalue())
        self.assertNotIn("synthetic-secret", output.getvalue())


if __name__ == "__main__":
    unittest.main()
