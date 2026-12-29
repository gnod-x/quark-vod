"""Shared HTTP pool, task budgets, errors and link parsing for search adapters."""

import atexit
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing
import html
import json
import re
import socket
import ssl
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET

import httpx

from quark_vod.domain.shares import canonical_quark_share
from quark_vod.infrastructure.drives.catalogue import canonical_share

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
      "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
      "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7"}
_http_slots = threading.BoundedSemaphore(24)
_task_slots = threading.BoundedSemaphore(64)
_clients = OrderedDict()
_clients_lock = threading.RLock()


class ProviderRateLimited(RuntimeError):
    """Upstream challenge/redirect, with safe status but no upstream details."""
    def __init__(self, message, *, http_status=0, redirect=False):
        super().__init__(message)
        self.http_status = http_status
        self.redirect = redirect


def _error_status(exc, fallback=0):
    status = (exc.response.status_code if isinstance(exc, httpx.HTTPStatusError)
              else getattr(exc, "http_status", fallback))
    return max(0, min(int(status), 599))


def _start_task(function, *args):
    """A hung trusted plugin cannot block shutdown or create unbounded threads."""
    if not _task_slots.acquire(blocking=False):
        return None
    future = Future()
    def run():
        try:
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(function(*args))
                except BaseException as exc:
                    future.set_exception(exc)
        finally:
            _task_slots.release()
    threading.Thread(target=run, daemon=True, name="vod-search").start()
    return future


def _close_clients():
    with _clients_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        client.close()


atexit.register(_close_clients)


ERROR_CLASSES = frozenset(("challenge", "rate_limited", "redirect", "http_404", "http_403", "http_5xx",
                           "tls_error", "dns_error", "connect_error", "timeout", "parse_error", "unknown"))


def _error_class(exc, status=0):
    if status == 429: return "rate_limited"
    if status in (404, 410): return "http_404"
    if status == 403: return "http_403"
    if 500 <= status <= 599: return "http_5xx"
    if getattr(exc, "redirect", False) or 300 <= status < 400: return "redirect"
    if isinstance(exc, ProviderRateLimited): return "challenge"
    chain = []
    cur = exc
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    if any(isinstance(x, TimeoutError) or isinstance(x, httpx.TimeoutException) for x in chain): return "timeout"
    if any(isinstance(x, ssl.SSLError) for x in chain): return "tls_error"
    if any(isinstance(x, socket.gaierror) for x in chain): return "dns_error"
    if any(isinstance(x, (httpx.ConnectError, ConnectionError)) for x in chain): return "connect_error"
    if any(isinstance(x, (ValueError, json.JSONDecodeError, ET.ParseError)) for x in chain): return "parse_error"
    return "unknown"


def extract_quark_links_and_pwd(text):
    text = html.unescape(text or '')
    text = re.sub(r'(?i)(https?:)\\/\\/pan\.quark\.cn\\/s\\/', r'\1//pan.quark.cn/s/', text)
    found = {}
    link_re = re.compile(r'https?://pan\.quark\.cn(?::[0-9]+)?/[^\s"\'<>，；】》」』]+', re.I)
    matches = list(link_re.finditer(text))
    delimiters = '.,。;；,，:：)）]}\"\'`\\】》」』'
    for index, m in enumerate(matches):
        raw = m.group().rstrip(delimiters)
        base = canonical_share(raw)
        if not base:
            continue
        parsed = urllib.parse.urlsplit(raw)
        pwd = urllib.parse.parse_qs(parsed.query + '&' + parsed.fragment).get('pwd', [''])[0]
        if not pwd:
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            tail = text[m.end():min(end, m.end() + 120)]
            next_url = re.search(r'https?://', tail, re.I)
            if next_url:
                tail = tail[:next_url.start()]
            attr = re.search(r'\bdata-(?:pwd|code)\s*=\s*["\']([a-zA-Z0-9]{4})(?![a-zA-Z0-9])["\']', tail, re.I)
            code = re.search(r'(?:(?:提取码|访问码|密码)\s*[:：=]?\s*|(?<![A-Za-z0-9_])pwd\s*[:：=\s]\s*)([a-zA-Z0-9]{4})(?![a-zA-Z0-9])', re.sub('<[^>]+>', ' ', tail), re.I)
            pwd = attr.group(1) if attr else (code.group(1) if code else '')
        result = base + ('#pwd=' + pwd if re.fullmatch('[a-zA-Z0-9]{4}', pwd) else '')
        if base not in found or '#pwd=' in result:
            found[base] = result
    return list(found.values())


