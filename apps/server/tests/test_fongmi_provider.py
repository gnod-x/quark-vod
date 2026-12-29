"""FongMi type-1 JSON API compatibility using mocked bounded HTTP calls."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

BOOT = tempfile.TemporaryDirectory(prefix="vod-fongmi-provider-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.engine.search import search_runtime
from quark_vod.engine.search import panshare_matrix as matrix, search_plugins as plugins


class FongMiProviderTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.node = {
            "id": "fongmi_fixture",
            "key": "fongmi_fixture",
            "provider": "fongmi",
            "base": "https://api.example.invalid",
            "path": "/api.php/provide/vod",
            "query_param": "wd",
            "timeout": 4,
        }

    def test_builtin_config_defaults_and_cannot_be_overridden(self):
        node = plugins.snapshot_from_nodes([{
            "id": "fongmi_fixture",
            "provider": "fongmi",
            "base": "https://api.example.invalid",
        }]).nodes[0]
        self.assertEqual(node.path, "/api.php/provide/vod")
        self.assertEqual(node.query_param, "wd")
        self.assertIn("fongmi", plugins.provider_names())
        with self.assertRaises(plugins.PluginConfigError):
            plugins.register_provider("fongmi", lambda *args: ([], {}))

    def test_search_pages_and_batches_detail_lookup(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            self.calls.append((urlsplit(url).path, query, timeout))
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [
                    {"vod_id": "id1", "vod_name": "Sample S02E02",
                     "vod_content": "https://pan.quark.cn/s/first#pwd=ab12"},
                    {"vod_id": "id2", "vod_name": "Sample S02E03",
                     "vod_play_url": "第3集$https://pan.quark.cn/s/second"},
                ]})
            page = query.get("pg", ["1"])[0]
            row = {"vod_id": "id1", "vod_name": "Sample S02E02"}
            if page == "2":
                row = {"vod_id": "id2", "vod_name": "Sample S02E03"}
            return json.dumps({"pagecount": 2, "list": [row]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=3)

        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[0][1]["wd"], ["Sample"])
        self.assertEqual(self.calls[0][1]["quick"], ["false"])
        self.assertEqual(self.calls[0][1]["extend"], [""])
        self.assertEqual(self.calls[1][1]["pg"], ["2"])
        self.assertEqual(self.calls[2][1]["ac"], ["detail"])
        self.assertEqual(self.calls[2][1]["ids"], ["id1,id2"])
        self.assertEqual([row["share_url"] for row in rows], [
            "https://pan.quark.cn/s/first#pwd=ab12",
            "https://pan.quark.cn/s/second",
        ])
        self.assertFalse(report["partial"])
        self.assertEqual(report["pages"], 2)
        self.assertEqual(report["details"], 2)

    def test_nonquark_detail_is_not_a_candidate(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [{
                    "vod_id": "id1", "vod_name": "Sample",
                    "vod_content": "https://www.alipan.com/s/not-quark",
                }]})
            return json.dumps({"pagecount": 1,
                               "list": [{"vod_id": "id1", "vod_name": "Sample"}]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=1)

        self.assertEqual(rows, [])
        self.assertFalse(report["partial"])
        self.assertEqual(report["candidates"], 0)

    def test_wrong_detail_ids_are_discarded_and_mark_partial(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [
                    {"vod_id": "not-requested", "vod_name": "Other title",
                     "vod_content": "https://pan.quark.cn/s/wrong"},
                    {"vod_id": "id1", "vod_name": "Sample S01E01",
                     "vod_content": "https://pan.quark.cn/s/right"},
                ]})
            return json.dumps({"list": [{"vod_id": "id1", "vod_name": "Sample S01E01"}]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=1)

        self.assertEqual([row["share_url"] for row in rows], [
            "https://pan.quark.cn/s/right"])
        self.assertTrue(report["partial"])
        self.assertGreater(report["errors"], 0)
        self.assertFalse(report["rate_limited"])

    def test_detail_rate_limit_marks_partial_without_leaking_error(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                raise matrix.ProviderRateLimited(
                    "private upstream message", http_status=429)
            return json.dumps({"list": [{"vod_id": "id1", "vod_name": "Sample"}]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=1)

        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertEqual(report["http_status"], 429)
        self.assertTrue(report["rate_limited"])
        self.assertNotIn("private upstream message", str(report))

    def test_missing_page_count_scans_until_empty_within_page_budget(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            self.calls.append(query)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": [
                    {"vod_id": "id1", "vod_name": "Sample",
                     "vod_content": "https://pan.quark.cn/s/first"},
                    {"vod_id": "id2", "vod_name": "Sample",
                     "vod_content": "https://pan.quark.cn/s/second"},
                ]})
            page = query.get("pg", ["1"])[0]
            rows = ([{"vod_id": "id1", "vod_name": "Sample"}]
                    if page == "1" else
                    [{"vod_id": "id2", "vod_name": "Sample"}]
                    if page == "2" else [])
            return json.dumps({"list": rows})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=3)

        self.assertEqual([query.get("pg", ["1"])[0]
                          for query in self.calls[:3]], ["1", "2", "3"])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual({row["share_url"] for row in rows}, {
            "https://pan.quark.cn/s/first", "https://pan.quark.cn/s/second"})
        self.assertFalse(report["truncated"])
        self.assertFalse(report["partial"])

    def test_missing_page_count_at_page_cap_is_partial(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": []})
            return json.dumps({"list": [
                {"vod_id": "id1", "vod_name": "Sample"},
            ]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=2)

        self.assertEqual(rows, [])
        self.assertEqual(report["pages"], 2)
        self.assertTrue(report["truncated"])
        self.assertTrue(report["partial"])

    def test_upstream_partial_and_malformed_search_rows_are_reported(self):
        def fake_request(url, timeout):
            query = parse_qs(urlsplit(url).query, keep_blank_values=True)
            if query.get("ac") == ["detail"]:
                return json.dumps({"list": []})
            return json.dumps({"pagecount": 1, "partial": True,
                               "list": [None, {"vod_id": "id1", "vod_name": "Sample"}]})

        with patch.object(search_runtime, "_http_request", side_effect=fake_request):
            rows, report = matrix._fetch_provider(
                self.node, "Sample", limit=10, max_pages=2)

        self.assertEqual(rows, [])
        self.assertTrue(report["partial"])
        self.assertGreater(report["errors"], 0)


if __name__ == "__main__":
    unittest.main()
