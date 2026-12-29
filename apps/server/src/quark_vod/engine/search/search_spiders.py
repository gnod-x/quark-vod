"""Small, native search-spider runtime with a CatVod-style site contract.

Site behavior is implemented by reviewed Python adapters in this package. The
search configuration selects an adapter; it never contains or downloads code.
"""
from collections import OrderedDict
import re
import threading
import time

# Preserve the Spider API and the single adapter registry used by embedders.
from quark_vod.engine.search.spider_adapters import (
    CmsJsonSpider, CmsXmlSpider, DslHtmlSpider, PanWebShareHJSpider, PanWebShareSpider,
    Spider, SpiderActionResult, SpiderCapabilities, SpiderDetails, SpiderHome, SpiderPage,
    SpiderPlay, UnsupportedSpiderCapability, _SPIDERS, _canonical_drive_candidate,
    _canonical_quark_candidate, _detail_result, _pan_video_rows, _validate_detail_ids,
    spider_capability_map, spider_names,
)

_SEARCH_PATH_MEMORY = OrderedDict()
_SEARCH_PATH_MEMORY_LOCK = threading.RLock()
_SEARCH_PATH_MEMORY_TTL = 6 * 3600
_SEARCH_PATH_MEMORY_MAX = 128


def _clear_search_path_memory():
    with _SEARCH_PATH_MEMORY_LOCK:
        _SEARCH_PATH_MEMORY.clear()


def _search_path_candidates(spider):
    configured = spider.path or '/search'
    paths = [("query", configured),
             ("query", "/index.php/vod/search.html"),
             ("query", "/vodsearch/-------------.html"),
             ("path_wd", "/index.php/vod/search/wd/{keyword}.html"),
             ("query", "/search.html")]
    result = []
    seen = set()
    for path in paths:
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result


def _memory_key(node, spider):
    return (spider.base, node.get('spider', ''), spider.path, spider.query_param)


def _remember_search_path(key, path):
    with _SEARCH_PATH_MEMORY_LOCK:
        _SEARCH_PATH_MEMORY[key] = (time.monotonic(), path)
        _SEARCH_PATH_MEMORY.move_to_end(key)
        while len(_SEARCH_PATH_MEMORY) > _SEARCH_PATH_MEMORY_MAX:
            _SEARCH_PATH_MEMORY.popitem(last=False)


def _get_search_path(key):
    with _SEARCH_PATH_MEMORY_LOCK:
        value = _SEARCH_PATH_MEMORY.get(key)
        if not value:
            return ''
        if time.monotonic() - value[0] > _SEARCH_PATH_MEMORY_TTL:
            _SEARCH_PATH_MEMORY.pop(key, None)
            return ''
        _SEARCH_PATH_MEMORY.move_to_end(key)
        return value[1]


def _forget_search_path(key):
    with _SEARCH_PATH_MEMORY_LOCK:
        _SEARCH_PATH_MEMORY.pop(key, None)