def extract_drive_links_and_pwd(text):
    from quark_vod.domain.shares import DriveError
    from quark_vod.infrastructure.drives.catalogue import parse_share
    text = html.unescape(text or "").replace("\\/", "/")
    found = list(extract_quark_links_and_pwd(text))
    matches = list(re.finditer(r"""https?://[^\s"'<>，；】》」』]+""", text, re.I))
    for index, match in enumerate(matches):
        raw = match.group().rstrip(".,。;；,，:：)）]}\\\"'\\\\】》」』"+chr(96))
        # The strict Quark parser above already handled these links. Loading
        # native accounts for every Quark URL can exhaust the search budget.
        if canonical_quark_share(raw):
            continue
        try:
            ref = parse_share(raw)
        except (DriveError, ValueError):
            continue
        if ref.drive_id == "quark":
            continue
        from quark_vod.engine.drives.admission import require_drive
        try:
            require_drive(ref,"inspect")
        except DriveError:
            continue
        password = ref.password
        if not password:
            end = matches[index+1].start() if index+1 < len(matches) else len(text)
            tail = re.sub("<[^>]+>", " ", text[match.end():min(end,match.end()+120)])
            code = re.search(r"(?:提取码|访问码|密码)\s*[:：=]?\s*([A-Za-z0-9]{4,8})(?![A-Za-z0-9])", tail)
            password = code[1] if code else ""
        url = ref.canonical_url+("#pwd="+password if password else "")
        if url not in found:
            found.append(url)
    return found


def parse_download_rows(text):
    rows=[]
    chunks=re.split(r'<div\b[^>]*class=["\'][^"\']*\bmodule-row-title\b[^"\']*["\'][^>]*>', text or '', flags=re.I)
    for chunk in chunks[1:]:
        title=re.search(r'<h4\b[^>]*>(.*?)</h4>',chunk,re.S|re.I)
        if not title:continue
        name=html.unescape(re.sub('<[^>]+>', '', title.group(1))).strip()
        # Preserve version/season suffixes; never truncate at the first hyphen.
        for link in extract_drive_links_and_pwd(chunk):
            rows.append({'title':name,'url':link})
    return rows


def detail_paths(text):
    links=re.findall(r'href\s*=\s*["\']([^"\']+)["\']',text,re.I)
    return list(dict.fromkeys(html.unescape(p) for p in links
        if re.fullmatch(r'/(?:index\.php/vod/detail/id/\d+|voddetail/\d+|vod/\d+|detail/\d+|play/\d+-\d+-\d+)\.html',p)))


def next_page(text, current, base):
    origin=urllib.parse.urlsplit(base)
    for match in re.finditer(r'<a\b([^>]*?)>(.*?)</a>',text,re.I|re.S):
        label=html.unescape(re.sub('<[^>]+>','',match.group(2))).strip()
        if not ('下一页' in label or label.lower() in ('next','>','›','»') or re.search(r'rel=["\']next',match.group(1),re.I)):
            continue
        href=re.search(r'href=["\']([^"\']+)',match.group(1),re.I)
        if not href:continue
        url=urllib.parse.urljoin(current,html.unescape(href.group(1)))
        parsed=urllib.parse.urlsplit(url)
        if parsed.netloc==origin.netloc and parsed.scheme==origin.scheme and '/search' in parsed.path and url!=current:
            return url
    return None


