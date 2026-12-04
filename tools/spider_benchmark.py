#!/usr/bin/env python3
"""Evaluate frozen Spider benchmark records without network or share access."""

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


SCHEMA_VERSION = 1
MIN_REAL_SAMPLES = 30
MAX_INPUT_BYTES = 8 * 1024 * 1024
GATE_EXIT_CODE = 3
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}\Z")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
_URL_TEXT = re.compile(r"(?:https?://|ftp://|www\.)", re.IGNORECASE)
_FORBIDDEN_KEYS = frozenset({
    "url", "share_url", "source_url", "candidate_url", "href", "link",
    "cookie", "token", "authorization", "password", "pwd", "api_key",
})
_STATUSES = frozenset({"found", "not_found", "partial", "unavailable", "skipped"})
_QUARK_SHARE_PATH = re.compile(r"/s/([A-Za-z0-9_-]{1,128})\Z")
_QUARK_SHARE_PASSWORD = re.compile(r"pwd=[A-Za-z0-9]{4}\Z")
_TOP_FIELDS = frozenset({"schema_version", "provenance", "samples"})
_SAMPLE_FIELDS = frozenset({
    "sample_id", "reviewed", "work", "truth_candidate_fingerprints",
    "observed_candidate_fingerprints", "elapsed_ms", "partial",
    "rate_limited", "node_reports",
})
_WORK_FIELDS = frozenset({"title", "aliases", "year", "season", "episode", "variant"})
_NODE_FIELDS = frozenset({"status", "partial", "rate_limited", "http_status"})


class BenchmarkInputError(ValueError):
    """The benchmark manifest is incomplete, unsafe, or malformed."""


def candidate_fingerprint(share_url):
    """Return a deterministic, password-independent fingerprint for a Quark share.

    Only the exact public share identity is hashed. The accepted ``#pwd=NNNN``
    fragment is validation-only and is never included in the fingerprint. The
    original URL and password are never returned or written by this helper.
    """
    if (not isinstance(share_url, str) or not share_url or len(share_url) > 2048 or
            not share_url.isascii() or
            any(ord(char) <= 32 or ord(char) == 127 for char in share_url)):
        raise ValueError("invalid Quark share candidate")
    # Empty delimiters and additional parameter syntaxes are ambiguous too.
    if "?" in share_url or share_url.count("#") > 1:
        raise ValueError("invalid Quark share candidate")
    try:
        parsed = urlsplit(share_url)
    except ValueError:
        raise ValueError("invalid Quark share candidate") from None
    if (parsed.scheme.casefold() != "https" or
            parsed.netloc.casefold() != "pan.quark.cn" or
            parsed.username is not None or parsed.password is not None or
            parsed.query or parsed.path.endswith("/")):
        raise ValueError("invalid Quark share candidate")
    match = _QUARK_SHARE_PATH.fullmatch(parsed.path)
    if match is None:
        raise ValueError("invalid Quark share candidate")
    if "#" in share_url and _QUARK_SHARE_PASSWORD.fullmatch(parsed.fragment) is None:
        raise ValueError("invalid Quark share candidate")

    # Share codes are case-sensitive. Normalize only URL components whose
    # semantics are case-insensitive, and deliberately omit the password.
    identity = "https://pan.quark.cn/s/" + match.group(1)
    digest = hashlib.sha256(identity.encode("ascii")).hexdigest()
    return "sha256:" + digest


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BenchmarkInputError("duplicate JSON field")
        result[key] = value
    return result


def _exact_fields(value, expected, label):
    if not isinstance(value, dict) or set(value) != expected:
        raise BenchmarkInputError("invalid " + label + " fields")


