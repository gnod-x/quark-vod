"""Offline search diversity, provider fairness and shared deadline regressions."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix="vod-search-scheduling-")
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + "/data",
                  AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.engine.search import panshare_matrix as matrix, search, search_plugins as plugins


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        matrix._health.clear()
        matrix._mem_cache.clear()
        dead = patch.object(matrix.db, "get_dead_sources_set", return_value=set())
        dead.start()
        self.addCleanup(dead.stop)

    def snapshot(self, *providers):
        return plugins.snapshot_from_nodes([
            {"id": f"fixture-{index}", "provider": provider,
             "base": f"https://fixture-{index}.invalid"}
            for index, provider in enumerate(providers)])

    @staticmethod
    def response(node, count=1, *, name="Sample 4K"):
        items = [{"source": node["key"], "name": name,
                  "share_url": f"https://pan.quark.cn/s/fixture{node['key'][-1]}row{index}"}
                 for index in range(count)]
        return items, {"node": node["key"], "provider": node["provider"],
                       "errors": 0, "pages": 1, "details": 0,
                       "truncated": False, "partial": False,
                       "candidates": count,
                       "result_state": "found" if count else "not_found"}

    def test_one_fast_source_cannot_skip_a_pending_spider(self):
        snapshot = self.snapshot("pansou", "spider")
        first_returned = threading.Event()
        spider_returned = threading.Event()

        def fetch(node, *args):
            if node["provider"] == "pansou":
                first_returned.set()
                return self.response(node, 5)
            self.assertTrue(first_returned.wait(1))
            threading.Event().wait(.03)
            spider_returned.set()
            return self.response(node)

        with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
             patch.object(matrix, "_fetch_provider", side_effect=fetch):
            report = search.search_report("Sample", use_cache=False)
        self.assertTrue(spider_returned.is_set())
        self.assertTrue(report["early_stopped"])
        self.assertEqual(len(report["results"]), 6)
        self.assertEqual({row["result_state"] for row in report["nodes"]}, {"found"})
        self.assertEqual({source for row in report["results"] for source in row.sources},
                         {"fixture-0", "fixture-1"})

    def test_unrelated_second_source_does_not_satisfy_high_score_diversity(self):
        snapshot = self.snapshot("pansou", "spider", "html")
        returned = []

        def fetch(node, *args):
            if node["provider"] == "html":
                threading.Event().wait(.06)
            elif node["provider"] == "spider":
                threading.Event().wait(.02)
            returned.append(node["key"])
            return self.response(node, 5 if node["provider"] == "pansou" else 1,
                                 name="Unrelated 4K" if node["provider"] == "spider" else "Sample 4K")

        with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
             patch.object(matrix, "_fetch_provider", side_effect=fetch):
            report = search.search_report("Sample", use_cache=False)
        self.assertEqual(set(returned), {"fixture-0", "fixture-1", "fixture-2"})
        self.assertTrue(report["early_stopped"])
        self.assertFalse(any(row.get("skipped") for row in report["nodes"]))

    def test_duplicate_unrelated_title_cannot_credit_a_second_matching_node(self):
        snapshot = self.snapshot("pansou", "spider", "html")
        last_finished = threading.Event()

        def fetch(node, *args):
            if node['provider'] == 'html':
                threading.Event().wait(.06)
                last_finished.set()
            elif node['provider'] == 'spider':
                threading.Event().wait(.02)
                items, report = self.response(node, name='Unrelated 4K')
                items[0]['share_url'] = 'https://pan.quark.cn/s/fixture0row0'
                return items, report
            return self.response(node, 5 if node['provider'] == 'pansou' else 1)

        with patch.object(matrix, 'source_snapshot', return_value=(snapshot, None)), \
             patch.object(matrix, '_fetch_provider', side_effect=fetch):
            report = search.search_report('Sample', use_cache=False)
        self.assertTrue(last_finished.is_set())
        self.assertFalse(any(row.get('skipped') for row in report['nodes']))
        self.assertEqual(len(report['results']), 6)

    def test_duplicate_unrelated_4k_label_cannot_supply_quality_gate(self):
        snapshot = self.snapshot('pansou', 'spider', 'html')
        last_finished = threading.Event()

        def fetch(node, *args):
            if node['provider'] == 'html':
                threading.Event().wait(.06)
                last_finished.set()
                return self.response(node)
            if node['provider'] == 'pansou':
                return self.response(node, 5, name='Sample 1080p')
            threading.Event().wait(.02)
            items, report = self.response(node, 2, name='Sample 1080p')
            items[0].update(name='Unrelated 4K',
                            share_url='https://pan.quark.cn/s/fixture0row0')
            return items, report

        with patch.object(matrix, 'source_snapshot', return_value=(snapshot, None)), \
             patch.object(matrix, '_fetch_provider', side_effect=fetch):
            report = search.search_report('Sample', use_cache=False)
        self.assertTrue(last_finished.is_set())
        self.assertFalse(any(row.get('skipped') for row in report['nodes']))
        self.assertEqual(len(report['results']), 7)

    def test_outer_query_aggregation_waits_for_a_second_node(self):
        snapshot = self.snapshot("pansou", "spider")
        nodes = [node.as_dict() for node in snapshot.enabled_nodes]
        second_finished = threading.Event()

        def query_report(query, **kwargs):
            index = 0 if query == "primary" else 1
            if index:
                threading.Event().wait(.03)
                second_finished.set()
            items, node_report = self.response(nodes[index], 1 if index else 5)
            node_reports = [node_report]
            if not index:
                node_reports.append({"node": "fixture-1", "skipped": True,
                                     "result_state": "skipped"})
            return {"items": items, "nodes": node_reports, "partial": False,
                    "cached": False}

        with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
             patch.object(search, "query_variants", return_value=["primary", "secondary"]), \
             patch.object(matrix.PanshareMatrix, "search_report", side_effect=query_report):
            report = search.search_report("Sample", use_cache=False)
        self.assertTrue(second_finished.is_set())
        self.assertTrue(report["early_stopped"])
        self.assertEqual(len(report["results"]), 6)
        self.assertEqual({row["status"] for row in report["query_reports"]}, {"completed"})

    def test_single_enabled_node_retains_sufficient_early_stop(self):
        snapshot = self.snapshot("pansou")
        with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
             patch.object(matrix, "_fetch_provider", side_effect=lambda node, *args: self.response(node, 5)):
            report = search.search_report("Sample", use_cache=False)
        self.assertTrue(report["early_stopped"])
        self.assertFalse(report["partial"])
        self.assertEqual(len(report["results"]), 5)

    def test_category_filtered_single_node_can_stop(self):
        snapshot = plugins.snapshot_from_nodes([
            {"id": "fixture-0", "provider": "pansou", "base": "https://one.invalid",
             "categories": ["电影"]},
            {"id": "fixture-1", "provider": "spider", "base": "https://two.invalid",
             "categories": ["剧集"]}])
        with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
             patch.object(matrix, "_fetch_provider", side_effect=lambda node, *args: self.response(node, 5)) as fetch:
            report = search.search_report("Sample", category="电影", use_cache=False)
        fetch.assert_called_once()
        self.assertTrue(report["early_stopped"])

    def test_all_other_nodes_completed_empty_allows_single_source_stop(self):
        snapshot = self.snapshot("pansou", "spider")

        def fetch(node, *args):
            return self.response(node, 5 if node["provider"] == "pansou" else 0)

        with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
             patch.object(matrix, "_fetch_provider", side_effect=fetch):
            report = search.search_report("Sample", use_cache=False)
        self.assertTrue(report["early_stopped"])
        self.assertEqual(len(report["results"]), 5)
        self.assertEqual({row["result_state"] for row in report["nodes"]}, {"found", "not_found"})

    def test_deduplicated_candidate_retains_two_node_identities(self):
        items = matrix.merge_items([
            {"source": source, "name": "Sample 4K",
             "share_url": "https://pan.quark.cn/s/syntheticduplicate"}
            for source in ("fixture-0", "fixture-1", "daily_hot")])
        self.assertEqual(matrix._candidate_node_sources(items, {"fixture-0", "fixture-1"}),
                         {"fixture-0", "fixture-1"})
        self.assertEqual(matrix._candidate_node_sources(items, {"fixture-0"}), {"fixture-0"})

    def test_title_provenance_survives_repeated_merge_without_cross_credit(self):
        items = matrix.merge_items([
            {'source': source, 'name': name,
             'share_url': 'https://pan.quark.cn/s/syntheticduplicate'}
            for source, name in (('fixture-0', 'Sample 1080p'),
                                 ('fixture-1', 'Unrelated 4K'))])
        expected = {'fixture-0': ['Sample 1080p'], 'fixture-1': ['Unrelated 4K']}
        self.assertEqual(items[0]['source_names'], expected)
        self.assertEqual(matrix.merge_items(items)[0]['source_names'], expected)

    def test_old_single_source_early_stop_cache_is_invalidated(self):
        with tempfile.TemporaryDirectory(prefix="vod-search-cache-") as cache_dir, \
             patch.object(matrix, "SEARCH_CACHE_DIR", cache_dir):
            key = matrix._cache_key("Sample", fingerprint="synthetic")
            matrix._cache_put(key, {"items": [], "nodes": [], "partial": False})
            matrix._mem_cache[key]["magic"] = 7
            self.assertIsNone(matrix._cache_get(key))
            self.assertNotIn(key, matrix._mem_cache)

    def test_fair_queue_keeps_family_order_and_configuration_order(self):
        nodes = [{"key": "html-a", "provider": "html"},
                 {"key": "html-b", "provider": "html"},
                 {"key": "pan-a", "provider": "pansou"},
                 {"key": "spider-a", "provider": "spider"},
                 {"key": "tg-a", "provider": "tg_web"},
                 {"key": "spider-b", "provider": "spider"}]
        self.assertEqual([row["key"] for row in matrix._fair_node_queue(nodes)],
                         ["pan-a", "spider-a", "html-a", "tg-a", "spider-b", "html-b"])

    def test_tail_spider_starts_in_first_five_slots_with_concurrency_cap(self):
        snapshot = self.snapshot(*(["html"] * 8), "pansou", "tg_web", "spider")
        release = threading.Event()
        five_started = threading.Event()
        started, active = [], [0]
        peak = [0]
        lock = threading.Lock()

        def fetch(node, *args):
            with lock:
                started.append(node["key"])
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                if len(started) == 5:
                    five_started.set()
            release.wait(1)
            with lock:
                active[0] -= 1
            return self.response(node, 0)

        result = []
        def run():
            result.append(matrix.PanshareMatrix.search_report(
                "Sample", snapshot=snapshot, use_cache=False, max_workers=99,
                deadline_seconds=.8))

        worker = threading.Thread(target=run)
        try:
            with patch.object(matrix, "_fetch_provider", side_effect=fetch):
                worker.start()
                self.assertTrue(five_started.wait(.5))
                with lock:
                    first_batch = set(started)
                    self.assertEqual(len(started), 5)
                self.assertTrue({"fixture-8", "fixture-9", "fixture-10"} <= first_batch)
                release.set()
                worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertLessEqual(peak[0], 5)
            self.assertEqual(len(result[0]["nodes"]), 11)
        finally:
            release.set()
            worker.join(1)

    def test_missing_second_source_waits_only_until_shared_deadline(self):
        snapshot = self.snapshot("pansou", "spider")
        release = threading.Event()
        finished = threading.Event()

        def fetch(node, *args):
            if node["provider"] == "spider":
                release.wait(1)
                finished.set()
                return self.response(node)
            return self.response(node, 5)

        try:
            with patch.object(matrix, "source_snapshot", return_value=(snapshot, None)), \
                 patch.object(matrix, "_fetch_provider", side_effect=fetch):
                started = time.monotonic()
                report = search.search_report("Sample", use_cache=False, deadline_seconds=.15)
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, .3)
                self.assertFalse(report["early_stopped"])
                self.assertTrue(report["deadline_exhausted"])
                self.assertEqual(len(report["results"]), 5)
                self.assertFalse(finished.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(1))

    def test_queued_nodes_are_reported_at_deadline_without_starting(self):
        snapshot = self.snapshot("pansou", "html", "spider")
        release = threading.Event()
        finished = threading.Event()
        started_nodes = []

        def fetch(node, *args):
            started_nodes.append(node["key"])
            if node["provider"] == "spider":
                release.wait(1)
                finished.set()
            return self.response(node, 5)

        try:
            with patch.object(matrix, "_fetch_provider", side_effect=fetch):
                report = matrix.PanshareMatrix.search_report(
                    "Sample", snapshot=snapshot, use_cache=False, max_workers=1,
                    deadline_seconds=.1, stop_when=lambda rows: len(rows) >= 5)
            self.assertEqual(started_nodes, ["fixture-0", "fixture-2"])
            self.assertFalse(report["early_stopped"])
            by_node = {row["node"]: row for row in report["nodes"]}
            self.assertEqual(by_node["fixture-1"]["error_type"], "SearchDeadline")
            self.assertEqual(by_node["fixture-2"]["error_type"], "ProviderTimeout")
        finally:
            release.set()
            self.assertTrue(finished.wait(1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