def _is_drive_share_host(hostname):
    from quark_vod.infrastructure.drives import catalogue
    from quark_vod.domain.shares import matches_host
    if not isinstance(hostname, str):
        return False
    host = hostname.casefold().rstrip(".")
    return any(matches_host(host, item.descriptor.hosts) for item in catalogue.current().entries)


def _http_request(url, timeout, *, method="GET", json_body=None, headers=None,
                  public=False):
    """Bounded persistent pool; public requests strip session credentials."""
    origin = urllib.parse.urlsplit(url)
    if _is_drive_share_host(origin.hostname):
        raise ValueError("Quark share origin is forbidden")
    client_key = (origin.scheme, origin.netloc)
    with _clients_lock:
        client = _clients.get(client_key)
        if client is None:
            # Config has at most 32 nodes; reject excess distinct origins rather
            # than closing a client which another request may still be using.
            if len(_clients) >= 64:
                raise RuntimeError("search client capacity")
            client = httpx.Client(headers=UA, follow_redirects=False,
                                  limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
                                  trust_env=False)
            _clients[client_key] = client
    timeout = max(.01, float(timeout))
    started = time.monotonic()
    if not _http_slots.acquire(timeout=timeout):
        raise TimeoutError("search capacity")
    try:
        remaining = max(.01, timeout - (time.monotonic()-started))
        if public:
            # build_request merges the shared client's cookie jar and default
            # headers. Strip credentials after that merge, and disable client
            # auth when sending, while reusing the same connection/HTTP slots.
            request = client.build_request(method, url, timeout=remaining,
                                           json=json_body, headers=headers)
            for name in ('Cookie', 'Authorization', 'Proxy-Authorization'):
                request.headers.pop(name, None)
            request.headers['Accept-Encoding'] = 'identity'
            response_context = closing(client.send(
                request, stream=True, auth=None, follow_redirects=False))
        else:
            response_context = client.stream(method, url, timeout=remaining,
                                             json=json_body, headers=headers)
        with response_context as response:
            # Reject redirects; never send cookies or requests to Location.
            if ((public and 300 <= response.status_code < 400) or
                    response.status_code in (301, 302, 303, 307, 308)):
                raise ProviderRateLimited("redirect or challenge",
                    http_status=response.status_code, redirect=True)
            response.raise_for_status()
            if public:
                if response.headers.get('content-encoding', 'identity').strip().lower() not in ('', 'identity'):
                    raise ValueError('unsupported public response encoding')
                length = response.headers.get('content-length', '')
                if length.isdecimal() and (len(length) > 16 or int(length) > 2 * 1024 * 1024):
                    raise ValueError('search response too large')
            if time.monotonic() - started >= timeout:
                raise TimeoutError('search response deadline')
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > 2*1024*1024:
                    raise ValueError("search response too large")
                if time.monotonic()-started > timeout:
                    raise TimeoutError("search response deadline")
                data.extend(chunk)
            if time.monotonic() - started >= timeout:
                raise TimeoutError('search response deadline')
            return bytes(data).decode("utf-8", "replace")
    finally:
        _http_slots.release()


def _fetch_html(url, timeout):
    return _http_request(url, timeout)


def _soft_block(text):
    """Detect an actual challenge page, keeping result-card pages usable."""
    if not isinstance(text, str):
        return False
    if re.search(r"cf-chl-|challenge-platform|turnstile|cf-browser-verification", text, re.I):
        return True
    if re.search(r"<title[^>]*>[^<]*(?:安全验证|人机验证|验证码)[^<]*</title>", text, re.I):
        return True
    if re.search(r"(?:搜索太频繁|请完成(?:安全)?验证|访问过于频繁)", text, re.I):
        return not bool(re.search(r"module-search-item|module-card-item|voddetail|vod/\d+", text, re.I))
    if re.search(r"验证码|安全验证|Just a moment", text, re.I):
        return not bool(re.search(r"module-search-item|module-card-item|voddetail|vod/\d+", text, re.I))
    return False
