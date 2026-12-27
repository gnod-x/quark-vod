#!/usr/bin/env python3
"""Probe explicitly selected, disabled Spider candidates with a fixed budget.

The command reads only the supplied catalog.  It never loads production search
settings, opens Quark shares, enables nodes, or executes downloaded site code.
Only native adapters and source-reviewed production DSL references are allowed.
"""

import argparse
import hashlib
import ipaddress
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

import httpx


APP_PATH = Path(__file__).resolve().parents[1] / "apps/server/src"
if str(APP_PATH) not in sys.path:
    sys.path.insert(0, str(APP_PATH))

from quark_vod.engine.search import search_plugins
from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block
from quark_vod.engine.search.search_spiders import (
    CmsJsonSpider,
    CmsXmlSpider,
    DslHtmlSpider,
    PanWebShareHJSpider,
    PanWebShareSpider,
    SpiderPage,
    _canonical_quark_candidate,
    _validate_detail_ids,
)


SCHEMA_VERSION = 1
MAX_CATALOG_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MIN_REQUEST_PAUSE_SECONDS = 3.0
POLICY = {
    "max_search_pages": 1,
    "max_details": 1,
    "retries": 0,
    "follow_redirects": False,
    "quark_requests": 0,
    "cloud_writes": 0,
    "min_request_pause_seconds": MIN_REQUEST_PAUSE_SECONDS,
}
_ADAPTERS = {
    "cms_json": CmsJsonSpider,
    "cms_xml": CmsXmlSpider,
    "panwebshare": PanWebShareSpider,
    "panwebshare_hj": PanWebShareHJSpider,
    "dsl_html": DslHtmlSpider,
}
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
_SHARE_TEXT = re.compile(r"https://pan\.quark\.cn/[^\s\"'<>，；]+", re.I)
_CONTENT_TYPES = frozenset({
    "text/html", "application/json", "application/xml", "text/xml", "text/plain",
})


def _is_public_probe_host(hostname):
    """Reject literal/private probe targets before any transport is created.

    Hostnames are deliberately not resolved here: DNS resolution would add an
    uncontrolled network step and could make a safe catalog change meaning
    between validation and the request. Literal IPs are still rejected unless
    they are globally routable; synthetic ``.invalid`` fixture hosts remain
    valid because tests inject an HTTPX transport.
    """
    if not isinstance(hostname, str) or hostname.casefold().rstrip(".") in {
            "localhost", "localhost.localdomain"}:
        return False
    try:
        address = ipaddress.ip_address(hostname.rstrip("."))
    except ValueError:
        return True
    return address.is_global


class CanaryInputError(ValueError):
    """Safe input error whose message never includes input values."""


class CanaryStop(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _no_duplicate_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise CanaryInputError("duplicate catalog field")
        value[key] = item
    return value


def load_catalog(path):
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_CATALOG_BYTES + 1)
        if len(raw) > MAX_CATALOG_BYTES:
            raise CanaryInputError("catalog is too large")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except CanaryInputError:
        raise
    except (OSError, UnicodeError, ValueError):
        raise CanaryInputError("catalog cannot be read") from None


def _validate_catalog(catalog, site_ids):
    if (not isinstance(catalog, dict) or set(catalog) != {"version", "nodes"}
            or type(catalog["version"]) is not int or catalog["version"] != 1):
        raise CanaryInputError("invalid catalog schema")
    try:
        snapshot = search_plugins.snapshot_from_nodes(catalog["nodes"])
    except (TypeError, ValueError):
        raise CanaryInputError("invalid catalog nodes") from None
    if (not isinstance(site_ids, (list, tuple)) or not site_ids
            or len(site_ids) > 32
            or any(not isinstance(item, str) or not _TAG.fullmatch(item)
                   for item in site_ids)
            or len(set(site_ids)) != len(site_ids)):
        raise CanaryInputError("explicit unique site selection is required")
    nodes = {node.id: node for node in snapshot.nodes}
    selected = []
    for site_id in site_ids:
        node = nodes.get(site_id)
        if node is None:
            raise CanaryInputError("selected site is missing")
        parts = urlsplit(node.base)
        if (node.enabled or node.provider != "spider" or node.spider not in _ADAPTERS
                or parts.scheme != "https"
                or not node.base.isascii()
                or re.fullmatch(r"[A-Za-z0-9.-]+", parts.hostname or "") is None
                or not _is_public_probe_host(parts.hostname)
                or parts.port is not None
                or search_plugins._is_quark_share_host(parts.hostname)):
            raise CanaryInputError("selected site is not a disabled HTTPS candidate")
        if node.spider_rule:
            from quark_vod.engine.search.spider_registry import get_rule

            try:
                ref, _ = get_rule(node.spider_rule, node.spider_rule_version,
                                  adapter=node.spider, base=node.base)
            except ValueError:
                raise CanaryInputError("selected rule is not reviewed for this origin") from None
            if ref.tier != "production":
                raise CanaryInputError("fixture rules cannot be probed")
        selected.append(node.as_dict())
    return selected


