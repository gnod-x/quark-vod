"""Real redirects and connection pinning; no external network or credentials."""
import http.server
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory(prefix="vod-download-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_ENV_FILE="", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.infrastructure.http import download_http


class Downloads(unittest.TestCase):
    def setUp(self):
        self.hits = []
        self.headers = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.hits.append((self.server.server_port, self.path))
                outer.headers.append({name.lower(): value for name, value in self.headers.items()})
                redirects = {"/d/same": "/d/video", "/d/private": outer.other + "/secret",
                             "/d/admin": "/api/admin", "/d/file": "file:///etc/passwd"}
                if self.path.startswith("/d/hop/"):
                    redirects[self.path] = "/d/hop/" + str(int(self.path.rsplit("/", 1)[1]) + 1)
                if self.path in redirects:
                    self.send_response(302)
                    self.send_header("Location", redirects[self.path])
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "5")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(b"video")

            do_HEAD = do_GET

        self.servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        for server in self.servers:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{self.servers[0].server_port}"
        self.other = f"http://127.0.0.1:{self.servers[1].server_port}"
        patches = [patch.object(download_http.config, key, self.base) for key in ("OPENLIST_API", "OPENLIST_PUBLIC")]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_trusted_openlist_redirect_works_without_environment_proxy(self):
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"}):
            with download_http.urlopen(self.base + "/d/same") as response:
                self.assertEqual(response.read(), b"video")
        self.assertEqual([path for _, path in self.hits], ["/d/same", "/d/video"])

    def test_compose_reads_use_service_and_keep_external_url(self):
        public = "http://player.invalid:5244/prefix"
        url = public + "/d/%E5%89%A7/video.mp4?sample=1"
        req = urllib.request.Request(url, headers={"Range": "bytes=0-4"})
        with patch.object(download_http.config, "OPENLIST_PUBLIC", public):
            self.assertIs(download_http._server_request(req, url, download_http.DownloadRoutes.current()), req)
            with patch.object(download_http.config, "VOD_OPENLIST_INTERNAL_DOWNLOADS", True):
                mapped = download_http._server_request(req, url, download_http.DownloadRoutes.current())
                self.assertEqual(mapped.get_header("Range"), "bytes=0-4")
                self.assertEqual(req.full_url, url)
                with download_http.urlopen(req) as response:
                    self.assertEqual(response.read(), b"video")
                with download_http.urlopen(public + "/d/same") as response:
                    self.assertEqual(response.read(), b"video")
                with self.assertRaises(urllib.error.URLError):
                    download_http.urlopen(public + "/api/public/settings")
        self.assertEqual([p for _, p in self.hits], ["/d/%E5%89%A7/video.mp4?sample=1", "/d/same", "/d/video"])

    def test_redirects_cannot_reach_another_private_service_or_openlist_admin(self):
        for suffix in ("private", "admin", "file"):
            with self.subTest(suffix=suffix), self.assertRaises(urllib.error.URLError):
                download_http.urlopen(self.base + "/d/" + suffix)
        self.assertEqual([path for _, path in self.hits], ["/d/private", "/d/admin", "/d/file"])

    def test_untrusted_first_hop_is_rejected_without_request(self):
        with self.assertRaises(urllib.error.URLError):
            download_http.urlopen(self.other + "/d/video")
        self.assertEqual(self.hits, [])

    def test_read_only_for_both_routes_and_redirects(self):
        public = "http://PLAYER.invalid:80/prefix"
        routes = download_http.DownloadRoutes(public, self.base, True)
        for mode, origin in ((False, self.base), (True, "http://player.invalid./prefix")):
            current = routes if mode else download_http.DownloadRoutes(self.base, self.base, False)
            with patch.object(download_http.DownloadRoutes, "current", return_value=current):
                for method, data in (("POST", None), ("GET", b""), ("HEAD", b"x"), ("PUT", b"x")):
                    req = urllib.request.Request(origin + "/d/same", method=method, data=data)
                    with self.assertRaises(urllib.error.URLError):
                        download_http.urlopen(req)
                req = urllib.request.Request(origin + "/d/same", method="HEAD", headers={
                    "Cookie": "fixture", "Authorization": "fixture", "Proxy-Authorization": "fixture",
                    "X-Key": "fixture", "Range": "bytes=0-4", "If-Range": "version", "Accept": "*/*",
                })
                with download_http.urlopen(req) as response:
                    self.assertEqual(response.read(), b"")
                redirected = download_http._RedirectHandler(current).redirect_request(
                    req, None, 303, "", {}, "https://cdn.invalid/movie"
                )
                self.assertEqual(redirected.get_method(), "HEAD")
                self.assertEqual(set(k.lower() for k, _ in redirected.header_items()),
                                 {"range", "if-range", "accept"})
        self.assertEqual(len(self.hits), 4)
        for headers in self.headers:
            self.assertFalse({"authorization", "proxy-authorization", "cookie", "x-key"} & headers.keys())
            self.assertEqual(headers["range"], "bytes=0-4")

    def test_redirect_budget(self):
        with self.assertRaises(urllib.error.URLError):
            download_http.urlopen(self.base + "/d/hop/0")
        self.assertEqual(len(self.hits), 6)

    def test_only_native_global_unicast_answers(self):
        for ip in (
            "0.0.0.0", "10.1.2.3", "127.0.0.1", "172.16.0.1", "192.168.0.1",
            "169.254.1.2", "100.64.1.2", "224.0.0.1", "240.1.2.3", "192.0.2.1",
            '::ffff:169.254.169.254', '64:ff9b::127.0.0.1', '2002:c0a8:101::1',
            '100.64.0.1',
            "::", "::1", "fd00::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1",
            "::ffff:8.8.8.8", "2002:808:808::1", "2001::1", "64:ff9b::808:808",
            "64:ff9b:1::1", "3fff::1",
        ):
            with self.subTest(ip=ip):
                self.assertFalse(download_http._public_unicast(ip))
        for ip in ("8.8.8.8", "2606:4700:4700::1111"):
            self.assertTrue(download_http._public_unicast(ip))

    def test_scoped_ipv6_answers_are_rejected_even_for_global_unicast(self):
        for address in ("fe80::1%eth0", "2001:4860:4860::8888%eth0"):
            with self.subTest(address=address):
                self.assertFalse(download_http._public_unicast(address))
        records = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%eth0", 80, 0, 1))]
        with patch.object(socket, "getaddrinfo", return_value=records), \
             patch.object(socket, "create_connection") as connected:
            connection = download_http._HTTPConnection("cdn.example.invalid", routes=download_http.DownloadRoutes.current())
            with self.assertRaises(OSError):
                connection.connect()
            connected.assert_not_called()

    def test_dns_mixed_or_mapped_private_addresses_are_rejected(self):
        for addresses in [("1.1.1.1", "127.0.0.1"), ("::ffff:127.0.0.1",), ("169.254.169.254",)]:
            records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80)) for address in addresses]
            with self.subTest(addresses=addresses), patch.object(socket, "getaddrinfo", return_value=records), \
                 patch.object(socket, "create_connection") as connected:
                connection = download_http._HTTPConnection("cdn.example.invalid", routes=download_http.DownloadRoutes.current())
                with self.assertRaises(OSError):
                    connection.connect()
                connected.assert_not_called()

    def test_public_dns_is_pinned_at_connect_and_original_tls_hostname_is_preserved(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
        with patch.object(socket, "getaddrinfo", return_value=records), \
             patch.object(socket, "create_connection") as connected:
            connection = download_http._HTTPSConnection("cdn.example.invalid", routes=download_http.DownloadRoutes.current())
            context = connection._context
            with patch.object(context, "wrap_socket") as wrap:
                connection.connect()
                self.assertEqual(connected.call_args.args[0], ("1.1.1.1", 443))
                self.assertEqual(wrap.call_args.kwargs["server_hostname"], "cdn.example.invalid")
                self.assertEqual(connection.host, "cdn.example.invalid")


if __name__ == "__main__":
    unittest.main()
