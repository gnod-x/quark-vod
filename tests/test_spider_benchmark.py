"""Tests for the offline Spider benchmark manifest evaluator."""
import importlib.util
from pathlib import Path
import unittest


MODULE_PATH = Path(__file__).resolve().parents[1] / "tools" / "spider_benchmark.py"
SPEC = importlib.util.spec_from_file_location("spider_benchmark", MODULE_PATH)
spider_benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(spider_benchmark)


def fingerprint(char):
    return "sha256:" + char * 64


def sample(sample_id, truth, observed, elapsed, *, partial=False, limited=False,
           node_reports=None):
    return {
        "sample_id": sample_id,
        "reviewed": False,
        "work": {
            "title": "Synthetic Work " + sample_id,
            "aliases": [],
            "year": 2024,
            "season": None,
            "episode": None,
            "variant": "standard",
        },
        "truth_candidate_fingerprints": truth,
        "observed_candidate_fingerprints": observed,
        "elapsed_ms": elapsed,
        "partial": partial,
        "rate_limited": limited,
        "node_reports": node_reports or [],
    }


def fixture_manifest():
    return {
        "schema_version": 1,
        "provenance": "fixture",
        "samples": [
            sample("fixture-1", [fingerprint("a"), fingerprint("b")],
                   [fingerprint("a"), fingerprint("c")], 100,
                   node_reports=[{"status": "found", "http_status": 200}]),
            sample("fixture-2", [fingerprint("d")], [], 300,
                   partial=True, limited=True,
                   node_reports=[{"status": "partial", "rate_limited": True}]),
        ],
    }


class CandidateFingerprintTests(unittest.TestCase):
    def test_normalizes_share_identity_and_ignores_valid_password_fragment(self):
        plain = spider_benchmark.candidate_fingerprint(
            "https://pan.quark.cn/s/Ab_C-123")
        password_one = spider_benchmark.candidate_fingerprint(
            "HTTPS://PAN.QUARK.CN/s/Ab_C-123#pwd=A1b2")
        password_two = spider_benchmark.candidate_fingerprint(
            "https://pan.quark.cn/s/Ab_C-123#pwd=Z9x8")

        self.assertEqual(plain, password_one)
        self.assertEqual(plain, password_two)
        self.assertRegex(plain, r"\Asha256:[0-9a-f]{64}\Z")
        self.assertNotIn("pan.quark.cn", plain)
        self.assertNotIn("Ab_C-123", plain)

    def test_share_code_remains_case_sensitive(self):
        upper = spider_benchmark.candidate_fingerprint(
            "https://pan.quark.cn/s/AbCd1234")
        lower = spider_benchmark.candidate_fingerprint(
            "https://pan.quark.cn/s/abcd1234")
        self.assertNotEqual(upper, lower)

    def test_rejects_bad_domain_protocol_path_and_ambiguous_parameters(self):
        invalid = (
            "http://pan.quark.cn/s/AbCd1234",
            "https://pan.quark.cn.evil.invalid/s/AbCd1234",
            "https://evil.invalid/s/AbCd1234",
            "https://user@pan.quark.cn/s/AbCd1234",
            "https://pan.quark.cn:443/s/AbCd1234",
            "https://pan.quark.cn/share/AbCd1234",
            "https://pan.quark.cn/s/AbCd1234/extra",
            "https://pan.quark.cn/s/AbCd1234/",
            "https://pan.quark.cn/s/Ab%43d1234",
            "https://pan.quark.cn/s/AbCd1234?",
            "https://pan.quark.cn/s/AbCd1234?pwd=1234",
            "https://pan.quark.cn/s/AbCd1234#",
            "https://pan.quark.cn/s/AbCd1234#pwd=1234&other=x",
            "https://pan.quark.cn/s/AbCd1234#pwd=1234#extra",
            "https://pan.quark.cn/s/AbCd1234#pwd=123",
            "https://pan.quark.cn/s/AbCd1234#pwd=12%34",
            "https://pan.quark.cn/s/AbCd1234#password=1234",
        )
        for value in invalid:
            with self.subTest(candidate="invalid candidate"):
                with self.assertRaises(ValueError):
                    spider_benchmark.candidate_fingerprint(value)


