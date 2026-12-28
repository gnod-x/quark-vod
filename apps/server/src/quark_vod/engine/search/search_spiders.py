"""Small, native search-spider runtime with a CatVod-style site contract.

Site behavior is implemented by reviewed Python adapters in this package. The
search configuration selects an adapter; it never contains or downloads code.
"""
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import dataclass, field
import json
import re
import threading
import time
from collections import OrderedDict
from urllib.parse import quote, urlencode, urljoin, urlsplit
import xml.etree.ElementTree as ET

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


@dataclass(frozen=True)
class SpiderPage:
    rows: list
    page_count: int | None = None
    malformed: int = 0
    page: int | None = None
    total: int | None = None
    filters: list = field(default_factory=list)
    partial: bool = False


class SpiderDetails(list):
    """List-compatible detail result with bounded alignment diagnostics.

    CatVod callers traditionally treat ``detailContent`` as a list. Keeping
    that shape preserves the lifecycle contract while exposing safe
    ``errors``/``partial`` metadata to callers that need to distinguish an
    incomplete response from a valid empty detail list.
    """

    def __init__(self, rows=(), errors=()):
        super().__init__(rows)
        self.errors = list(errors)
        self.partial = bool(self.errors)


@dataclass(frozen=True)
class SpiderCapabilities:
    """可选生命周期能力；配置不能凭空启用未实现的方法。"""

    home: bool = False
    home_video: bool = False
    category: bool = False
    player: bool = True
    action: bool = False
    local_search: bool = False

    def as_dict(self):
        return {
            "home": self.home,
            "home_video": self.home_video,
            "category": self.category,
            "player": self.player,
            "action": self.action,
            "local_search": self.local_search,
        }


@dataclass(frozen=True)
class SpiderHome:
    classes: list = field(default_factory=list)
    filters: list = field(default_factory=list)
    videos: list = field(default_factory=list)
    partial: bool = False


@dataclass(frozen=True)
class SpiderPlay:
    """安全的候选播放记录，不代表已访问或解析夸克分享。"""

    flag: str
    id: str
    share_url: str | None = None
    parse: bool = False
    headers: dict = field(default_factory=dict)
    candidate_name: str = ""
    partial: bool = False


@dataclass(frozen=True)
class SpiderActionResult:
    action: str
    consumed: bool = False
    data: dict = field(default_factory=dict)
    partial: bool = False


class UnsupportedSpiderCapability(NotImplementedError):
    """适配器没有实现请求的可选生命周期能力。"""

    def __init__(self, capability):
        self.capability = str(capability)
        super().__init__(self.capability)


def _safe_text(value, maximum=256):
    if not isinstance(value, str):
        raise ValueError("Spider text must be a string")
    value = value.strip()
    if not value or len(value) > maximum or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("invalid Spider text")
    return value


def _canonical_drive_candidate(value):
    """Validate a share candidate without making a network request."""
    from urllib.parse import urlsplit

    value = _safe_text(value, 2048)
    parsed = urlsplit(value)
    from quark_vod.infrastructure.drives.catalogue import parse_share
    from quark_vod.engine.drives.admission import require_drive
    ref = parse_share(value)
    if ref.drive_id != "quark":
        if parsed.scheme.casefold() != "https":
            raise ValueError("invalid Spider share candidate")
        require_drive(ref, "inspect")
        return ref.canonical_url + ("#pwd=" + ref.password if ref.password else "")
    if (parsed.scheme.casefold() != "https" or parsed.hostname is None or
            parsed.hostname.casefold() != "pan.quark.cn" or
            parsed.port is not None or parsed.username is not None or
            parsed.password is not None):
        raise ValueError("invalid Spider share candidate")
    if (not re.fullmatch(r"/s/[A-Za-z0-9_-]+", parsed.path) or
            parsed.query or ("#" in value and
                             not re.fullmatch(r"pwd=[A-Za-z0-9]{4}", parsed.fragment))):
        raise ValueError("invalid Spider share candidate")
    result = "https://pan.quark.cn" + parsed.path
    if parsed.fragment:
        result += "#" + parsed.fragment
    return result


def _canonical_quark_candidate(value):
    """Legacy Quark-only canary boundary; general playback uses drive parsing."""
    from quark_vod.infrastructure.drives.catalogue import parse_share
    if parse_share(_safe_text(value, 2048)).drive_id != "quark":
        raise ValueError("invalid Spider Quark candidate")
    return _canonical_drive_candidate(value)


_DETAIL_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_PAN_DETAIL_PATH = re.compile(
    r"/(?:index\.php/vod/detail/id/[0-9]+|voddetail/[0-9]+|vod/[0-9]+|detail/[0-9]+|play/[0-9]+-[0-9]+-[0-9]+)\.html\Z"
)
_PAN_TYPE_PATH = re.compile(r"/(?:index\.php/vod/type/id/[0-9]+|vod/type/id/[0-9]+)\.html\Z")


