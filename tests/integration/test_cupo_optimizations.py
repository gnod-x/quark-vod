"""Offline regressions for Quark parsing, Spider routing, health and discovery.

All responses and clocks are synthetic. The socket guards make an accidental
network call fail immediately, including DNS and urllib/httpx connections.
"""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, urlsplit
import xml.etree.ElementTree as ET

import httpx


BOOT = tempfile.TemporaryDirectory(prefix="cupo-offline-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps/server/src"))
from quark_vod.infrastructure.drives.catalogue import canonical_share
from quark_vod.engine.search import search_runtime
from quark_vod.engine.search import panshare_matrix as matrix, search_plugins as plugins
from quark_vod.engine.search import search_providers as providers, search_spiders as spiders
from quark_vod.application.cinema import catalog as portal


ORIGIN = "https://fixture.example.invalid"
SHARE = "https://pan.quark.cn/s/abc123"
DETAIL = "/voddetail/7.html"


def node(adapter="panwebshare", **values):
    return {"id": "fixture", "key": "fixture", "provider": "spider",
            "spider": adapter, "base": ORIGIN,
            "path": "/index.php/vod/search.html", "query_param": "wd",
            "timeout": 4, **values}


def http_error(status):
    request = httpx.Request("GET", ORIGIN + "/private-fixture")
    return httpx.HTTPStatusError("synthetic-private-upstream-text",
                                request=request,
                                response=httpx.Response(status, request=request))


def card(title="合成作品", identifier=7, container="div", css="module-card-item"):
    path = f"/voddetail/{identifier}.html"
    return (
        f'<{container} class="{css}"><div class="module-card-item-poster">'
        f'<a href="{path}"><img src="poster.jpg"><span>更新至99集</span></a>'
        '</div><div class="module-card-item-title">'
        f'<a href="{path}"><span>{title}</span></a></div></{container}>'
    )


class OfflineTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "socket.getaddrinfo", "socket.create_connection"):
            stack.enter_context(patch(target, side_effect=AssertionError("offline fixture only")))
        spiders._clear_search_path_memory()
        self.addCleanup(spiders._clear_search_path_memory)
        with matrix._health_lock:
            matrix._health.clear()
        portal._clear_trending_cache()
        self.addCleanup(portal._clear_trending_cache)
        self.assertIsNone(portal._TRENDING_INFLIGHT)


class QuarkParserTests(OfflineTests):
    def test_chinese_delimiters_before_adjacent_password(self):
        for value in (SHARE + "，提取码：aB12", "【" + SHARE + "】提取码：aB12"):
            with self.subTest(value=value):
                self.assertEqual(matrix.extract_quark_links_and_pwd(value), [SHARE + "#pwd=aB12"])

    def test_text_pwd_requires_identifier_boundary_and_separator(self):
        for suffix in ("pwdtest", "mypwd:aB12", "mypwd:[SECRET]", "_pwd:aB12", "1pwd:aB12"):
            with self.subTest(suffix=suffix):
                self.assertEqual(matrix.extract_quark_links_and_pwd(SHARE + " " + suffix), [SHARE])
        for suffix in ("pwd:aB12", "PWD：aB12", "pwd=aB12", "pwd aB12", "pwd\taB12"):
            with self.subTest(suffix=suffix):
                self.assertEqual(matrix.extract_quark_links_and_pwd(SHARE + " " + suffix),
                                 [SHARE + "#pwd=aB12"])

    def test_escaped_prefix_password_and_delimiters(self):
        for scheme in ("http", "https", "HTTPS"):
            for suffix in ("}", "]", "\\", "。", "，", "；", "】", "》", "」", "』"):
                for password in ("", "?pwd=aB12"):
                    with self.subTest(scheme=scheme, suffix=suffix, password=bool(password)):
                        value = scheme + r":\/\/pan.quark.cn\/s\/abc123" + password + suffix
                        expected = SHARE + ("#pwd=aB12" if password else "")
                        self.assertEqual(matrix.extract_quark_links_and_pwd(value), [expected])

    def test_delayed_code_and_data_attributes(self):
        for suffix in (' <span>稍后显示</span> 提取码：aB12',
                       '" data-pwd="aB12">复制</a>',
                       "' data-code='aB12'>复制</a>",
                       " " + "合成说明 " * 10 + "访问码 aB12"):
            with self.subTest(suffix=suffix):
                self.assertEqual(matrix.extract_quark_links_and_pwd(SHARE + suffix),
                                 [SHARE + "#pwd=aB12"])
        self.assertEqual(matrix.extract_quark_links_and_pwd(SHARE + " " * 121 + "提取码 aB12"), [SHARE])

    def test_next_url_bounds_password_window(self):
        for other in ("https://pan.baidu.com/s/other", "http://drive.uc.cn/s/other",
                      "HTTPS://other.invalid/file", "https://pan.quark.cn/s/next123"):
            with self.subTest(other=other):
                links = matrix.extract_quark_links_and_pwd(SHARE + " " + other + " 提取码：zZ99")
                self.assertEqual(links[0], SHARE)
                if "pan.quark.cn" in other:
                    self.assertEqual(links[1], other + "#pwd=zZ99")

    def test_rejects_extra_paths_domains_ports_credentials_and_parameters(self):
        invalid = (
            SHARE + "/extra", SHARE + r"\/extra", SHARE + ".evil", SHARE + "%2Fextra",
            SHARE + "/", SHARE + "?pwd=1234&other=x", SHARE + "?other=x",
            SHARE + "?pwd=12345", SHARE + "#other=1234", SHARE + "#pwd=12345",
            SHARE + "?pwd=1234#pwd=5678", "https://pan.quark.cn:443/s/abc123",
            "https://user@pan.quark.cn/s/abc123", "https://pan.quark.cn.evil.invalid/s/abc123",
            "https://pan.quark.cn/s/abc-123", "https://pan.quark.cn/s/abc_123",
            "https://pan.quark.cn/s/abc123\\/extra",
            r"https:\/\/pan.quark.cn\/s\/abc123\/extra",
            r"https:\/\/pan.quark.cn\/s\/abc123?pwd=aB12\/extra",
        )
        for value in invalid:
            with self.subTest(value=value):
                self.assertEqual(canonical_share(value), "")
                self.assertEqual(matrix.extract_quark_links_and_pwd(value), [])

    def test_duplicate_links_prefer_password(self):
        self.assertEqual(matrix.extract_quark_links_and_pwd(
            SHARE + "\n" + SHARE + "?pwd=aB12\n" + SHARE), [SHARE + "#pwd=aB12"])