class SpiderBenchmarkTests(unittest.TestCase):
    def test_aggregate_metrics_exclude_incomplete_samples_from_precision_recall(self):
        result = spider_benchmark.evaluate_dataset(
            fixture_manifest(), min_samples=2, allow_fixture=True)
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["eligible_sample_count"], 1)
        self.assertEqual(result["true_positive_count"], 1)
        self.assertEqual(result["false_positive_count"], 1)
        self.assertEqual(result["false_negative_count"], 1)
        self.assertEqual(result["precision"], 0.5)
        self.assertEqual(result["recall"], 0.5)
        self.assertEqual(result["p50_latency_ms"], 200.0)
        self.assertEqual(result["p95_latency_ms"], 290.0)
        self.assertEqual(result["node_success_ratio"], 0.5)
        self.assertEqual(result["partial_ratio"], 0.5)
        self.assertEqual(result["rate_limited_ratio"], 0.5)
        self.assertNotIn("sample_id", result)
        self.assertNotIn(fingerprint("a"), str(result))

    def test_default_evaluation_requires_thirty_real_reviewed_samples(self):
        manifest = fixture_manifest()
        with self.assertRaisesRegex(spider_benchmark.BenchmarkInputError, "real provenance"):
            spider_benchmark.evaluate_dataset(manifest)

        manifest["provenance"] = "real"
        for row in manifest["samples"]:
            row["reviewed"] = True
        with self.assertRaisesRegex(spider_benchmark.BenchmarkInputError, "sample count"):
            spider_benchmark.evaluate_dataset(manifest)

    def test_fixture_mode_cannot_be_enabled_by_cli(self):
        result = spider_benchmark.evaluate_dataset(
            fixture_manifest(), min_samples=2, allow_fixture=True)
        self.assertEqual(result["sample_count"], 2)
        with self.assertRaises(spider_benchmark.BenchmarkInputError):
            spider_benchmark.evaluate_dataset(fixture_manifest())

    def test_raw_urls_and_sensitive_fields_are_rejected_recursively(self):
        for mutate in (
            lambda data: data["samples"][0].update(share_url="https://pan.quark.cn/s/x"),
            lambda data: data["samples"][0]["work"].update(note="https://example.invalid"),
            lambda data: data["samples"][0]["node_reports"].append({"token": "secret"}),
        ):
            data = fixture_manifest()
            mutate(data)
            with self.subTest(data=data):
                with self.assertRaises(spider_benchmark.BenchmarkInputError):
                    spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)

    def test_malformed_fingerprints_duplicate_ids_and_unreviewed_real_rows_are_rejected(self):
        cases = []
        bad_fingerprint = fixture_manifest()
        bad_fingerprint["samples"][0]["observed_candidate_fingerprints"] = ["candidate-1"]
        cases.append(bad_fingerprint)

        duplicate_ids = fixture_manifest()
        duplicate_ids["samples"][1]["sample_id"] = duplicate_ids["samples"][0]["sample_id"]
        cases.append(duplicate_ids)

        unreviewed = fixture_manifest()
        unreviewed["provenance"] = "real"
        for row in unreviewed["samples"]:
            row["reviewed"] = True
        unreviewed["samples"][0]["reviewed"] = False
        cases.append(unreviewed)

        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(spider_benchmark.BenchmarkInputError):
                    spider_benchmark.evaluate_dataset(
                        data, min_samples=1, allow_fixture=True)

    def test_same_work_cannot_be_counted_twice_through_an_alias(self):
        data = fixture_manifest()
        data["samples"][1]["work"]["title"] = "Alternate title"
        data["samples"][1]["work"]["aliases"] = ["Synthetic Work fixture-1"]
        with self.assertRaisesRegex(spider_benchmark.BenchmarkInputError, "duplicate work"):
            spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)

    def test_same_work_cannot_be_counted_twice_as_a_different_variant(self):
        data = fixture_manifest()
        data["samples"][1]["work"]["title"] = data["samples"][0]["work"]["title"]
        data["samples"][1]["work"]["variant"] = "director's cut"
        with self.assertRaisesRegex(spider_benchmark.BenchmarkInputError, "duplicate work"):
            spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)

    def test_unknown_node_status_and_duplicate_json_keys_are_rejected(self):
        data = fixture_manifest()
        data["samples"][0]["node_reports"] = [{"status": "unknown"}]
        with self.assertRaises(spider_benchmark.BenchmarkInputError):
            spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)

        data["samples"][0]["node_reports"] = [{"status": []}]
        with self.assertRaises(spider_benchmark.BenchmarkInputError):
            spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)

        data = fixture_manifest()
        data["samples"][0]["node_reports"] = [{"status": "unavailable", "http_status": 429}]
        data["samples"][0]["partial"] = False
        data["samples"][0]["rate_limited"] = False
        result = spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)
        self.assertEqual(result["partial_ratio"], 0.5)
        self.assertEqual(result["rate_limited_ratio"], 1.0)

        data = fixture_manifest()
        data["schema_version"] = True
        with self.assertRaises(spider_benchmark.BenchmarkInputError):
            spider_benchmark.evaluate_dataset(data, min_samples=2, allow_fixture=True)

        with self.assertRaises(spider_benchmark.BenchmarkInputError):
            spider_benchmark._no_duplicate_keys([("schema_version", 1), ("schema_version", 1)])

    def test_quality_gate_reports_explicit_failures_and_passes(self):
        metrics = spider_benchmark.evaluate_dataset(
            fixture_manifest(), min_samples=2, allow_fixture=True)
        gate = spider_benchmark.evaluate_gate(
            metrics, min_precision=.6, min_recall=.5, max_p95_latency_ms=300,
            max_partial_ratio=.5, max_rate_limited_ratio=.5)
        self.assertFalse(gate["passed"])
        self.assertEqual([row["metric"] for row in gate["failures"]], ["precision"])

        passing = spider_benchmark.evaluate_gate(
            metrics, min_precision=.5, min_recall=.5, max_p95_latency_ms=300,
            max_partial_ratio=.5, max_rate_limited_ratio=.5)
        self.assertTrue(passing["passed"])
        self.assertEqual(passing["failures"], [])

    def test_quality_gate_rejects_invalid_thresholds_and_missing_metrics(self):
        with self.assertRaisesRegex(spider_benchmark.BenchmarkInputError, "min_precision"):
            spider_benchmark.evaluate_gate({"precision": None}, min_precision=float("nan"))
        with self.assertRaisesRegex(spider_benchmark.BenchmarkInputError, "max_partial_ratio"):
            spider_benchmark.evaluate_gate({}, max_partial_ratio=1.1)
        gate = spider_benchmark.evaluate_gate({}, min_recall=.8)
        self.assertFalse(gate["passed"])
        self.assertIsNone(gate["failures"][0]["actual"])


if __name__ == "__main__":
    unittest.main()
