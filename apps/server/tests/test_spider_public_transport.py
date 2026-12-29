"""Offline credential isolation for public Spider requests on the shared pool."""
import gzip
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

BOOT = tempfile.TemporaryDirectory(prefix='vod-spider-public-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + '/data',
                  AI_PARSE_ENABLED='0')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from quark_vod.engine.search import search_runtime


class TrackedStream(httpx.SyncByteStream):
    def __init__(self, chunks=(), error=None):
        self.chunks = chunks
        self.error = error
        self.closed = False
        self.iterated = False

    def __iter__(self):
        self.iterated = True
        yield from self.chunks
        if self.error:
            raise self.error

    def close(self):
        self.closed = True


class PublicTransportTests(unittest.TestCase):
    origin = 'https://fixture.example.invalid'

    def setUp(self):
        self.clients = {}
        clients = patch.object(search_runtime, '_clients', self.clients)
        clients.start()
        self.addCleanup(clients.stop)
        slots = patch.object(search_runtime, '_http_slots', threading.BoundedSemaphore(1))
        slots.start()
        self.addCleanup(slots.stop)
        self.addCleanup(self.close_clients)

    def close_clients(self):
        for client in self.clients.values():
            client.close()

    def client(self, handler, **kwargs):
        client = httpx.Client(transport=httpx.MockTransport(handler),
                              trust_env=False, **kwargs)
        self.clients[('https', 'fixture.example.invalid')] = client
        return client

    def assert_slot_released(self):
        self.assertTrue(search_runtime._http_slots.acquire(blocking=False))
        search_runtime._http_slots.release()

    def test_public_search_and_detail_strip_seeded_and_response_credentials(self):
        requests, streams = [], []

        def handler(request):
            requests.append(request)
            self.assertFalse(search_runtime._http_slots.acquire(blocking=False))
            stream = TrackedStream([b'{"items":[]}'])
            streams.append(stream)
            return httpx.Response(200, headers={'Set-Cookie': 'fixture_response=value; Path=/'},
                                  stream=stream)

        client = self.client(handler, auth=('fixture-user', 'fixture-password'),
                             headers={'Authorization': 'Bearer synthetic',
                                      'Cookie': 'fixture_default=value'})
        client.cookies.set('fixture_seed', 'value', domain='fixture.example.invalid')
        for index in range(3):
            result = search_runtime._http_request(
                self.origin + ('/search' if index == 0 else '/detail'), 1,
                method='POST' if index == 2 else 'GET',
                json_body={'id': 'fixture'} if index == 2 else None,
                headers={'Cookie': 'fixture_explicit=value',
                         'Authorization': 'Bearer explicit-synthetic',
                         'Proxy-Authorization': 'Basic synthetic',
                         'Accept': 'application/json',
                         'Accept-Encoding': 'gzip'}, public=True)
            self.assertEqual(result, '{"items":[]}')
            self.assert_slot_released()
        self.assertEqual(len(requests), 3)
        for request in requests:
            self.assertNotIn('Cookie', request.headers)
            self.assertNotIn('Authorization', request.headers)
            self.assertNotIn('Proxy-Authorization', request.headers)
            self.assertEqual(request.headers['Accept'], 'application/json')
            self.assertEqual(request.headers['Accept-Encoding'], 'identity')
        self.assertTrue(all(stream.closed for stream in streams))
        self.assertIn('fixture_response', client.cookies)
        self.assertIsNotNone(client.auth)
        self.assertEqual(len(self.clients), 1)

    def test_legacy_requests_keep_existing_cookie_jar_and_auth_behavior(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, headers={'Set-Cookie': 'fixture_response=value; Path=/'},
                                  text='fixture')

        self.client(handler, auth=('fixture-user', 'fixture-password'))
        for _ in range(2):
            self.assertEqual(search_runtime._http_request(self.origin + '/legacy', 1), 'fixture')
        self.assertNotIn('Cookie', requests[0].headers)
        self.assertIn('fixture_response=value', requests[1].headers['Cookie'])
        self.assertTrue(all('Authorization' in request.headers for request in requests))
        self.assert_slot_released()

    def test_public_send_does_not_invoke_client_auth_flow(self):
        class ForbiddenAuth(httpx.Auth):
            def auth_flow(self, request):
                raise AssertionError('public request invoked client auth')
                yield request

        requests = []
        self.client(lambda request: (requests.append(request) or httpx.Response(200, text='ok')),
                    auth=ForbiddenAuth())
        self.assertEqual(search_runtime._http_request(self.origin + '/search', 1, public=True), 'ok')
        self.assertEqual(len(requests), 1)
        self.assertNotIn('Authorization', requests[0].headers)
        self.assert_slot_released()

    def test_public_redirect_is_not_followed_and_closes_response(self):
        for status in (300, 302, 304, 306):
            with self.subTest(status=status):
                requests = []
                stream = TrackedStream([b'redirect'])

                def handler(request):
                    requests.append(request)
                    return httpx.Response(status, headers={'Location': self.origin + '/not-followed'},
                                          stream=stream)

                self.close_clients()
                self.client(handler, follow_redirects=True)
                with self.assertRaises(search_runtime.ProviderRateLimited) as caught:
                    search_runtime._http_request(self.origin + '/search', 1, public=True)
                self.assertEqual(caught.exception.http_status, status)
                self.assertTrue(caught.exception.redirect)
                self.assertEqual(len(requests), 1)
                self.assertFalse(stream.iterated)
                self.assertTrue(stream.closed)
                self.assert_slot_released()

    def test_public_compression_bomb_is_rejected_before_reading_or_decoding(self):
        compressed = gzip.compress(b'x' * (2 * 1024 * 1024 + 1))
        self.assertLess(len(compressed), 4096)
        for encoding in ('gzip', 'deflate', 'br', 'gzip, br'):
            with self.subTest(encoding=encoding):
                stream = TrackedStream([compressed])
                self.close_clients()
                self.client(lambda request: httpx.Response(
                    200, headers={'Content-Encoding': encoding,
                                  'Content-Length': str(len(compressed))}, stream=stream))
                with self.assertRaisesRegex(ValueError, 'unsupported public response encoding'):
                    search_runtime._http_request(self.origin + '/search', 1, public=True)
                self.assertFalse(stream.iterated)
                self.assertTrue(stream.closed)
                self.assert_slot_released()

    def test_public_declared_oversize_is_rejected_before_reading(self):
        for length in (str(2 * 1024 * 1024 + 1), '9' * 17):
            with self.subTest(length=length):
                stream = TrackedStream([b'not read'])
                self.close_clients()
                self.client(lambda request: httpx.Response(
                    200, headers={'Content-Length': length}, stream=stream))
                with self.assertRaisesRegex(ValueError, 'search response too large'):
                    search_runtime._http_request(self.origin + '/search', 1, public=True)
                self.assertFalse(stream.iterated)
                self.assertTrue(stream.closed)
                self.assert_slot_released()

    def test_public_http_error_closes_response_and_releases_same_slot(self):
        for status in (429, 503):
            with self.subTest(status=status):
                stream = TrackedStream([b'unavailable'])
                self.close_clients()
                self.client(lambda request: httpx.Response(status, stream=stream))
                with self.assertRaises(httpx.HTTPStatusError):
                    search_runtime._http_request(self.origin + '/search', 1, public=True)
                self.assertTrue(stream.closed)
                self.assert_slot_released()

    def test_public_size_and_read_errors_close_response_and_release_slot(self):
        for stream, error in (
            (TrackedStream([b'x' * (2 * 1024 * 1024 + 1)]), ValueError),
            (TrackedStream([b'partial'], httpx.ReadError('synthetic disconnect')), httpx.ReadError),
        ):
            with self.subTest(error=error.__name__):
                self.close_clients()
                self.client(lambda request: httpx.Response(200, stream=stream))
                with self.assertRaises(error):
                    search_runtime._http_request(self.origin + '/search', 1, public=True)
                self.assertTrue(stream.closed)
                self.assert_slot_released()

    def test_public_capacity_uses_the_existing_http_slot(self):
        requests = []
        self.client(lambda request: (requests.append(request) or httpx.Response(200, text='ok')))
        search_runtime._http_slots.acquire()
        try:
            with self.assertRaises(TimeoutError):
                search_runtime._http_request(self.origin + '/search', .01, public=True)
            self.assertEqual(requests, [])
        finally:
            search_runtime._http_slots.release()
        self.assert_slot_released()

    def test_public_response_deadline_closes_stream_and_releases_slot(self):
        clock = [0.0]

        class ExpiredStream(TrackedStream):
            def __iter__(self):
                clock[0] = 2.0
                yield b'expired response'

        stream = ExpiredStream()
        self.client(lambda request: httpx.Response(200, stream=stream))
        with patch.object(search_runtime.time, 'monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(TimeoutError):
                search_runtime._http_request(self.origin + '/search', 1, public=True)
        self.assertTrue(stream.closed)
        self.assert_slot_released()

    def test_public_deadline_checks_headers_and_empty_body_and_releases_slot(self):
        for stage in ('headers', 'empty_body'):
            with self.subTest(stage=stage):
                clock = [0.0]

                class EmptyDeadlineStream(TrackedStream):
                    def __iter__(self):
                        self.iterated = True
                        clock[0] = 1.0
                        yield from ()

                stream = TrackedStream() if stage == 'headers' else EmptyDeadlineStream()

                def handler(request):
                    if stage == 'headers':
                        clock[0] = 1.0
                    return httpx.Response(200, stream=stream)

                self.close_clients()
                self.client(handler)
                with patch.object(search_runtime.time, 'monotonic', side_effect=lambda: clock[0]):
                    with self.assertRaises(TimeoutError):
                        search_runtime._http_request(self.origin + '/search', 1, public=True)
                self.assertEqual(stream.iterated, stage == 'empty_body')
                self.assertTrue(stream.closed)
                self.assert_slot_released()

    def test_public_transport_rejects_quark_before_client_or_slot(self):
        with patch.object(search_runtime.httpx, 'Client') as client:
            with self.assertRaises(ValueError):
                search_runtime._http_request('https://pan.quark.cn/s/synthetic', 1, public=True)
            client.assert_not_called()
        self.assertEqual(self.clients, {})
        self.assert_slot_released()


if __name__ == '__main__':
    unittest.main(verbosity=2)
