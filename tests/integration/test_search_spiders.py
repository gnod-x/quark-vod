"""Contract tests for the native Spider adapter runtime; all HTTP is mocked."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

BOOT = tempfile.TemporaryDirectory(prefix="vod-search-spiders-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/server/src"))
from quark_vod.engine.search import search_runtime
from quark_vod.engine.search import panshare_matrix as matrix, search_plugins as plugins
from quark_vod.engine.search.search_spiders import (
    CmsJsonSpider,
    CmsXmlSpider,
    DslHtmlSpider,
    PanWebShareSpider,
    PanWebShareHJSpider,
    SpiderPage,
    SpiderPlay,
    UnsupportedSpiderCapability,
    spider_names,
)


class SearchSpiderTests(unittest.TestCase):
    def node(self, spider="cms_json", **values):
        return plugins.snapshot_from_nodes([{
            "id": "spider_fixture",
            "provider": "spider",
            "spider": spider,
            "base": "https://spider.example.invalid",
            **values,
        }]).nodes[0].as_dict()

    @staticmethod
    def dsl_definition():
        return {
            "name": "fixture_cards",
            "version": 1,
            "adapter": "dsl_html",
            "rule": {
                "name": "fixture_cards",
                "search": {
                    "selector": "li.card",
                    "url_template": "/search?wd={keyword}&page={page}",
                    "next_selector": "a.next",
                    "fields": {
                        "vod_id": {"selector": "a.title", "extract": "attr", "attr": "data-id"},
                        "vod_name": {"selector": "a.title"},
                    },
                },
                "detail": {
                    "selector": "div.record",
                    "url_template": "/detail/{id}",
                    "fields": {
                        "vod_id": {"selector": "span.item-id"},
                        "vod_name": {"selector": "h4.title"},
                        "vod_play_url": {"selector": "a.share", "extract": "attr", "attr": "href"},
                    },
                },
            },
        }

    def test_selector_validation_defaults_and_fingerprint(self):
        default = plugins.snapshot_from_nodes([{
            "id": "spider_fixture", "provider": "spider",
            "base": "https://spider.example.invalid",
        }])
        self.assertEqual(default.nodes[0].spider, "panwebshare")
        self.assertEqual(default.nodes[0].path, "/index.php/vod/search.html")
        self.assertIn("spider", plugins.provider_names())
        self.assertEqual(spider_names(), ("cms_json", "cms_xml", "dsl_html", "panwebshare", "panwebshare_hj"))
        xml = plugins.snapshot_from_nodes([{
            "id": "spider_fixture", "provider": "spider", "spider": "cms_xml",
            "base": "https://spider.example.invalid",
        }])
        self.assertNotEqual(default.fingerprint, xml.fingerprint)
        for row in (
            {"id": "bad", "provider": "spider", "spider": "unknown",
             "base": "https://spider.example.invalid"},
            {"id": "bad", "provider": "json", "spider": "cms_xml",
             "base": "https://spider.example.invalid"},
        ):
            with self.subTest(row=row):
                with self.assertRaises(plugins.PluginConfigError):
                    plugins.snapshot_from_nodes([row])

    def test_standard_cms_catalog_is_valid_and_disabled_by_default(self):
        catalog = json.loads((Path(__file__).resolve().parents[2] /
                              "examples/spider-cms-catalog.example.json").read_text())
        snapshot = plugins.snapshot_from_nodes(catalog["nodes"])
        self.assertEqual(len(snapshot.nodes), 6)
        self.assertTrue(all(node.spider == "cms_json" and not node.enabled for node in snapshot.nodes))

    def test_panwebshare_candidates_are_separate_and_disabled(self):
        catalog = json.loads((Path(__file__).resolve().parents[2] /
                              "examples/spider-panwebshare-catalog.example.json").read_text())
        snapshot = plugins.snapshot_from_nodes(catalog["nodes"])
        self.assertEqual(len(snapshot.nodes), 19)
        self.assertEqual([node.spider for node in snapshot.nodes], [
            "panwebshare", "panwebshare", "panwebshare", "panwebshare",
            "panwebshare", "panwebshare", "panwebshare", "panwebshare",
            "panwebshare", "panwebshare", "panwebshare", "panwebshare_hj",
            "panwebshare", "panwebshare_hj", "panwebshare", "panwebshare",
            "panwebshare", "panwebshare", "panwebshare"])
        self.assertTrue(all(not node.enabled for node in snapshot.nodes))
        self.assertEqual(snapshot.nodes[-1].path, "/index.php/vod/search.html")

    def test_panwebshare_lifecycle_capabilities_are_explicit(self):
        spider = PanWebShareSpider()
        spider.init(self.node(), 9999999999)
        self.assertEqual(spider.capabilities().as_dict(), {
            "home": True,
            "home_video": True,
            "category": True,
            "player": True,
            "action": False,
            "local_search": False,
        })
        with self.assertRaises(UnsupportedSpiderCapability):
            spider.action("refresh")
        with self.assertRaises(UnsupportedSpiderCapability):
            spider.localSearch("Series")

    def test_panwebshare_home_video_and_category_are_bounded(self):
        spider = PanWebShareSpider()
        spider.init(self.node("panwebshare"), 9999999999)
        calls = []

        def fake_request(path, params=None):
            calls.append(path)
            route = urlsplit(path).path if isinstance(path, str) and "//" in path else path
            if route == "/":
                return (
                    '<a href="/index.php/vod/type/id/1.html">电影</a>'
                    '<a href="/index.php/vod/detail/id/7.html">Home Sample</a>'
                    '<a href="https://other.invalid/detail/8.html">外站</a>'
                )
            if route == "/index.php/vod/type/id/1.html":
                return (
                    '<a href="/index.php/vod/detail/id/8.html">Category E01</a>'
                    '<a rel="next" href="/index.php/vod/type/id/1/page/2.html">下一页</a>'
                )
            if route == "/index.php/vod/type/id/1/page/2.html":
                return '<a href="/index.php/vod/detail/id/9.html">Category E02</a>'
            self.fail("unexpected PanWebShare lifecycle request")

        with patch.object(spider, "request", side_effect=fake_request):
            home = spider.homeContent()
            videos = spider.homeVideoContent()
            first = spider.categoryContent("1", 1)
            second = spider.categoryContent("1", 2)
        self.assertEqual(home.classes, [{"id": "1", "name": "电影"}])
        self.assertEqual(videos.rows, [{"vod_id": "/index.php/vod/detail/id/7.html", "vod_name": "Home Sample"}])
        self.assertEqual(first.rows[0]["vod_id"], "/index.php/vod/detail/id/8.html")
        self.assertEqual(first.page_count, 2)
        self.assertEqual(second.rows[0]["vod_id"], "/index.php/vod/detail/id/9.html")
        self.assertEqual([urlsplit(path).path if "//" in path else path for path in calls], [
            "/", "/", "/index.php/vod/type/id/1.html",
            "/index.php/vod/type/id/1/page/2.html",
        ])

    def test_panwebshare_category_rejects_unreviewed_routes_and_filters(self):
        spider = PanWebShareSpider()
        spider.init(self.node("panwebshare"), 9999999999)
        with patch.object(spider, "request", side_effect=AssertionError("must not request")):
            for args in (("movie", 1), ("1", 0), ("1", 1, {}, {"year": "2024"})):
                with self.subTest(args=args):
                    with self.assertRaises((ValueError, UnsupportedSpiderCapability)):
                        spider.categoryContent(*args)

    def test_player_content_validates_candidate_without_http(self):
        spider = CmsJsonSpider()
        spider.init(self.node(), 9999999999)
        with patch.object(spider, "request", side_effect=AssertionError("must not request share")):
            result = spider.playerContent("quark", "https://pan.quark.cn/s/abc#pwd=1234")
        self.assertIsInstance(result, SpiderPlay)
        self.assertEqual(result.share_url, "https://pan.quark.cn/s/abc#pwd=1234")
        self.assertFalse(result.parse)
        with patch.object(spider, "request", side_effect=AssertionError("must not request share")):
            normalized = spider.playerContent("quark", "HTTPS://PAN.QUARK.CN/s/Ab_C-123#pwd=Z9x8")
        self.assertEqual(normalized.share_url, "https://pan.quark.cn/s/Ab_C-123#pwd=Z9x8")
        for value in (
            "https://pan.quark.cn/",
            "http://pan.quark.cn/s/abc",
            "https://example.invalid/s/abc",
            "https://pan.quark.cn/s/abc?next=https://example.invalid",
            "https://pan.quark.cn/s/abc/extra",
            "https://pan.quark.cn/s/abc#",
            "https://pan.quark.cn/s/a%2fb",
            "https://pan.quark.cn/s/abc.def",
            "https://pan.quark.cn:443/s/abc",
            "https://user@pan.quark.cn/s/abc",
            "https://@pan.quark.cn/s/abc",
            "https://:secret@pan.quark.cn/s/abc",
            "https://user:@pan.quark.cn/s/abc",
            "javascript:alert(1)",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    spider.playerContent("quark", value)

    def test_search_arguments_are_validated_before_any_adapter_http(self):
        fixtures = [
            (PanWebShareSpider(), self.node("panwebshare")),
            (PanWebShareHJSpider(), self.node("panwebshare_hj")),
            (DslHtmlSpider(), self.node("dsl_html", spider_rule="fixture_cards",
                                        spider_rule_version=1)),
            (CmsJsonSpider(), self.node("cms_json")),
            (CmsXmlSpider(), self.node("cms_xml")),
        ]
        invalid = [
            ("", False, "1"),
            ("x" * 513, False, "1"),
            ("Sample", 1, "1"),
            ("Sample", False, True),
            ("Sample", False, "0"),
            ("Sample", False, "10001"),
            ("Sample", False, "١"),
        ]
        for spider, node in fixtures:
            spider.init(node, 9999999999)
            for args in invalid:
                with self.subTest(adapter=type(spider).__name__, args=args):
                    with patch.object(spider, "request",
                                      side_effect=AssertionError("invalid search reached HTTP")):
                        with self.assertRaises(ValueError):
                            spider.searchContent(*args)

    def test_panwebshare_pages_must_follow_returned_pagination(self):
        spider = PanWebShareSpider()
        spider.init(self.node("panwebshare"), 9999999999)
        with patch.object(spider, "request", return_value=(
                '<a rel="next" href="/index.php/vod/search.html?wd=Sample&amp;page=2">下一页</a>'
        )) as request:
            first = spider.searchContent("Sample", False, "1")
            self.assertEqual(first.page_count, 2)
            with self.assertRaises(ValueError):
                spider.searchContent("Sample", False, "3")
            request.assert_called_once()

    def test_cms_json_home_and_category_use_bounded_params(self):
        spider = CmsJsonSpider()
        spider.init(self.node(), 9999999999)
        calls = []

        def fake_request(path, params=None):
            calls.append(dict(params or {}))
            return json.dumps({
                "class": [{"type_id": "1", "type_name": "电影"}],
                "pagecount": 2,
                "list": [{"vod_id": "x", "vod_name": "Sample"}],
            })

        with patch.object(spider, "request", side_effect=fake_request):
            home = spider.homeContent()
            videos = spider.homeVideoContent()
            category = spider.categoryContent("1", 2, extend={"year": "2024"})
        self.assertEqual(home.classes, [{"id": "1", "name": "电影"}])
        self.assertEqual(videos.rows[0]["vod_id"], "x")
        self.assertEqual(category.page, 2)
        self.assertEqual(calls[0]["ac"], "list")
        self.assertEqual(calls[2], {"ac": "list", "t": "1", "pg": "2", "extend": "", "year": "2024"})
        with self.assertRaises(ValueError):
            spider.categoryContent("1/../other", 1)
        with self.assertRaises(ValueError):
            spider.categoryContent("1", 1, extend={"bad-key": "x"})

    def test_cms_json_home_accepts_class_only_response_and_sanitizes_filters(self):
        spider = CmsJsonSpider()
        spider.init(self.node(), 9999999999)
        with patch.object(spider, "request", return_value=json.dumps({
            "class": [{"type_id": 1, "type_name": "电影"}],
            "filters": {"1": [{"key": "year", "name": "年份", "value": [
                {"n": "2024", "v": "2024"}, {"n": "bad", "v": {"$code": "no"}},
            ]}]},
        })):
            home = spider.homeContent()
        self.assertEqual(home.classes, [{"id": "1", "name": "电影"}])
        self.assertEqual(home.filters[0]["values"], [{"id": "2024", "name": "2024"}])

    def test_local_search_only_uses_in_memory_index(self):
        spider = CmsJsonSpider()
        spider.init(self.node(), 9999999999)
        spider._local_index = {"Series": [{"vod_id": "1", "vod_name": "Series"}]}
        with patch.object(spider, "request", side_effect=AssertionError("local search made HTTP")):
            result = spider.localSearch("series")
        self.assertIsInstance(result, SpiderPage)
        self.assertEqual(result.rows[0]["vod_id"], "1")

    def test_detail_ids_share_a_bounded_pre_request_contract(self):
        fixtures = [
            (PanWebShareSpider(), self.node("panwebshare"), True),
            (PanWebShareHJSpider(), self.node("panwebshare_hj"), True),
            (DslHtmlSpider(), self.node("dsl_html", spider_rule="fixture_cards",
                                        spider_rule_version=1), False),
            (CmsJsonSpider(), self.node("cms_json"), False),
            (CmsXmlSpider(), self.node("cms_xml"), False),
        ]
        for spider, node, pan_paths in fixtures:
            spider.init(node, 9999999999)
            invalid_groups = [
                "1",
                [str(index) for index in range(31)],
                ["1,2"],
                ["1", "1"],
                [True],
                ["../private"],
            ]
            if pan_paths:
                invalid_groups = [
                    ["https://outside.example.invalid/detail/1.html"],
                    ["/index.php/vod/detail/id/1.html?next=/private"],
                    ["/detail/١٢٣.html"],
                    ["/detail/１２３.html"],
                    ["/index.php/vod/detail/id/1.html"] * 2,
                    ["/index.php/vod/detail/id/1.html"] * 31,
                ]
            for ids in invalid_groups:
                with self.subTest(adapter=type(spider).__name__, ids=ids):
                    with patch.object(spider, "request",
                                      side_effect=AssertionError("invalid IDs reached HTTP")):
                        with self.assertRaises(ValueError):
                            spider.detailContent(ids)
            with patch.object(spider, "request",
                              side_effect=AssertionError("empty ID batch reached HTTP")):
                self.assertEqual(spider.detailContent([]),
                                 ([], []) if pan_paths or isinstance(spider, DslHtmlSpider) else [])

    def test_json_and_xml_detail_accept_exactly_thirty_safe_ids(self):
        identifiers = [str(index) for index in range(1, 31)]
        json_spider = CmsJsonSpider()
        json_spider.init(self.node("cms_json"), 9999999999)
        json_calls = []

        def json_response(path, params=None):
            json_calls.append(dict(params or {}))
            return json.dumps({"list": []})

        with patch.object(json_spider, "request", side_effect=json_response):
            self.assertEqual(json_spider.detailContent(identifiers), [])
        self.assertEqual(json_calls, [{"ac": "detail", "ids": ",".join(identifiers)}])

        xml_spider = CmsXmlSpider()
        xml_spider.init(self.node("cms_xml"), 9999999999)
        xml_calls = []

        def xml_response(path, params=None):
            xml_calls.append(dict(params or {}))
            return "<rss><list pagecount=\"1\"/></rss>"

        with patch.object(xml_spider, "request", side_effect=xml_response):
            self.assertEqual(xml_spider.detailContent(identifiers), [])
        self.assertEqual(xml_calls, [{"ac": "detail", "ids": ",".join(identifiers)}])

    def test_direct_cms_detail_lifecycle_aligns_ids_and_exposes_safe_errors(self):
        cases = (
            (
                CmsJsonSpider(),
                lambda: json.dumps({"list": [
                    {"vod_id": "one", "vod_name": "One"},
                    {"vod_id": "one", "vod_name": "Duplicate"},
                    {"vod_id": "wrong-secret", "vod_name": "Unrelated"},
                ]}),
            ),
            (
                CmsXmlSpider(),
                lambda: (
                    "<rss><list><video><id>one</id><name>One</name></video>"
                    "<video><id>one</id><name>Duplicate</name></video>"
                    "<video><id>wrong-secret</id><name>Unrelated</name></video>"
                    "</list></rss>"
                ),
            ),
        )
        for spider, response in cases:
            with self.subTest(adapter=type(spider).__name__):
                spider.init(self.node("cms_json" if isinstance(spider, CmsJsonSpider)
                                      else "cms_xml"), 9999999999)
                with patch.object(spider, "request", return_value=response()):
                    result = spider.detailContent(["one", "missing"])
                self.assertEqual([row["vod_id"] for row in result], ["one"])
                self.assertTrue(result.partial)
                self.assertEqual(
                    {item["reason"] for item in result.errors},
                    {"duplicate_detail", "unexpected_detail", "missing_detail"},
                )
                self.assertNotIn("wrong-secret", str(result.errors))

    def test_json_spider_searches_pages_and_matches_details_by_id(self):
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            calls.append(query)
            if query.get("ac") == ["detail"]:
                rows = []
                if query["ids"] == ["one"]:
                    rows = [{"vod_id": "one", "vod_name": "Series S01E01",
                             "vod_content": "https://pan.quark.cn/s/first 提取码: ab12"}]
                if query["ids"] == ["two"]:
                    rows = [{"vod_id": "two", "vod_name": "Series S01E02",
                             "vod_play_url": "E2$https://pan.quark.cn/s/second"}]
                return json.dumps({"list": rows})
            page = query.get("pg", ["1"])[0]
            identifier = "one" if page == "1" else "two"
            return json.dumps({"pagecount": 2, "list": [{
                "vod_id": identifier, "vod_name": "Series S01E0" + ("1" if page == "1" else "2")
            }]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node(), "Series", limit=10, max_pages=3)

        self.assertEqual(calls[0], {"wd": ["Series"], "quick": ["false"], "extend": [""]})
        self.assertEqual(calls[1]["ac"], ["detail"])
        self.assertEqual(calls[1]["ids"], ["one"])
        self.assertEqual(calls[2]["pg"], ["2"])
        self.assertEqual(calls[3]["ac"], ["detail"])
        self.assertEqual(calls[3]["ids"], ["two"])
        by_url = {row["share_url"]: row["name"] for row in rows}
        self.assertEqual(by_url["https://pan.quark.cn/s/first#pwd=ab12"], "Series S01E01")
        self.assertEqual(by_url["https://pan.quark.cn/s/second"], "Series S01E02")
        self.assertFalse(report["partial"])

    def test_unknown_cms_page_count_is_reported_truncated_at_page_limit(self):
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            calls.append(query)
            if query.get("ac") == ["detail"]:
                identifiers = query["ids"][0].split(",")
                return json.dumps({"list": [{
                    "vod_id": identifier,
                    "vod_name": f"Series S01E0{index}",
                    "vod_play_url": f"E{index}$https://pan.quark.cn/s/share{identifier}",
                } for index, identifier in enumerate(identifiers, 1)]})
            page = query.get("pg", ["1"])[0]
            return json.dumps({"list": [{
                "vod_id": f"page{page}", "vod_name": f"Series S01E0{page}"
            }]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node(), "Series", limit=10, max_pages=2)

        self.assertEqual(report["pages"], 2)
        self.assertTrue(report["truncated"])
        self.assertTrue(report["partial"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(calls[2]["pg"], ["2"])

    def test_candidate_limit_marks_spider_result_partial(self):
        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [{
                    "vod_id": "one", "vod_name": "Series S01E01",
                    "vod_play_url": "E1$https://pan.quark.cn/s/one",
                }]})
            return json.dumps({"pagecount": 1, "list": [
                {"vod_id": "one", "vod_name": "Series S01E01"},
                {"vod_id": "two", "vod_name": "Series S01E02"},
            ]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                {**self.node().copy(), "key": "spider_fixture"},
                "Series", limit=1, max_pages=3)

        self.assertEqual(len(rows), 1)
        self.assertTrue(report["truncated"])
        self.assertTrue(report["partial"])

    def test_wrong_and_missing_detail_ids_make_result_partial(self):
        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [{
                    "vod_id": "not-requested", "vod_name": "Wrong",
                    "vod_content": "https://pan.quark.cn/s/wrong",
                }]})
            return json.dumps({"pagecount": 1, "list": [
                {"vod_id": "wanted", "vod_name": "Series S01E01"}
            ]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node(), "Series", limit=10, max_pages=1)

        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertGreaterEqual(report["errors"], 2)

    def test_duplicate_detail_ids_are_not_counted_as_aligned(self):
        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [
                    {"vod_id": "wanted", "vod_name": "Series S01E01",
                     "vod_play_url": "E1$https://pan.quark.cn/s/first"},
                    {"vod_id": "wanted", "vod_name": "Other Series S01E01",
                     "vod_play_url": "E1$https://pan.quark.cn/s/duplicate"},
                ]})
            return json.dumps({"pagecount": 1, "list": [
                {"vod_id": "wanted", "vod_name": "Series S01E01"},
            ]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node(), "Series", limit=10, max_pages=1)

        self.assertEqual([row["share_url"] for row in rows], [
            "https://pan.quark.cn/s/first"])
        self.assertTrue(report["partial"])
        self.assertGreater(report["errors"], 0)

    def test_upstream_partial_page_remains_partial(self):
        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [{
                    "vod_id": "wanted", "vod_name": "Series",
                    "vod_content": "https://pan.quark.cn/s/partial",
                }]})
            return json.dumps({"pagecount": 1, "partial": True, "list": [
                {"vod_id": "wanted", "vod_name": "Series"}
            ]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(self.node(), "Series", 4, 1)
        self.assertEqual(len(rows), 1)
        self.assertTrue(report["partial"])

    def test_panwebshare_search_paginates_then_extracts_detail(self):
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            calls.append(url)
            if "/detail/" in url:
                return (
                    '<title>Series S02E03</title>'
                    '<div class="module-row-title"><h4>Series S02E03</h4>'
                    '<a href="https://pan.quark.cn/s/panlink#pwd=cd34">share</a></div>'
                )
            if "page=2" in url:
                return '<a href="/index.php/vod/detail/id/3.html">Series</a>'
            return (
                '<a href="/index.php/vod/detail/id/2.html">Series</a>'
                '<a rel="next" href="/index.php/vod/search.html?wd=Series&amp;page=2">下一页</a>'
            )

        spider_node = self.node(
            "panwebshare", base="https://spider.example.invalid",
            path="/index.php/vod/search.html", query_param="wd")
        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(spider_node, "Series", 10, 3)
        self.assertEqual(len(calls), 4)
        self.assertTrue(any("page=2" in call for call in calls))
        self.assertEqual([row["share_url"] for row in rows], [
            "https://pan.quark.cn/s/panlink#pwd=cd34"])
        self.assertEqual(rows[0]["name"], "Series")
        self.assertFalse(report["partial"])

    def test_panwebshare_hj_selector_is_distinct_and_uses_reviewed_subset(self):
        fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "spider"
        search_page = (fixture_dir / "panwebshare-hj-search.html").read_text(encoding="utf-8")
        detail_page = (fixture_dir / "panwebshare-hj-detail.html").read_text(encoding="utf-8")
        spider_node = self.node("panwebshare_hj", path="/index.php/vod/search.html",
                                query_param="wd")
        spider = PanWebShareHJSpider()
        spider.init(spider_node, 9999999999)
        self.assertIsNot(type(spider), PanWebShareSpider)
        self.assertTrue(spider.capabilities().as_dict()["home"])
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            calls.append(url)
            parsed = urlsplit(url)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "spider.example.invalid")
            if parsed.path == "/index.php/vod/search.html":
                self.assertEqual(parse_qs(parsed.query), {"wd": ["Sample"]})
                return search_page
            if parsed.path == "/index.php/vod/detail/id/9.html":
                return detail_page
            self.fail("HJ Spider requested a URL outside the synthetic fixture paths")

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(spider_node, "Sample", 4, 1)
        self.assertEqual([row["share_url"] for row in rows], [
            "https://pan.quark.cn/s/hjfixture#pwd=hj42"])
        self.assertEqual(rows[0]["name"], "Sample S01E09")
        self.assertEqual(len(calls), 2)
        self.assertIn("/index.php/vod/detail/id/9.html", calls[1])
        self.assertNotIn("/index.php/vod/detail/id/11.html", calls)
        self.assertFalse(any("pan.quark.cn" in call for call in calls))
        self.assertFalse(report["partial"])

    def test_hj_detail_falls_back_to_standard_panwebshare_markup(self):
        node = self.node("panwebshare_hj", path="/index.php/vod/search.html",
                         query_param="wd")
        spider = PanWebShareHJSpider()
        spider.init(node, 9999999999)
        html = ('<title>Sample S01E01</title><div class="module-row-title">'
                '<h4>Sample S01E01 4K</h4><a href="https://pan.quark.cn/s/fallback123">share</a>'
                '</div>')
        with patch.object(spider, "request", return_value=html) as request:
            rows = spider._detail("/index.php/vod/detail/id/9.html")
        self.assertTrue(rows)
        self.assertTrue(all(row["vod_id"] == "/index.php/vod/detail/id/9.html" for row in rows))
        self.assertTrue(any("https://pan.quark.cn/s/fallback123" in row["vod_play_url"]
                            for row in rows))
        request.assert_called_once()

    def test_hj_search_falls_back_when_family_selector_is_absent(self):
        node = self.node("panwebshare_hj", path="/index.php/vod/search.html",
                         query_param="wd")
        spider = PanWebShareHJSpider()
        spider.init(node, 9999999999)
        html = '<a href="/index.php/vod/detail/id/9.html">Sample S01E01</a>'
        with patch.object(spider, "request", return_value=html):
            page = spider.searchContent("Sample", False, "1")
        self.assertEqual(page.rows, [{"vod_id": "/index.php/vod/detail/id/9.html",
                                     "vod_name": "Sample S01E01"}])

    def test_spider_emits_first_page_detail_before_requesting_next_page(self):
        node = self.node("panwebshare", path="/index.php/vod/search.html",
                         query_param="wd")
        calls = []
        def request(url, timeout, *, public=False):
            self.assertTrue(public)
            calls.append(url)
            if "page=2" in url:
                raise TimeoutError("synthetic later-page timeout")
            if "/detail/" in url:
                return ('<div class="module-row-title"><h4>Sample S01E01</h4>'
                        '<a href="https://pan.quark.cn/s/firstpage123">share</a></div>')
            return ('<a href="/index.php/vod/detail/id/9.html">Sample S01E01</a>'
                    '<a rel="next" href="/index.php/vod/search.html?wd=Sample&amp;page=2">下一页</a>')
        with patch.object(search_runtime, "_http_request", side_effect=request):
            rows, report = matrix._fetch_provider(node, "Sample", 4, 3)
        self.assertEqual([row["share_url"] for row in rows],
                         ["https://pan.quark.cn/s/firstpage123"])
        self.assertEqual(len(calls), 3)
        self.assertTrue(any("page=2" in url for url in calls))
        self.assertTrue(report["partial"])
        self.assertEqual(report["pages"], 1)

    def test_xml_spider_extracts_nested_play_urls_and_rejects_entities(self):
        spider = CmsXmlSpider()
        spider.init(self.node("cms_xml"), 9999999999)
        xml = (
            '<rss><list pagecount="1"><video><id>1</id><name>Series S01E01</name>'
            '<dl><dd flag="quark">E1$https://pan.quark.cn/s/xmlshare</dd></dl>'
            '</video></list></rss>')
        with patch.object(spider, "request", return_value=xml):
            rows = spider.detailContent(["1"])
        self.assertIn("https://pan.quark.cn/s/xmlshare", rows[0]["vod_play_url"])
        with patch.object(spider, "request", return_value='<!DOCTYPE rss [<!ENTITY x "boom">]><rss><list/></rss>'):
            with self.assertRaises(ValueError):
                spider.searchContent("Series", False, "1")
        with patch.object(spider, "request", return_value='<html>not XML feed</html>'):
            with self.assertRaises(Exception):
                spider.searchContent("Series", False, "1")
        with patch.object(spider, "request", return_value=(
                '<rss partial="true"><list pagecount="1"><video><id>1</id>'
                '<name>Series</name></video></list></rss>')):
            page = spider.searchContent("Series", False, "1")
        self.assertTrue(page.partial)

    def test_xml_home_and_category_lifecycle(self):
        spider = CmsXmlSpider()
        spider.init(self.node("cms_xml"), 9999999999)
        calls = []

        def response(path, params=None):
            calls.append(dict(params or {}))
            if params and params.get("ac") == "list" and "t" not in params:
                return '<rss><class><ty id="1">电影</ty></class></rss>'
            return '<rss><list pagecount="2"><video><id>1</id><name>Sample</name></video></list></rss>'

        with patch.object(spider, "request", side_effect=response):
            home = spider.homeContent()
            page = spider.categoryContent("1", "2")
        self.assertEqual(home.classes, [{"id": "1", "name": "电影"}])
        self.assertEqual(page.rows[0]["vod_name"], "Sample")
        self.assertEqual(calls[1], {"ac": "list", "t": "1", "pg": "2"})

    def test_cross_origin_panwebshare_detail_id_is_rejected(self):
        spider = self.node("panwebshare")
        adapter = PanWebShareSpider()
        adapter.init(spider, 9999999999)
        with self.assertRaises(ValueError):
            adapter._detail("https://other.example.invalid/detail/1")

    def test_redirect_and_detail_throttle_are_partial_and_keep_completed_candidates(self):
        def redirect_request(url, timeout, *, public=False):
            self.assertTrue(public)
            raise matrix.ProviderRateLimited("redirect", http_status=302, redirect=True)

        with patch.object(search_runtime, "_http_request", side_effect=redirect_request):
            rows, report = matrix._fetch_provider(self.node(), "Series", 10, 1)
        self.assertEqual(rows, [])
        self.assertEqual(report["http_status"], 302)
        self.assertTrue(report["redirect"])
        self.assertTrue(report["partial"])

        pan_node = self.node("panwebshare")

        def throttled_detail(url, timeout, *, public=False):
            self.assertTrue(public)
            if "/detail/id/3." in url:
                raise matrix.ProviderRateLimited("rate limit", http_status=429)
            if "/detail/id/2." in url:
                return (
                    '<div class="module-row-title"><h4>Series S01E02</h4>'
                    '<a href="https://pan.quark.cn/s/valid">share</a></div>')
            return (
                '<a href="/index.php/vod/detail/id/2.html">Series</a>'
                '<a href="/index.php/vod/detail/id/3.html">Series</a>')

        with patch.object(search_runtime, "_http_request", side_effect=throttled_detail):
            rows, report = matrix._fetch_provider(pan_node, "Series", 10, 1)
        self.assertEqual([row["share_url"] for row in rows], [
            "https://pan.quark.cn/s/valid"])
        self.assertTrue(report["partial"])
        self.assertGreater(report["errors"], 0)
        self.assertEqual(report["http_status"], 429)
        self.assertTrue(report["rate_limited"])

    def test_panwebshare_challenge_page_is_not_a_successful_empty_search(self):
        pan_node = self.node("panwebshare")
        with patch.object(search_runtime, "_http_request", return_value="安全验证，请稍后重试"):
            rows, report = matrix._fetch_provider(pan_node, "Series", 10, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertTrue(report["rate_limited"])

    def test_panwebshare_browse_challenges_with_valid_markup_never_enter_local_index(self):
        content = (
            '<a href="/index.php/vod/type/id/1.html">电影</a>'
            '<a href="/index.php/vod/detail/id/7.html">Synthetic Series</a>'
            '<a href="https://pan.quark.cn/s/syntheticChallenge">合成分享</a>')
        for factory, adapter in (
            (PanWebShareSpider, "panwebshare"),
            (PanWebShareHJSpider, "panwebshare_hj"),
        ):
            for marker in ('<div class="cf-chl-widget">challenge</div>', '<title>安全验证</title>'):
                for method, arguments in (("homeContent", ()), ("homeVideoContent", ()),
                                          ("categoryContent", ("1", 1))):
                    with self.subTest(adapter=adapter, marker=marker, method=method):
                        spider = factory()
                        spider.init(self.node(adapter), 9999999999)
                        with patch.object(search_runtime, "_http_request", return_value=marker + content) as request:
                            with self.assertRaises(matrix.ProviderRateLimited):
                                getattr(spider, method)(*arguments)
                        request.assert_called_once()
                        self.assertTrue(request.call_args.kwargs["public"])
                        with self.assertRaises(UnsupportedSpiderCapability):
                            spider.localSearch("Synthetic Series")

    def test_panwebshare_search_challenge_with_valid_card_stops_before_detail(self):
        response = (
            '<div class="cf-chl-widget">challenge</div>'
            '<a href="/index.php/vod/detail/id/7.html">Synthetic Series</a>'
            '<a rel="next" href="/index.php/vod/search.html?wd=Series&amp;page=2">下一页</a>')
        for adapter in ("panwebshare", "panwebshare_hj"):
            with self.subTest(adapter=adapter):
                with patch.object(search_runtime, "_http_request", return_value=response) as request:
                    rows, report = matrix._fetch_provider(self.node(adapter), "Series", 10, 3)
                self.assertEqual(rows, [])
                self.assertTrue(report["partial"])
                self.assertTrue(report["rate_limited"])
                self.assertEqual(report["details"], 0)
                request.assert_called_once()

    def test_panwebshare_detail_challenge_with_valid_share_never_returns_candidate(self):
        search_html = '<a href="/index.php/vod/detail/id/7.html">Synthetic Series</a>'
        challenged_detail = (
            '<div class="cf-chl-widget">challenge</div>'
            '<div class="module-row-title"><h4>Synthetic Series 4K</h4>'
            '<a href="https://pan.quark.cn/s/syntheticChallenge">合成分享</a></div>')
        for adapter in ("panwebshare", "panwebshare_hj"):
            with self.subTest(adapter=adapter):
                with patch.object(search_runtime, "_http_request", side_effect=[search_html, challenged_detail]) as request:
                    rows, report = matrix._fetch_provider(self.node(adapter), "Series", 10, 1)
                self.assertEqual(rows, [])
                self.assertTrue(report["partial"])
                self.assertTrue(report["rate_limited"])
                self.assertEqual(report["details"], 0)
                self.assertEqual(request.call_count, 2)

    def test_successful_empty_search_is_not_found_not_unavailable(self):
        node = self.node("cms_json")
        with patch.object(search_runtime, "_http_request", return_value=json.dumps({
                "pagecount": 1, "list": []})):
            rows, report = matrix._fetch_provider(node, "No match", 10, 1)
        self.assertEqual(rows, [])
        self.assertFalse(report["partial"])
        self.assertEqual(report["result_state"], "not_found")

    def test_request_exception_is_reported_as_unavailable(self):
        node = self.node("cms_json")
        with patch.object(search_runtime, "_http_request", side_effect=OSError("offline")):
            rows, report = matrix._fetch_provider(node, "Series", 10, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertEqual(report["result_state"], "unavailable")

    def test_dsl_html_adapter_runs_static_scoped_rules_and_bounded_pagination(self):
        from quark_vod.engine.search import spider_registry

        fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "spider"
        page1 = (fixture_dir / "dsl-search-page-1.html").read_text(encoding="utf-8")
        page2 = (fixture_dir / "dsl-search-page-2.html").read_text(encoding="utf-8")
        details = {
            "1": (fixture_dir / "dsl-detail-1.html").read_text(encoding="utf-8"),
            "2": (fixture_dir / "dsl-detail-2.html").read_text(encoding="utf-8"),
            "3": (fixture_dir / "dsl-detail-3.html").read_text(encoding="utf-8"),
        }
        registry = spider_registry.audit_registry([self.dsl_definition()])
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            calls.append(url)
            parsed = urlsplit(url)
            self.assertEqual(parsed.netloc, "spider.example.invalid")
            if parsed.path == "/prefix/search":
                query = parse_qs(parsed.query)
                self.assertEqual(query.get("wd"), ["爱你 & me"])
                return page1 if query.get("page") == ["1"] else page2
            if parsed.path.startswith("/prefix/detail/"):
                return details[parsed.path.rsplit("/", 1)[-1]]
            self.fail("DSL adapter requested a path outside its reviewed templates")

        with patch.object(spider_registry, "REGISTRY", registry):
            node = self.node("dsl_html", base="https://spider.example.invalid/prefix",
                             spider_rule="fixture_cards", spider_rule_version=1)
            with patch.object(search_runtime, "_http_request", side_effect=fake_request):
                rows, report = matrix._fetch_provider(node, "爱你 & me", 10, 3)

        self.assertFalse(report["partial"])
        self.assertEqual(report["result_state"], "found")
        self.assertEqual(report["pages"], 2)
        self.assertEqual(report["details"], 3)
        self.assertEqual({row["share_url"] for row in rows}, {
            "https://pan.quark.cn/s/dslfixture1",
            "https://pan.quark.cn/s/dslfixture3",
        })
        self.assertTrue(any("/prefix/search?wd=%E7%88%B1%E4%BD%A0%20%26%20me&page=1" in url
                            for url in calls))
        self.assertTrue(any("/prefix/search?wd=%E7%88%B1%E4%BD%A0%20%26%20me&page=2" in url
                            for url in calls))
        self.assertFalse(any("pan.quark.cn" in url for url in calls))

    def test_dsl_html_detail_id_mismatch_is_partial_and_candidate_is_rejected(self):
        from quark_vod.engine.search import spider_registry

        registry = spider_registry.audit_registry([self.dsl_definition()])
        wrong_detail = (
            '<main class="detail"><div class="record"><span class="item-id">999</span>'
            '<h4 class="title">Wrong result</h4>'
            '<a class="share" href="https://pan.quark.cn/s/wrong-id">share</a></div></main>')

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            if "/search?" in url:
                return '<li class="card"><a class="title" data-id="1">Sample</a></li>'
            return wrong_detail

        with patch.object(spider_registry, "REGISTRY", registry):
            node = self.node("dsl_html", spider_rule="fixture_cards", spider_rule_version=1)
            spider = DslHtmlSpider()
            spider.init(node, 9999999999)
            with self.assertRaises(ValueError):
                spider._detail("../outside")
            with patch.object(search_runtime, "_http_request", side_effect=fake_request):
                rows, report = matrix._fetch_provider(node, "Sample", 4, 1)

        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertEqual(report["result_state"], "partial")

    def test_dsl_adapter_enforces_deadline_and_same_origin_boundary(self):
        from quark_vod.engine.search import spider_registry

        registry = spider_registry.audit_registry([self.dsl_definition()])
        node = self.node("dsl_html", spider_rule="fixture_cards", spider_rule_version=1)

        with patch.object(spider_registry, "REGISTRY", registry):
            expired = DslHtmlSpider()
            expired.init(node, 0)
            with patch.object(search_runtime, "_http_request") as request:
                with self.assertRaises(TimeoutError):
                    expired.searchContent("Sample", False, 1)
                request.assert_not_called()

            spider = DslHtmlSpider()
            spider.init(node, 9999999999)
            with patch.object(search_runtime, "_http_request") as request:
                for target in (
                    "https://elsewhere.example.invalid/search",
                    "//elsewhere.example.invalid/search",
                ):
                    with self.subTest(target=target):
                        with self.assertRaisesRegex(ValueError, "outside configured origin"):
                            spider.request(target)
                with self.assertRaisesRegex(ValueError, "outside configured origin"):
                    spider.request(
                        "https://elsewhere.example.invalid/search",
                        method="POST", json_body={"wd": "Sample"},
                    )
                with self.assertRaises(ValueError):
                    spider.request("search", method="POST",
                                   json_body={"wd": "x" * 17_000})
                with self.assertRaises(ValueError):
                    spider.request("search", method="POST", json_body={"wd": "Sample"},
                                   headers={"Authorization": "Bearer fixture"})
                request.assert_not_called()

    def test_spider_network_boundary_never_requests_quark_share_origin(self):
        spider = CmsJsonSpider()
        spider.init(self.node("cms_json"), 9999999999)
        spider.base = "https://pan.quark.cn"

        with self.assertRaisesRegex(ValueError, "Quark share origin is forbidden"):
            matrix._http_request("https://pan.quark.cn/s/fixture", 1)
        with patch.object(search_runtime, "_http_request") as request:
            with self.assertRaisesRegex(ValueError, "Quark share origin is forbidden"):
                spider.request("/s/fixture")
            request.assert_not_called()

    def test_cms_json_static_rule_drives_search_pagination_and_details(self):
        fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "spider"
        pages = {
            1: (fixture_dir / "dsl-json-search-page-1.json").read_text(encoding="utf-8"),
            2: (fixture_dir / "dsl-json-search-page-2.json").read_text(encoding="utf-8"),
        }
        details = {
            "11": (fixture_dir / "dsl-json-detail-11.json").read_text(encoding="utf-8"),
            "12": (fixture_dir / "dsl-json-detail-12.json").read_text(encoding="utf-8"),
        }
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            calls.append(url)
            parsed = urlsplit(url)
            self.assertEqual(parsed.netloc, "spider.example.invalid")
            if parsed.path == "/prefix/json/search":
                page = int(parse_qs(parsed.query)["pg"][0])
                return pages[page]
            if parsed.path.startswith("/prefix/json/detail/"):
                return details[parsed.path.rsplit("/", 1)[-1]]
            self.fail("JSON rule requested a path outside its static templates")

        node = self.node("cms_json", base="https://spider.example.invalid/prefix",
                         spider_rule="fixture_json_cards", spider_rule_version=1)
        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(node, "Sample 2024", 10, 3)

        self.assertFalse(report["partial"])
        self.assertEqual(report["result_state"], "found")
        self.assertEqual(report["pages"], 2)
        self.assertEqual(report["details"], 2)
        self.assertEqual({row["share_url"] for row in rows}, {
            "https://pan.quark.cn/s/dsljson11",
            "https://pan.quark.cn/s/dsljson12",
        })
        self.assertFalse(any("pan.quark.cn" in url for url in calls))

    def test_cms_json_static_rule_uses_bounded_structured_post(self):
        node = self.node("cms_json", spider_rule="fixture_json_post_cards",
                         spider_rule_version=1)
        spider = CmsJsonSpider()
        spider.init(node, 9999999999)
        calls = []

        def fake_request(url, timeout, **kwargs):
            calls.append((url, kwargs))
            return json.dumps({"list": [{"id": "post-1", "name": "Sample"}],
                               "pagecount": 4})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            result = spider.searchContent("Sample", False, "2")

        self.assertEqual(result.rows[0]["vod_id"], "post-1")
        self.assertEqual(len(calls), 1)
        url, options = calls[0]
        self.assertEqual(url, "https://spider.example.invalid/json/post-search")
        self.assertEqual(options["method"], "POST")
        self.assertEqual(options["json_body"], {"wd": "Sample", "pg": "2"})
        self.assertEqual(options["headers"], {"Accept": "application/json"})
        self.assertFalse(any("pan.quark.cn" in call[0] for call in calls))

    def test_http_runtime_encodes_structured_post_without_network(self):
        observed = {}

        def handle(request):
            observed["method"] = request.method
            observed["body"] = json.loads(request.content.decode("utf-8"))
            observed["accept"] = request.headers.get("accept")
            observed["content_type"] = request.headers.get("content-type")
            return httpx.Response(200, content=b"ok")

        client = httpx.Client(transport=httpx.MockTransport(handle), trust_env=False)
        with patch.object(search_runtime, "_clients", {
                ("https", "spider.example.invalid"): client}):
            result = matrix._http_request(
                "https://spider.example.invalid/search", 1,
                method="POST", json_body={"wd": "Sample", "pg": "2"},
                headers={"Accept": "application/json"},
            )
        client.close()
        self.assertEqual(result, "ok")
        self.assertEqual(observed, {
            "method": "POST",
            "body": {"wd": "Sample", "pg": "2"},
            "accept": "application/json",
            "content_type": "application/json",
        })

    def test_cms_json_rule_keeps_detail_id_alignment(self):
        search_page = '{"list":[{"id":"11","name":"Sample 2024"}],"pagecount":1}'
        wrong_detail = (
            '{"list":[{"id":"999","name":"Wrong item",'
            '"play_url":"Wrong$https://pan.quark.cn/s/wrong"}]}'
        )

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            if urlsplit(url).path.endswith("/json/search"):
                return search_page
            return wrong_detail

        node = self.node("cms_json", spider_rule="fixture_json_cards", spider_rule_version=1)
        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(node, "Sample 2024", 4, 1)
        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertEqual(report["result_state"], "partial")

    def test_cms_xml_static_rule_drives_search_pagination_and_details(self):
        fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "spider"
        pages = {
            1: (fixture_dir / "dsl-xml-search-page-1.xml").read_text(encoding="utf-8"),
            2: (fixture_dir / "dsl-xml-search-page-2.xml").read_text(encoding="utf-8"),
        }
        details = {
            "21": (fixture_dir / "dsl-xml-detail-21.xml").read_text(encoding="utf-8"),
            "22": (fixture_dir / "dsl-xml-detail-22.xml").read_text(encoding="utf-8"),
        }
        calls = []

        def fake_request(url, timeout, *, public=False):
            self.assertTrue(public)
            calls.append(url)
            parsed = urlsplit(url)
            self.assertEqual(parsed.netloc, "spider.example.invalid")
            if parsed.path == "/prefix/xml/search":
                page = int(parse_qs(parsed.query)["pg"][0])
                return pages[page]
            if parsed.path.startswith("/prefix/xml/detail/"):
                return details[parsed.path.rsplit("/", 1)[-1]]
            self.fail("XML rule requested a path outside its static templates")

        node = self.node("cms_xml", base="https://spider.example.invalid/prefix",
                         spider_rule="fixture_xml_cards", spider_rule_version=1)
        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(node, "Sample 2024", 10, 3)

        self.assertFalse(report["partial"])
        self.assertEqual(report["result_state"], "found")
        self.assertEqual(report["pages"], 2)
        self.assertEqual(report["details"], 2)
        self.assertEqual({row["share_url"] for row in rows}, {
            "https://pan.quark.cn/s/dslxml21",
            "https://pan.quark.cn/s/dslxml22",
        })
        self.assertFalse(any("pan.quark.cn" in url for url in calls))

    def test_static_document_rules_report_malformed_and_reject_cross_origin_before_http(self):
        configs = (
            ("cms_json", "fixture_json_cards", CmsJsonSpider, "not-json"),
            ("cms_xml", "fixture_xml_cards", CmsXmlSpider,
             '<!DOCTYPE rss [<!ENTITY x "unsafe">]><rss/>'),
        )
        for adapter, rule, spider_type, malformed in configs:
            with self.subTest(adapter=adapter):
                node = self.node(adapter, spider_rule=rule, spider_rule_version=1)
                with patch.object(search_runtime, "_http_request", return_value=malformed):
                    rows, report = matrix._fetch_provider(node, "Sample", 4, 1)
                self.assertTrue(report["partial"])
                self.assertEqual(report["result_state"], "unavailable")
                self.assertEqual(rows, [])

                expired = spider_type()
                expired.init(node, 0)
                with patch.object(search_runtime, "_http_request") as request:
                    with self.assertRaises(TimeoutError):
                        expired.searchContent("Sample", False, 1)
                    request.assert_not_called()

                live = spider_type()
                live.init(node, 9999999999)
                with patch.object(search_runtime, "_http_request") as request:
                    with self.assertRaisesRegex(ValueError, "outside configured origin"):
                        live.request("https://elsewhere.example.invalid/search")
                    request.assert_not_called()

    def test_static_document_rules_preserve_partial_markers_and_reject_wrong_detail_ids(self):
        cases = (
            (
                "cms_json", "fixture_json_cards", CmsJsonSpider,
                '{"list":[],"pagecount":1,"partial":true}',
                '{"list":[{"id":"11","name":"Sample 2024"}],"pagecount":1}',
                '{"list":[{"id":"wrong","name":"Wrong",'
                '"play_url":"Wrong$https://pan.quark.cn/s/wrong"}]}',
                "/json/search", "/json/detail/11",
            ),
            (
                "cms_xml", "fixture_xml_cards", CmsXmlSpider,
                '<rss><list pagecount="1" partial="true"/></rss>',
                '<rss><list pagecount="1" partial="false"><video><id>21</id>'
                '<name>Sample 2024</name></video></list></rss>',
                '<rss><list><video><id>wrong</id><name>Wrong</name>'
                '<dl>Wrong$https://pan.quark.cn/s/wrong</dl></video></list></rss>',
                "/xml/search", "/xml/detail/21",
            ),
        )
        for adapter, rule, spider_type, partial_body, search_body, detail_body, search_path, detail_path in cases:
            with self.subTest(adapter=adapter):
                node = self.node(adapter, spider_rule=rule, spider_rule_version=1)
                spider = spider_type()
                spider.init(node, 9999999999)
                with patch.object(search_runtime, "_http_request", return_value=partial_body):
                    partial = spider.searchContent("Sample 2024", False, 1)
                self.assertTrue(partial.partial)

                def wrong_detail(url, timeout, *, public=False):
                    self.assertTrue(public)
                    return search_body if urlsplit(url).path == search_path else detail_body

                with patch.object(search_runtime, "_http_request", side_effect=wrong_detail):
                    rows, report = matrix._fetch_provider(node, "Sample 2024", 4, 1)
                self.assertEqual(rows, [])
                self.assertTrue(report["partial"])
                self.assertEqual(report["result_state"], "partial")

if __name__ == "__main__":
    unittest.main()
