"""Bounded multi-node drive search with pagination and observable failures."""
import atexit
from collections import OrderedDict, deque
from contextlib import closing
import hashlib
import html
import json
import math
import os
import re
import socket
import ssl
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import httpx
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED, TimeoutError as FuturesTimeout
from . import config, db
from . import search_plugins

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
      "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
      "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7"}
# Deprecated test/embedding override; deployment sources live in VOD_SEARCH_CONFIG.
ACTIVE_PAN_NODES = []

SEARCH_CACHE_TTL = 1800
SEARCH_CACHE_DIR = os.path.join(config.DATA_DIR, "search_cache")
_CACHE_MAGIC = 8
PANSOU_DEFAULT_LIMIT = 180
_mem_cache = OrderedDict()
_cache_lock = threading.RLock()
_cache_sweep_at = 0.0
CACHE_SWEEP_INTERVAL = 60
_search_slots = threading.BoundedSemaphore(2)
_http_slots = threading.BoundedSemaphore(24)
_task_slots = threading.BoundedSemaphore(64)
NODE_HARD_DEADLINE = 22.0
_clients = OrderedDict()
_clients_lock = threading.RLock()
_health = {}
_health_lock = threading.RLock()
_health_limit = 128
CIRCUIT_FAILURES = 3
CIRCUIT_COOLDOWN = 300.0
CIRCUIT_MAX_COOLDOWN = 1800.0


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


def _caller_budget_exhausted(node, report):
    deadline = node.get("_request_deadline")
    return bool(deadline is not None and time.monotonic() >= deadline-.025
                and (report.get("errors") or report.get("partial") or report.get("truncated"))
                and report.get("http_status", 0) < 300
                and not report.get("rate_limited") and not report.get("redirect"))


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


def _health_key(node):
    # Config changes must not inherit another endpoint's circuit.
    return hashlib.sha256(json.dumps(node, sort_keys=True, default=str).encode()).hexdigest()


def node_health():
    with _health_lock:
        now = time.monotonic()
        result = []
        for value in _health.values():
            recent = [(ts, ok) for ts, ok in value["events"] if ts >= now-86400]
            latencies = sorted(value.get("latencies", ()))
            p95_index = max(0, math.ceil(len(latencies) * .95) - 1)
            result.append({
                "node": value["node"],
                "state": ("HALF_OPEN" if value.get("probing") else
                          "OPEN" if value.get("opened_until", 0) > now else "CLOSED"),
                "consecutive_failures": value["failures"],
                "successes": value["successes"],
                "attempts": value["attempts"],
                "ewma_seconds": round(value["latency"], 3),
                "p95_seconds": round(latencies[p95_index], 3) if latencies else None,
                "latency_samples": len(latencies),
                "candidates": value["candidates"],
                "budget_exhaustions": value.get("budget_exhaustions", 0),
                "partial_count": value.get("partial_count", 0),
                "rate_limited_count": value.get("rate_limited_count", 0),
                "http_429_count": value.get("http_429_count", 0),
                "redirect_count": value.get("redirect_count", 0),
                "last_http_status": value.get("last_http_status", 0),
                "last_partial": value.get("last_partial", False),
                "last_rate_limited": value.get("last_rate_limited", False),
                "last_redirect": value.get("last_redirect", False),
                "last_error_class": value.get("last_error_class", ""),
                "error_class_counts": dict(value.get("error_class_counts", {})),
                "cooldown_remaining_seconds": round(max(0.0, value.get("opened_until", 0) - now), 1),
                "open_strikes": value.get("open_strikes", 0),
                "last_seen_at": value.get("last_seen_at"),
                "success_rate_24h": round(sum(ok for _, ok in recent) /
                                           max(1, len(recent)), 3),
            })
        return result


def _admit_node(node):
    key = _health_key(node)
    with _health_lock:
        state = _health.get(key)
        if state is None:
            if len(_health) >= _health_limit:
                _health.pop(next(iter(_health)))
            _health[key] = {"node": node["key"], "failures": 0, "opened_until": 0,
                            "probing": False, "successes": 0, "attempts": 0,
                            "latency": 0.0, "latencies": deque(maxlen=256),
                            "candidates": 0, "events": deque(maxlen=2048),
                            "partial_count": 0, "rate_limited_count": 0,
                            "http_429_count": 0,
                            "redirect_count": 0, "last_http_status": 0,
                            "last_partial": False, "last_rate_limited": False,
                            "last_redirect": False, "last_seen_at": None,
                            "last_error_class": "", "error_class_counts": {},
                            "open_strikes": 0}
            return True
        if state["opened_until"]:
            if time.monotonic() < state["opened_until"] or state["probing"]:
                return False
            state["probing"] = True
        return True