def _pan_video_rows(body, *, limit=200):
    """Extract named detail cards from a PanWebShare/MacCMS HTML page.

    The route check is deliberately stricter than a generic anchor scraper:
    only the reviewed detail URL forms become VOD rows.  Images, external
    links, pagination and arbitrary actions therefore cannot leak into the
    lifecycle result.
    """
    from quark_vod.engine.search.spider_dsl import RuleError, _parse_html_document, _select_nodes

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise RuleError("invalid selector limit")
    root = _parse_html_document(body)

    # Card scoped extraction avoids the global navigation anchor cap.
    rows = []
    seen = set()
    for selector in ("div.module-card-item", "div.module-search-item", "li.vodlist_item"):
        for card in _select_nodes(root, selector, limit):
            selected = None
            for title_selector in ("div.module-card-item-title a", "h4 a", "h3 a", "a"):
                for anchor in _select_nodes(card, title_selector, 1000):
                    path = anchor.attrs.get("href", "").split('?', 1)[0].split('#', 1)[0]
                    name = " ".join((anchor.plain_text() or anchor.attrs.get("title", "")).split())[:1000]
                    if _PAN_DETAIL_PATH.fullmatch(path) and name:
                        selected = (path, name)
                        break
                if selected:
                    break
            if selected and selected[0] not in seen:
                seen.add(selected[0])
                rows.append({"vod_id": selected[0], "vod_name": selected[1]})
                if len(rows) >= limit:
                    return rows
        if rows:
            return rows
    for anchor in _select_nodes(root, "a", limit):
        path = anchor.attrs.get("href", "").split("?", 1)[0].split("#", 1)[0]
        if not _PAN_DETAIL_PATH.fullmatch(path) or path in seen:
            continue
        name = " ".join((anchor.plain_text() or anchor.attrs.get("title", "")).split())[:1000]
        if not name:
            continue
        seen.add(path)
        rows.append({"vod_id": path, "vod_name": name})
    return rows


def _pan_category_rows(body, *, limit=100):
    """Extract safe numeric MacCMS category links and their labels."""
    from quark_vod.engine.search.spider_dsl import select_html

    hrefs = select_html(body, "a", "href", limit=limit)
    titles = select_html(body, "a", "text", limit=limit)
    rows = []
    seen = set()
    for href, title in zip(hrefs, titles):
        if not isinstance(href, str):
            continue
        path = href.split("?", 1)[0].split("#", 1)[0]
        match = _PAN_TYPE_PATH.fullmatch(path)
        if match is None or path in seen:
            continue
        name = " ".join(title.split())[:128] if isinstance(title, str) else ""
        if not name:
            continue
        seen.add(path)
        rows.append({"id": path.rsplit("/", 1)[-1][:-5], "name": name})
    return rows


def _pan_category_next(body, current, base):
    """Return a same-origin category next URL for bounded pagination."""
    from html import unescape

    origin = urlsplit(base)
    for match in re.finditer(r"<a\b([^>]*?)>(.*?)</a>", body or "", re.I | re.S):
        label = unescape(re.sub(r"<[^>]+>", "", match.group(2))).strip()
        if not ("下一页" in label or label.casefold() in {"next", ">", "›", "»"}
                or re.search(r"rel=[\"']next", match.group(1), re.I)):
            continue
        href = re.search(r"href=[\"']([^\"']+)", match.group(1), re.I)
        if href is None:
            continue
        target = urljoin(current, unescape(href.group(1)))
        if not urlsplit(target).scheme:
            target = urljoin(base.rstrip("/") + "/", target.lstrip("/"))
        parsed = urlsplit(target)
        if (parsed.scheme == origin.scheme and parsed.netloc == origin.netloc
                and re.fullmatch(r"/(?:index\.php/)?vod/type/id/[0-9]+/page/[0-9]+\.html", parsed.path)
                and target != current):
            return target
    return None


def _validate_detail_ids(ids, *, pan_paths=False):
    """Apply one bounded input contract before any adapter starts requests."""
    if not isinstance(ids, (list, tuple)) or len(ids) > 30:
        raise ValueError("invalid Spider detail ids")
    result = []
    seen = set()
    for value in ids:
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str) or not value or len(value) > 128:
            raise ValueError("invalid Spider detail id")
        if pan_paths:
            valid = _PAN_DETAIL_PATH.fullmatch(value) is not None
        else:
            valid = (_DETAIL_IDENTIFIER.fullmatch(value) is not None and ".." not in value)
        if not valid or value in seen:
            raise ValueError("invalid Spider detail id")
        seen.add(value)
        result.append(value)
    return result


def _align_detail_rows(requested_ids, rows):
    """Keep only details whose IDs exactly match the requested batch.

    CMS endpoints sometimes return stale, duplicated, or unrelated records.
    The adapter must not expose those rows to a direct lifecycle caller.  The
    diagnostics deliberately contain only safe reason codes; upstream IDs and
    titles from rejected rows are not copied into the result.
    """
    requested = set(requested_ids)
    seen = set()
    valid = []
    errors = []
    for row in rows:
        if not isinstance(row, dict):
            errors.append({"reason": "malformed_detail"})
            continue
        raw_id = row.get("vod_id")
        identifier = (str(raw_id).strip()
                      if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
                      else "")
        if not identifier or identifier not in requested:
            errors.append({"reason": "unexpected_detail"})
            continue
        if identifier in seen:
            errors.append({"reason": "duplicate_detail"})
            continue
        seen.add(identifier)
        valid.append(row)
    errors.extend({"reason": "missing_detail"} for _ in (requested - seen))
    return valid, errors


def _detail_result(ids, result):
    """Normalize an adapter detail result for direct lifecycle callers."""
    identifiers = _validate_detail_ids(ids)
    if not identifiers:
        return SpiderDetails()
    if isinstance(result, tuple) and len(result) == 2:
        rows, errors = result
    else:
        rows = result
        errors = getattr(result, "errors", ())
    if not isinstance(rows, list):
        rows = []
        errors = [*errors] if isinstance(errors, (list, tuple)) else []
        errors.append({"reason": "malformed_detail_response"})
    aligned, alignment_errors = _align_detail_rows(identifiers, rows)
    safe_errors = []
    for item in errors if isinstance(errors, (list, tuple)) else ():
        if not isinstance(item, dict):
            safe_errors.append({"reason": "detail_request_failed"})
            continue
        safe = {}
        reason = item.get("reason")
        if isinstance(reason, str) and reason in {
                "malformed_detail", "unexpected_detail", "duplicate_detail",
                "missing_detail", "malformed_detail_response", "detail_request_failed"}:
            safe["reason"] = reason
        for key in ("http_status", "redirect", "rate_limited"):
            if key in item and isinstance(item[key], (bool, int)) and not isinstance(item[key], str):
                safe[key] = item[key]
        from quark_vod.engine.search.panshare_matrix import ERROR_CLASSES
        if item.get("error_class") in ERROR_CLASSES:
            safe["error_class"] = item["error_class"]
        safe_errors.append(safe or {"reason": "detail_request_failed"})
    return SpiderDetails(aligned, [*safe_errors, *alignment_errors])