def _scan_safe_values(value):
    if isinstance(value, dict):
        for key, nested in value.items():
            if not isinstance(key, str) or key.casefold() in _FORBIDDEN_KEYS:
                raise BenchmarkInputError("forbidden input field")
            _scan_safe_values(nested)
    elif isinstance(value, list):
        for nested in value:
            _scan_safe_values(nested)
    elif isinstance(value, str) and _URL_TEXT.search(value):
        raise BenchmarkInputError("raw URL text is forbidden")


def _text(value, maximum, label, *, allow_empty=False):
    if (not isinstance(value, str) or len(value) > maximum or
            (not allow_empty and not value.strip()) or
            any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise BenchmarkInputError("invalid " + label)
    return value.strip()


def _fingerprints(value, label):
    if not isinstance(value, list) or len(value) > 500:
        raise BenchmarkInputError("invalid " + label)
    fingerprints = []
    for fingerprint in value:
        if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
            raise BenchmarkInputError("invalid candidate fingerprint")
        fingerprints.append(fingerprint)
    if len(set(fingerprints)) != len(fingerprints):
        raise BenchmarkInputError("duplicate candidate fingerprint")
    return set(fingerprints)


def _validate_work(work):
    _exact_fields(work, _WORK_FIELDS, "work metadata")
    _text(work["title"], 256, "work title")
    if not isinstance(work["aliases"], list) or len(work["aliases"]) > 32:
        raise BenchmarkInputError("invalid work aliases")
    for alias in work["aliases"]:
        _text(alias, 256, "work alias")
    year = work["year"]
    if isinstance(year, bool) or not isinstance(year, int) or not 1888 <= year <= 2100:
        raise BenchmarkInputError("invalid work year")
    for field in ("season", "episode"):
        value = work[field]
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or
                                  not 0 <= value <= 9999):
            raise BenchmarkInputError("invalid work " + field)
    _text(work["variant"], 128, "work variant", allow_empty=True)


def _work_alias_keys(work):
    # A different cut/encoding label must not let the same work be counted
    # more than once toward the real-sample minimum.
    identity = (work["year"], work["season"], work["episode"])
    titles = [work["title"], *work["aliases"]]
    return {
        (identity, " ".join(title.casefold().split()))
        for title in titles
    }


def _validate_node_reports(reports):
    if not isinstance(reports, list) or len(reports) > 256:
        raise BenchmarkInputError("invalid node reports")
    normalized = []
    for report in reports:
        if not isinstance(report, dict) or not set(report) <= _NODE_FIELDS or "status" not in report:
            raise BenchmarkInputError("invalid node report fields")
        status = report["status"]
        if not isinstance(status, str) or status not in _STATUSES:
            raise BenchmarkInputError("invalid node status")
        partial = report.get("partial", status == "partial")
        limited = report.get("rate_limited", False)
        if not isinstance(partial, bool) or not isinstance(limited, bool):
            raise BenchmarkInputError("invalid node diagnostics")
        if "http_status" in report:
            code = report["http_status"]
            if isinstance(code, bool) or not isinstance(code, int) or not 0 <= code <= 599:
                raise BenchmarkInputError("invalid node HTTP status")
        else:
            code = None
        normalized.append({
            "status": status,
            "partial": partial or status == "partial",
            "rate_limited": limited or code == 429,
        })
    return normalized