def _validate_query(keyword, fixture_version):
    if (not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in keyword)
            or re.search(r"https?://|www\.|(?:cookie|token|password|authorization)\s*[:=]",
                         keyword, re.I)):
        raise CanaryInputError("invalid public search keyword")
    if not isinstance(fixture_version, str) or not _TAG.fullmatch(fixture_version):
        raise CanaryInputError("invalid fixture version")
    return keyword.strip()


def _http_record():
    return {"attempted": False, "http_status": 0, "content_type": None,
            "response_bytes": 0, "elapsed_ms": 0.0}


def _challenge_reason(text):
    for pattern, reason in ((r"cf-chl-", "cf_chl_marker"),
                            (r"challenge-platform", "challenge_platform_marker"),
                            (r"turnstile", "turnstile_marker"),
                            (r"cf-browser-verification", "cf_browser_verification_marker"),
                            (r"captcha|验证码|安全验证|Just a moment", "challenge_text_marker")):
        if re.search(pattern, text, re.I):
            return reason
    return None


class _RequestPacer:
    """One serial audit run pauses between requests, including across sites."""

    def __init__(self):
        self.has_requested = False

    def wait(self):
        if not self.has_requested:
            return 0.0
        started = time.monotonic()
        time.sleep(MIN_REQUEST_PAUSE_SECONDS)
        return time.monotonic() - started

    def completed(self):
        self.has_requested = True


