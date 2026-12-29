"""Reviewed live-site structures exercised with short synthetic documents."""
import ast
import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

BOOT = tempfile.TemporaryDirectory(prefix="vod-production-rules-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/src"))
from quark_vod.engine.search import search_runtime
from quark_vod.engine.search import panshare_matrix as matrix, search_plugins, spider_registry
from quark_vod.engine.search.search_spiders import DslHtmlSpider, PanWebShareHJSpider
from quark_vod.engine.search.spider_rules import STATIC_RULE_DEFINITIONS


FIXTURES = Path(__file__).resolve().parents[2] / "tests/fixtures" / "spider"
BASE = "https://www.huanjuanwp.shop"
RULE = "huajuan_mx"
TITLE = "合成剧集示例 (2026) 4K"
DETAIL_PATH = "/index.php/vod/detail/id/71001.html"


class HuajuanProductionRuleTests(unittest.TestCase):
    def setUp(self):
        self.search_html = (FIXTURES / "production-huajuan-search.html").read_text(encoding="utf-8")
        self.detail_html = (FIXTURES / "production-huajuan-detail.html").read_text(encoding="utf-8")
        self.empty_html = (FIXTURES / "production-huajuan-empty.html").read_text(encoding="utf-8")
        self.node = search_plugins.snapshot_from_nodes([{
            "id": "huajuan_synthetic",
            "provider": "spider",
            "spider": "dsl_html",
            "spider_rule": RULE,
            "spider_rule_version": 1,
            "base": BASE,
            "timeout": 2,
            "enabled": False,
        }]).nodes[0].as_dict()
        self.spider = DslHtmlSpider()
        self.spider.init(self.node, time.monotonic() + 10)

    def response(self, url, timeout, **options):
        parsed = urlsplit(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "www.huanjuanwp.shop")
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 2)
        self.assertEqual(options, {"public": True})
        if parsed.path == "/index.php/vod/search.html":
            self.assertEqual(parse_qs(parsed.query), {"wd": [TITLE], "page": ["1"]})
            return self.search_html
        self.assertEqual(parsed.path, DETAIL_PATH)
        self.assertEqual(parsed.query, "")
        return self.detail_html

    def test_live_rule_extracts_literal_id_title_and_all_download_candidates(self):
        with patch.object(search_runtime, "_http_request", side_effect=self.response) as request:
            page = self.spider.searchContent(TITLE, False, 1)
            details = self.spider._detail(page.rows[0]["vod_id"])
        self.assertEqual(page.rows, [{"vod_id": "71001", "vod_name": TITLE}])
        self.assertEqual(page.malformed, 0)
        self.assertEqual(details[0]["vod_id"], "71001")
        self.assertEqual(details[0]["vod_name"], TITLE)
        self.assertEqual(details[0]["vod_play_url"].splitlines(), [
            "https://pan.quark.cn/s/syntheticHuajuanA",
            "https://pan.quark.cn/s/syntheticHuajuanB"])
        self.assertEqual(request.call_count, 2)

    def test_integrated_candidate_pipeline_keeps_scope_without_share_or_script_requests(self):
        with patch.object(search_runtime, "_http_request", side_effect=self.response) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["share_url"] for row in rows}, {
            "https://pan.quark.cn/s/syntheticHuajuanA",
            "https://pan.quark.cn/s/syntheticHuajuanB"})
        self.assertFalse(report["partial"])
        self.assertEqual(report["pages"], 1)
        self.assertEqual(report["details"], 1)
        self.assertEqual(report["result_state"], "found")
        self.assertEqual(request.call_count, 2)

    def test_empty_search_is_complete_without_detail_request(self):
        with patch.object(search_runtime, "_http_request", return_value=self.empty_html) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(rows, [])
        self.assertFalse(report["partial"])
        self.assertEqual(report["details"], 0)
        self.assertEqual(report["result_state"], "not_found")
        request.assert_called_once()

    def test_bad_search_ids_are_rejected_before_any_detail_request(self):
        for invalid in (
            "https://outside.example/" + DETAIL_PATH.lstrip("/"),
            "http://www.huanjuanwp.shop" + DETAIL_PATH,
            "//www.huanjuanwp.shop" + DETAIL_PATH,
            DETAIL_PATH + "?unexpected=1", DETAIL_PATH + "#fragment",
            DETAIL_PATH.replace("71001", "%37%31%30%30%31"),
            DETAIL_PATH.replace("71001", "../71001"),
            DETAIL_PATH.replace("71001", "a" * 129),
            "/unreviewed/71001.html",
        ):
            with self.subTest(identifier=invalid):
                search = self.search_html.replace(DETAIL_PATH, invalid)
                with patch.object(search_runtime, "_http_request", return_value=search) as request:
                    rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
                self.assertEqual(rows, [])
                self.assertTrue(report["partial"])
                self.assertEqual(report["details"], 0)
                request.assert_called_once()
        with patch.object(search_runtime, "_http_request") as request:
            for identifier in ("../71001", "/detail/71001", "https://outside.example/detail/1"):
                with self.assertRaises(ValueError):
                    self.spider._detail(identifier)
            request.assert_not_called()

    def test_wrong_detail_identity_is_partial_and_its_candidates_are_discarded(self):
        wrong = self.detail_html.replace('data-id="71001"', 'data-id="71002"')
        with patch.object(search_runtime, "_http_request", side_effect=[self.search_html, wrong]) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertEqual(report["result_state"], "partial")
        self.assertEqual(request.call_count, 2)

    def test_each_detail_identity_must_match_its_own_request_in_a_batch(self):
        card_start = self.search_html.index('<div class="module-card-item">')
        card_end = self.search_html.index("</body>")
        second_card = self.search_html[card_start:card_end].replace("71001", "71002")
        two_cards = self.search_html.replace("</body>", second_card + "</body>")

        def swapped_response(url, timeout, **options):
            self.assertEqual(options, {"public": True})
            path = urlsplit(url).path
            if path.endswith("/search.html"):
                return two_cards
            if path == DETAIL_PATH:
                return self.detail_html.replace('data-id="71001"', 'data-id="71002"')
            self.assertEqual(path, DETAIL_PATH.replace("71001", "71002"))
            return self.detail_html

        with patch.object(search_runtime, "_http_request", side_effect=swapped_response) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])

    def test_duplicate_detail_records_are_rejected_before_exposing_candidates(self):
        body_start = self.detail_html.index("<body>")
        body_end = self.detail_html.index("</body>") + len("</body>")
        # A malformed upstream document contains two complete detail records.
        duplicate = self.detail_html.replace(
            "</html>", self.detail_html[body_start:body_end] + "</html>")
        with patch.object(search_runtime, "_http_request", return_value=duplicate):
            with self.assertRaises(ValueError):
                self.spider._detail("71001")
        with patch.object(search_runtime, "_http_request", side_effect=[self.search_html, duplicate]) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])

    def test_expired_deadline_and_detail_timeout_do_not_return_candidates(self):
        self.spider.deadline = 0
        with patch.object(search_runtime, "_http_request") as request:
            with self.assertRaises(TimeoutError):
                self.spider.searchContent(TITLE, False, 1)
            with self.assertRaises(TimeoutError):
                self.spider._detail("71001")
            request.assert_not_called()
        with patch.object(search_runtime, "_http_request", side_effect=[self.search_html, TimeoutError()]) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertEqual(request.call_count, 2)

    def test_real_rule_is_origin_pinned_in_both_configuration_and_runtime_init(self):
        with patch.object(search_runtime, "_http_request") as request:
            for base in ("https://outside.example", "http://www.huanjuanwp.shop",
                         BASE + "/prefix", BASE + ":443", "https://fixture.example.invalid"):
                with self.subTest(base=base):
                    with self.assertRaises(ValueError):
                        search_plugins.snapshot_from_nodes([{
                            **{key: value for key, value in self.node.items()
                               if key not in {"key", "_spider_rule_sha256"}},
                            "base": base}])
                    with self.assertRaises(ValueError):
                        DslHtmlSpider().init({**self.node, "base": base}, time.monotonic() + 10)
            for target in ("https://outside.example/search", "//outside.example/search",
                           "https://pan.quark.cn/s/synthetic-never-requested"):
                with self.subTest(target=target):
                    with self.assertRaises(ValueError):
                        self.spider.request(target)
            request.assert_not_called()

    def test_challenge_responses_stop_search_and_detail(self):
        challenge = "<html><body>Just a moment... cf-turnstile challenge-platform</body></html>"
        with patch.object(search_runtime, "_http_request", return_value=challenge) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertTrue(report["rate_limited"])
        request.assert_called_once()
        with patch.object(search_runtime, "_http_request", side_effect=[self.search_html, challenge]) as request:
            rows, report = matrix._fetch_provider(self.node, TITLE, 10, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertTrue(report["rate_limited"])
        self.assertEqual(request.call_count, 2)

    def test_static_review_rejects_remote_templates_expressions_and_secret_headers(self):
        source = next(item for item in STATIC_RULE_DEFINITIONS if item["name"] == RULE)
        ref, rule = spider_registry.get_rule(RULE, 1, adapter="dsl_html", base=BASE)
        self.assertEqual(ref.tier, "production")
        self.assertEqual(ref.origins, (BASE,))
        self.assertEqual(rule["search"]["id_template"], "/index.php/vod/detail/id/{id}.html")
        self.assertTrue(rule["detail"]["fields"]["vod_play_url"]["all"])
        self.assertEqual(spider_registry.audit_registry([source]).resolve(RULE, 1)[0], ref)
        for section, change in (
            ("search", {"id_template": "/detail/{id.__class__}"}),
            ("search", {"url_template": "https://outside.example/?wd={keyword}&page={page}"}),
            ("detail", {"headers": {"Cookie": "synthetic-only"}}),
            ("detail", {"headers": {"Authorization": "synthetic-only"}}),
            ("detail", {"selector": "body:has(script)"}),
        ):
            modified = copy.deepcopy(source)
            modified["rule"][section].update(change)
            with self.subTest(change=change):
                with self.assertRaises(spider_registry.RegistryError):
                    spider_registry.audit_registry([modified])
        for module in ("spider_rules.py", "spider_registry.py", "spider_dsl.py",
                       "spider_adapters.py", "search_runtime.py", "search_spiders.py"):
            tree = ast.parse((Path(__file__).resolve().parents[2] / "apps/server/src" / "quark_vod/engine/search" / module)
                             .read_text(encoding="utf-8"))
            forbidden = [call.func.id for call in ast.walk(tree)
                         if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                         and call.func.id in {"eval", "exec", "compile", "__import__"}]
            self.assertEqual(forbidden, [])

    def test_production_canary_uses_one_search_one_detail_and_redacts_candidates(self):
        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location("production_rule_canary", root / "tools/spider_canary.py")
        canary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(canary)
        calls = []
        card_start = self.search_html.index('<div class="module-card-item">')
        card_end = self.search_html.index("</body>")
        second_card = self.search_html[card_start:card_end].replace("71001", "71002")
        two_cards = self.search_html.replace(
            "</body>", second_card + '<a class="page-next" href="?page=2">下一页</a></body>')

        def handle(request):
            calls.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "www.huanjuanwp.shop")
            self.assertNotIn("Cookie", request.headers)
            self.assertNotIn("Authorization", request.headers)
            content = two_cards if request.url.path.endswith("/search.html") else self.detail_html
            return httpx.Response(200, text=content, headers={"Content-Type": "text/html"})

        catalog = {"version": 1, "nodes": [{key: value for key, value in self.node.items()
                                             if key not in {"key", "_spider_rule_sha256"}}]}
        with patch.object(canary.time, "sleep"), \
             patch.object(search_runtime, "_http_request", side_effect=AssertionError("canary HTTP isolation")):
            report = canary.run_canary(catalog, [self.node["id"]], TITLE,
                                       "synthetic-huajuan-v1", transport=httpx.MockTransport(handle))
        result = report["sites"][0]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].url.path, DETAIL_PATH)
        self.assertEqual(result["search_rows"], 2)
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["detail_id_match_ratio"], 1.0)
        self.assertEqual(result["rule_name"], RULE)
        self.assertEqual(result["rule_version"], 1)
        self.assertEqual(result["stop_reason"], "candidate_found")
        self.assertFalse(result["partial"])
        self.assertFalse(result["quark_usable"])
        self.assertEqual(report["policy"]["quark_requests"], 0)
        self.assertEqual(report["policy"]["max_search_pages"], 1)
        self.assertEqual(report["policy"]["max_details"], 1)
        self.assertFalse(report["policy"]["follow_redirects"])
        self.assertEqual(report["policy"]["retries"], 0)
        encoded = json.dumps(report)
        for private in ("syntheticHuajuanA", "syntheticHuajuanB", "pan.quark.cn/s/", "71001"):
            self.assertNotIn(private, encoded)

    def test_hj_card_fallback_ignores_crowded_navigation_and_poster_update_note(self):
        navigation = "".join('<a href="/nav/%d.html">导航</a>' % number for number in range(205))
        crowded = self.search_html.replace("<nav>", "<nav>" + navigation)
        native = PanWebShareHJSpider()
        native.init({**self.node, "spider": "panwebshare_hj",
                     "path": "/index.php/vod/search.html"}, time.monotonic() + 10)
        with patch.object(search_runtime, "_http_request", return_value=crowded) as request:
            result = native.searchContent(TITLE, False, 1)
        self.assertEqual(result.rows, [{"vod_id": DETAIL_PATH, "vod_name": TITLE}])
        request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
