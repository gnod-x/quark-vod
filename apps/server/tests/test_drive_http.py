"""Drive HTTP responses use the real streaming client with an offline transport."""
import gzip
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import httpx

TMP = tempfile.TemporaryDirectory(prefix="vod-drive-http-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_ENV_FILE="", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.engine.drives.drive_common import DriveHttp, MAX_RESPONSE


class Body(httpx.SyncByteStream):
    def __init__(self, data):
        self.data = data
        self.yielded = 0
        self.closed = False

    def __iter__(self):
        for offset in range(0, len(self.data), 16384):
            self.yielded += 1
            yield self.data[offset:offset + 16384]

    def close(self):
        self.closed = True


class DriveHttpTests(unittest.TestCase):
    def request(self, encoding, data, *, body=None, as_text=False, status_code=200):
        body = body if body is not None else Body(data)
        requests = []

        def send(request):
            requests.append(request)
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            headers = {} if encoding is None else {"Content-Encoding": encoding}
            return httpx.Response(status_code, headers=headers, stream=body)

        transport = httpx.MockTransport(send)
        client = httpx.Client
        drive = DriveHttp(("drive.example.invalid",))
        request = drive.request_text if as_text else drive.request
        with patch.object(httpx, "Client", side_effect=lambda **kwargs: client(transport=transport, **kwargs)):
            try:
                return request("GET", "https://drive.example.invalid/api",
                               headers={"Accept-Encoding": "br"})
            finally:
                self.assertEqual(len(requests), 1)
                self.assertTrue(body.closed)

    def test_unencoded_and_identity_json(self):
        for encoding in (None, "", "identity"):
            with self.subTest(encoding=encoding):
                self.assertEqual(self.request(encoding, b'{"ok":true}'), {"ok": True})

    def test_forced_gzip_x_gzip_and_deflate_json(self):
        for encoding, compress in (
            ("gzip", gzip.compress), ("X-GZip", gzip.compress), ("deflate", zlib.compress),
        ):
            with self.subTest(encoding=encoding):
                self.assertEqual(self.request(encoding, compress(b'{"ok":true}')), {"ok": True})

    def test_gzip_stream_spans_multiple_raw_chunks(self):
        text = "fixture" * 20000
        wire = gzip.compress(text.encode(), compresslevel=0)
        self.assertGreater(len(wire), 2 * 65536)
        self.assertEqual(self.request("gzip", wire, as_text=True), text)

    def test_decoded_limit_accepts_exact_eight_mib_and_rejects_one_more(self):
        valid = gzip.compress(b"x" * MAX_RESPONSE)
        bomb = gzip.compress(b"x" * (MAX_RESPONSE + 1))
        self.assertLess(len(bomb), MAX_RESPONSE)
        self.assertEqual(len(self.request("gzip", valid, as_text=True)), MAX_RESPONSE)
        with self.assertRaises(TransferNotReady):
            self.request("gzip", bomb, as_text=True)

    def test_wire_and_decoded_limits_are_independent(self):
        # A stored deflate stream has framing overhead and no compression gain.
        wire = zlib.compress(b"x" * (MAX_RESPONSE - 1), level=0)
        self.assertGreater(len(wire), MAX_RESPONSE)
        with self.assertRaises(TransferNotReady):
            self.request("deflate", wire, as_text=True)
        self.assertEqual(len(self.request("identity", b"x" * MAX_RESPONSE, as_text=True)), MAX_RESPONSE)
        with self.assertRaises(TransferNotReady):
            self.request("identity", b"x" * (MAX_RESPONSE + 1), as_text=True)

    def test_rejects_truncated_corrupt_and_trailing_gzip(self):
        valid = gzip.compress(b'{"ok":true}')
        for data in (
            b"", valid[:-1], valid[:-8], b"invalid gzip",
            valid[:-8] + bytes([valid[-8] ^ 1]) + valid[-7:],
            valid + b"unconsumed", valid + gzip.compress(b""),
        ):
            with self.subTest(wire_length=len(data)), self.assertRaises(TransferNotReady):
                self.request("gzip", data)

    def test_rejects_truncated_and_trailing_deflate(self):
        valid = zlib.compress(b'{"ok":true}')
        for data in (valid[:-1], valid + b"unconsumed"):
            with self.subTest(wire_length=len(data)), self.assertRaises(TransferNotReady):
                self.request("deflate", data)

    def test_rejects_unknown_and_stacked_encodings_without_reading(self):
        for encoding in ("br", "gzip, gzip", "identity, gzip"):
            body = Body(b'{"ok":true}')
            with self.subTest(encoding=encoding), self.assertRaises(TransferNotReady):
                self.request(encoding, None, body=body)
            self.assertEqual(body.yielded, 0)


if __name__ == "__main__":
    unittest.main()