class HtmlSpiderTests(OfflineTests):
    def test_video_rows_parse_once_for_each_card_type_and_page_fallback(self):
        from quark_vod.engine.search import spider_dsl

        bodies = [card(container=tag, css=css) for tag, css in (
            ("div", "module-card-item"), ("div", "module-search-item"), ("li", "vodlist_item"))]
        bodies.extend((f'<a href="{DETAIL}">合成作品</a>', "<p>无搜索结果</p>"))
        for body in bodies:
            with self.subTest(body=body), patch.object(
                    spider_dsl, "_parse_html_document", wraps=spider_dsl._parse_html_document) as parse:
                rows = spiders._pan_video_rows(body)
            parse.assert_called_once_with(body)
            self.assertEqual(rows, [{"vod_id": DETAIL, "vod_name": "合成作品"}] if "href" in body else [])

    def test_video_rows_prefer_visible_title_and_keep_image_title_fallback(self):
        for container in ("", '<div class="module-card-item">'):
            for content, expected in (("真实片名", "真实片名"), ("<img>", "点击查看详情")):
                body = container + f'<a href="{DETAIL}" title="点击查看详情">{content}</a>'
                if container:
                    body += "</div>"
                with self.subTest(container=bool(container), content=content):
                    self.assertEqual(spiders._pan_video_rows(body), [{"vod_id": DETAIL, "vod_name": expected}])

    def adapter(self, cls=spiders.PanWebShareHJSpider):
        adapter = cls()
        adapter.init(node(), matrix.time.monotonic() + 30)
        return adapter

    def test_nested_hj_rows_extract_all_supported_attributes_and_text_once(self):
        body = (
            '<div class="hj-download-row"><div><h4>合成作品 <span>4K</span></h4></div>'
            f'<div><a href="{SHARE}">复制</a><div data-clipboard-text="{SHARE}">'
            f'<button data-url="{SHARE}" data-href="{SHARE}">复制</button>'
            f'<input value="{SHARE}"></div>{SHARE}</div></div>'
            '<div class="hj-download-row"><div><h4>其他版本</h4></div><div>'
            '<button data-clipboard-text="https://pan.quark.cn/s/clip123"></button>'
            '<button data-url="https://pan.quark.cn/s/url123"></button>'
            '<button data-href="https://pan.quark.cn/s/href123"></button>'
            '<input value="https://pan.quark.cn/s/input123">'
            'https://pan.quark.cn/s/text123</div></div>'
        )
        adapter = self.adapter()
        with patch.object(adapter, "request", return_value=body) as request:
            rows = adapter._detail(DETAIL)
        request.assert_called_once_with(DETAIL)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[0]["vod_name"], "合成作品 4K")
        self.assertEqual(rows[0]["vod_play_url"], "合成作品 4K$" + SHARE)
        self.assertEqual(len({row["vod_play_url"].split("$", 1)[1] for row in rows}), 6)
        self.assertTrue(all(row["vod_id"] == DETAIL for row in rows))

    def test_hj_standard_fallback_reuses_body_with_one_get(self):
        for body in (
            '<div class="hj-download-row"><div><h4>无链接</h4></div></div>'
            f'<div class="module-row-title"><h4>标准版本</h4><a href="{SHARE}">分享</a></div>',
            '<div class="hj-download-row"><h4>无链接</h4></div>',
        ):
            adapter = self.adapter()
            with self.subTest(has_share=SHARE in body), \
                    patch.object(adapter, "request", return_value=body) as request, \
                    patch.object(spiders.PanWebShareSpider, "_standard_detail",
                                 wraps=adapter._standard_detail) as standard:
                rows = adapter._detail(DETAIL)
            request.assert_called_once_with(DETAIL)
            standard.assert_called_once_with(DETAIL, body)
            self.assertEqual(len(rows), int(SHARE in body))

    def test_challenge_precedes_hj_extraction_and_standard_fallback(self):
        adapter = self.adapter()
        with patch.object(adapter, "request", return_value='<div>cf-chl-test</div>' + card()), \
                patch.object(adapter, "_standard_detail") as standard, \
                patch("quark_vod.engine.search.spider_dsl.select_html_nodes") as select:
            with self.assertRaises(matrix.ProviderRateLimited):
                adapter._detail(DETAIL)
        standard.assert_not_called()
        select.assert_not_called()

    def test_nested_cards_after_navigation_use_real_title(self):
        navigation = "".join(f'<a href="/nav/{i}">导航{i}</a>' for i in range(240))
        for cls in (spiders.PanWebShareSpider, spiders.PanWebShareHJSpider):
            adapter = self.adapter(cls)
            with self.subTest(adapter=cls.__name__), patch.object(
                    adapter, "request", return_value=navigation + card()):
                page = adapter.searchContent("合成作品", False, "1")
                self.assertEqual(page.rows, [{"vod_id": DETAIL, "vod_name": "合成作品"}])

    def test_search_and_list_card_title_fallbacks(self):
        for tag, css, heading in (("div", "module-search-item", "h4"),
                                  ("li", "vodlist_item", "h3")):
            body = (f'<{tag} class="{css}"><div><a href="{DETAIL}"><img></a></div>'
                    f'<{heading}><a href="{DETAIL}">真实标题</a></{heading}></{tag}>')
            self.assertEqual(spiders._pan_video_rows(body), [{"vod_id": DETAIL, "vod_name": "真实标题"}])
        self.assertEqual(spiders._pan_video_rows(
            f'<li class="vodlist_item"><div><a href="{DETAIL}" title="属性标题"><img></a></div></li>'),
            [{"vod_id": DETAIL, "vod_name": "属性标题"}])
        self.assertEqual(spiders._pan_video_rows(f'<a href="{DETAIL}">全页回退</a>'),
                         [{"vod_id": DETAIL, "vod_name": "全页回退"}])