class _BoundedTransport:
    """Instance-local synchronous transport; no global patches or worker pool."""

    def __init__(self, node, deadline, report, transport, pacer):
        self.node = node
        self.deadline = deadline
        self.report = report
        self.transport = transport
        self.pacer = pacer
        self.spider = None
        self.stage = "search"

    def request(self, path, params=None, *, method="GET", json_body=None, headers=None):
        record = self.report[self.stage]
        if record["attempted"]:
            raise CanaryStop("budget_violation")
        from quark_vod.engine.search.spider_dsl import validate_headers

        try:
            safe_headers = validate_headers({} if headers is None else headers)
        except ValueError:
            raise CanaryStop("unsafe_target") from None
        reviewed = bool(self.node.get("spider_rule"))
        if (method not in {"GET", "POST"} or
                (not reviewed and (method != "GET" or json_body is not None or safe_headers)) or
                (method == "GET" and json_body is not None)):
            raise CanaryStop("unsafe_target")
        if method == "POST":
            from quark_vod.engine.search.spider_dsl import _validate_json_body

            try:
                _validate_json_body(json_body)
            except ValueError:
                raise CanaryStop("unsafe_target") from None
        try:
            target = urljoin(self.node["base"].rstrip("/") + "/", path)
            origin = urlsplit(self.node["base"])
            parsed = urlsplit(target)
            if (parsed.scheme != "https" or parsed.netloc != origin.netloc
                    or parsed.username is not None or parsed.password is not None
                    or parsed.fragment or parsed.port is not None
                    or search_plugins._is_quark_share_host(parsed.hostname)):
                raise CanaryStop("unsafe_target")
        except (TypeError, ValueError):
            raise CanaryStop("unsafe_target") from None
        if params:
            target += ("&" if "?" in target else "?") + urlencode(params)
        if self.deadline - time.monotonic() <= .02:
            raise CanaryStop("timeout")
        # Pacing belongs to the audit's wall-clock duration, not the site's
        # network budget. Preserve the same bounded remaining budget across
        # the pause, including when the previous request was another site.
        paused = self.pacer.wait()
        self.deadline += paused
        self.report["pacing_elapsed_ms"] += paused * 1000
        if self.spider is not None:
            self.spider.deadline = self.deadline
        remaining = min(self.node["timeout"], self.deadline - time.monotonic())
        if remaining <= .02:
            raise CanaryStop("timeout")
        record["attempted"] = True
        started = time.monotonic()
        request_deadline = min(self.deadline, started + remaining)
        # A fresh client for each request cannot carry Set-Cookie into detail.
        # trust_env=False also excludes proxy credentials and netrc auth.
        transport = self.transport or httpx.HTTPTransport(retries=0)
        try:
            with httpx.Client(transport=transport, trust_env=False,
                              follow_redirects=False,
                              headers={"User-Agent": "Quark-VOD-Spider-Canary/1",
                                       "Accept": "text/html,application/json,application/xml",
                                       "Accept-Encoding": "identity"}) as client:
                with client.stream(method, target, timeout=remaining,
                                   json=json_body, headers=safe_headers,
                                   follow_redirects=False) as response:
                    if time.monotonic() >= request_deadline:
                        raise CanaryStop("timeout")
                    record["http_status"] = response.status_code
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    record["content_type"] = content_type if content_type in _CONTENT_TYPES else "other"
                    if 300 <= response.status_code < 400:
                        self.report["redirect"] = True
                        raise CanaryStop("redirect")
                    if response.status_code == 429:
                        self.report["rate_limited"] = True
                        raise CanaryStop("rate_limited")
                    if not 200 <= response.status_code < 300:
                        raise CanaryStop("http_error")
                    # Avoid an unbounded decompression allocation before the
                    # decoded-byte limit can be checked. This audit client asks
                    # for identity and stops when an upstream ignores it.
                    if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
                        raise CanaryStop("unsupported_encoding")
                    length = response.headers.get("content-length", "")
                    if length.isdecimal() and (len(length) > 16 or int(length) > MAX_RESPONSE_BYTES):
                        raise CanaryStop("response_too_large")
                    body = bytearray()
                    # Check each transport chunk: a fixed output chunk size
                    # would buffer a slow trickle before checking deadline.
                    for chunk in response.iter_bytes():
                        record["response_bytes"] += len(chunk)
                        if record["response_bytes"] > MAX_RESPONSE_BYTES:
                            raise CanaryStop("response_too_large")
                        if time.monotonic() >= request_deadline:
                            raise CanaryStop("timeout")
                        body.extend(chunk)
                    if time.monotonic() >= request_deadline:
                        raise CanaryStop("timeout")
                    text = body.decode("utf-8", errors="replace")
                    challenge_reason = _challenge_reason(text)
                    if (_soft_block(text) or challenge_reason or re.search(
                            r"\bcaptcha\b|cf-chl-|challenge-platform|\bturnstile\b", text, re.I)):
                        self.report["rate_limited"] = True
                        self.report["challenge_reason"] = challenge_reason or "soft_block_marker"
                        raise CanaryStop("challenge")
                    return text
        except httpx.TimeoutException:
            raise CanaryStop("timeout") from None
        except httpx.TransportError:
            raise CanaryStop("connection_error") from None
        finally:
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
            self.pacer.completed()


def _candidate_identities(rows):
    candidates = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        for field in ("vod_content", "vod_play_url", "vod_play_id"):
            value = row.get(field)
            if not isinstance(value, str):
                continue
            for match in _SHARE_TEXT.finditer(value):
                try:
                    candidate = _canonical_quark_candidate(match.group().rstrip(".,。;)）"))
                except ValueError:
                    continue
                candidates.add(candidate.split("#", 1)[0])
    return candidates


def _detail_rows(spider, identifier):
    """Run one reviewed detail synchronously, avoiding runtime workers."""
    if isinstance(spider, PanWebShareSpider):
        _validate_detail_ids([identifier], pan_paths=True)
        rows = spider._detail(identifier)
        return [rows] if isinstance(rows, dict) else rows
    if isinstance(spider, DslHtmlSpider):
        _validate_detail_ids([identifier])
        return spider._detail(identifier)
    return spider.detailContent([identifier])