class Spider:
    """CatVod-style lifecycle contract with optional, safe capabilities.

    Existing adapters only need ``init``, ``searchContent`` and
    ``detailContent``. Optional methods fail explicitly instead of returning
    an indistinguishable empty result.
    """

    def init(self, node, deadline):
        self.node = node
        self.deadline = deadline
        self.base = node["base"].rstrip("/")
        self.path = node["path"]
        self.query_param = node["query_param"]
        self._local_index = {}

    def capabilities(self):
        return SpiderCapabilities(player=True, local_search=bool(self._local_index))

    def request(self, path, params=None, *, method="GET", json_body=None, headers=None):
        from quark_vod.engine.search.panshare_matrix import _http_request
        from quark_vod.engine.search.spider_dsl import validate_headers

        if not isinstance(method, str) or method not in {"GET", "POST"}:
            raise ValueError("unsupported Spider request method")
        if (method == "GET" and json_body is not None) or (method == "POST" and
                not isinstance(json_body, dict)):
            raise ValueError("invalid Spider request body")
        safe_headers = validate_headers({} if headers is None else headers)
        if json_body is not None:
            encoded_body = json.dumps(json_body, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8")
            if len(encoded_body) > 16 * 1024:
                raise ValueError("Spider request body too large")

        target = urljoin(self.base + "/", path)
        base_parts = urlsplit(self.base)
        target_parts = urlsplit(target)
        if (target_parts.scheme != base_parts.scheme or
                target_parts.netloc != base_parts.netloc or
                target_parts.username is not None or target_parts.password is not None):
            raise ValueError("Spider request outside configured origin")
        from quark_vod.engine.search.search_plugins import _is_drive_share_host

        if (_is_drive_share_host(base_parts.hostname) or
                _is_drive_share_host(target_parts.hostname)):
            raise ValueError("Quark share origin is forbidden")
        if params:
            target += ("&" if "?" in target else "?") + urlencode(params)
        remaining = min(float(self.node.get("timeout", 4)), self.deadline - time.monotonic())
        if remaining <= .02:
            raise TimeoutError("Spider deadline")
        if method == "GET" and not safe_headers:
            return _http_request(target, remaining, public=True)
        return _http_request(target, remaining, method=method,
                             json_body=json_body, headers=safe_headers or None, public=True)

    def request_rule(self, section, *, keyword="", page=1, id="", tid=""):
        from quark_vod.engine.search.spider_dsl import render_json_body, render_url

        path = render_url(section["url_template"], keyword=keyword, page=page,
                          id=id, tid=tid)
        method = section.get("method", "GET")
        body_template = section.get("body")
        body = (render_json_body(body_template, keyword=keyword, page=page,
                                 id=id, tid=tid)
                if body_template is not None else None)
        return self.request(path.lstrip("/"), method=method,
                            json_body=body,
                            headers=section.get("headers"))

    def searchContent(self, keyword, quick, page):
        raise NotImplementedError

    def detailContent(self, ids):
        raise NotImplementedError

    def homeContent(self, filter=False):
        raise UnsupportedSpiderCapability("home")

    def homeVideoContent(self):
        raise UnsupportedSpiderCapability("home_video")

    def categoryContent(self, tid, page, filter=None, extend=None):
        _safe_text(tid, 128)
        if not isinstance(page, (str, int)) or isinstance(page, bool):
            raise ValueError("invalid Spider category page")
        raise UnsupportedSpiderCapability("category")

    def playerContent(self, flag, id, vip=False):
        """Return a validated drive candidate without opening its URL.

        A site adapter may override this for a reviewed local mapping, but
        arbitrary media URLs, cookies and remote parsers are never accepted.
        """
        _safe_text(flag, 64)
        if not isinstance(vip, bool):
            raise ValueError("invalid Spider vip flag")
        share_url = _canonical_drive_candidate(id)
        return SpiderPlay(flag=flag, id=share_url, share_url=share_url)

    def playContent(self, url):
        """Normalize a player result without resolving its share or media URL."""
        share_url = _canonical_drive_candidate(url)
        from quark_vod.infrastructure.drives.catalogue import parse_share
        return SpiderPlay(flag=parse_share(share_url).drive_id, id=share_url, share_url=share_url)

    def action(self, action, value=None):
        _safe_text(action, 64)
        raise UnsupportedSpiderCapability("action")

    def localSearch(self, keyword):
        """Search the adapter's in-memory index only; never performs HTTP."""
        keyword = _safe_text(keyword, 256).casefold()
        rows = []
        for key, values in self._local_index.items():
            if keyword in key.casefold():
                rows.extend(values)
        if not self._local_index:
            raise UnsupportedSpiderCapability("local_search")
        return SpiderPage(rows=rows, page=1, page_count=1)

    def _remember(self, rows):
        """Keep a bounded local index for explicit, zero-network localSearch."""
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            name = row.get("vod_name")
            if not isinstance(name, str) or not name.strip():
                continue
            key = " ".join(name.split())[:256]
            bucket = self._local_index.setdefault(key, [])
            if row not in bucket:
                bucket.append(row)
            if len(bucket) > 20:
                del bucket[:-20]
        while len(self._local_index) > 200:
            self._local_index.pop(next(iter(self._local_index)))


class PanWebShareSpider(Spider):
    """Native adapter for the PanWebShare family used by local TVBox sites."""

    def init(self, node, deadline):
        super().init(node, deadline)
        self.next_url = None
        self._next_page_number = 1
        self._category_next_url = None
        self._category_next_page_number = 1
        self._allow_path_fallback = False
        self._search_spec = ("query", self.path)

    def _search_first_page_url(self, keyword):
        kind, path = self._search_spec
        if kind == "path_wd":
            return self.base + path.format(keyword=quote(keyword, safe=""))
        return self.base + path + "?" + urlencode({self.query_param: keyword})

    def capabilities(self):
        base = super().capabilities()
        return SpiderCapabilities(home=True, home_video=True, category=True,
                                  player=base.player, local_search=base.local_search)

    def homeContent(self, filter=False):
        """Read public category links from the same-origin home page."""
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block

        if not isinstance(filter, bool):
            raise ValueError("invalid Spider home filter flag")
        body = self.request("/")
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        classes = _pan_category_rows(body)
        return SpiderHome(classes=classes)

    def homeVideoContent(self):
        """Return bounded video cards visible on the public home page."""
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block

        body = self.request("/")
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        rows = _pan_video_rows(body)
        self._remember(rows)
        return SpiderPage(rows=rows, page=1, page_count=1)

    def categoryContent(self, tid, page, filter=None, extend=None):
        """Fetch a numeric MacCMS category using its bounded page route."""
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block

        if isinstance(tid, int) and not isinstance(tid, bool):
            tid = str(tid)
        if (not isinstance(tid, str) or
                not re.fullmatch(r"[0-9]{1,9}", tid.strip())):
            raise ValueError("invalid Spider category id")
        identifier = tid.strip()
        page_number = _page_count(page)
        if page_number is None or not 1 <= page_number <= 10000:
            raise ValueError("invalid Spider category page")
        if filter not in (None, False, True) or extend not in (None, {}, False):
            raise UnsupportedSpiderCapability("category_filter")
        if page_number == 1:
            current = f"/index.php/vod/type/id/{identifier}.html"
            self._category_next_page_number = 2
        else:
            if page_number != self._category_next_page_number:
                raise ValueError("invalid Spider category page sequence")
            current = self._category_next_url
        if not current:
            return SpiderPage([], page=page_number, page_count=page_number)
        body = self.request(current)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        rows = _pan_video_rows(body)
        self._remember(rows)
        self._category_next_url = _pan_category_next(body, current, self.base)
        if page_number > 1:
            self._category_next_page_number += 1
        return SpiderPage(rows=rows, page=page_number,
                          page_count=page_number + 1 if self._category_next_url else page_number)

    def searchContent(self, keyword, quick, page):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block, detail_paths, next_page

        keyword, quick, page_number = _validate_search_inputs(keyword, quick, page)
        if page_number == 1:
            current = self._search_first_page_url(keyword)
            self._next_page_number = 2
        else:
            if page_number != self._next_page_number:
                raise ValueError("invalid Spider page sequence")
            current = self.next_url
        if not current:
            return SpiderPage([], page=page_number, page_count=page_number)
        body = self.request(current)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        cards = _pan_video_rows(body)
        paths = [row["vod_id"] for row in cards] or detail_paths(body)
        self.next_url = next_page(body, current, self.base)
        if page_number > 1:
            self._next_page_number += 1
        title_by_path = {row["vod_id"]: row.get("vod_name", "") for row in cards}
        return SpiderPage([{"vod_id": path, "vod_name": title_by_path.get(path, "")} for path in paths],
                          page=page_number,
                          page_count=page_number + 1 if self.next_url else page_number)

    def _detail(self, path):
        if not isinstance(path, str) or not _PAN_DETAIL_PATH.fullmatch(path):
            raise ValueError("invalid Spider detail id")
        body = self.request(path)
        return self._standard_detail(path, body)

    def _standard_detail(self, path, body):
        from quark_vod.engine.search.panshare_matrix import (ProviderRateLimited, _soft_block,
                                      extract_drive_links_and_pwd, parse_download_rows)

        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        rows = parse_download_rows(body)
        links = extract_drive_links_and_pwd(body)
        if not rows:
            title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
            title = " ".join(re.sub(r"<[^>]+>", "", title_match.group(1)).split()) if title_match else ""
            rows = [{"title": title, "url": url} for url in links]
        return {"vod_id": path, "vod_name": "", "vod_play_url": "\n".join(
            f"{row['title']}${row['url']}" for row in rows if row.get("url")),
            "_spider_titles": [row.get("title", "") for row in rows]}

    def detailContent(self, ids):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _error_class, _error_status, _start_task

        ids = _validate_detail_ids(ids, pan_paths=True)
        pending = {}
        todo = iter(ids)
        exhausted = False
        rows = []
        errors = []
        while not exhausted or pending:
            while not exhausted and len(pending) < 2 and time.monotonic() < self.deadline:
                path = next(todo, None)
                if path is None:
                    exhausted = True
                    break
                future = _start_task(self._detail, path)
                if future is None:
                    errors.append({})
                else:
                    pending[future] = path
            if not pending:
                break
            done, _ = wait(pending, timeout=max(0, self.deadline - time.monotonic()),
                           return_when=FIRST_COMPLETED)
            if not done:
                errors.extend({} for _ in pending)
                break
            for future in done:
                pending.pop(future)
                try:
                    rows.append(future.result())
                except Exception as exc:
                    status = _error_status(exc)
                    errors.append({
                        "http_status": status,
                        "error_class": _error_class(exc, status),
                        "redirect": bool(getattr(exc, "redirect", False)),
                        "rate_limited": (
                            _error_status(exc) == 429 or
                            isinstance(exc, ProviderRateLimited)),
                    })
        return rows, errors


class PanWebShareHJSpider(PanWebShareSpider):
    """Reviewed PanWebShareHJ parser subset with family-specific selectors."""

    _DETAIL_PATH = _PAN_DETAIL_PATH

    def searchContent(self, keyword, quick, page):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block, next_page
        from quark_vod.engine.search.spider_dsl import extract_html_rows, select_html

        keyword, quick, page_number = _validate_search_inputs(keyword, quick, page)
        if page_number == 1:
            current = self._search_first_page_url(keyword)
            self._next_page_number = 2
        else:
            if page_number != self._next_page_number:
                raise ValueError("invalid Spider page sequence")
            current = self.next_url
        if not current:
            return SpiderPage([], page=page_number, page_count=page_number)

        body = self.request(current)
        paths = select_html(body, "a.hj-title", "href", limit=100)
        titles = select_html(body, "a.hj-title", "text", limit=100)
        if not paths:
            # MX cards separate poster notes from the actual title anchor.
            # Scope extraction to each card so navigation/empty posters cannot
            # consume the generic anchor limit or supply an update-note title.
            cards = extract_html_rows(body, "div.module-card-item", {
                "vod_id": {"selector": "div.module-card-item-title a",
                           "extract": "attr", "attr": "href"},
                "vod_name": {"selector": "div.module-card-item-title a"},
            }, limit=100)
            cards = [row for row in cards if self._DETAIL_PATH.fullmatch(row["vod_id"])
                     and row["vod_name"].strip()] or _pan_video_rows(body)
            paths = [row["vod_id"] for row in cards]
            titles = [row.get("vod_name", "") for row in cards]
        rows = []
        for path, title in zip(paths, titles):
            if not isinstance(path, str) or not self._DETAIL_PATH.fullmatch(path):
                continue
            rows.append({"vod_id": path, "vod_name": " ".join(title.split())[:1000]})
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        self.next_url = next_page(body, current, self.base)
        if page_number > 1:
            self._next_page_number += 1
        return SpiderPage(rows, page=page_number,
                          page_count=page_number + 1 if self.next_url else page_number)

    def _detail(self, path):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block, extract_drive_links_and_pwd
        from quark_vod.engine.search.spider_dsl import _descendants, _select_nodes, select_html_nodes

        if not isinstance(path, str) or not self._DETAIL_PATH.fullmatch(path):
            raise ValueError("invalid Spider detail id")
        body = self.request(path)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        results = []
        for row in select_html_nodes(body, "div.hj-download-row", limit=100):
            headings = _select_nodes(row, "h4", 1)
            title = headings[0].plain_text()[:1000] if headings else ""
            values = []
            for child in (row, *_descendants(row)):
                for attr in ("href", "data-clipboard-text", "data-url", "data-href",
                             "data-pwd", "data-code"):
                    if attr in child.attrs:
                        values.append(f'{attr}="{child.attrs[attr]}"')
                if child.tag == "input" and "value" in child.attrs:
                    values.append(child.attrs["value"])
            values.append(row.plain_text())
            links = extract_drive_links_and_pwd("\n".join(values))
            for link in links:
                results.append({
                    "vod_id": path,
                    "vod_name": title,
                    "vod_play_url": f"{title or '夸克分享'}${link}",
                    "_spider_titles": [title] if title else [],
                })
        if not results:
            # Some HJ pages retain the reviewed PanWebShare download markup.
            # Parse the already fetched document; do not issue a second GET.
            standard = super()._standard_detail(path, body)
            if standard.get("vod_play_url"):
                return [standard]
        if not results and _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        return results

    def detailContent(self, ids):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _error_class, _error_status, _start_task

        ids = _validate_detail_ids(ids, pan_paths=True)
        pending = {}
        todo = iter(ids)
        exhausted = False
        rows = []
        errors = []
        while not exhausted or pending:
            while not exhausted and len(pending) < 2 and time.monotonic() < self.deadline:
                path = next(todo, None)
                if path is None:
                    exhausted = True
                    break
                future = _start_task(self._detail, path)
                if future is None:
                    errors.append({})
                else:
                    pending[future] = path
            if not pending:
                break
            done, _ = wait(pending, timeout=max(0, self.deadline - time.monotonic()),
                           return_when=FIRST_COMPLETED)
            if not done:
                errors.extend({} for _ in pending)
                break
            for future in done:
                pending.pop(future)
                try:
                    rows.extend(future.result())
                except Exception as exc:
                    status = _error_status(exc)
                    errors.append({
                        "http_status": status,
                        "error_class": _error_class(exc, status),
                        "redirect": bool(getattr(exc, "redirect", False)),
                        "rate_limited": status == 429 or isinstance(exc, ProviderRateLimited),
                    })
        return rows, errors


class DslHtmlSpider(Spider):
    """Run a source-controlled HTML mapping rule without executing site code."""

    def init(self, node, deadline):
        super().init(node, deadline)
        from quark_vod.engine.search.spider_registry import get_rule

        _, self.rule = get_rule(
            node.get("spider_rule", ""),
            node.get("spider_rule_version"),
            adapter="dsl_html",
            base=node["base"],
        )

    def searchContent(self, keyword, quick, page):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block
        from quark_vod.engine.search.spider_dsl import extract_html_rows, extract_url_identifier, select_html

        keyword, quick, page_number = _validate_search_inputs(keyword, quick, page)
        search_rule = self.rule["search"]
        # Rendered paths are root-relative. Strip only the leading slash so
        # Spider.request retains a configured base path prefix, if present.
        body = self.request_rule(search_rule, keyword=keyword, page=page_number)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        fields = search_rule["fields"]
        rows = extract_html_rows(body, search_rule["selector"], fields, limit=100)
        valid = []
        malformed = 0
        for row in rows:
            identifier = row.get("vod_id", "").strip()
            if search_rule.get("id_template"):
                try:
                    identifier = extract_url_identifier(
                        identifier, search_rule["id_template"], self.base)
                except ValueError:
                    malformed += 1
                    continue
            name = " ".join(row.get("vod_name", "").split())[:1000]
            if (not identifier or len(identifier) > 128 or
                    not re.fullmatch(r"[A-Za-z0-9_.:-]+", identifier) or ".." in identifier or
                    not name):
                malformed += 1
                continue
            normalized = dict(row)
            normalized["vod_id"] = identifier
            normalized["vod_name"] = name
            valid.append(normalized)
        self._remember(valid)
        next_selector = search_rule.get("next_selector")
        has_next = bool(next_selector and select_html(body, next_selector, "text", limit=1))
        return SpiderPage(rows=valid,
                          page_count=page_number + 1 if has_next else page_number,
                          malformed=malformed, page=page_number)

    def _detail(self, identifier):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block, extract_drive_links_and_pwd
        from quark_vod.engine.search.spider_dsl import extract_html_rows, select_html

        if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", identifier)
                or ".." in identifier):
            raise ValueError("invalid Spider detail id")
        detail_rule = self.rule["detail"]
        body = self.request_rule(detail_rule, id=identifier)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        if not select_html(body, detail_rule["selector"], "text", limit=1):
            raise ValueError("invalid Spider detail response")
        rows = extract_html_rows(body, detail_rule["selector"],
                                 detail_rule["fields"], limit=100)
        results = []
        for row in rows:
            detail_id = " ".join(row.get("vod_id", "").split())
            title = " ".join(row.get("vod_name", "").split())[:1000]
            links = extract_drive_links_and_pwd(row.get("vod_play_url", ""))
            if detail_id:
                results.append({"vod_id": detail_id, "vod_name": title,
                                "vod_play_url": "\n".join(dict.fromkeys(links)),
                                "_spider_titles": [title] if title else []})
        aligned, errors = _align_detail_rows([identifier], results)
        if errors:
            raise ValueError("invalid Spider detail identity")
        return aligned

    def detailContent(self, ids):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _error_class, _error_status, _start_task

        ids = _validate_detail_ids(ids)
        pending = {}
        todo = iter(ids)
        exhausted = False
        rows = []
        errors = []
        while not exhausted or pending:
            while not exhausted and len(pending) < 2 and time.monotonic() < self.deadline:
                identifier = next(todo, None)
                if identifier is None:
                    exhausted = True
                    break
                future = _start_task(self._detail, identifier)
                if future is None:
                    errors.append({})
                else:
                    pending[future] = identifier
            if not pending:
                break
            done, _ = wait(pending, timeout=max(0, self.deadline - time.monotonic()),
                           return_when=FIRST_COMPLETED)
            if not done:
                errors.extend({} for _ in pending)
                break
            for future in done:
                pending.pop(future)
                try:
                    rows.extend(future.result())
                except Exception as exc:
                    status = _error_status(exc)
                    errors.append({"http_status": status,
                                   "error_class": _error_class(exc, status),
                                   "redirect": bool(getattr(exc, "redirect", False)),
                                   "rate_limited": status == 429 or
                                   isinstance(exc, ProviderRateLimited)})
        return rows, errors