def _validate_sample(sample, *, require_reviewed):
    _exact_fields(sample, _SAMPLE_FIELDS, "sample")
    sample_id = sample["sample_id"]
    if not isinstance(sample_id, str) or not _SAFE_ID.fullmatch(sample_id):
        raise BenchmarkInputError("invalid sample identifier")
    if not isinstance(sample["reviewed"], bool) or (require_reviewed and not sample["reviewed"]):
        raise BenchmarkInputError("sample is not reviewed")
    _validate_work(sample["work"])
    truth = _fingerprints(sample["truth_candidate_fingerprints"], "truth candidates")
    observed = _fingerprints(sample["observed_candidate_fingerprints"], "observed candidates")
    if not truth:
        raise BenchmarkInputError("sample has no labeled truth candidate")
    elapsed = sample["elapsed_ms"]
    if (isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or
            not math.isfinite(elapsed) or not 0 <= elapsed <= 3_600_000):
        raise BenchmarkInputError("invalid sample latency")
    if not isinstance(sample["partial"], bool) or not isinstance(sample["rate_limited"], bool):
        raise BenchmarkInputError("invalid sample diagnostics")
    reports = _validate_node_reports(sample["node_reports"])
    partial = sample["partial"] or any(row["partial"] for row in reports)
    rate_limited = sample["rate_limited"] or any(row["rate_limited"] for row in reports)
    return {
        "truth": truth,
        "observed": observed,
        "elapsed_ms": float(elapsed),
        "partial": partial,
        "rate_limited": rate_limited,
        "node_reports": reports,
    }


def _percentile(values, quantile):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(ordered[lower], 3)
    fraction = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 3)


def _evaluate_samples(samples):
    eligible = [row for row in samples if not row["partial"] and not row["rate_limited"]]
    true_positive = false_positive = false_negative = 0
    for row in eligible:
        true_positive += len(row["truth"] & row["observed"])
        false_positive += len(row["observed"] - row["truth"])
        false_negative += len(row["truth"] - row["observed"])

    attempts = [report for row in samples for report in row["node_reports"]
                if report["status"] != "skipped"]
    node_successes = sum(report["status"] in {"found", "not_found"} and
                         not report["partial"] and not report["rate_limited"]
                         for report in attempts)
    latencies = [row["elapsed_ms"] for row in samples]
    count = len(samples)
    precision_denominator = true_positive + false_positive
    recall_denominator = true_positive + false_negative
    partial_count = sum(row["partial"] for row in samples)
    limited_count = sum(row["rate_limited"] for row in samples)
    return {
        "sample_count": count,
        "eligible_sample_count": len(eligible),
        "excluded_sample_count": count - len(eligible),
        "true_positive_count": true_positive,
        "false_positive_count": false_positive,
        "false_negative_count": false_negative,
        "precision": round(true_positive / precision_denominator, 6)
        if precision_denominator else None,
        "recall": round(true_positive / recall_denominator, 6)
        if recall_denominator else None,
        "p50_latency_ms": _percentile(latencies, 0.50),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "node_success_count": node_successes,
        "node_attempt_count": len(attempts),
        "node_success_ratio": round(node_successes / len(attempts), 6) if attempts else None,
        "partial_sample_count": partial_count,
        "partial_ratio": round(partial_count / count, 6),
        "rate_limited_sample_count": limited_count,
        "rate_limited_ratio": round(limited_count / count, 6),
    }


def evaluate_dataset(payload, *, min_samples=MIN_REAL_SAMPLES, allow_fixture=False):
    """Validate a frozen manifest and return aggregate metrics without IDs."""
    _scan_safe_values(payload)
    _exact_fields(payload, _TOP_FIELDS, "manifest")
    if (isinstance(payload["schema_version"], bool) or
            not isinstance(payload["schema_version"], int) or
            payload["schema_version"] != SCHEMA_VERSION):
        raise BenchmarkInputError("unsupported benchmark schema")
    provenance = payload["provenance"]
    allowed_provenance = {"real", "fixture"} if allow_fixture else {"real"}
    if not isinstance(provenance, str) or provenance not in allowed_provenance:
        raise BenchmarkInputError("real provenance is required")
    rows = payload["samples"]
    if not isinstance(rows, list) or not min_samples <= len(rows) <= 10_000:
        raise BenchmarkInputError("benchmark sample count is outside the accepted range")
    samples = [_validate_sample(row, require_reviewed=provenance == "real") for row in rows]
    ids = [row["sample_id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise BenchmarkInputError("duplicate sample identifier")
    identities = set()
    for row in rows:
        keys = _work_alias_keys(row["work"])
        if identities.intersection(keys):
            raise BenchmarkInputError("duplicate work sample")
        identities.update(keys)
    return _evaluate_samples(samples)


def _threshold(value, label, *, ratio=False):
    """Validate a CLI quality threshold without accepting NaN or infinity."""
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value)):
        raise BenchmarkInputError("invalid " + label)
    if value < 0 or (ratio and value > 1):
        raise BenchmarkInputError("invalid " + label)
    return float(value)


