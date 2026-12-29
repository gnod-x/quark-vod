"""HTTP byte ranges, streaming and bounded detection of video prefixes."""

import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.http import api_http, download_http

# 伪装特征常量
PNG_MAGIC_HEX = "89504e470d0a1a0a"
MKV_MAGIC_HEX = "1a45dfa3"
MP4_FTYP_HEX = "66747970"
MAX_POSITION = (1 << 63) - 1
MAX_DISCARD = 2 * 1024**2


class CleanStreamError(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(message)
        self.status = status
        self.headers = headers or {}


def parse_range_header(value):
    """Only single byte ranges are supported. Ignore malformed/multipart ranges."""
    if not value:
        return None
    if not isinstance(value, str) or len(value) > 128 or not value.isascii():
        raise CleanStreamError(416, "invalid range")
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value.strip(" \t"), re.I)
    if not match:
        return None
    left, right = match.groups()
    if any(len(n) > 19 or int(n) > MAX_POSITION for n in (left, right) if n):
        raise CleanStreamError(416, "invalid range")
    if not left:
        if right and int(right) > 0:
            return None, int(right)
        raise CleanStreamError(416, "invalid suffix range")
    start, end = int(left), int(right) if right else None
    if end is not None and end < start:
        raise CleanStreamError(416, "invalid range order")
    return start, end