class _DocumentRuleSpider(Spider):
    """Optional static JSON/XML rule execution shared by CMS adapters."""

    document_kind = ""
    rule_adapter = ""

    def init(self, node, deadline):
        super().init(node, deadline)
        self.rule = None
        if node.get("spider_rule"):
            from quark_vod.engine.search.spider_registry import get_rule

            _, self.rule = get_rule(
                node["spider_rule"], node.get("spider_rule_version"),
                adapter=self.rule_adapter,
                base=node["base"],
            )

    def _rule_search(self, keyword, page):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block
        from quark_vod.engine.search.spider_dsl import extract_document_rows, select_json, select_xml

        keyword = _safe_text(keyword, 512)
        page_number = _validate_search_inputs(keyword, False, page)[2]
        section = self.rule["search"]
        body = self.request_rule(section, keyword=keyword, page=page_number)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        rows, malformed = extract_document_rows(
            body, section["path"], section["fields"],
            kind=self.document_kind, limit=100,
        )
        page_count = None
        partial = False
        count_path = section.get("page_count_path")
        if count_path:
            values = (select_json(body, count_path, limit=1) if self.document_kind == "json"
                      else select_xml(body, count_path, limit=1))
            page_count = _page_count(values[0]) if values else None
        partial_path = section.get("partial_path")
        if partial_path:
            values = (select_json(body, partial_path, limit=1) if self.document_kind == "json"
                      else select_xml(body, partial_path, limit=1))
            partial = bool(values and values[0] in (True, 1, "1", "true", "True"))
        self._remember(rows)
        return SpiderPage(rows=rows, page_count=page_count, malformed=malformed,
                          page=page_number, partial=partial)

    def _rule_detail_one(self, identifier):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block
        from quark_vod.engine.search.spider_dsl import extract_document_rows

        if (not isinstance(identifier, str) or
                not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", identifier) or ".." in identifier):
            raise ValueError("invalid Spider detail id")
        section = self.rule["detail"]
        body = self.request_rule(section, id=identifier)
        if _soft_block(body):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        rows, malformed = extract_document_rows(
            body, section["path"], section["fields"],
            kind=self.document_kind, limit=100,
        )
        if malformed:
            raise ValueError("invalid Spider detail rows")
        aligned, errors = _align_detail_rows([identifier], rows)
        if errors:
            raise ValueError("invalid Spider detail identity")
        return aligned

    def _rule_details(self, ids):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _error_class, _error_status

        ids = _validate_detail_ids(ids)
        rows = []
        errors = []
        identifiers = ids
        for index, identifier in enumerate(identifiers):
            if time.monotonic() >= self.deadline:
                errors.extend({} for _ in identifiers[index:])
                break
            try:
                rows.extend(self._rule_detail_one(identifier))
            except Exception as exc:
                status = _error_status(exc)
                errors.append({
                    "http_status": status,
                    "error_class": _error_class(exc, status),
                    "redirect": bool(getattr(exc, "redirect", False)),
                    "rate_limited": status == 429 or isinstance(exc, ProviderRateLimited),
                })
        return rows, errors


class CmsJsonSpider(_DocumentRuleSpider):
    """Adapter for the common FongMi/CatVod type-1 JSON CMS API."""

    document_kind = "json"
    rule_adapter = "cms_json"

    def _json(self, params, require_list=True):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block

        raw = self.request(self.path, params)
        if _soft_block(raw):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        body = json.loads(raw)
        if (not isinstance(body, dict) or
                (require_list and not isinstance(body.get("list"), list)) or
                ("list" in body and not isinstance(body.get("list"), list))):
            raise ValueError("invalid Spider JSON response")
        return body

    def searchContent(self, keyword, quick, page):
        keyword, quick, page_number = _validate_search_inputs(keyword, quick, page)
        if self.rule is not None:
            return self._rule_search(keyword, page_number)
        params = {self.query_param: keyword, "quick": "true" if quick else "false", "extend": ""}
        if page_number != 1:
            params["pg"] = str(page_number)
        body = self._json(params)
        self._remember(body["list"])
        return SpiderPage(body["list"], _page_count(body.get("pagecount")),
                          sum(not isinstance(row, dict) for row in body["list"]),
                          page=page_number, partial=body.get("partial") is True)

    def _list_page(self, params, page):
        body = self._json(params)
        rows = body["list"]
        self._remember(rows)
        return SpiderPage(rows, _page_count(body.get("pagecount")),
                          sum(not isinstance(row, dict) for row in rows),
                          page=_page_count(page), partial=body.get("partial") is True)

    def capabilities(self):
        base = super().capabilities()
        return SpiderCapabilities(home=True, home_video=True, category=True,
                                  player=base.player, local_search=base.local_search)

    def homeContent(self, filter=False):
        if not isinstance(filter, bool):
            raise ValueError("invalid Spider home filter flag")
        body = self._json({"ac": "list", "extend": ""}, require_list=False)
        classes = []
        raw_classes = body.get("class", [])
        if isinstance(raw_classes, dict):
            raw_classes = raw_classes.get("list", [])
        if not isinstance(raw_classes, list):
            raise ValueError("invalid Spider CMS classes")
        for item in raw_classes[:100]:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("type_id", item.get("typeid", item.get("id")))
            raw_name = item.get("type_name", item.get("typename", item.get("name")))
            if not isinstance(raw_id, (str, int)) or isinstance(raw_id, bool) or not isinstance(raw_name, str):
                continue
            identifier = str(raw_id).strip()
            name = " ".join(raw_name.split())[:128]
            if (not identifier or len(identifier) > 128 or not name or
                    any(ord(char) < 33 or ord(char) == 127 for char in identifier)):
                continue
            if not any(row["id"] == identifier for row in classes):
                classes.append({"id": identifier, "name": name})
        filters = []
        raw_filters = body.get("filters", {})
        if isinstance(raw_filters, dict):
            for class_id, class_filters in list(raw_filters.items())[:100]:
                if not isinstance(class_id, str) or not class_id or len(class_id) > 128 or not isinstance(class_filters, list):
                    continue
                for item in class_filters[:50]:
                    if not isinstance(item, dict):
                        continue
                    key = item.get("key")
                    name = item.get("name")
                    raw_values = item.get("value", item.get("values", []))
                    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", key):
                        continue
                    if not isinstance(name, str) or not name.strip() or len(name) > 128 or not isinstance(raw_values, list):
                        continue
                    values = []
                    for value in raw_values[:100]:
                        if not isinstance(value, dict):
                            continue
                        value_id = value.get("v", value.get("id"))
                        value_name = value.get("n", value.get("name"))
                        if isinstance(value_id, (str, int)) and not isinstance(value_id, bool) and isinstance(value_name, str) and value_name.strip():
                            values.append({"id": str(value_id)[:128], "name": value_name.strip()[:128]})
                    filters.append({"class_id": class_id, "key": key, "name": name.strip()[:128], "values": values})
        return SpiderHome(classes=classes, filters=filters)

    def homeVideoContent(self):
        return self._list_page({"ac": "list", "extend": ""}, 1)

    def categoryContent(self, tid, page, filter=None, extend=None):
        identifier = _safe_text(str(tid), 128)
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", identifier):
            raise ValueError("invalid Spider category id")
        if isinstance(page, bool) or not isinstance(page, (str, int)):
            raise ValueError("invalid Spider category page")
        page_number = _page_count(page)
        if page_number is None or not 1 <= page_number <= 10000:
            raise ValueError("invalid Spider category page")
        if filter not in (None, False, True) and not isinstance(filter, dict):
            raise ValueError("invalid Spider category filter")
        params = {"ac": "list", "t": identifier, "pg": str(page_number), "extend": ""}
        selections = {}
        if isinstance(filter, dict):
            selections.update(filter)
        if isinstance(extend, dict):
            selections.update(extend)
        if selections:
            if len(selections) > 20:
                raise ValueError("invalid Spider category extend")
            for key, value in selections.items():
                if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", key)
                        or not isinstance(value, (str, int, float)) or isinstance(value, bool)):
                    raise ValueError("invalid Spider category extend")
                text = str(value)
                if len(text) > 128 or any(ord(char) < 32 for char in text):
                    raise ValueError("invalid Spider category extend")
                params[key] = text
        return self._list_page(params, page_number)

    def detailContent(self, ids):
        if self.rule is not None:
            return _detail_result(ids, self._rule_details(ids))
        identifiers = _validate_detail_ids(ids)
        if not identifiers:
            return SpiderDetails()
        rows = self._json({"ac": "detail", "ids": ",".join(identifiers)})["list"]
        aligned, errors = _align_detail_rows(identifiers, rows)
        return SpiderDetails(aligned, errors)


