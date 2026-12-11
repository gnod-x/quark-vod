"""HTTP transport for configured APIs carrying application credentials.

Redirects are rejected even within one origin: credentials and write requests
belong to the exact configured endpoint. Callers retain urllib's response,
timeout and HTTPError behavior and remain responsible for bounded decoding.
"""
import urllib.request


class _NoAPIRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


def urlopen(request, timeout=30):
    return urllib.request.build_opener(_NoAPIRedirect()).open(request, timeout=timeout)