def fetch_spider(node, keyword, limit, max_pages):
    """Run one reviewed adapter and normalize VOD records to enabled drive candidates."""
    from quark_vod.engine.search.search_runtime import (
        ERROR_CLASSES,
        ProviderRateLimited,
        _error_class,
        _error_status,
        extract_drive_links_and_pwd,
    )
    from quark_vod.infrastructure.drives.catalogue import canonical_share

    started = time.monotonic()
    timeout = max(.1, float(node.get("timeout", 4)))
    deadline = min(started + min(22.0, timeout * 3), node.get("_request_deadline", float("inf")))
    report = {"errors": 0, "pages": 0, "details": 0, "truncated": False,
              "partial": False}
    factory = _SPIDERS.get(node.get("spider", ""))
    if factory is None:
        raise ValueError("unknown Spider adapter")
    spider = factory()
    spider.init(node, deadline)
    allow_fallback = bool(node.get('spider') in ('panwebshare', 'panwebshare_hj')
                          and node.get('_allow_path_fallback', True))
    memory_key = _memory_key(node, spider)
    attempted_paths = []
    if allow_fallback:
        remembered = _get_search_path(memory_key)
        attempted_paths = ([remembered] if remembered else []) + [p for p in _search_path_candidates(spider) if p != remembered]

    page_limit = max(1, min(int(max_pages), 3))
    candidate_limit = max(1, int(limit))
    candidates = {}
    page = 1
    last_page_count = None
    last_page_had_rows = False
    current_ids = set()
    while page <= page_limit and time.monotonic() < deadline:
        try:
            if page == 1 and allow_fallback and attempted_paths:
                response = None
                last_404_exc = None
                for candidate_spec in attempted_paths:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Spider deadline")
                    spider._search_spec = candidate_spec
                    spider.next_url = None
                    spider._next_page_number = 1
                    try:
                        response = spider.searchContent(keyword, False, '1')
                        if isinstance(response, SpiderPage) and response.rows:
                            _remember_search_path(memory_key, candidate_spec)
                        break
                    except Exception as candidate_exc:
                        status = _error_status(candidate_exc)
                        if status in (404, 410):
                            last_404_exc = candidate_exc
                            if _get_search_path(memory_key) == candidate_spec:
                                _forget_search_path(memory_key)
                            continue
                        raise
                if response is None:
                    if last_404_exc is not None:
                        raise last_404_exc
                    raise ValueError("invalid Spider page")
            else:
                response = spider.searchContent(keyword, False, str(page))
            if not isinstance(response, SpiderPage) or not isinstance(response.rows, list):
                raise ValueError("invalid Spider page")
            report["pages"] += 1
            report["partial"] = report["partial"] or bool(response.partial)
            last_page_count = response.page_count
            if response.malformed:
                report["errors"] += response.malformed
                report["partial"] = True
            rows = [row for row in response.rows if isinstance(row, dict)]
            last_page_had_rows = bool(rows)
            terms = [part.casefold() for part in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", keyword)
                     if part]
            indexed_rows = list(enumerate(rows))
            indexed_rows.sort(key=lambda pair: (
                -sum(term in str(pair[1].get("vod_name", "")).casefold() for term in terms),
                pair[0]))
            requested = []
            names_by_id = {}
            for _, row in indexed_rows:
                raw_name = row.get("vod_name")
                name = " ".join(raw_name.split())[:1000] if isinstance(raw_name, str) else ""
                values = "\n".join(row.get(key, "") for key in
                                    ("vod_content", "vod_play_url", "vod_play_id")
                                    if isinstance(row.get(key, ""), str))
                links = extract_drive_links_and_pwd(values)
                raw_id = row.get("vod_id")
                identifier = (str(raw_id).strip() if isinstance(raw_id, (str, int))
                              and not isinstance(raw_id, bool) else "")
                if links and name:
                    for link in links:
                        key = canonical_share(link)
                        if key:
                            candidates.setdefault(key, {"source": node["key"], "name": name,
                                                        "share_url": link})
                elif links:
                    report["errors"] += 1
                    report["partial"] = True
                if links:
                    continue
                if ((not name and node.get("spider") not in ("panwebshare", "panwebshare_hj"))
                        or not identifier or len(identifier) > 128
                        or any(ord(char) < 33 or ord(char) == 127 for char in identifier)
                        or "," in identifier):
                    report["errors"] += 1
                    report["partial"] = True
                    continue
                names_by_id.setdefault(identifier, name)
                if identifier not in current_ids and identifier not in requested and len(requested) < 30:
                    requested.append(identifier)

            if len(candidates) < candidate_limit and requested and time.monotonic() < deadline:
                try:
                    detail_result = spider.detailContent(requested)
                    if isinstance(detail_result, tuple) and len(detail_result) == 2:
                        detail_rows, detail_errors = detail_result
                    else:
                        detail_rows = detail_result
                        detail_errors = getattr(detail_result, "errors", ())
                    if not isinstance(detail_rows, list):
                        raise ValueError("invalid Spider detail")
                    report["details"] += len(detail_rows)
                    if detail_errors:
                        entries = detail_errors if isinstance(detail_errors, list) else [{}] * int(detail_errors)
                        report["errors"] += len(entries)
                        report["partial"] = True
                        error_classes = [entry.get("error_class") for entry in entries
                                         if isinstance(entry, dict) and entry.get("error_class") in ERROR_CLASSES]
                        if error_classes and not report.get("error_class"):
                            report["error_class"] = error_classes[0]
                        statuses = [entry.get("http_status", 0) for entry in entries
                                    if isinstance(entry, dict) and entry.get("http_status", 0)]
                        if statuses and not report.get("http_status"):
                            report["http_status"] = statuses[0]
                        report["redirect"] = report.get("redirect", False) or any(
                            isinstance(entry, dict) and entry.get("redirect") for entry in entries)
                        report["rate_limited"] = report.get("rate_limited", False) or any(
                            isinstance(entry, dict) and entry.get("rate_limited") for entry in entries)
                    seen_ids = set()
                    for row in detail_rows:
                        if not isinstance(row, dict):
                            report["errors"] += 1
                            report["partial"] = True
                            continue
                        raw_id = row.get("vod_id")
                        identifier = (str(raw_id).strip() if isinstance(raw_id, (str, int))
                                      and not isinstance(raw_id, bool) else "")
                        if identifier not in names_by_id:
                            report["errors"] += 1
                            report["partial"] = True
                            continue
                        seen_ids.add(identifier)
                        title_rows = row.get("_spider_titles")
                        spider_title = next((value.strip() for value in title_rows
                                             if isinstance(value, str) and value.strip()), "") \
                            if isinstance(title_rows, list) else ""
                        # Search cards are often the best title source and are
                        # kept ahead of provider-specific detail headings.
                        name = names_by_id[identifier] or spider_title or row.get("vod_name") or keyword
                        values = "\n".join(row.get(key, "") for key in
                                            ("vod_content", "vod_play_url", "vod_play_id")
                                            if isinstance(row.get(key, ""), str))
                        for link in extract_drive_links_and_pwd(values):
                            key = canonical_share(link)
                            if key:
                                candidates.setdefault(key, {"source": node["key"], "name": name,
                                                            "share_url": link})
                    if len(seen_ids) < len(requested):
                        report["errors"] += len(requested) - len(seen_ids)
                        report["partial"] = True
                except Exception as exc:
                    report["errors"] += 1
                    report["partial"] = True
                    report["http_status"] = _error_status(exc)
                    report["error_class"] = _error_class(exc, report["http_status"])
                    report["redirect"] = bool(getattr(exc, "redirect", False))
                    report["rate_limited"] = (report.get("rate_limited", False)
                                               or report["http_status"] == 429
                                               or isinstance(exc, ProviderRateLimited))
            current_ids.update(requested)
            if len(candidates) >= candidate_limit:
                if (len(rows) > candidate_limit or response.page_count is None
                        or response.page_count > page):
                    report["truncated"] = True
                break
            if not rows:
                if response.page_count is not None and response.page_count > page:
                    report["errors"] += 1
                    report["partial"] = True
                break
            if response.page_count is not None and response.page_count <= page:
                break
            if time.monotonic() >= deadline:
                report["truncated"] = True
                report["partial"] = True
                break
            page += 1
        except Exception as exc:
            report["errors"] += 1
            report["partial"] = True
            report["http_status"] = _error_status(exc)
            report["error_class"] = _error_class(exc, report["http_status"])
            report["redirect"] = bool(getattr(exc, "redirect", False))
            report["rate_limited"] = (report["http_status"] == 429
                                       or isinstance(exc, ProviderRateLimited))
            break

    items = list(candidates.values())[:candidate_limit]
    if page > page_limit and last_page_had_rows and (last_page_count is None or last_page_count > page_limit):
        report["truncated"] = True
    if getattr(spider, "next_url", None) and page >= page_limit:
        report["truncated"] = True
    if time.monotonic() >= deadline and len(items) < candidate_limit:
        report["truncated"] = True
    report["upstream_partial"] = bool(report["partial"])
    report["partial"] = report["partial"] or report["truncated"]
    report["candidates"] = len(items)
    report["seconds"] = round(time.monotonic() - started, 3)
    return items, report