class CmsXmlSpider(_DocumentRuleSpider):
    """Adapter for the common FongMi/CatVod type-0 XML CMS API."""

    document_kind = "xml"
    rule_adapter = "cms_xml"

    def _xml_root(self, params):
        from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _soft_block

        raw = self.request(self.path, params)
        if _soft_block(raw):
            raise ProviderRateLimited("upstream challenge", http_status=200)
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.I):
            raise ValueError("unsafe Spider XML declaration")
        root = ET.fromstring(raw)
        if root.tag.lower() != "rss":
            raise ValueError("invalid Spider XML root")
        return root

    def _xml(self, params, require_list=True):
        root = self._xml_root(params)
        listing = root.find("./list")
        if listing is None and require_list:
            raise ValueError("invalid Spider XML response")
        rows = []
        for video in listing.findall("./video") if listing is not None else []:
            row = {child.tag: (child.text or "") if not list(child)
                   else ET.tostring(child, encoding="unicode") for child in video}
            if "id" in row:
                row["vod_id"] = row["id"]
            if "name" in row:
                row["vod_name"] = row["name"]
            if "des" in row:
                row["vod_content"] = row["des"]
            if "dl" in row:
                row["vod_play_url"] = row["dl"]
            rows.append(row)
        page_count = _page_count(listing.attrib.get("pagecount")) if listing is not None else None
        malformed = len(listing) - len(rows) if listing is not None else 0
        partial_value = ((listing.attrib.get("partial", "") if listing is not None else "") or
                         root.attrib.get("partial", ""))
        partial = partial_value.strip().casefold() in {"1", "true", "yes"}
        self._remember(rows)
        return SpiderPage(rows, page_count, malformed, partial=partial)

    def capabilities(self):
        base = super().capabilities()
        return SpiderCapabilities(home=True, home_video=True, category=True,
                                  player=base.player, local_search=base.local_search)

    def homeContent(self, filter=False):
        if not isinstance(filter, bool):
            raise ValueError("invalid Spider home filter flag")
        root = self._xml_root({"ac": "list"})
        classes = []
        for element in root.findall("./class/ty")[:100]:
            identifier = element.attrib.get("id", "").strip()
            name = " ".join((element.text or "").split())
            if identifier and name and len(identifier) <= 128 and len(name) <= 128:
                classes.append({"id": identifier, "name": name})
        return SpiderHome(classes=classes)

    def homeVideoContent(self):
        return self._xml({"ac": "list"})

    def categoryContent(self, tid, page, filter=None, extend=None):
        identifier = _safe_text(str(tid), 128)
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", identifier):
            raise ValueError("invalid Spider category id")
        page_number = _page_count(page)
        if page_number is None or not 1 <= page_number <= 10000:
            raise ValueError("invalid Spider category page")
        if filter not in (None, False, True) or (extend not in (None, {}, False)):
            raise UnsupportedSpiderCapability("category_filter")
        return self._xml({"ac": "list", "t": identifier, "pg": str(page_number)})

    def searchContent(self, keyword, quick, page):
        keyword, quick, page_number = _validate_search_inputs(keyword, quick, page)
        if self.rule is not None:
            return self._rule_search(keyword, page_number)
        params = {self.query_param: keyword, "quick": "true" if quick else "false", "extend": ""}
        if page_number != 1:
            params["pg"] = str(page_number)
        result = self._xml(params)
        return SpiderPage(result.rows, result.page_count, result.malformed,
                          page=page_number, partial=result.partial)

    def detailContent(self, ids):
        if self.rule is not None:
            return _detail_result(ids, self._rule_details(ids))
        identifiers = _validate_detail_ids(ids)
        if not identifiers:
            return SpiderDetails()
        page = self._xml({"ac": "detail", "ids": ",".join(identifiers)})
        aligned, errors = _align_detail_rows(identifiers, page.rows)
        return SpiderDetails(aligned, errors)