def _length(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > MAX_POSITION:
        raise CleanStreamError(502, "invalid upstream length")
    return int(value)


@dataclass
class CleanStream:
    response: object
    status: int
    headers: dict
    discard: int
    length: object

    def close(self):
        self.response.close()

    def chunks(self):
        discard, remaining = self.discard, self.length
        try:
            while discard:
                part = self.response.read(min(discard, 128 * 1024))
                if not part:
                    raise OSError("upstream ended before clean stream start")
                discard -= len(part)
            while remaining is None or remaining > 0:
                part = self.response.read(128 * 1024 if remaining is None else min(remaining, 128 * 1024))
                if not part:
                    if remaining:
                        raise OSError("upstream ended before clean stream end")
                    break
                yield part
                if remaining is not None:
                    remaining -= len(part)
        finally:
            self.close()


def open_clean_stream(url, skip, range_header="", request_headers=None, *, opener=None, on_unavailable=None):
    """Open and validate a prefixed stream; body reads are bounded and lazy."""
    if type(skip) is not int or not 0 <= skip <= 4096:
        raise CleanStreamError(400, "invalid skip")
    try:
        api_http.parse_http_url(url)
    except ValueError:
        raise CleanStreamError(400, "HTTP URL required") from None
    selected = parse_range_header(range_header)
    headers = {"Accept-Encoding": "identity"}
    for key in ("User-Agent", "Accept"):
        value = (request_headers or {}).get(key.lower()) or (request_headers or {}).get(key)
        if value:
            headers[key] = value
    if selected is None:
        translated = f"bytes={skip}-"
    elif selected[0] is None:
        translated = f"bytes=-{selected[1]}"
    else:
        start, end = selected
        if start + skip > MAX_POSITION or (end is not None and end + skip > MAX_POSITION):
            raise CleanStreamError(416, "range offset too large")
        translated = f"bytes={start + skip}-{end + skip if end is not None else ''}"
    headers["Range"] = translated
    try:
        response = (opener or download_http.urlopen)(urllib.request.Request(url, headers=headers), timeout=20)
    except urllib.error.HTTPError as exc:
        try:
            if exc.code == 416:
                match = re.fullmatch(r"bytes \*/([0-9]{1,19})", exc.headers.get("Content-Range", ""))
                out = {"Content-Range": f"bytes */{max(0, _length(match[1]) - skip)}"} if match else {}
                raise CleanStreamError(416, "range not satisfiable", out) from None
            if on_unavailable and (exc.code in (404, 410) or exc.code >= 500):
                on_unavailable(url)
            raise CleanStreamError(502, f"upstream HTTP {exc.code}") from None
        finally:
            exc.close()
    try:
        if response.status not in (200, 206):
            raise CleanStreamError(502, "unexpected upstream status")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise CleanStreamError(502, "encoded upstream cannot be byte translated")
        actual_start = 0
        declared = response.headers.get("Content-Length")
        if hasattr(response.headers, "get_all") and any(
            len(response.headers.get_all(key, [])) > 1
            for key in ("Content-Length", "Content-Range", "Content-Encoding")
        ):
            raise CleanStreamError(502, "ambiguous upstream headers")
        if response.status == 206:
            match = re.fullmatch(
                r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})",
                response.headers.get("Content-Range", ""),
            )
            if not match:
                raise CleanStreamError(502, "invalid upstream Content-Range")
            actual_start, actual_end, total = map(_length, match.groups())
            if not (0 <= actual_start <= actual_end < total):
                raise CleanStreamError(502, "invalid upstream byte bounds")
            if declared is not None and _length(declared) != actual_end - actual_start + 1:
                raise CleanStreamError(502, "inconsistent upstream length")
        else:
            if response.headers.get("Content-Range") is not None:
                raise CleanStreamError(502, "unexpected upstream Content-Range")
            total = _length(declared)
            actual_end = total - 1
        clean_total = max(0, total - skip)
        if selected is None:
            start, end = 0, clean_total - 1
        elif selected[0] is None:
            start, end = max(0, clean_total - selected[1]), clean_total - 1
        else:
            start = selected[0]
            end = min(selected[1], clean_total - 1) if selected[1] is not None else clean_total - 1
        if selected is not None and (clean_total == 0 or start >= clean_total):
            raise CleanStreamError(416, "range not satisfiable", {"Content-Range": f"bytes */{clean_total}"})
        raw_start = skip + start
        if not 0 <= raw_start - actual_start <= MAX_DISCARD or actual_end < skip + end:
            raise CleanStreamError(502, "upstream returned a different byte range")
        length = max(0, end - start + 1)
        content_type = response.headers.get("Content-Type", "video/x-matroska").split(";")[0].strip().lower()
        out = {
            "Accept-Ranges": "bytes",
            "Content-Type": content_type if re.fullmatch(r"(video|audio)/[a-z0-9.+-]{1,48}", content_type)
            else "application/octet-stream",
            "Content-Length": str(length),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if selected is not None:
            out["Content-Range"] = f"bytes {start}-{end}/{clean_total}"
        return CleanStream(
            response, 206 if selected is not None else 200, out, raw_start - actual_start, length
        )
    except Exception:
        response.close()
        raise


class StreamProbes:
    """Reuse the readiness probe only within one playback backend."""

    def __init__(self):
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def clear(self):
        with self._lock:
            self._entries.clear()

    def remember_probe(self, direct_url, data):
        with self._lock:
            self._entries[direct_url] = (time.monotonic() + 300, bytes(data))
            self._entries.move_to_end(direct_url)
            while len(self._entries) > 64:
                self._entries.popitem(last=False)

    def detect_stream_obfuscation(self, direct_url, timeout=2.5):
        """Reuse the readiness probe; only remove a proven video prefix."""
        if not direct_url or not direct_url.startswith("http"):
            return False, 0, ""
        with self._lock:
            cached = self._entries.get(direct_url)
        data = cached[1] if cached and cached[0] > time.monotonic() else None
        if data is None:
            try:
                req = urllib.request.Request(
                    direct_url, headers={"Range": "bytes=0-63", "User-Agent": "curl/8.14.1"}
                )
                with download_http.urlopen(req, timeout=timeout) as response:
                    data = response.read(64)
                self.remember_probe(direct_url, data)
            except Exception:
                return False, 0, ""
        if not data or len(data) < 16:
            return False, 0, ""
        if data.startswith(bytes.fromhex(PNG_MAGIC_HEX)):
            if data[8:12] == bytes.fromhex(MKV_MAGIC_HEX):
                return True, 8, "matroska"
            if data[12:16] == b"ftyp":
                return True, 8, "mp4"
            return False, 0, ""
        if data[:4] == bytes.fromhex(MKV_MAGIC_HEX):
            return False, 0, "matroska"
        if data[4:8] == b"ftyp":
            return False, 0, "mp4"
        return False, 0, ""

    def clean_url_if_obfuscated(self, direct_url):
        """若直链存在混淆，转换为 8099 透明流清洗 URL；否则原样返回直链。"""
        if not direct_url or not direct_url.startswith("http"):
            return direct_url
        if "/clean?" in direct_url or "/pending?" in direct_url:
            return direct_url

        is_obf, skip, fmt = self.detect_stream_obfuscation(direct_url)
        if is_obf and skip > 0:
            enc_url = urllib.parse.quote(direct_url)
            clean_url = f"{config.PENDING_BASE_URL}/clean?url={enc_url}&skip={skip}"
            # Direct URLs may carry short-lived signatures. Keep them out of logs;
            # the returned URL still contains the upstream address for the player.
            print(
                f"[{config.SERVICE_NAME}] [自动流清洗] 检测到 {skip} 字节混淆头({fmt})，已激活纯净路由（URL 已省略）",
                flush=True,
            )
            return clean_url
        return direct_url
