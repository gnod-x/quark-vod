"""Offline canary budget, transport and safe-report regressions."""
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx


BOOT = tempfile.TemporaryDirectory(prefix="vod-spider-canary-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps/server/src"))
SPEC = importlib.util.spec_from_file_location("spider_canary", ROOT / "tools/spider_canary.py")
canary = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(canary)


def node(site_id="fixture_cms", adapter="cms_json", **values):
    return {"id": site_id, "provider": "spider", "spider": adapter,
            "base": "https://" + site_id.replace("_", "-") + ".example.invalid",
            "enabled": False, **values}


def catalog(*nodes):
    return {"version": 1, "nodes": list(nodes or [node()])}


def listing(*rows, **values):
    return {"list": list(rows), "pagecount": 50, **values}


def row(identifier="7", **values):
    return {"vod_id": identifier, "vod_name": "Synthetic Work", **values}


class SpiderCanaryTests(unittest.TestCase):
    def setUp(self):
        # Offline transport tests do not spend real time pacing. Timing
        # regressions below explicitly advance a synthetic monotonic clock.
        sleeper = patch.object(canary.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def run_probe(self, handler, *, definition=None, sites=None):
        with patch("quark_vod.engine.search.panshare_matrix._http_request",
                   side_effect=AssertionError("production HTTP helper must stay unused")):
            return canary.run_canary(
                definition or catalog(), sites or ["fixture_cms"], "合成作品",
                "fixture-v1", transport=httpx.MockTransport(handler))

    def test_reviewed_production_html_rule_uses_two_synchronous_public_requests(self):
        candidate = node("huajuan_reviewed", adapter="dsl_html",
                         base="https://www.huanjuanwp.shop",
                         spider_rule="huajuan_mx", spider_rule_version=1)
        fixtures = ROOT / "tests/fixtures/spider"
        calls = []

        def handle(request):
            calls.append(request)
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("authorization", request.headers)
            stage = "detail" if "/detail/" in request.url.path else "search"
            return httpx.Response(200, text=(fixtures / (
                "production-huajuan-" + stage + ".html")).read_text(),
                headers={"set-cookie": "synthetic=ignored"})

        with patch("quark_vod.engine.search.panshare_matrix._start_task",
                   side_effect=AssertionError("canary must remain synchronous")):
            result = self.run_probe(handle, definition=catalog(candidate),
                                    sites=["huajuan_reviewed"])
        report = result["sites"][0]
        self.assertEqual(len(calls), 2)
        self.assertEqual(report["stop_reason"], "candidate_found")
        self.assertEqual(report["detail_id_match_ratio"], 1.0)
        self.assertEqual(report["rule_name"], "huajuan_mx")
        self.assertEqual(report["rule_version"], 1)
        self.assertGreaterEqual(report["candidate_count"], 1)
        self.assertNotIn("pan.quark.cn", json.dumps(result))

    def test_production_rule_origin_version_and_inline_override_fail_before_network(self):
        base = node("reviewed", adapter="dsl_html", base="https://www.huanjuanwp.shop",
                    spider_rule="huajuan_mx", spider_rule_version=1)
        for override in ({"base": "https://unreviewed.invalid"},
                         {"spider_rule_version": 2}, {"selector": "script"},
                         {"rule": {"search": {}}}):
            with self.subTest(override=override), \
                    patch.object(httpx.MockTransport, "handle_request",
                                 side_effect=AssertionError("unexpected network")):
                with self.assertRaises(canary.CanaryInputError):
                    self.run_probe(lambda request: None,
                                   definition=catalog({**base, **override}), sites=["reviewed"])

    def test_reviewed_structured_post_rule_keeps_public_headers_and_no_cookies(self):
        from quark_vod.engine.search import spider_registry
        from quark_vod.engine.search.spider_rules import STATIC_RULE_DEFINITIONS

        definition = copy.deepcopy(next(item for item in STATIC_RULE_DEFINITIONS
                                        if item["name"] == "fixture_json_post_cards"))
        definition.pop("fixture_only")
        definition.update(name="reviewed_post", tier="production",
                          origins=("https://reviewed.example",))
        definition["rule"]["name"] = "reviewed_post"
        registry = spider_registry.audit_registry([definition])
        calls = []

        def handle(request):
            calls.append(request)
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("authorization", request.headers)
            if request.method == "POST":
                self.assertEqual(request.headers["accept"], "application/json")
                self.assertEqual(json.loads(request.content), {"wd": "合成作品", "pg": "1"})
                return httpx.Response(200, json={"list": [{"id": "7", "name": "合成作品"}]},
                                      headers={"set-cookie": "synthetic=ignored"})
            return httpx.Response(200, json={"list": [{"id": "7", "name": "合成作品",
                "play_url": "https://pan.quark.cn/s/SyntheticPostCanary123"}]})

        candidate = node("post_reviewed", base="https://reviewed.example",
                         spider_rule="reviewed_post", spider_rule_version=1)
        with patch.object(spider_registry, "REGISTRY", registry):
            report = self.run_probe(handle, definition=catalog(candidate),
                                    sites=["post_reviewed"])["sites"][0]
        self.assertEqual([request.method for request in calls], ["POST", "GET"])
        self.assertEqual(report["candidate_count"], 1)
        self.assertFalse(report["partial"])

    def test_pacing_preserves_remaining_network_budget_for_detail(self):
        now = [0.0]
        starts, pauses, timeouts = [], [], []

        def sleep(seconds):
            pauses.append(seconds)
            now[0] += seconds

        def handle(request):
            starts.append(now[0])
            timeouts.append(request.extensions["timeout"]["read"])
            now[0] += 1.6
            share = ("https://pan.quark.cn/s/Abcd1234"
                     if request.url.params.get("ac") == "detail" else "")
            return httpx.Response(200, json=listing(row(vod_play_url=share)))

        with patch.object(canary.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(canary.time, "sleep", side_effect=sleep):
            report = self.run_probe(handle, definition=catalog(node(timeout=2)))["sites"][0]
        self.assertEqual(report["stop_reason"], "candidate_found")
        self.assertEqual(pauses, [3.0])
        self.assertEqual(starts, [0.0, 4.6])
        self.assertEqual(timeouts, [2.0, 2.0])
        self.assertEqual(report["network_budget_ms"], 4000)
        self.assertEqual(report["network_elapsed_ms"], 3200)
        self.assertEqual(report["pacing_elapsed_ms"], 3000)
        self.assertEqual(report["elapsed_ms"], 6200)

    def test_pacing_waits_three_seconds_after_each_completed_request_across_sites(self):
        now = [0.0]
        starts, ends, sleeps = [], [], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        def handle(request):
            starts.append(now[0])
            now[0] += .2
            ends.append(now[0])
            # Each site's empty first page completes without a detail request.
            return httpx.Response(200, json=listing())

        with patch.object(canary.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(canary.time, "sleep", side_effect=sleep):
            reports = self.run_probe(
                handle, definition=catalog(node("first", timeout=.1), node("second", timeout=.1)),
                sites=["first", "second"])["sites"]
        self.assertEqual(sleeps, [3.0])
        self.assertGreaterEqual(starts[1] - ends[0], 3.0)
        self.assertEqual([item["stop_reason"] for item in reports], ["timeout", "timeout"])
        self.assertEqual(reports[1]["pacing_elapsed_ms"], 3000)

    def test_site_budget_is_not_reset_between_search_and_detail(self):
        now = [0.0]
        calls, timeouts = [], []

        class SlowParse(canary.CmsJsonSpider):
            def searchContent(self, keyword, quick, page):
                result = super().searchContent(keyword, quick, page)
                now[0] += .6
                return result

        def handle(request):
            calls.append(request)
            timeouts.append(request.extensions["timeout"]["read"])
            now[0] += .8
            return httpx.Response(200, json=listing(row()))

        def sleep(seconds):
            now[0] += seconds

        with patch.object(canary.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(canary.time, "sleep", side_effect=sleep), \
                patch.dict(canary._ADAPTERS, cms_json=SlowParse):
            report = self.run_probe(handle, definition=catalog(node(timeout=1)))["sites"][0]
        self.assertEqual(len(calls), 2)
        self.assertAlmostEqual(timeouts[0], 1)
        self.assertAlmostEqual(timeouts[1], .6)
        self.assertEqual(report["stop_reason"], "timeout")
        self.assertTrue(report["partial"])

    def test_streaming_read_keeps_original_request_deadline(self):
        now = [0.0]
        chunks = []

        class TrickleBody(httpx.SyncByteStream):
            def __iter__(self):
                for tick in (.4, .8, 1.2, 1.6):
                    now[0] = tick
                    chunks.append(tick)
                    yield b" "

        def handle(request):
            return httpx.Response(200, stream=TrickleBody())

        with patch.object(canary.time, "monotonic", side_effect=lambda: now[0]):
            report = self.run_probe(handle, definition=catalog(node(timeout=1)))["sites"][0]
        self.assertEqual(chunks, [.4, .8, 1.2])
        self.assertEqual(report["stop_reason"], "timeout")
        self.assertFalse(report["detail_attempted"])

    def test_failed_site_stops_and_next_site_still_observes_pause(self):
        now = [0.0]
        calls, sleeps = [], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        def handle(request):
            calls.append(request.url.host)
            if request.url.host.startswith("first"):
                raise httpx.ConnectError("synthetic failure", request=request)
            return httpx.Response(200, json=listing())

        with patch.object(canary.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(canary.time, "sleep", side_effect=sleep):
            reports = self.run_probe(
                handle, definition=catalog(node("first"), node("second")),
                sites=["first", "second"])["sites"]
        self.assertEqual(calls, ["first.example.invalid", "second.example.invalid"])
        self.assertEqual(sleeps, [3.0])
        self.assertEqual(reports[0]["stop_reason"], "connection_error")
        self.assertEqual(reports[1]["stop_reason"], "search_empty")

    def test_one_search_and_one_detail_ignore_extra_pages_and_rows(self):
        calls = []

        def handle(request):
            calls.append(request)
            if request.url.params.get("ac") == "detail":
                self.assertEqual(request.url.params["ids"], "7")
                return httpx.Response(200, json=listing(row(
                    vod_play_url="main$https://pan.quark.cn/s/Ab_C-123#pwd=A1b2")))
            return httpx.Response(200, json=listing(row(), row("8")))

        report = self.run_probe(handle)["sites"][0]
        self.assertEqual(len(calls), 2)
        self.assertEqual(report["search_rows"], 2)
        self.assertEqual(report["candidate_count"], 1)
        self.assertEqual(report["detail_id_match_ratio"], 1.0)
        self.assertTrue(report["detail_attempted"])
        self.assertEqual(report["status"], "candidate_found")
        self.assertFalse(report["quark_usable"])
        self.assertFalse(report["identity_verified"])
        self.assertEqual(report["policy"], canary.POLICY)

    def test_sites_are_fully_serial_and_cookies_are_not_forwarded(self):
        calls = []

        def handle(request):
            calls.append((request.url.host, request.url.params.get("ac")))
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("authorization", request.headers)
            self.assertEqual(request.headers["accept-encoding"], "identity")
            if request.url.params.get("ac") == "detail":
                return httpx.Response(200, json=listing(row()))
            return httpx.Response(200, json=listing(row()),
                                  headers={"set-cookie": "session=synthetic-secret"})

        definition = catalog(node("first"), node("second"))
        reports = self.run_probe(handle, definition=definition,
                                 sites=["first", "second"])["sites"]
        self.assertEqual(calls, [
            ("first.example.invalid", None), ("first.example.invalid", "detail"),
            ("second.example.invalid", None), ("second.example.invalid", "detail")])
        self.assertTrue(all(report["policy"]["quark_requests"] == 0 for report in reports))
        self.assertNotIn("synthetic-secret", json.dumps(reports))

    def test_empty_search_and_direct_candidates_do_not_request_details(self):
        for rows, expected in (([], "search_empty"),
                               ([row(vod_play_url="https://pan.quark.cn/s/Abcd1234")],
                                "candidate_found")):
            calls = []

            def handle(request):
                calls.append(request)
                return httpx.Response(200, json=listing(*rows))

            with self.subTest(expected=expected):
                report = self.run_probe(handle)["sites"][0]
                self.assertEqual(len(calls), 1)
                self.assertFalse(report["detail_attempted"])
                self.assertEqual(report["stop_reason"], expected)

    def test_redirect_rate_limit_and_challenge_stop_without_retry(self):
        for status, body, expected in ((300, "", "redirect"),
                                       (302, "", "redirect"),
                                       (304, "", "redirect"),
                                       (307, "", "redirect"),
                                       (429, "", "rate_limited"),
                                       (200, "<html>captcha verification</html>", "challenge"),
                                       (200, "安全验证 https://pan.quark.cn/s/Abcd1234", "challenge")):
            calls = []

            def handle(request):
                calls.append(request)
                return httpx.Response(status, text=body, headers={
                    "location": "https://pan.quark.cn/s/Secret123#pwd=AB12"})

            with self.subTest(status=status, expected=expected):
                report = self.run_probe(handle)["sites"][0]
                self.assertEqual(len(calls), 1)
                self.assertTrue(report["partial"])
                self.assertEqual(report["stop_reason"], expected)
                self.assertFalse(report["detail_attempted"])
                self.assertNotIn("Secret123", json.dumps(report))

    def test_transport_errors_are_safe_and_not_retried(self):
        for error, expected in ((httpx.ReadTimeout, "timeout"),
                                (httpx.ConnectError, "connection_error")):
            calls = []

            def handle(request):
                calls.append(request)
                raise error("https://pan.quark.cn/s/Sensitive123 token=secret", request=request)

            with self.subTest(expected=expected):
                report = self.run_probe(handle)["sites"][0]
                self.assertEqual(len(calls), 1)
                self.assertEqual(report["stop_reason"], expected)
                self.assertNotIn("Sensitive123", json.dumps(report))
                self.assertNotIn("token", json.dumps(report))

    def test_response_limit_and_total_deadline_stop_before_detail(self):
        def large_response(request):
            return httpx.Response(200, content=b"x" * (canary.MAX_RESPONSE_BYTES + 1))

        report = self.run_probe(large_response)["sites"][0]
        self.assertEqual(report["stop_reason"], "response_too_large")
        self.assertFalse(report["detail_attempted"])

        def encoded_response(request):
            return httpx.Response(200, headers={"content-encoding": "gzip"},
                                  stream=httpx.ByteStream(b"not decoded"))

        report = self.run_probe(encoded_response)["sites"][0]
        self.assertEqual(report["stop_reason"], "unsupported_encoding")
        self.assertFalse(report["detail_attempted"])

        now = [0.0]

        class SlowBody(httpx.SyncByteStream):
            def __iter__(self):
                now[0] = 30.0
                yield b"{}"

        def slow_response(request):
            return httpx.Response(200, stream=SlowBody())

        with patch.object(canary.time, "monotonic", side_effect=lambda: now[0]):
            report = self.run_probe(slow_response)["sites"][0]
        self.assertEqual(report["stop_reason"], "timeout")
        self.assertFalse(report["detail_attempted"])

    def test_cms_wrong_duplicate_or_missing_detail_ids_are_partial(self):
        for details in ([row("wrong")], [row(), row()], []):
            def handle(request):
                if request.url.params.get("ac") == "detail":
                    return httpx.Response(200, json=listing(*details))
                return httpx.Response(200, json=listing(row()))

            with self.subTest(detail_count=len(details)):
                report = self.run_probe(handle)["sites"][0]
                self.assertTrue(report["partial"])
                self.assertEqual(report["status"], "partial")
                self.assertIn(report["stop_reason"], {"detail_id_mismatch", "detail_partial"})
                self.assertFalse(report["quark_usable"])

    def test_invalid_protocol_and_partial_search_never_request_detail(self):
        for content in ("not JSON", json.dumps(listing(row(), partial=True))):
            calls = []

            def handle(request):
                calls.append(request)
                return httpx.Response(200, text=content)

            report = self.run_probe(handle)["sites"][0]
            self.assertEqual(len(calls), 1)
            self.assertTrue(report["partial"])
            self.assertFalse(report["detail_attempted"])

    def test_panwebshare_and_hj_use_one_synchronous_detail(self):
        for adapter in ("panwebshare", "panwebshare_hj"):
            calls = []

            def handle(request):
                calls.append(request.url.path)
                if "search" in request.url.path:
                    return httpx.Response(200, text=(
                        '<a class="hj-title" href="/voddetail/7.html">Synthetic Work</a>'
                        '<a class="hj-title" href="/voddetail/8.html">Other Work</a>'))
                return httpx.Response(200, text=(
                    '<div class="hj-download-row"><h4>Synthetic Work</h4>'
                    '<a href="https://pan.quark.cn/s/Abcd1234#pwd=AB12">分享</a></div>'))

            with patch("quark_vod.engine.search.panshare_matrix._start_task",
                       side_effect=AssertionError("canary cannot use background workers")):
                report = self.run_probe(handle, definition=catalog(node(adapter=adapter)))["sites"][0]
            self.assertEqual(calls, ["/index.php/vod/search.html", "/voddetail/7.html"])
            self.assertEqual(report["candidate_count"], 1)
            self.assertEqual(report["detail_id_match_ratio"], 1.0)

    def test_xml_adapter_uses_one_search_and_one_detail(self):
        calls = []

        def handle(request):
            calls.append(request)
            share = ("<dl><dd>https://pan.quark.cn/s/Abcd1234</dd></dl>"
                     if request.url.params.get("ac") == "detail" else "")
            return httpx.Response(200, text=(
                '<rss><list pagecount="99"><video><id>7</id><name>Synthetic Work</name>'
                + share + '</video></list></rss>'))

        report = self.run_probe(handle, definition=catalog(node(adapter="cms_xml")))["sites"][0]
        self.assertEqual(len(calls), 2)
        self.assertEqual(report["candidate_count"], 1)

    def test_budget_guard_blocks_second_search_request(self):
        class RepeatingSearch(canary.CmsJsonSpider):
            def searchContent(self, keyword, quick, page):
                self.request("/search")
                self.request("/search?page=2")

        calls = []

        def handle(request):
            calls.append(request)
            return httpx.Response(200, text="{}")

        with patch.dict(canary._ADAPTERS, cms_json=RepeatingSearch):
            report = self.run_probe(handle)["sites"][0]
        self.assertEqual(len(calls), 1)
        self.assertEqual(report["stop_reason"], "budget_violation")

    def test_runtime_cross_origin_or_quark_targets_are_blocked_before_transport(self):
        for target in ("https://pan.quark.cn/s/Abcd1234", "https://other.example.invalid/detail"):
            class UnsafeSearch(canary.CmsJsonSpider):
                def searchContent(self, keyword, quick, page):
                    return self.request(target)

            with patch.dict(canary._ADAPTERS, cms_json=UnsafeSearch):
                with patch.object(httpx.MockTransport, "handle_request",
                                  side_effect=AssertionError("unsafe request escaped")):
                    report = self.run_probe(lambda request: None)["sites"][0]
            self.assertEqual(report["stop_reason"], "unsafe_target")
            self.assertFalse(report["search"]["attempted"])

    def test_catalog_selection_rejects_enabled_unsafe_and_remote_rule_nodes(self):
        for definition in (
            catalog(node(enabled=True)), catalog(node(base="http://fixture.example.invalid")),
            catalog(node(base="https://pan.quark.cn")),
            catalog(node(base="https://pan.quark.cn.")),
            catalog(node(base="https://pan。quark.cn")),
            catalog(node(base="https://%70an.quark.cn")),
            catalog(node(base="https://127.0.0.1")),
            catalog(node(base="https://localhost")),
            catalog(node(base="https://fixture.example.invalid:443")),
            catalog(node(adapter="dsl_html", spider_rule="fixture_cards", spider_rule_version=1)),
        ):
            with self.subTest(definition=definition):
                with self.assertRaises(canary.CanaryInputError):
                    canary.run_canary(definition, ["fixture_cms"], "合成作品", "v1")
        for selection in ([], ["missing"], ["fixture_cms", "fixture_cms"], [{}]):
            with self.assertRaises(canary.CanaryInputError):
                canary.run_canary(catalog(), selection, "合成作品", "v1")

    def test_report_excludes_upstream_text_links_passwords_and_headers(self):
        def handle(request):
            if request.url.params.get("ac") == "detail":
                return httpx.Response(200, json=listing(row(
                    vod_name="Untrusted Upstream Title Sensitive123",
                    vod_play_url="https://pan.quark.cn/s/Sensitive123#pwd=AB12")), headers={
                        "content-type": "malicious-secret/type; token=synthetic-secret",
                        "set-cookie": "session=synthetic-secret"})
            return httpx.Response(200, json=listing(row()))

        result = self.run_probe(handle)
        serialized = json.dumps(result)
        for secret in ("Sensitive123", "synthetic-secret", "AB12", "https://", "Untrusted Upstream"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(result["sites"][0]["detail"]["content_type"], "other")

    def test_completed_search_candidates_survive_detail_failure(self):
        def handle(request):
            if request.url.params.get("ac") == "detail":
                return httpx.Response(429)
            return httpx.Response(200, json=listing(row(), row(
                "8", vod_play_url="https://pan.quark.cn/s/Abcd1234")))

        report = self.run_probe(handle)["sites"][0]
        self.assertTrue(report["partial"])
        self.assertEqual(report["candidate_count"], 1)
        self.assertEqual(report["stop_reason"], "rate_limited")

    def test_cli_safe_input_errors_and_duplicate_json_keys(self):
        path = Path(BOOT.name) / "catalog.json"
        path.write_text('{"version":1,"version":1,"nodes":[]}', encoding="utf-8")
        with self.assertRaisesRegex(canary.CanaryInputError, "duplicate"):
            canary.load_catalog(path)
        for keyword in ("https://pan.quark.cn/s/Sensitive123", "token=synthetic-secret", "bad\nquery"):
            with self.assertRaises(canary.CanaryInputError):
                canary.run_canary(catalog(), ["fixture_cms"], keyword, "v1")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = canary.main([str(path), "--site", "fixture_cms", "--keyword", "合成作品",
                                "--fixture-version", "v1"])
        self.assertEqual(code, 2)
        self.assertNotIn(str(path), stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
