"""HTTP transport for the public cleaner: trusted OpenList or public CDNs.

CDN DNS answers are checked and pinned for each connection. TLS still verifies
the original hostname; environment proxies cannot bypass address validation.
"""

from dataclasses import dataclass
from functools import partial
import http.client
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.http.api_http import direct_opener, parse_http_url

_READ_HEADERS = ("accept", "accept-encoding", "range", "if-range", "user-agent")
_GLOBAL_V6 = "2000::/3"
_SPECIAL_V6 = ("2001::/23", "2002::/16", "3fff::/20")
_SPECIAL_V4 = ("192.0.0.0/24", "192.88.99.0/24")


@dataclass(frozen=True, slots=True)
class DownloadRoutes:
    """The only configuration forwarded to redirects and DNS handling."""

    public: str
    internal: str
    use_internal: bool

    @classmethod
    def current(cls):
        settings = config.playback_settings()
        return cls(settings.public, settings.api, settings.internal_downloads)


def _origin(value):
    return (
        value.scheme,
        value.hostname.lower().rstrip("."),
        value.port or (443 if value.scheme == "https" else 80),
    )


def _configured_origin(value, routes):
    return any(base and _origin(value) == _origin(parse_http_url(base))
               for base in (routes.public, routes.internal))


def allowed_openlist_url(url):
    return _allowed(url, DownloadRoutes.current())


def _download_suffix(value, base):
    if not base:
        return None
    configured = parse_http_url(base)
    prefix = configured.path.rstrip("/") + "/d/"
    if _origin(value) != _origin(configured) or not value.path.startswith(prefix):
        return None
    decoded = urllib.parse.unquote(value.path, errors="strict")
    if ("\\" in decoded or any(part in {".", ".."} for part in decoded.split("/"))
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
        return None
    return value.path[len(prefix):]


def _allowed(url, routes):
    try:
        value = parse_http_url(url)
        return any(_download_suffix(value, base) is not None for base in (routes.public, routes.internal))
    except ValueError:
        return False


def _public_unicast(address):
    # is_global varies by Python release and includes some multicast and
    # transition ranges. Restrict v6 to native global unicast allocations.
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        return False
    if ip.version == 6 and (ip.scope_id or ip not in ipaddress.ip_network(_GLOBAL_V6)):
        return False
    ranges = _SPECIAL_V6 if ip.version == 6 else _SPECIAL_V4
    return not any(ip in ipaddress.ip_network(net) for net in ranges)


def _public_addresses(host, port):
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    # All answers must independently qualify before attempting any connection.
    for address in addresses:
        if not _public_unicast(address):
            raise OSError("download redirect address is not public")
    if not addresses:
        raise OSError("download host has no addresses")
    return addresses


class _PinnedConnection:
    def __init__(self, *args, routes, **kwargs):
        self.routes = routes
        super().__init__(*args, **kwargs)

    def _download_connect(
        self, address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **kwargs
    ):
        host, port = address
        value = urllib.parse.urlsplit(
            f"{self.download_scheme}://{host if ':' not in host else '[' + host + ']'}:{port}"
        )
        if _configured_origin(value, self.routes):
            return socket.create_connection(address, timeout, source_address, **kwargs)
        addresses = _public_addresses(host, port)
        for pinned in addresses:
            try:
                return socket.create_connection((pinned, port), timeout, source_address, **kwargs)
            except OSError as exc:
                last_error = exc
        raise last_error

    def connect(self):
        self._create_connection = self._download_connect
        super().connect()


class _HTTPConnection(_PinnedConnection, http.client.HTTPConnection):
    download_scheme = "http"


class _HTTPSConnection(_PinnedConnection, http.client.HTTPSConnection):
    download_scheme = "https"


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, routes):
        self.routes = routes
        super().__init__()

    def http_open(self, request):
        return self.do_open(partial(_HTTPConnection, routes=self.routes), request)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, routes):
        self.routes = routes
        super().__init__()

    def https_open(self, request):
        return self.do_open(partial(_HTTPSConnection, routes=self.routes), request, context=self._context)


def _read_request(request, target):
    method = request.get_method()
    if method not in ("GET", "HEAD") or request.data is not None:
        raise urllib.error.URLError("download requires a read request")
    headers = {}
    for name, value in request.header_items():
        if name.lower() not in _READ_HEADERS:
            continue
        if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise urllib.error.URLError("invalid download header")
        headers[name] = value
    return urllib.request.Request(target, headers=headers, method=method)


class _RedirectHandler(urllib.request.BaseHandler):
    max_redirections = 5

    def __init__(self, routes):
        self.routes = routes
        super().__init__()
        for code in (301, 302, 303, 307, 308):
            setattr(self, f"http_error_{code}", self._redirect)

    def redirect_request(self, request, fp, code, message, headers, newurl):
        try:
            value = parse_http_url(newurl)
            if _configured_origin(value, self.routes) and not _allowed(newurl, self.routes):
                raise ValueError("OpenList redirect is outside download paths")
        except ValueError:
            raise urllib.error.URLError("download redirect is not allowed") from None
        hops = getattr(request, "_download_hops", 0)
        if hops >= self.max_redirections:
            raise urllib.error.URLError("too many download redirects")
        redirected = _read_request(request, newurl)
        redirected._download_hops = hops + 1
        return redirected

    def _redirect(self, request, fp, code, message, headers):
        # urllib's default redirect implementation drains the entire response.
        # These connections are not reused, so close without reading the body.
        fp.close()
        location = headers.get("Location")
        if not location or not location.isprintable() or "#" in location or " " in location:
            raise urllib.error.URLError("invalid download redirect")
        try:
            target = urllib.parse.urljoin(request.full_url, location)
        except ValueError:
            raise urllib.error.URLError("invalid download redirect") from None
        redirected = self.redirect_request(request, fp, code, message, headers, target)
        return self.parent.open(redirected, timeout=request.timeout)


def _server_request(request, url, routes=None):
    """Use the configured service network for reads, keeping player URLs public."""
    routes = routes or DownloadRoutes.current()
    if not routes.use_internal or routes.public == routes.internal:
        return request
    value = parse_http_url(url)
    suffix = _download_suffix(value, routes.public)
    if suffix is None:
        return request
    internal = parse_http_url(routes.internal)
    target = internal._replace(path=internal.path.rstrip("/") + "/d/" + suffix, query=value.query).geturl()
    if not _allowed(target, routes):
        raise urllib.error.URLError("invalid OpenList download address")
    if isinstance(request, str):
        return target
    return _read_request(request, target)


def urlopen(request, timeout=20):
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    routes = DownloadRoutes.current()
    if not _allowed(url, routes):
        raise urllib.error.URLError("download origin is not allowed")
    if isinstance(request, str):
        request = urllib.request.Request(url)
    safe = _read_request(request, url)
    mapped = _server_request(safe, url, routes)
    opener = direct_opener(_HTTPHandler(routes), _HTTPSHandler(routes), _RedirectHandler(routes))
    return opener.open(mapped, timeout=timeout)
