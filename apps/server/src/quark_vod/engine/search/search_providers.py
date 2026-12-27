"""Built-in public Telegram and PanSou providers; no account credentials."""
from concurrent.futures import wait, FIRST_COMPLETED
from html.parser import HTMLParser
import html
import json
import re
import time
import urllib.parse

# Examples, not a guarantee that a channel exists or carries a given work.
DEFAULT_TG_CHANNELS = (
    "Quark_Movies", "XiangxiuNB", "Aliyun_4K_Movies", "alyp_1",
    "yunpanshare", "PanjClub", "Quark_4K", "Aliyun_4K", "shareAliyun",
    "YunPanPan", "tianyirigeng", "NewAliPan", "ucpanpan", "zaihuayun",
    "yunpanziyuan",
)


class _Messages(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.depth = 0
        self.text_depth = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if "tgme_widget_message_wrap" in classes:
            if self.row is not None:
                self.rows.append(self.row)
            self.row = {"texts": [], "links": [], "evidence": [], "published_at": ""}
            self.depth = 0
            self.text_depth = None
        if self.row is None:
            return
        if tag not in ("br", "img", "hr", "meta", "input", "link", "source", "wbr"):
            self.depth += 1
        if "tgme_widget_message_text" in classes:
            self.text_depth = self.depth
        if tag == "a" and attrs.get("href"):
            self.row["links"].append(attrs["href"])
            if self.text_depth is not None:self.row["evidence"].append(attrs["href"]+" ")
        if tag == "time":
            self.row["published_at"] = attrs.get("datetime", "")[:40]
        if tag == "br" and self.text_depth is not None:
            self.row["texts"].append("\n")

    def handle_endtag(self, tag):
        if self.row is not None:
            if tag == "a" and self.text_depth is not None and self.row["links"]:
                self.row["evidence"].append(" " + self.row["links"][-1] + " ")
            if self.depth == self.text_depth:
                self.text_depth = None
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if self.row is not None and self.text_depth is not None:
            self.row["texts"].append(data)
            self.row["evidence"].append(data)

    def finish(self):
        if self.row is not None:
            self.rows.append(self.row)
            self.row = None
        return self.rows


def telegram_rows(text, keyword, source):
    from quark_vod.engine.search.panshare_matrix import extract_drive_links_and_pwd
    parser = _Messages()
    parser.feed(text)
    result = []
    for message in parser.finish():
        name = " ".join("".join(message["texts"]).split())
        if not name:
            continue
        combined = "".join(message["evidence"]) + "\n" + "\n".join(message["links"])
        for link in extract_drive_links_and_pwd(combined):
            result.append({"source": source, "name": name[:1000],
                           "share_url": link, "published_at": message["published_at"]})
    return result


def fetch_tg_web(node, keyword, limit, max_pages):
    from quark_vod.engine.search.panshare_matrix import _fetch_html, _start_task, _error_class, _error_status
    channels = node.get("channels") or DEFAULT_TG_CHANNELS
    deadline = min(time.monotonic() + min(22.0, max(.1, node.get("timeout", 4)) * 3),
                   node.get("_request_deadline", float("inf")))
    pending = {}
    remaining = iter(channels)
    items = []
    report = {"errors": 0, "pages": 0, "details": 0, "truncated": False,
              "http_status_counts": {}}
    def fetch(channel):
        url = node["base"].rstrip("/") + "/s/" + channel + "?" + urllib.parse.urlencode({"q": keyword})
        text = _fetch_html(url, min(node.get("timeout", 4), max(.1, deadline-time.monotonic())))
        return telegram_rows(text, keyword, node["key"])
    exhausted = False
    while not exhausted or pending:
        while not exhausted and len(pending) < 4 and time.monotonic() < deadline:
            channel = next(remaining, None)
            if channel is None:
                exhausted = True
                break
            future = _start_task(fetch, channel)
            if future is None:
                report["errors"] += 1
            else:
                pending[future] = channel
        if not pending or time.monotonic() >= deadline:
            break
        done, _ = wait(pending, timeout=max(0, deadline-time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            break
        for future in done:
            pending.pop(future)
            try:
                items.extend(future.result())
                report["pages"] += 1
                report["http_status_counts"]["200"] = report["http_status_counts"].get("200", 0) + 1
            except Exception as exc:
                report["errors"] += 1
                status = _error_status(exc)
                report["error_class"] = _error_class(exc, status)
                if status:
                    report["http_status_counts"][str(status)] = report["http_status_counts"].get(str(status), 0) + 1
                    report["http_status"] = status
                if getattr(exc, "redirect", False):
                    report["redirect"] = True
    if pending or not exhausted:
        report["errors"] += len(pending) or 1
        report["truncated"] = True
    # A few failed channels do not invalidate an otherwise useful broad search.
    if 0 < report["errors"] <= 2 and report["pages"] and len(items) >= 8:
        report["degraded"] = True
    return items[:1200], report


_BLOCKED_PANSOU_PLUGINS = frozenset({"plugin:miosou"})


def _blocked_pansou_item(value):
    item_src = str(value.get("source") or "").strip().casefold()
    return item_src in _BLOCKED_PANSOU_PLUGINS or any(
        item_src.startswith(prefix + ":") for prefix in _BLOCKED_PANSOU_PLUGINS
    )


def pansou_rows(body, keyword, source, limit):
    """Accept merged_by_type, results[].links and compatible items shapes."""
    from quark_vod.engine.search.panshare_matrix import canonical_share, extract_drive_links_and_pwd
    if not isinstance(body, dict):
        raise ValueError("invalid provider response")
    if body.get("code") not in (None, 0, 200, "0", "200"):
        raise ValueError("provider response failure")
    root = body.get("data", body)
    if not isinstance(root, (dict, list)):
        raise ValueError("invalid provider response")
    result = []
    def visit(value, inherited="", depth=0):
        if depth > 8 or len(result) >= limit:
            return
        if isinstance(value, list):
            for row in value[:1200]:
                visit(row, inherited, depth+1)
        elif isinstance(value, dict):
            name = next((value[k] for k in ("name", "title", "note", "content", "text")
                         if isinstance(value.get(k), str) and value[k].strip()), inherited or keyword)
            raw = next((value[k] for k in ("share_url", "url", "link")
                        if isinstance(value.get(k), str)), "")
            if canonical_share(raw) and not _blocked_pansou_item(value):
                links = extract_drive_links_and_pwd(raw)
                if links:
                    url = links[0]
                    password = value.get("password", value.get("pwd", ""))
                    if isinstance(password, str) and re.fullmatch(r"[A-Za-z0-9]{4}", password):
                        url = canonical_share(url) + "#pwd=" + password
                    result.append({"name": name[:1000], "share_url": url, "source": source})
            for key in ("merged_by_type", "results", "items", "links", "quark", "aliyun", "alipan", "115", "tianyi", "baidu"):
                if key in value:
                    visit(value[key], name, depth+1)
    visit(root)
    return result


def fetch_pansou(node, keyword, limit, max_pages):
    from quark_vod.engine.search.panshare_matrix import _http_request
    from quark_vod.engine.drives.drives import DRIVES, DriveError
    types = []
    names = {"quark":"quark","alipan":"aliyun","p115":"115","cloud189":"tianyi","baidu":"baidu"}
    from quark_vod.engine.drives.drive_plugins import manifests
    names.update({ident: manifest["pansou_type"] for ident, manifest in manifests().items()
                  if manifest.get("pansou_type")})
    for ident, name in names.items():
        try:
            DRIVES.require_id(ident,"inspect")
            types.append(name)
        except DriveError:
            pass
    payload = {"kw": keyword, "cloud_types": types, "res": "merge"}
    body = json.loads(_http_request(node["base"].rstrip("/") + node.get("path", "/api/search"),
                                   node.get("timeout", 4), method="POST", json_body=payload))
    rows = pansou_rows(body, keyword, node["key"], limit)
    return rows, {"errors": 0, "pages": 1, "details": 0,
                  "truncated": len(rows) >= limit, "partial": bool(body.get("partial"))}


def _fongmi_list(body):
    if not isinstance(body, dict) or not isinstance(body.get("list"), list):
        raise ValueError("invalid FongMi JSON response")
    return body["list"]


def _fongmi_page_count(body):
    value = body.get("pagecount") if isinstance(body, dict) else None
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        count = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}", value):
        count = int(value)
    else:
        return None
    return count if 0 <= count <= 10000 else None


def _fongmi_search_url(node, params):
    from urllib.parse import urlencode
    path = node.get("path", "/api.php/provide/vod")
    query = urlencode(params)
    return node["base"].rstrip("/") + path + ("?" + query if query else "")


def _fongmi_rows_to_shares(rows, source, fallback_names=None):
    from quark_vod.engine.search.panshare_matrix import extract_drive_links_and_pwd
    fallback_names = fallback_names or {}
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_name = row.get("vod_name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raw_id = row.get("vod_id")
            raw_name = fallback_names.get(str(raw_id), "")
        name = " ".join(raw_name.split())[:1000] if isinstance(raw_name, str) else ""
        text_parts = [row.get(key, "") for key in ("vod_content", "vod_play_url", "vod_play_id")]
        for text in text_parts:
            if not isinstance(text, str):
                continue
            for share_url in extract_drive_links_and_pwd(text):
                if name:
                    result.append({"source": source, "name": name, "share_url": share_url})
    return result


def fetch_fongmi(node, keyword, limit, max_pages):
    """Search a FongMi type-1 JSON API without executing remote Spider code."""
    from quark_vod.engine.search.panshare_matrix import ProviderRateLimited, _error_class, _error_status, _http_request, _soft_block

    started = time.monotonic()
    timeout = max(.1, float(node.get("timeout", 4)))
    deadline = min(started + min(22.0, timeout * 3),
                   node.get("_request_deadline", float("inf")))
    report = {"errors": 0, "pages": 0, "details": 0, "truncated": False,
              "partial": False}
    search_rows = []
    advertised_pages = None
    last_page_count = None
    last_page_had_rows = False
    page_limit = max(1, min(int(max_pages), 3))
    query_param = node.get("query_param", "wd")

    def request_json(params):
        remaining = min(timeout, deadline - time.monotonic())
        if remaining <= .02:
            raise TimeoutError("FongMi search deadline")
        text = _http_request(_fongmi_search_url(node, params), remaining)
        try:
            body = json.loads(text)
        except ValueError:
            if _soft_block(text):
                raise ProviderRateLimited("challenge", http_status=200) from None
            raise
        if not isinstance(body, dict):
            raise ValueError("invalid FongMi JSON response")
        return body

    for page in range(1, page_limit + 1):
        params = {query_param: keyword, "quick": "false", "extend": ""}
        if page > 1:
            params["pg"] = str(page)
        try:
            body = request_json(params)
            page_rows = _fongmi_list(body)
            report["pages"] += 1
            last_page_count = _fongmi_page_count(body)
            raw_page_count = body.get("pagecount")
            if raw_page_count is not None and last_page_count is None:
                report["errors"] += 1
                report["partial"] = True
            if last_page_count is not None:
                if advertised_pages is not None and last_page_count != advertised_pages:
                    report["errors"] += 1
                    report["partial"] = True
                advertised_pages = max(advertised_pages or 0, last_page_count)
            if "partial" in body and not isinstance(body["partial"], bool):
                report["errors"] += 1
                report["partial"] = True
            elif body.get("partial") is True:
                report["partial"] = True
        except Exception as exc:
            report["errors"] += 1
            report["partial"] = True
            report["http_status"] = _error_status(exc)
            report["redirect"] = bool(getattr(exc, "redirect", False))
            report["rate_limited"] = (report["http_status"] == 429 or
                                       isinstance(exc, ProviderRateLimited))
            report["error_class"] = _error_class(exc, report["http_status"])
            break
        remaining = max(0, int(limit) - len(search_rows))
        valid_page_rows = [row for row in page_rows if isinstance(row, dict)]
        malformed_rows = len(page_rows) - len(valid_page_rows)
        if malformed_rows:
            report["errors"] += malformed_rows
            report["partial"] = True
        last_page_had_rows = bool(valid_page_rows)
        if valid_page_rows and last_page_count == 0:
            report["errors"] += 1
            report["partial"] = True
        if len(valid_page_rows) > remaining:
            report["truncated"] = True
        search_rows.extend(valid_page_rows[:remaining])
        if len(search_rows) >= limit:
            report["truncated"] = (report["truncated"] or last_page_count is None or
                                    bool(advertised_pages and advertised_pages > page))
            break
        if not valid_page_rows:
            if advertised_pages is not None and advertised_pages > page:
                report["errors"] += 1
                report["partial"] = True
            break
        if advertised_pages is not None and advertised_pages <= page:
            break
    if (report["pages"] >= page_limit and last_page_had_rows and
            (last_page_count is None or last_page_count > report["pages"])):
        report["truncated"] = True

    direct_rows = []
    direct_ids = set()
    for row in search_rows:
        shares = _fongmi_rows_to_shares([row], node["key"])
        if not shares:
            continue
        direct_rows.extend(shares)
        if row.get("vod_id") is not None:
            direct_ids.add(str(row["vod_id"]).strip())
    detail_ids = []
    fallback_names = {}
    for row in search_rows:
        raw_id = row.get("vod_id")
        if raw_id is None:
            continue
        identifier = str(raw_id).strip()
        if (not identifier or len(identifier) > 128 or
                any(ord(char) < 33 or ord(char) == 127 for char in identifier) or
                "," in identifier or identifier in direct_ids or identifier in detail_ids):
            if identifier not in direct_ids and identifier not in detail_ids:
                report["errors"] += 1
                report["partial"] = True
            continue
        detail_ids.append(identifier)
        name = row.get("vod_name")
        if isinstance(name, str):
            fallback_names[identifier] = " ".join(name.split())[:1000]
        if len(detail_ids) >= min(30, max(1, int(limit))):
            report["truncated"] = report["truncated"] or len(search_rows) > len(detail_ids)
            break

    detail_rows = []
    valid_detail_rows = []
    if detail_ids and time.monotonic() < deadline:
        try:
            body = request_json({"ac": "detail", "ids": ",".join(detail_ids)})
            detail_rows = _fongmi_list(body)
            report["details"] = len(detail_rows)
            requested_ids = set(detail_ids)
            seen_detail_ids = set()
            for row in detail_rows:
                raw_id = row.get("vod_id") if isinstance(row, dict) else None
                identifier = (str(raw_id).strip()
                              if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
                              else "")
                if identifier not in requested_ids or identifier in seen_detail_ids:
                    report["errors"] += 1
                    report["partial"] = True
                    continue
                seen_detail_ids.add(identifier)
                valid_detail_rows.append(row)
            missing_details = len(requested_ids - seen_detail_ids)
            if missing_details:
                report["errors"] += missing_details
                report["partial"] = True
        except Exception as exc:
            report["errors"] += 1
            report["partial"] = True
            report["http_status"] = _error_status(exc)
            report["redirect"] = bool(getattr(exc, "redirect", False))
            report["rate_limited"] = (report.get("rate_limited", False) or
                                       report["http_status"] == 429 or
                                       isinstance(exc, ProviderRateLimited))
            report["error_class"] = _error_class(exc, report["http_status"])
    elif detail_ids:
        report["errors"] += 1
        report["partial"] = True
        report["truncated"] = True

    detail_shares = _fongmi_rows_to_shares(valid_detail_rows, node["key"], fallback_names)
    items = (direct_rows + detail_shares)[:max(1, int(limit))]
    if len(direct_rows) + len(detail_shares) > len(items):
        report["truncated"] = True
    report["upstream_partial"] = bool(report.get("partial"))
    if report["truncated"]:
        report["partial"] = True
    report["candidates"] = len(items)
    report["seconds"] = round(time.monotonic() - started, 3)
    return items, report