def _page_count(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        return max(0, min(10000, int(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def _validate_search_inputs(keyword, quick, page):
    """Validate lifecycle arguments before a provider can issue HTTP."""
    keyword = _safe_text(keyword, 512)
    if not isinstance(quick, bool):
        raise ValueError("invalid Spider quick flag")
    if isinstance(page, bool):
        raise ValueError("invalid Spider page")
    if isinstance(page, int):
        page_number = page
    elif isinstance(page, str) and re.fullmatch(r"[0-9]{1,5}", page):
        page_number = int(page)
    else:
        raise ValueError("invalid Spider page")
    if not 1 <= page_number <= 10000:
        raise ValueError("invalid Spider page")
    return keyword, quick, page_number


_SPIDERS = {
    "panwebshare": PanWebShareSpider,
    "panwebshare_hj": PanWebShareHJSpider,
    "dsl_html": DslHtmlSpider,
    "cms_json": CmsJsonSpider,
    "cms_xml": CmsXmlSpider,
}


def spider_names():
    return tuple(sorted(_SPIDERS))


def spider_capability_map():
    """Describe implemented lifecycle methods without constructing requests."""
    rows = []
    for name, adapter in sorted(_SPIDERS.items()):
        rows.append({
            "adapter": name,
            "search": adapter.searchContent is not Spider.searchContent,
            "detail": adapter.detailContent is not Spider.detailContent,
            "home": adapter.homeContent is not Spider.homeContent,
            "home_video": adapter.homeVideoContent is not Spider.homeVideoContent,
            "category": adapter.categoryContent is not Spider.categoryContent,
            "category_filters": name == "cms_json",
            "play_candidate": True,
            "play_resolution": False,
            "action": adapter.action is not Spider.action,
            "local_search": name in {"dsl_html", "cms_json", "cms_xml"},
        })
    return rows


def fetch_spider(node, keyword, limit, max_pages):
    """Run one reviewed adapter and normalize VOD records to enabled drive candidates."""
    from quark_vod.engine.search.panshare_matrix import (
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