def _record_node(node, report):
    with _health_lock:
        state = _health.get(_health_key(node))
        if state is None:
            return
        # Caller cancellation/capacity says nothing about upstream health.
        if report.get("budget_exhausted") or report.get("error_type") in ("SearchDeadline", "SearchCapacity"):
            state["probing"] = False
            state["budget_exhaustions"] = state.get("budget_exhaustions", 0) + 1
            return
        state["attempts"] += 1
        elapsed = max(0.0, float(report.get("seconds", 0)))
        state["latency"] = elapsed if state["attempts"] == 1 else .25*elapsed + .75*state["latency"]
        state.setdefault("latencies", deque(maxlen=256)).append(elapsed)
        state["candidates"] += max(0, int(report.get("candidates", 0)))
        partial = bool(report.get("partial"))
        rate_limited = bool(report.get("rate_limited"))
        redirect = bool(report.get("redirect"))
        state["partial_count"] = state.get("partial_count", 0) + int(partial)
        state["rate_limited_count"] = state.get("rate_limited_count", 0) + int(rate_limited)
        http_status = max(0, min(int(report.get("http_status", 0) or 0), 599))
        state["http_429_count"] = state.get("http_429_count", 0) + int(http_status == 429)
        state["redirect_count"] = state.get("redirect_count", 0) + int(redirect)
        state["last_http_status"] = http_status
        state["last_partial"] = partial
        state["last_rate_limited"] = rate_limited
        state["last_redirect"] = redirect
        state["last_seen_at"] = int(time.time())
        error_class = report.get("error_class", "") if report.get("error_class", "") in ERROR_CLASSES else ""
        state["last_error_class"] = error_class
        if error_class:
            counts = state.setdefault("error_class_counts", {})
            counts[error_class] = counts.get(error_class, 0) + 1
        upstream_partial = (bool(report["upstream_partial"]) if "upstream_partial" in report
                            else bool(report.get("partial")))
        local_truncated_only = bool(report.get("truncated")) and not upstream_partial and not report.get("errors") and not rate_limited and not redirect and http_status < 400 and report.get("candidates", 0) > 0
        failed = bool(report.get("errors") or upstream_partial or rate_limited or redirect or http_status >= 400) and not report.get("degraded")
        if local_truncated_only:
            failed = False
        if failed:
            state["failures"] += 1
            if state["failures"] >= CIRCUIT_FAILURES or state["probing"]:
                state["open_strikes"] = state.get("open_strikes", 0) + 1
                cooldown = min(CIRCUIT_MAX_COOLDOWN, CIRCUIT_COOLDOWN * (2 ** max(0, state["open_strikes"] - 1)))
                state["opened_until"] = time.monotonic() + cooldown
        else:
            state["successes"] += 1
            state["failures"] = 0
            state["opened_until"] = 0
            state["open_strikes"] = 0
        state["events"].append((time.monotonic(), not failed))
        while state["events"] and state["events"][0][0] < time.monotonic()-86400:
            state["events"].popleft()
        state["probing"] = False


def _close_clients():
    with _clients_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        client.close()


atexit.register(_close_clients)



def canonical_share(url):
    from .drives import DriveError, parse_share
    quark = _canonical_quark_share(url)
    if quark:
        return quark
    try:
        ref = parse_share(html.unescape(url or "").strip())
    except (DriveError, ValueError):
        return ""
    if ref.drive_id != "quark":
        return ref.canonical_url
    return _canonical_quark_share(url)