def _probe(node, keyword, fixture_version, transport, pacer):
    started = time.monotonic()
    report = {
        "site_id": node["id"], "host": urlsplit(node["base"]).hostname,
        "adapter": node["spider"], "query": keyword,
        "rule_name": node.get("spider_rule") or None,
        "rule_version": node.get("spider_rule_version"),
        "fixture_version": fixture_version,
        "node_fingerprint": "sha256:" + hashlib.sha256(json.dumps(
            node, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest(),
        "policy": dict(POLICY), "search": _http_record(), "detail": _http_record(),
        "search_rows": 0, "detail_attempted": False,
        "detail_id_match_ratio": None, "candidate_count": 0,
        "partial": False, "redirect": False, "rate_limited": False,
        "challenge_reason": None,
        "status": "unavailable", "stop_reason": None,
        "identity_verified": False, "quark_usable": False,
        "network_budget_ms": min(14.0, node["timeout"] * 2) * 1000,
        "pacing_elapsed_ms": 0.0,
    }
    deadline = started + min(14.0, node["timeout"] * 2)
    bounded = _BoundedTransport(node, deadline, report, transport, pacer)
    spider = _ADAPTERS[node["spider"]]()
    spider.init(node, deadline)
    bounded.spider = spider
    # Only this instance uses the canary transport. Production helpers, caches,
    # circuit state and search configuration are never called or patched.
    spider.request = bounded.request
    try:
        page = spider.searchContent(keyword, False, "1")
        if not isinstance(page, SpiderPage) or not isinstance(page.rows, list):
            raise CanaryStop("protocol_error")
        report["search_rows"] = len(page.rows)
        if page.partial or page.malformed or any(not isinstance(row, dict) for row in page.rows):
            raise CanaryStop("search_partial")
        candidates = _candidate_identities(page.rows)
        report["candidate_count"] = len(candidates)
        if not page.rows:
            report.update(status="not_found", stop_reason="search_empty")
        else:
            first = page.rows[0]
            raw_id = first.get("vod_id")
            identifier = str(raw_id).strip() if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
            if not _candidate_identities([first]):
                try:
                    _validate_detail_ids([identifier], pan_paths=isinstance(spider, PanWebShareSpider))
                except ValueError:
                    raise CanaryStop("no_safe_detail") from None
                bounded.stage = "detail"
                rows = _detail_rows(spider, identifier)
                report["detail_attempted"] = report["detail"]["attempted"]
                if not isinstance(rows, list):
                    raise CanaryStop("protocol_error")
                matches = [row for row in rows if isinstance(row, dict)
                           and str(row.get("vod_id", "")).strip() == identifier]
                report["detail_id_match_ratio"] = len(matches) / len(rows) if rows else 0.0
                if len(matches) != len(rows) or not rows:
                    raise CanaryStop("detail_id_mismatch")
                if getattr(rows, "errors", ()):
                    raise CanaryStop("detail_partial")
                candidates.update(_candidate_identities(rows))
            report.update(status="candidate_found" if candidates else "not_found",
                          stop_reason="candidate_found" if candidates else "no_candidate")
        report["candidate_count"] = len(candidates)
    except CanaryStop as exc:
        report.update(partial=True, stop_reason=exc.reason)
        if report["search_rows"]:
            report["status"] = "partial"
    except (TimeoutError, httpx.TimeoutException):
        report.update(partial=True, stop_reason="timeout")
    except ProviderRateLimited:
        report.update(partial=True, rate_limited=True, stop_reason="challenge")
    except Exception:
        # Exception text, upstream IDs, titles, URLs and headers are untrusted.
        report.update(partial=True, stop_reason="protocol_error")
    if report["partial"] and report["search_rows"]:
        report["status"] = "partial"
    report["detail_attempted"] = report["detail"]["attempted"]
    report["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
    report["pacing_elapsed_ms"] = round(report["pacing_elapsed_ms"], 3)
    report["network_elapsed_ms"] = round(
        report["search"]["elapsed_ms"] + report["detail"]["elapsed_ms"], 3)
    return report


def run_canary(catalog, site_ids, keyword, fixture_version, *, transport=None):
    """Return serial, bounded, URL-free reports for explicit candidate IDs.

    ``transport`` is a test-only HTTPX transport injection; the CLI never
    accepts transport, proxy, code, header, or endpoint overrides.
    """
    keyword = _validate_query(keyword, fixture_version)
    nodes = _validate_catalog(catalog, site_ids)
    reports = []
    pacer = _RequestPacer()
    for node in nodes:
        reports.append(_probe(node, keyword, fixture_version, transport, pacer))
    return {"schema_version": SCHEMA_VERSION, "policy": dict(POLICY), "sites": reports}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path, help="Explicit disabled-candidate JSON catalog")
    parser.add_argument("--site", action="append", required=True, help="Candidate ID; repeat to probe serially")
    parser.add_argument("--keyword", required=True, help="One public work title")
    parser.add_argument("--fixture-version", required=True, help="Reviewed parser fixture version")
    args = parser.parse_args(argv)
    try:
        result = run_canary(load_catalog(args.catalog), args.site, args.keyword,
                            args.fixture_version)
    except CanaryInputError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if all(not row["partial"] for row in result["sites"]) else 3


if __name__ == "__main__":
    raise SystemExit(main())
