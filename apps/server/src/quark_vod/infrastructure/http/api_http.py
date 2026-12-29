"""HTTP transport for configured APIs carrying application credentials.

Redirects are rejected even within one origin: credentials and write requests
belong to the exact configured endpoint. Callers retain urllib's response,
timeout and HTTPError behavior and remain responsible for bounded decoding.
"""
import re
import urllib.error
import urllib.parse
import urllib.request


def parse_http_url(url: str) -> urllib.parse.SplitResult:
    """Check raw input before urllib can trim whitespace or discard controls."""
    if (not isinstance(url, str) or not url.isascii() or not url.isprintable()
            or any(c in url for c in (" ", "#", "\\"))):
        raise ValueError("invalid HTTP URL")
    try:
        value = urllib.parse.urlsplit(url)
        host = value.hostname
        port = value.port
    except ValueError:
        raise ValueError("invalid HTTP URL") from None
    if (value.scheme not in {"http", "https"} or not host
            or value.username is not None or value.password is not None
            or port == 0 or value.netloc.endswith(":") or "%" in value.netloc):
        raise ValueError("invalid HTTP URL")
    # urlsplit validates bracketed IPv6 literals but may leave extra authority
    # text outside the brackets. Require the entire authority to agree.
    if ":" in host:
        valid = re.fullmatch(r"\[" + re.escape(host) + r"\](?::[0-9]+)?", value.netloc.lower())
    else:
        labels = host.removesuffix(".").split(".")
        valid = (len(host) <= 254 and "[" not in value.netloc
                 and all(re.fullmatch(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", label)
                         for label in labels))
    if not valid:
        raise ValueError("invalid HTTP host")
    return value


def direct_opener(http, https, redirects):
    """Install only the requested transports and urllib's HTTP status handling."""
    opener = urllib.request.OpenerDirector()
    for handler in (http, https, redirects, urllib.request.HTTPErrorProcessor(),
                    urllib.request.HTTPDefaultErrorHandler()):
        opener.add_handler(handler)
    return opener


class _NoAPIRedirect(urllib.request.BaseHandler):
    def http_error_302(self, request, fp, code, message, headers):
        raise urllib.error.HTTPError(request.full_url, code, "API redirect rejected", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def urlopen(request, timeout=30):
    try:
        if isinstance(request, urllib.request.Request):
            target = parse_http_url(request.full_url)
            if (request.type != target.scheme or request.host != target.netloc
                    or request.has_proxy() or request.fragment is not None):
                raise ValueError
        else:
            parse_http_url(request)
    except ValueError:
        raise urllib.error.URLError("invalid API endpoint") from None
    opener = direct_opener(
        urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(), _NoAPIRedirect()
    )
    return opener.open(request, timeout=timeout)