def _canonical_quark_share(url):
    raw = html.unescape(url or '').strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
        if (parsed.scheme.lower() not in {'http', 'https'} or
                parsed.hostname is None or parsed.hostname.casefold() != 'pan.quark.cn' or
                parsed.username is not None or parsed.password is not None or
                parsed.port is not None):
            return ''
    except ValueError:
        return ''
    match = re.fullmatch(r'/s/([a-zA-Z0-9]+)', parsed.path)
    if not match:
        return ''

    query_password = ''
    if parsed.query:
        query_match = re.fullmatch(r'pwd=([a-zA-Z0-9]{4})', parsed.query)
        if not query_match:
            return ''
        query_password = query_match.group(1)
    fragment_password = ''
    if parsed.fragment:
        fragment_match = re.fullmatch(r'pwd=([a-zA-Z0-9]{4})', parsed.fragment)
        if not fragment_match:
            return ''
        fragment_password = fragment_match.group(1)
    if query_password and fragment_password and query_password != fragment_password:
        return ''
    return 'https://pan.quark.cn/s/' + match.group(1)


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
    from .drives import DriveError, parse_share
    text = html.unescape(text or "").replace("\\/", "/")
    found = list(extract_quark_links_and_pwd(text))
    matches = list(re.finditer(r"""https?://[^\s"'<>，；】》」』]+""", text, re.I))
    for index, match in enumerate(matches):
        raw = match.group().rstrip(".,。;；,，:：)）]}\\\"'\\\\】》」』"+chr(96))
        # The strict Quark parser above already handled these links. Loading
        # native accounts for every Quark URL can exhaust the search budget.
        if _canonical_quark_share(raw):
            continue
        try:
            ref = parse_share(raw)
        except (DriveError, ValueError):
            continue
        if ref.drive_id == "quark":
            continue
        from .drives import require_drive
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


def source_snapshot():
    registry = search_plugins.get_registry()
    snapshot = registry.snapshot()
    error = registry.status(refresh=False)['error']
    # Old embedding/test code may explicitly set this list. An explicit JSON
    # configuration always wins, including an intentionally empty one.
    if not os.environ.get('VOD_SEARCH_CONFIG') and ACTIVE_PAN_NODES:
        snapshot = search_plugins.snapshot_from_nodes(ACTIVE_PAN_NODES)
        error = None
    return snapshot, error


def _drive_cache_scope():
    """Only hashed nonsecret account/configuration identity enters cache keys."""
    from .drive_settings import DriveSettingsError, providers, effective
    from .runtime_settings import RuntimeSettingsError
    scopes = []
    for ident in providers():
        try:
            item = effective(ident)
        except (DriveSettingsError, RuntimeSettingsError):
            scopes.append((ident, "unavailable"))
            continue
        scopes.append((ident, bool(item.get("enabled")),
                       *(str(item.get(key) or "") for key in (
                           "account_id", "drive_id", "root_id", "write_mount",
                           "write_root", "play_mount", "play_root"))))
    return hashlib.sha256(repr(scopes).encode()).hexdigest()


def _cache_key(keyword, pages=3, limit=24, fingerprint=None):
    if fingerprint is None:
        fingerprint = source_snapshot()[0].fingerprint
    from .drive_plugins import fingerprint_value
    raw=f'{keyword.strip()}|{pages}|{limit}|{fingerprint}|{_drive_cache_scope()}|{fingerprint_value()}'
    return 'ps4_'+hashlib.sha256(raw.encode()).hexdigest()[:32]


def _cache_path(key):return os.path.join(SEARCH_CACHE_DIR,key+'.json')


def _cache_get(key):
    with _cache_lock:
        blob=_mem_cache.get(key)
        if blob is None:
            try:
                with open(_cache_path(key),encoding='utf-8') as f:blob=json.load(f)
            except (OSError,ValueError):return None
        if blob.get('magic')!=_CACHE_MAGIC or blob.get('expire',0)<=time.time():
            _mem_cache.pop(key,None)
            try:os.unlink(_cache_path(key))
            except OSError:pass
            return None
        _mem_cache[key]=blob
        if hasattr(_mem_cache, 'move_to_end'):_mem_cache.move_to_end(key)
        while len(_mem_cache)>128:_mem_cache.pop(next(iter(_mem_cache)))
        return blob['payload']