def evaluate_gate(metrics, *, min_precision=None, min_recall=None,
                  max_p95_latency_ms=None, max_partial_ratio=None,
                  max_rate_limited_ratio=None):
    """Compare aggregate metrics with explicit release thresholds.

    Thresholds are opt-in so the evaluator remains useful while a real
    baseline is being collected.  A missing metric (for example, precision
    when every sample is partial) fails a requested threshold instead of
    being treated as zero or success.
    """
    thresholds = {
        "min_precision": (min_precision, False),
        "min_recall": (min_recall, False),
        "max_p95_latency_ms": (max_p95_latency_ms, False),
        "max_partial_ratio": (max_partial_ratio, True),
        "max_rate_limited_ratio": (max_rate_limited_ratio, True),
    }
    normalized = {}
    for name, (value, ratio) in thresholds.items():
        if value is not None:
            normalized[name] = _threshold(value, name, ratio=ratio)

    failures = []
    comparisons = (
        ("min_precision", "precision", lambda actual, expected: actual >= expected),
        ("min_recall", "recall", lambda actual, expected: actual >= expected),
        ("max_p95_latency_ms", "p95_latency_ms", lambda actual, expected: actual <= expected),
        ("max_partial_ratio", "partial_ratio", lambda actual, expected: actual <= expected),
        ("max_rate_limited_ratio", "rate_limited_ratio", lambda actual, expected: actual <= expected),
    )
    for threshold_name, metric_name, predicate in comparisons:
        if threshold_name not in normalized:
            continue
        actual = metrics.get(metric_name)
        expected = normalized[threshold_name]
        if actual is None or not predicate(actual, expected):
            failures.append({
                "threshold": threshold_name,
                "metric": metric_name,
                "expected": expected,
                "actual": actual,
            })
    return {
        "passed": not failures,
        "thresholds": normalized,
        "failures": failures,
    }


def _load_manifest(path):
    try:
        if path.stat().st_size > MAX_INPUT_BYTES:
            raise BenchmarkInputError("benchmark manifest is too large")
        text = path.read_text(encoding="utf-8")
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except BenchmarkInputError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise BenchmarkInputError("cannot read benchmark manifest") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="frozen, reviewed real-sample JSON manifest")
    parser.add_argument("--min-precision", type=float,
                        help="fail with exit code 3 when precision is below this ratio")
    parser.add_argument("--min-recall", type=float,
                        help="fail with exit code 3 when recall is below this ratio")
    parser.add_argument("--max-p95-ms", type=float,
                        help="fail with exit code 3 when P95 latency exceeds this value")
    parser.add_argument("--max-partial-ratio", type=float,
                        help="fail with exit code 3 when partial ratio exceeds this value")
    parser.add_argument("--max-rate-limited-ratio", type=float,
                        help="fail with exit code 3 when rate-limited ratio exceeds this value")
    args = parser.parse_args(argv)
    try:
        result = evaluate_dataset(_load_manifest(args.manifest))
        gate = evaluate_gate(
            result,
            min_precision=args.min_precision,
            min_recall=args.min_recall,
            max_p95_latency_ms=args.max_p95_ms,
            max_partial_ratio=args.max_partial_ratio,
            max_rate_limited_ratio=args.max_rate_limited_ratio,
        )
    except BenchmarkInputError as exc:
        print("spider benchmark: " + str(exc), file=sys.stderr)
        return 2
    result["gate"] = gate
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if gate["passed"] else GATE_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())