class SearchRouteTests(OfflineTests):
    def search(self, handle, keyword="首个关键词", **values):
        with patch.object(search_runtime, "_http_request", side_effect=handle):
            return spiders.fetch_spider(node(**values), keyword, 10, 1)

    def test_specs_deduplicate_and_keep_configured_path_first(self):
        adapter = spiders.PanWebShareSpider()
        adapter.init(node(path="/custom"), matrix.time.monotonic() + 30)
        specs = spiders._search_path_candidates(adapter)
        self.assertEqual(specs[0], ("query", "/custom"))
        self.assertEqual(len(specs), 5)
        adapter.path = "/index.php/vod/search.html"
        self.assertEqual(len(spiders._search_path_candidates(adapter)), 4)

    def test_fallback_and_memory_render_new_keywords_for_both_adapters(self):
        for adapter in ("panwebshare", "panwebshare_hj"):
            for kind, template in (("query", "/vodsearch/-------------.html"),
                                   ("path_wd", "/index.php/vod/search/wd/{keyword}.html")):
                with self.subTest(adapter=adapter, kind=kind):
                    spiders._clear_search_path_memory()
                    calls = []
                    keyword = "首个 / 关键词"

                    def handle(url, *args, **kwargs):
                        calls.append(url)
                        if urlsplit(url).path == DETAIL:
                            return SHARE
                        expected = template.format(keyword=quote(active[0], safe=""))
                        if urlsplit(url).path == expected:
                            if kind == "path_wd":
                                self.assertEqual(urlsplit(url).query, "")
                            else:
                                self.assertEqual(parse_qs(urlsplit(url).query), {"wd": [active[0]]})
                            return card(active[0])
                        raise http_error(410 if len(calls) % 2 else 404)

                    active = [keyword]
                    rows, report = self.search(handle, keyword, spider=adapter)
                    self.assertEqual(report["errors"], 0)
                    self.assertEqual(len(rows), 1)
                    expected_attempts = 2 if kind == "query" else 3
                    self.assertEqual(len(calls), expected_attempts + 1)
                    key = (ORIGIN, adapter, "/index.php/vod/search.html", "wd")
                    self.assertEqual(spiders._get_search_path(key), (kind, template))
                    calls.clear()
                    active[0] = "下部 / 新片"
                    rows, report = self.search(handle, active[0], spider=adapter)
                    self.assertEqual(report["errors"], 0)
                    self.assertEqual(rows[0]["name"], active[0])
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(urlsplit(calls[0]).path,
                                     template.format(keyword=quote(active[0], safe="")))

    def test_remembered_404_is_forgotten_and_reprobed(self):
        key = (ORIGIN, "panwebshare", "/index.php/vod/search.html", "wd")
        spiders._remember_search_path(key, ("query", "/search.html"))
        calls = []

        def handle(url, *args, **kwargs):
            calls.append(urlsplit(url).path)
            if calls[-1] == "/search.html":
                raise http_error(404)
            if calls[-1] == DETAIL:
                return SHARE
            self.assertFalse(spiders._get_search_path(key))
            return card()

        rows, report = self.search(handle)
        self.assertEqual(report["errors"], 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(calls, ["/search.html", "/index.php/vod/search.html", DETAIL])
        self.assertEqual(spiders._get_search_path(key), ("query", "/index.php/vod/search.html"))

    def test_200_empty_is_one_page_one_request_and_preserves_memory(self):
        key = (ORIGIN, "panwebshare", "/index.php/vod/search.html", "wd")
        for remembered in (None, ("query", "/search.html")):
            spiders._clear_search_path_memory()
            if remembered:
                spiders._remember_search_path(key, remembered)
            request = Mock(return_value="<html>没有匹配结果</html>")
            rows, report = self.search(request)
            self.assertEqual(rows, [])
            self.assertEqual(report["pages"], 1)
            self.assertEqual(report["errors"], 0)
            self.assertFalse(report["partial"])
            request.assert_called_once()
            self.assertEqual(spiders._get_search_path(key), remembered or "")

    def test_all_paths_404_or_410_keep_original_status(self):
        for status in (404, 410):
            request = Mock(side_effect=http_error(status))
            rows, report = self.search(request)
            self.assertEqual(rows, [])
            self.assertEqual(request.call_count, 4)
            self.assertEqual(report["http_status"], status)
            self.assertEqual(report["error_class"], "http_404")

    def test_other_failures_and_challenge_never_try_second_path(self):
        cases = [(http_error(403), "http_403"), (http_error(429), "rate_limited"),
                 (http_error(302), "redirect"), (TimeoutError("private"), "timeout"),
                 (socket.gaierror("private"), "dns_error"), (ssl.SSLError("private"), "tls_error"),
                 (httpx.ConnectError("private"), "connect_error"),
                 (ValueError("private"), "parse_error")]
        for exc, expected in cases:
            with self.subTest(expected=expected):
                request = Mock(side_effect=exc)
                _, report = self.search(request)
                request.assert_called_once()
                self.assertEqual(report["error_class"], expected)
        request = Mock(return_value="<html>cf-chl-test</html>")
        _, report = self.search(request)
        request.assert_called_once()
        self.assertEqual(report["error_class"], "challenge")

    def test_deadline_is_checked_before_each_fallback(self):
        clock = [100.0]

        def fail(*args, **kwargs):
            clock[0] += 20
            raise http_error(404)

        request = Mock(side_effect=fail)
        with patch.object(matrix.time, "monotonic", side_effect=lambda: clock[0]):
            _, report = self.search(request)
        request.assert_called_once()
        self.assertEqual(report["error_class"], "timeout")

    def test_direct_adapter_and_disabled_fetch_are_single_request(self):
        for cls in (spiders.PanWebShareSpider, spiders.PanWebShareHJSpider):
            adapter = cls()
            adapter.init(node(), matrix.time.monotonic() + 30)
            self.assertFalse(adapter._allow_path_fallback)
            with patch.object(search_runtime, "_http_request", side_effect=http_error(404)) as request:
                with self.assertRaises(httpx.HTTPStatusError):
                    adapter.searchContent("合成作品", False, "1")
            request.assert_called_once()
        for fetch in (spiders.fetch_spider, matrix._fetch_provider):
            with patch.object(search_runtime, "_http_request", side_effect=http_error(404)) as request:
                _, report = fetch(node(_allow_path_fallback=False), "合成作品", 10, 1)
            request.assert_called_once()
            self.assertEqual(report["error_class"], "http_404")

    def test_canary_404_stays_single_request_zero_retry(self):
        spec = importlib.util.spec_from_file_location("cupo_canary", ROOT / "tools/spider_canary.py")
        canary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(canary)
        for adapter in ("panwebshare", "panwebshare_hj"):
            calls = []

            def handle(request):
                calls.append(request)
                return httpx.Response(404)

            catalog = {"version": 1, "nodes": [{"id": "fixture", "provider": "spider",
                       "spider": adapter, "base": ORIGIN, "enabled": False}]}
            report = canary.run_canary(catalog, ["fixture"], "合成作品", "fixture-v1",
                                       transport=httpx.MockTransport(handle))["sites"][0]
            self.assertEqual(len(calls), 1)
            self.assertEqual(report["policy"]["retries"], 0)
            self.assertEqual(report["search"]["http_status"], 404)
            self.assertFalse(report["detail_attempted"])

    def test_memory_ttl_lru_and_configuration_isolation(self):
        key = (ORIGIN, "panwebshare", "/custom", "q")
        spec = ("query", "/search.html")
        with patch.object(matrix.time, "monotonic", return_value=100):
            spiders._remember_search_path(key, spec)
        with patch.object(matrix.time, "monotonic", return_value=100 + 21601):
            self.assertFalse(spiders._get_search_path(key))
        with patch.object(spiders, "_SEARCH_PATH_MEMORY_MAX", 2):
            for index in range(3):
                spiders._remember_search_path((*key, index), spec)
            self.assertEqual(len(spiders._SEARCH_PATH_MEMORY), 2)
            self.assertFalse(spiders._get_search_path((*key, 0)))
        adapter = spiders.PanWebShareSpider()
        adapter.init(node(path="/custom", query_param="q"), matrix.time.monotonic() + 10)
        self.assertEqual(spiders._memory_key(node(), adapter), key)


class ErrorAndHealthTests(OfflineTests):
    def test_error_classes_and_cyclic_causes(self):
        cases = [(matrix.ProviderRateLimited("private", http_status=200), 200, "challenge"),
                 (None, 429, "rate_limited"), (None, 302, "redirect"),
                 (None, 404, "http_404"), (None, 410, "http_404"),
                 (None, 403, "http_403"), (None, 503, "http_5xx"),
                 (ssl.SSLError("private"), 0, "tls_error"),
                 (socket.gaierror("private"), 0, "dns_error"),
                 (httpx.ConnectError("private"), 0, "connect_error"),
                 (ConnectionError("private"), 0, "connect_error"),
                 (TimeoutError("private"), 0, "timeout"),
                 (httpx.ReadTimeout("private"), 0, "timeout"),
                 (ET.ParseError("private"), 0, "parse_error"),
                 (ValueError("private"), 0, "parse_error"),
                 (json.JSONDecodeError("private", "", 0), 0, "parse_error")]
        for exc, status, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(matrix._error_class(exc, status), expected)
                if exc is not None and not status:
                    outer = RuntimeError("synthetic-private-upstream-text")
                    outer.__cause__ = exc
                    exc.__context__ = outer
                    self.assertEqual(matrix._error_class(outer), expected)
        first, second = RuntimeError("first"), RuntimeError("second")
        first.__cause__ = second
        second.__cause__ = first
        self.assertEqual(matrix._error_class(first), "unknown")

    def test_provider_safe_reports_preserve_classes_without_upstream_text(self):
        cases = [(http_error(404), "http_404"), (http_error(403), "http_403"),
                 (http_error(503), "http_5xx"), (http_error(429), "rate_limited"),
                 (http_error(302), "redirect"),
                 (matrix.ProviderRateLimited("synthetic-private-upstream-text", http_status=200), "challenge"),
                 (ssl.SSLError("synthetic-private-upstream-text"), "tls_error"),
                 (socket.gaierror("synthetic-private-upstream-text"), "dns_error"),
                 (httpx.ConnectError("synthetic-private-upstream-text"), "connect_error"),
                 (TimeoutError("synthetic-private-upstream-text"), "timeout"),
                 (ET.ParseError("synthetic-private-upstream-text"), "parse_error")]
        for provider in ("json", "tg_web", "spider", "pansou", "fongmi"):
            for exc, expected in cases:
                with self.subTest(provider=provider, expected=expected), ExitStack() as stack:
                    stack.enter_context(patch.object(matrix, "_fetch_html", side_effect=exc))
                    stack.enter_context(patch.object(search_runtime, "_http_request", side_effect=exc))
                    _, report = matrix._fetch_provider(node(provider=provider, channels=["fixture"]), "合成作品", 2, 1)
                self.assertEqual(report["error_class"], expected)
                public = json.dumps(report)
                self.assertNotIn(ORIGIN, public)
                self.assertNotIn("synthetic-private-upstream-text", public)

    def test_detail_class_propagates_from_every_adapter(self):
        for cls in (spiders.PanWebShareSpider, spiders.PanWebShareHJSpider,
                    spiders.DslHtmlSpider, spiders.CmsJsonSpider):
            adapter = cls()
            spiders.Spider.init(adapter, node(), matrix.time.monotonic() + 30)
            is_rule = cls is spiders.CmsJsonSpider
            target = "_rule_detail_one" if is_rule else "_detail"
            identifier = "7" if cls in (spiders.DslHtmlSpider, spiders.CmsJsonSpider) else DETAIL
            with patch.object(adapter, target, side_effect=ssl.SSLError("private")):
                result = adapter._rule_details([identifier]) if is_rule else adapter.detailContent([identifier])
            self.assertEqual(result[1][0]["error_class"], "tls_error")
            with patch.dict(spiders._SPIDERS, fixture=lambda: adapter), \
                    patch.object(adapter, "init"), \
                    patch.object(adapter, "searchContent", return_value=spiders.SpiderPage(
                        [{"vod_id": identifier, "vod_name": "合成作品"}], page_count=1)), \
                    patch.object(adapter, "detailContent", return_value=result):
                _, report = spiders.fetch_spider(node("fixture"), "合成作品", 10, 1)
            self.assertEqual(report["error_class"], "tls_error")
            self.assertTrue(report["partial"])
        details = spiders._detail_result(["7"], ([], [{"error_class": "tls_error", "unsafe": "private"}]))
        self.assertEqual(details.errors[0], {"error_class": "tls_error"})

    def test_provider_legacy_flags_and_budget_priority(self):
        cases = [({"redirect": True, "http_status": 200}, "redirect"),
                 ({"http_status": 429}, "rate_limited"),
                 ({"rate_limited": True, "http_status": 200}, "challenge"),
                 ({"http_status": 404}, "http_404"),
                 ({"error_class": "tls_error"}, "tls_error"),
                 ({"error_class": "not-a-class", "http_status": 403}, "http_403")]
        for values, expected in cases:
            with patch.object(providers, "fetch_pansou", return_value=([], {"errors": 1, **values})):
                _, report = matrix._fetch_provider(node(provider="pansou"), "合成作品", 2, 1)
            self.assertEqual(report["error_class"], expected)
        with patch.object(matrix.time, "monotonic", return_value=100), \
                patch.object(providers, "fetch_pansou", return_value=([], {
                    "errors": 1, "error_class": "parse_error"})):
            _, report = matrix._fetch_provider(node(provider="pansou", _request_deadline=99), "合成作品", 2, 1)
        self.assertEqual(report["error_class"], "timeout")
        self.assertTrue(report["budget_exhausted"])

    def test_provider_exception_budget_exhaustion_overrides_error_class(self):
        for deadline, expected in ((99, "timeout"), (101, "parse_error")):
            with self.subTest(deadline=deadline), \
                    patch.object(matrix.time, "monotonic", return_value=100), \
                    patch.object(providers, "fetch_pansou", side_effect=ValueError("synthetic error")):
                items, report = matrix._fetch_provider(
                    node(provider="pansou", _request_deadline=deadline), "合成作品", 2, 1)
            self.assertEqual(items, [])
            self.assertEqual(report["error_class"], expected)
            self.assertEqual(report["budget_exhausted"], deadline < 100)
            self.assertEqual(report["error_type"], "SearchDeadline" if deadline < 100 else "ProviderError")
            if deadline < 100:
                self.assertTrue(report["partial"])

    def test_real_providers_local_truncation_never_opens_circuit(self):
        for provider in ("pansou", "spider", "fongmi"):
            current = node(provider=provider)
            rows = [{"vod_id": str(i), "vod_name": "合成作品",
                     "vod_play_url": f"https://pan.quark.cn/s/link{i}"} for i in range(181)]
            if provider == "pansou":
                body = {"items": [{"name": "合成作品", "share_url": row["vod_play_url"]} for row in rows]}
            else:
                body = {"list": rows[:3], "pagecount": 2}
            with self.subTest(provider=provider), ExitStack() as stack:
                stack.enter_context(patch.object(search_runtime, "_http_request", return_value=json.dumps(body)))
                if provider == "spider":
                    stack.enter_context(patch.object(spiders.PanWebShareSpider, "searchContent", return_value=
                        spiders.SpiderPage(rows[:3], page_count=2)))
                for _ in range(5):
                    self.assertTrue(matrix._admit_node(current))
                    items, report = matrix._fetch_provider(current, "合成作品", 1, 1)
                    self.assertGreater(len(items), 0)
                    self.assertTrue(report["truncated"])
                    self.assertTrue(report["partial"])
                    self.assertFalse(report["upstream_partial"])
                    self.assertEqual(report["errors"], 0)
                    matrix._record_node(current, report)
                health = next(row for row in matrix.node_health() if row["node"] == current["key"] and row["attempts"] == 5)
                self.assertEqual(health["state"], "CLOSED")
                self.assertEqual(health["consecutive_failures"], 0)
            matrix._health.clear()

    def test_upstream_partial_and_errors_still_open_after_three(self):
        for report in ({"partial": True}, {"errors": 1},
                       {"partial": True, "truncated": True, "upstream_partial": True}):
            matrix._health.clear()
            for _ in range(3):
                self.assertTrue(matrix._admit_node(node()))
                matrix._record_node(node(), {"candidates": 1, **report})
            self.assertEqual(matrix.node_health()[0]["state"], "OPEN")
        for provider in ("spider", "fongmi"):
            with self.subTest(provider=provider), ExitStack() as stack:
                stack.enter_context(patch.object(search_runtime, "_http_request", return_value=json.dumps({
                    "list": [{"vod_id": "7", "vod_name": "合成作品", "vod_play_url": SHARE}],
                    "pagecount": 1, "partial": True})))
                if provider == "spider":
                    stack.enter_context(patch.object(spiders.PanWebShareSpider, "searchContent", return_value=
                        spiders.SpiderPage([{"vod_id": "7", "vod_name": "合成作品", "vod_play_url": SHARE}],
                                           page_count=1, partial=True)))
                _, report = matrix._fetch_provider(node(provider=provider), "合成作品", 1, 1)
            self.assertTrue(report["upstream_partial"])

    def test_circuit_backoff_health_and_success_reset(self):
        clock = [1000.0]
        failed = {"errors": 1, "error_class": "timeout", "http_status": 0}
        with patch.object(matrix.time, "monotonic", side_effect=lambda: clock[0]):
            for _ in range(3):
                self.assertTrue(matrix._admit_node(node()))
                matrix._record_node(node(), failed)
            for strike, seconds in enumerate((300, 600, 1200, 1800, 1800), 1):
                health = matrix.node_health()[0]
                self.assertEqual(health["state"], "OPEN")
                self.assertEqual(health["open_strikes"], strike)
                self.assertEqual(health["cooldown_remaining_seconds"], seconds)
                self.assertEqual(health["last_error_class"], "timeout")
                self.assertEqual(health["error_class_counts"], {"timeout": strike + 2})
                self.assertFalse(matrix._admit_node(node()))
                clock[0] += seconds
                self.assertTrue(matrix._admit_node(node()))
                self.assertEqual(matrix.node_health()[0]["state"], "HALF_OPEN")
                self.assertFalse(matrix._admit_node(node()))
                if strike < 5:
                    matrix._record_node(node(), failed)
            matrix._record_node(node(), {"errors": 0, "candidates": 1})
            health = matrix.node_health()[0]
        self.assertEqual(health["state"], "CLOSED")
        self.assertEqual(health["open_strikes"], 0)
        self.assertEqual(health["consecutive_failures"], 0)
        self.assertEqual(health["last_error_class"], "")
        self.assertEqual(health["cooldown_remaining_seconds"], 0)

    def test_scheduler_timeout_report_has_safe_timeout_class(self):
        snapshot = plugins.snapshot_from_nodes([{
            "id": "fixture", "provider": "json", "base": ORIGIN, "enabled": True}])
        pending = Future()
        with patch.object(matrix, "_start_task", return_value=pending), \
                patch.object(matrix.db, "get_dead_sources_set", return_value=set()):
            report = matrix.PanshareMatrix.search_report("合成作品", snapshot=snapshot,
                use_cache=False, deadline_seconds=.01)
        self.assertEqual(report["nodes"][0]["error_class"], "timeout")


class DiscoveryCacheTests(OfflineTests):
    item = {"id": 7, "media_type": "movie", "title": "Synthetic Work",
            "release_date": "2026-01-01", "origin_country": ["US"]}

    def setUp(self):
        super().setUp()
        connection = Mock()
        connection.execute.return_value = []
        self.enterContext(patch.object(portal.db, "_conn", return_value=connection))
        self.enterContext(patch.object(portal.db, "watching_seasons", return_value=[]))
        self.library = self.enterContext(patch.object(portal, "check_in_library", return_value=False))

    def test_fresh_cache_avoids_tmdb_but_rechecks_library(self):
        with patch.object(portal.time, "monotonic", return_value=10000), \
                patch.object(portal, "_tmdb", return_value={"results": [self.item]}) as tmdb:
            first = portal.discovery()
            self.library.return_value = True
            second = portal.discovery()
        tmdb.assert_called_once_with("trending/all/day")
        self.assertFalse(first["trending"][0]["in_library"])
        self.assertTrue(second["trending"][0]["in_library"])
        self.assertEqual(self.library.call_count, 2)

    def test_empty_results_do_not_populate_or_replace_cache(self):
        with patch.object(portal, "_tmdb", return_value={"results": []}) as tmdb:
            self.assertEqual(portal.discovery()["trending"], [])
            self.assertIsNone(portal._TRENDING_CACHE)
            portal.discovery()
            self.assertEqual(tmdb.call_count, 2)
            old = (portal.time.monotonic() - 1000, [self.item])
            portal._TRENDING_CACHE = old
            self.assertEqual(portal.discovery()["trending"], [])
            self.assertIs(portal._TRENDING_CACHE, old)

    def concurrent_discovery(self, *, result=None, exception=None, cache_age=None):
        started, release, waiting = threading.Event(), threading.Event(), threading.Event()
        clock = 100000.0
        if cache_age is not None:
            portal._TRENDING_CACHE = (clock - cache_age, [self.item])

        def fetch(*args):
            started.set()
            if not release.wait(timeout=5):
                raise AssertionError("owner was not released")
            if exception is not None:
                raise exception
            return {"results": [self.item] if result is None else result}

        with patch.object(portal.time, "monotonic", return_value=clock), \
                patch.object(portal, "_tmdb", side_effect=fetch) as tmdb, \
                ThreadPoolExecutor(max_workers=2) as pool:
            owner = pool.submit(portal.discovery)
            try:
                self.assertTrue(started.wait(timeout=5))
                holder = portal._TRENDING_INFLIGHT
                original_wait = holder["event"].wait

                def wait(timeout):
                    waiting.set()
                    return original_wait(timeout)

                with patch.object(holder["event"], "wait", side_effect=wait):
                    waiter = pool.submit(portal.discovery)
                    self.assertTrue(waiting.wait(timeout=5))
                    release.set()
                    results = []
                    for future in (owner, waiter):
                        try:
                            results.append(future.result(timeout=5))
                        except RuntimeError as exc:
                            results.append(exc)
            finally:
                release.set()
        tmdb.assert_called_once_with("trending/all/day")
        self.assertIsNone(portal._TRENDING_INFLIGHT)
        return results, holder

    def test_concurrent_success_shares_one_fetch(self):
        results, holder = self.concurrent_discovery()
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(results[0]["trending"]), 1)
        self.assertFalse(holder["stale"])
        self.assertFalse(holder["error"])
        self.assertEqual(self.library.call_count, 2)

    def test_concurrent_stale_failure_preserves_snapshot_and_flags_for_both(self):
        results, holder = self.concurrent_discovery(exception=ValueError("offline"), cache_age=1000)
        self.assertEqual(results[0], results[1])
        for result in results:
            self.assertTrue(result["trending_stale"])
            self.assertEqual(result["trending"][0]["id"], self.item["id"])
        self.assertTrue(holder["stale"])
        self.assertTrue(holder["error"])

    def test_concurrent_empty_success_has_no_false_error(self):
        for age in (None, 1000):
            portal._clear_trending_cache()
            results, holder = self.concurrent_discovery(result=[], cache_age=age)
            self.assertEqual(results[0], results[1])
            self.assertEqual(holder["snapshot"], [])
            self.assertFalse(holder["error"])
            for result in results:
                self.assertEqual(result["trending"], [])
                self.assertNotIn("trending_error", result)

    def test_expired_cache_never_served_to_owner_or_waiter(self):
        results, holder = self.concurrent_discovery(exception=ValueError("offline"), cache_age=21601)
        self.assertEqual(results[0], results[1])
        self.assertIsNone(holder["snapshot"])
        for result in results:
            self.assertEqual(result["trending"], [])
            self.assertIn("trending_error", result)
            self.assertNotIn("trending_stale", result)

    def test_stale_age_uses_failure_time_not_request_start(self):
        clock = [30000.0]
        portal._TRENDING_CACHE = (clock[0] - 21599, [self.item])

        def fail(*args):
            clock[0] += 2
            raise ValueError("offline")

        with patch.object(portal.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(portal, "_tmdb", side_effect=fail):
            result = portal.discovery()
        self.assertEqual(result["trending"], [])
        self.assertNotIn("trending_stale", result)
        self.assertIn("trending_error", result)

    def test_wait_timeout_only_uses_cache_within_stale_window(self):
        for age in (1000, 21601):
            portal._TRENDING_CACHE = (30000 - age, [self.item])
            event = Mock()
            event.wait.return_value = False
            portal._TRENDING_INFLIGHT = {"event": event, "snapshot": [], "stale": False, "error": False}
            try:
                with patch.object(portal.time, "monotonic", return_value=30000), \
                        patch.object(portal, "_tmdb") as tmdb:
                    result = portal.discovery()
                tmdb.assert_not_called()
                event.wait.assert_called_once_with(timeout=30)
                self.assertEqual(bool(result["trending"]), age < 21600)
                self.assertEqual(result.get("trending_stale", False), age < 21600)
            finally:
                portal._TRENDING_INFLIGHT = None

    def test_unexpected_owner_exception_always_wakes_waiter(self):
        results, holder = self.concurrent_discovery(exception=RuntimeError("unexpected"))
        self.assertIsInstance(results[0], RuntimeError)
        self.assertTrue(holder["event"].is_set())
        self.assertTrue(holder["error"])
        self.assertIn("trending_error", results[1])


if __name__ == "__main__":
    unittest.main()