def _expire_disk_cache():
    """Remove only our regular cache files after their maximum possible TTL."""
    global _cache_sweep_at
    with _cache_lock:
        now = time.monotonic()
        if now < _cache_sweep_at:
            return
        _cache_sweep_at = now + CACHE_SWEEP_INTERVAL
        cutoff = time.time() - SEARCH_CACHE_TTL
        try:
            with os.scandir(SEARCH_CACHE_DIR) as entries:
                for entry in entries:
                    if not re.fullmatch(r"ps4_[0-9a-f]{32}\.json", entry.name):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime <= cutoff:
                            os.unlink(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass


def _cache_put(key,payload):
    _expire_disk_cache()
    # Partial/outage results expire quickly; never hide failures for 30 minutes.
    ttl=SEARCH_CACHE_TTL if payload['items'] and not payload['partial'] else 45
    blob={'magic':_CACHE_MAGIC,'expire':time.time()+ttl,'payload':payload}
    with _cache_lock:
        _mem_cache[key]=blob
        if hasattr(_mem_cache, 'move_to_end'):_mem_cache.move_to_end(key)
        while len(_mem_cache)>128:_mem_cache.pop(next(iter(_mem_cache)))
    tmp=None
    try:
        os.makedirs(SEARCH_CACHE_DIR,exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=SEARCH_CACHE_DIR,delete=False) as f:
            tmp=f.name;json.dump(blob,f,ensure_ascii=False)
        os.replace(tmp,_cache_path(key));tmp=None
    except OSError:pass
    finally:
        if tmp:
            try:os.unlink(tmp)
            except OSError:pass


def cache_purge(keyword=None):
    with _cache_lock:
        keys=[_cache_key(keyword)] if keyword else list(_mem_cache)
        for k in keys:_mem_cache.pop(k,None)
    if os.path.isdir(SEARCH_CACHE_DIR):
        for name in os.listdir(SEARCH_CACHE_DIR):
            if name.endswith('.json') and (not keyword or name==_cache_key(keyword)+'.json'):
                try:os.unlink(os.path.join(SEARCH_CACHE_DIR,name))
                except OSError:pass
    return len(keys)


def _http_request(url, timeout, *, method="GET", json_body=None, headers=None,
                  public=False):
    """Bounded persistent pool; public requests strip session credentials."""
    origin = urllib.parse.urlsplit(url)
    if search_plugins._is_drive_share_host(origin.hostname):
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



def _fetch_node(node,keyword,limit,max_pages):
    start=time.monotonic();deadline=min(start+NODE_HARD_DEADLINE,node.get('_request_deadline',float('inf')))
    base=node['base'].rstrip('/')
    configured_path = node.get('path', '/search')
    if configured_path == '/search':
        configured_path, query_param = '/index.php/vod/search.html', 'wd'
    else:
        query_param = node.get('query_param', 'q')
    url=base+configured_path+'?'+urllib.parse.urlencode({query_param: keyword})
    report={'node':node['key'],'pages':0,'details':0,'errors':0,'truncated':False}
    paths=[];visited=set();items=[]
    try:
        for page in range(max_pages):
            if not url or url in visited:break
            visited.add(url)
            text=_fetch_html(url,min(node.get('timeout', 7),max(.1,deadline-time.monotonic())))
            report['pages']+=1
            if _soft_block(text) and not detail_paths(text):raise ProviderRateLimited('challenge')
            paths=list(dict.fromkeys(paths+detail_paths(text)))
            following=next_page(text,url,base)
            if len(paths)>=limit or time.monotonic()>=deadline:
                report['truncated']=bool(following) or len(paths)>limit;break
            url=following
        else:report['truncated']=bool(url)
    except Exception as exc:
        report["errors"] += 1
        report["error_type"] = type(exc).__name__
        report["search_failed"] = True
        report["http_status"] = _error_status(exc, 200 if report["pages"] else 0)
        report["redirect"] = bool(getattr(exc, "redirect", False))
        report["rate_limited"] = report["http_status"] == 429 or isinstance(exc, ProviderRateLimited)
        report["error_class"] = _error_class(exc, report["http_status"])
    def detail(path):
        if time.monotonic()>=deadline:raise TimeoutError('node deadline')
        text=_fetch_html(base+path,min(node.get('timeout', 7),max(.1,deadline-time.monotonic())))
        if _soft_block(text) and not extract_drive_links_and_pwd(text):raise ProviderRateLimited('challenge')
        rows=parse_download_rows(text)
        if not rows:
            tm=re.search(r'<title[^>]*>(.*?)</title>',text,re.S|re.I)
            name=html.unescape(re.sub('<[^>]+>','',tm.group(1))).strip() if tm else keyword
            rows=[{'title':name,'url':url} for url in extract_drive_links_and_pwd(text)]
        return [{'source':node['key'],'name':r['title'],'share_url':r['url']} for r in rows]
    todo = iter(paths[:limit])
    pending = set()
    exhausted = False
    while not exhausted or pending:
        while not exhausted and len(pending) < 2 and time.monotonic() < deadline:
            path = next(todo, None)
            if path is None:
                exhausted = True
                break
            future = _start_task(detail, path)
            if future is None:
                report["errors"] += 1
            else:
                pending.add(future)
        if not pending or time.monotonic() >= deadline:
            if pending or not exhausted:
                report["errors"] += len(pending) or 1
                report["truncated"] = True
            break
        done, _ = wait(pending, timeout=max(0,deadline-time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            report["errors"] += len(pending)
            report["truncated"] = True
            break
        for future in done:
            pending.remove(future)
            try:
                items.extend(future.result())
                report["details"] += 1
            except Exception as exc:
                report["errors"] += 1
                report["error_type"] = type(exc).__name__
                report["http_status"] = _error_status(exc, report.get("http_status", 200))
                report["redirect"] = bool(getattr(exc, "redirect", False))
                report["error_class"] = _error_class(exc, report["http_status"])
    if report["errors"] <= 2 and report["errors"] and not report.get("search_failed") and len(items) >= 8:
        report["degraded"] = True
    report.update(seconds=round(time.monotonic()-start,3),candidates=len(items))
    return items,report



def _fetch_json_node(node, keyword, limit, max_pages):
    start = time.monotonic()
    report = {'node': node['key'], 'pages': 0, 'details': 0, 'errors': 0,
              'truncated': False}
    items = []
    try:
        url = node['base'].rstrip('/') + node.get('path', '/search') + '?' + urllib.parse.urlencode({
            node.get('query_param', 'q'): keyword})
        body = json.loads(_fetch_html(url, node.get('timeout', 4.0)))
        if not isinstance(body, dict) or not isinstance(body.get('items'), list):
            raise ValueError('invalid provider response')
        report['pages'] = 1
        report['truncated'] = len(body['items']) > limit
        report['partial'] = bool(body.get('partial', False))
        for row in body['items'][:limit]:
            if (not isinstance(row, dict) or not isinstance(row.get('name'), str)
                or not row['name'].strip() or len(row['name']) > 1000
                or not isinstance(row.get('share_url'), str)
                or len(row['share_url']) > 4096):
                report['errors'] += 1
                continue
            if not canonical_share(row['share_url']):
                continue
            items.append({'source': node['key'], 'name': row['name'].strip(),
                          'share_url': row['share_url']})
    except Exception as exc:
        report['errors'] += 1
        report['error_type'] = type(exc).__name__
        report["http_status"] = _error_status(exc)
        report["redirect"] = bool(getattr(exc, "redirect", False))
        report["rate_limited"] = report["http_status"] == 429 or isinstance(exc, ProviderRateLimited)
        report["error_class"] = _error_class(exc, report["http_status"])
    report.update(seconds=round(time.monotonic()-start, 3), candidates=len(items))
    return items, report


def _fetch_provider(node, keyword, limit, max_pages):
    provider = node.get('provider', 'html')
    from .search_providers import fetch_tg_web, fetch_pansou, fetch_fongmi
    from .search_spiders import fetch_spider
    handler = (_fetch_node if provider == 'html' else
               _fetch_json_node if provider == 'json' else
               fetch_tg_web if provider == 'tg_web' else
               fetch_pansou if provider == 'pansou' else
               fetch_fongmi if provider == 'fongmi' else
               fetch_spider if provider == 'spider' else search_plugins.get_provider(provider))
    started = time.monotonic()
    try:
        if handler is None:
            raise ValueError('provider unavailable')
        provider_limit = max(int(limit), PANSOU_DEFAULT_LIMIT) if provider == 'pansou' else limit
        fetch_node = dict(node)
        items, report = handler(fetch_node, keyword, provider_limit, max_pages)
        if not isinstance(items, list) or not isinstance(report, dict):
            raise ValueError('invalid provider result')
        if len(items) > 1200:
            raise ValueError('provider result too large')
        normalized = []
        invalid = 0
        for row in items:
            if (not isinstance(row, dict) or not isinstance(row.get('name'), str)
                or not isinstance(row.get('share_url'), str)
                or len(row['name']) > 1000 or len(row['share_url']) > 4096):
                invalid += 1
                continue
            normalized.append({'name': row['name'], 'share_url': row['share_url'],
                               'source': node['key'], **({'published_at': row['published_at']} if isinstance(row.get('published_at'), str) and re.fullmatch(r'[0-9TZ:+. -]{10,40}', row['published_at']) else {})})
        # Retain diagnostic counters only. Plugins must not leak upstream URLs
        # or arbitrary error text into the public report.
        safe = {'node': node['key'], 'provider': provider,
                'errors': max(0, min(int(report.get('errors', 0)), 10000)) + invalid,
                'pages': max(0, min(int(report.get('pages', 0)), 10000)),
                'details': max(0, min(int(report.get('details', 0)), 10000)),
                'truncated': bool(report.get('truncated')),
                # A bounded scan that stopped before exhaustion is never a
                # complete negative result, even when the provider did not
                # explicitly label its response partial.
                'partial': bool(report.get('partial') or report.get('truncated')),
                'upstream_partial': bool(report.get('upstream_partial', report.get('partial'))),
                'degraded': bool(report.get('degraded')),
                'rate_limited': bool(report.get('rate_limited')) or report.get('error_type') == 'ProviderRateLimited',
                'http_status': max(0,min(int(report.get('http_status',200 if report.get('pages') else 0)),599)),
                'redirect': bool(report.get('redirect')),
                'http_status_counts': {str(code): max(0, min(int(count), 10000))
                    for code, count in report.get('http_status_counts', {}).items()
                    if str(code).isdigit() and 100 <= int(code) <= 599},
                'seconds': round(time.monotonic()-started, 3),
                'candidates': len(normalized)}
        safe["budget_exhausted"] = _caller_budget_exhausted(node, safe)
        if safe["budget_exhausted"]:
            safe['error_class'] = 'timeout'
        elif report.get('error_class') in ERROR_CLASSES:
            safe['error_class'] = report['error_class']
        elif safe['errors']:
            safe['error_class'] = ('redirect' if safe['redirect'] else
                                   'rate_limited' if safe['http_status'] == 429 else
                                   'challenge' if safe['rate_limited'] else
                                   _error_class(None, safe['http_status']))
        if safe["budget_exhausted"]:
            safe["partial"] = True
        if safe["partial"] or safe["errors"] or safe["truncated"]:
            safe["result_state"] = (
                "unavailable" if safe["pages"] == 0 and not safe["candidates"]
                else "partial")
        else:
            safe["result_state"] = "found" if safe["candidates"] else "not_found"
        if safe['errors']:
            safe['error_type'] = 'SearchDeadline' if safe["budget_exhausted"] else 'ProviderError'
        return normalized, safe
    except Exception as exc:
        status = _error_status(exc)
        report = {'node': node['key'], 'provider': provider, 'pages': 0,
                  'http_status': status, 'redirect': bool(getattr(exc, 'redirect', False)),
                  'rate_limited': status == 429 or isinstance(exc, ProviderRateLimited),
                  'details': 0, 'errors': 1, 'truncated': False,
                  'error_type': 'ProviderError', 'candidates': 0,
                  'result_state': 'unavailable',
                  'seconds': round(time.monotonic()-started, 3)}
        report['error_class'] = _error_class(exc, status)
        report["budget_exhausted"] = _caller_budget_exhausted(node, report)
        if report["budget_exhausted"]:
            report.update(partial=True, error_type="SearchDeadline", error_class="timeout")
        return [], report


def share_drive_id(url):
    from .drives import DriveError, parse_share
    try:
        return parse_share(url).drive_id
    except (DriveError, ValueError):
        return ""


def merge_items(items):
    from .quality import quality_hint
    merged={}
    # Deterministic dedup, retain all title evidence and a later extraction code.
    for item in sorted(items,key=lambda i:(i.get('source',''),i.get('name',''))):
        base=canonical_share(item.get('share_url'))
        if not base:continue
        links=extract_drive_links_and_pwd(item['share_url'])
        if not links:continue
        name=item.get('name','').strip()
        if base not in merged:
            merged[base]={**item,'share_url':links[0],'names':[],'sources':[],
                          'source_names':{}}
        dst=merged[base]
        for title in item.get('names',[name]):
            if title and title not in dst['names']:dst['names'].append(title)
        for source in item.get('sources',[item.get('source','')]):
            if source and source not in dst['sources']:dst['sources'].append(source)
        evidence = item.get('source_names')
        if evidence is None:
            # A legacy merged row cannot establish which node supplied which
            # title. Attribute unmerged rows only; never invent provenance.
            sources = item.get('sources', [item.get('source', '')])
            evidence = ({sources[0]: item.get('names', [name])}
                        if len(sources) == 1 and sources[0] else {})
        for source, titles in evidence.items():
            if source not in dst['sources']:
                continue
            source_titles = dst['source_names'].setdefault(source, [])
            for title in titles:
                if title in dst['names'] and title not in source_titles:
                    source_titles.append(title)
        if '#pwd=' in links[0]:dst['share_url']=links[0]
        dst['name']=max(dst['names'],key=lambda n:(quality_hint(n)['level']=='4k',len(n)))
    return list(merged.values())


def _candidate_node_sources(items, node_ids):
    """Count configured node identities, including deduplicated provenance."""
    return {source for row in items
            for source in row.get('sources', [row.get('source', '')])
            if source in node_ids}


def _fair_node_queue(nodes):
    """Give each provider one turn before dispatching its next node."""
    families = {}
    for node in nodes:
        families.setdefault(node.get('provider', 'html'), deque()).append(node)
    # Reserve the first round for public provider families. Keep configuration
    # order within a family, including newly added Spider nodes at the tail.
    priority = ('pansou', 'spider', 'html', 'tg_web', 'json', 'fongmi')
    order = [family for family in priority if family in families]
    order.extend(family for family in families if family not in priority)
    queue = deque()
    while any(families.values()):
        for family in order:
            if families[family]:
                queue.append(families[family].popleft())
    return queue


class PanshareMatrix:
    @classmethod
    def search_report(cls,keyword,limit_per_node=24,max_workers=5,use_cache=True,max_pages=3,
                      *, snapshot=None, configuration_error=None, category=None, deadline_seconds=None,
                      deadline_at=None, stop_when=None, reuse_partial_cache=True):
        caller_limited = deadline_seconds is not None or deadline_at is not None
        search_started = time.monotonic()
        deadline_all = search_started + min(NODE_HARD_DEADLINE,
            max(.001, deadline_seconds if deadline_seconds is not None else NODE_HARD_DEADLINE))
        if deadline_at is not None:
            deadline_all = min(deadline_all, deadline_at)
        keyword=' '.join((keyword or '').split())[:120]
        if snapshot is None:
            snapshot, configuration_error = source_snapshot()
        nodes = [node.as_dict() for node in snapshot.enabled_nodes
                 if not category or not node.categories or category in node.categories]
        empty={'items':[],'nodes':[],'partial':not bool(nodes) or bool(configuration_error),
               'cached':False,'configured':bool(nodes),
               'configuration_error':configuration_error,
               'config_fingerprint':snapshot.fingerprint}
        if not keyword:return empty
        max_pages=max(1,min(int(max_pages),3));limit_per_node=max(1,min(int(limit_per_node),30))
        cache_budget = (deadline_all - search_started) if caller_limited else None
        key=_cache_key(keyword,max_pages,limit_per_node,snapshot.fingerprint +
                       ('|category='+str(category) if category else '') +
                       (f'|budget={cache_budget:.3f}' if cache_budget is not None else '') +
                       ('|early' if stop_when else ''))
        if use_cache:
            hit=_cache_get(key)
            if hit is not None and (reuse_partial_cache or not hit.get("partial")):
                return cls._filter_dead({**hit,'cached':True,
                    'configuration_error':configuration_error,
                    'partial':bool(hit.get('partial')) or bool(configuration_error)})
        if not nodes:
            return empty
        remaining = max(0, deadline_all-time.monotonic())
        if not _search_slots.acquire(timeout=min(2, remaining)):
            reason = "SearchDeadline" if time.monotonic() >= deadline_all else "SearchCapacity"
            return {**empty, 'partial': True, 'busy': True, 'nodes': [
                {"node": node["key"], "provider": node.get("provider", "html"),
                 "pages": 0, "details": 0, "errors": 1, "partial": True,
                 "truncated": True, "error_type": reason, "candidates": 0,
                 "result_state": "unavailable",
                 "seconds": round(time.monotonic()-search_started, 3)} for node in nodes]}
        try:
            items=[];reports=[]
            try:
                with open(os.path.join(config.BASE_DIR,'web','daily_hot.json'),encoding='utf-8') as f:hot=json.load(f)
                for row in hot if isinstance(hot,list) else []:
                    if keyword.casefold() in row.get('clean_name','').casefold():
                        items.append({'source':'daily_hot','name':row.get('title') or row['clean_name'],'share_url':row.get('quark_url','')})
            except (OSError,ValueError,KeyError,TypeError):pass
            workers = max(1,min(int(max_workers),5,len(nodes)))
            early_stopped = False
            node_ids = {node['key'] for node in nodes}
            queue = _fair_node_queue(nodes)
            pending = {}
            def failure(node, reason):
                return {"node":node["key"], "provider":node.get("provider","html"),
                        "pages":0, "details":0, "errors":1, "partial":True,
                        "truncated":False, "error_type":reason,
                        **({"error_class": "timeout"} if reason in ("ProviderTimeout", "SearchDeadline") else {}),
                        "result_state":"unavailable",
                        "budget_exhausted":caller_limited and reason in ("ProviderTimeout", "SearchDeadline"),
                        "seconds":round(time.monotonic()-search_started,3),
                        "candidates":0}
            while queue or pending:
                if time.monotonic() >= deadline_all:
                    for future, (node, _) in pending.items():
                        future.cancel()
                        report = failure(node, "ProviderTimeout")
                        reports.append(report)
                        _record_node(node, report)
                    pending.clear()
                    for node in queue:
                        reports.append(failure(node, "SearchDeadline"))
                    break
                while queue and len(pending) < workers:
                    node = queue.popleft()
                    if not _admit_node(node):
                        reports.append(failure(node, "CircuitOpen"))
                        continue
                    future = _start_task(_fetch_provider, {**node, '_request_deadline':deadline_all-.05,
                        'timeout':min(node.get('timeout',4),max(.01,deadline_all-time.monotonic()-.05))}, keyword, limit_per_node, max_pages)
                    if future is None:
                        report = failure(node, "SearchCapacity")
                        reports.append(report)
                        _record_node(node, report)
                    else:
                        pending[future] = (node, min(deadline_all, time.monotonic()+NODE_HARD_DEADLINE))
                if not pending:
                    continue
                delay = max(0, min(deadline for _,deadline in pending.values())-time.monotonic())
                done, _ = wait(pending, timeout=delay, return_when=FIRST_COMPLETED)
                for future in list(pending):
                    node, deadline = pending[future]
                    if future in done:
                        found, report = future.result()
                        items.extend(found)
                    elif time.monotonic() >= deadline:
                        future.cancel()
                        report = failure(node, "ProviderTimeout")
                    else:
                        continue
                    pending.pop(future)
                    reports.append(report)
                    _record_node(node, report)
                filtered = cls._filter_dead({**empty, 'items': merge_items(items)})['items'] if stop_when else merge_items(items)
                # A fast node's unverified cards must not cancel independent
                # sources still queued or in flight. Count node IDs rather
                # than provider names; aliases and daily_hot add no diversity.
                diverse = (not (queue or pending) or len(node_ids) < 2 or
                           len(_candidate_node_sources(filtered, node_ids)) >= 2)
                if (stop_when and time.monotonic() < deadline_all and
                        diverse and stop_when(filtered) and time.monotonic() < deadline_all):
                    early_stopped = True
                    def skipped_report(node):
                        return {"node":node["key"], "provider":node.get("provider","html"),
                            "errors":0, "pages":0, "details":0, "truncated":True,
                            "partial":False, "skipped":True, "result_state":"skipped",
                            "candidates":0, "seconds":0}

                    for future, (node, _) in pending.items():
                        future.cancel()
                        reports.append(skipped_report(node))
                        with _health_lock:
                            state = _health.get(_health_key(node))
                            if state:state["probing"] = False
                    pending.clear()
                    # Report nodes that were still queued as well as requests
                    # already in flight. Otherwise an early stop can silently
                    # omit part of the configured source matrix.
                    reports.extend(skipped_report(node) for node in queue)
                    break
            # Remove known dead links before evaluating sufficient() so stale
            # 4K cards cannot cancel reliable nodes still in flight.
            filtered_items = cls._filter_dead({**empty, 'items': merge_items(items)})['items']
            result={**empty,'items':filtered_items,'nodes':sorted(reports,key=lambda n:n['node']),
                    'degraded_nodes':[r['node'] for r in reports if r.get('degraded')],
                    'early_stopped':early_stopped,
                    'partial':bool(configuration_error) or any(
                        (r['errors'] and not r.get('degraded')) or r.get('partial') or
                        (r.get('truncated') and not r.get('skipped')) for r in reports)}
            if use_cache:_cache_put(key,result)
            return cls._filter_dead(result)
        finally:_search_slots.release()

    @staticmethod
    def _filter_dead(report):
        dead={canonical_share(u) for u in db.get_dead_sources_set('panshare')}
        return {**report,'items':[r for r in report['items'] if canonical_share(r['share_url']) not in dead]}

    @classmethod
    def search(cls,keyword,limit_per_node=24,max_workers=5,use_cache=True):
        from .search import SearchResult
        report=cls.search_report(keyword,limit_per_node,max_workers,use_cache)
        return [SearchResult(engine='panshare',source=r['source'],name=r['name'],year='',poster='',episodes=[],
                share_url=r['share_url'],pan_type=share_drive_id(r['share_url']),names=r.get('names'),sources=r.get('sources')) for r in report['items']]
