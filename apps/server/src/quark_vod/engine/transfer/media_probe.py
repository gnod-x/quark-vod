"""Bounded byte-range evidence for readiness and read-only canaries.

Failure is unknown/transient; this module never authorizes deletion or claims
that an entire file can be decoded or played by a device.
"""
import re
from types import MappingProxyType

from quark_vod.engine.transfer.transfer_runtime import (
    detect_video_magic,
    is_poisoned_fake_header,
)

PROBE_BYTES = 64
HEADERS = MappingProxyType({'Range': 'bytes=0-63', 'Accept-Encoding': 'identity', 'User-Agent': 'curl/8.5.0'})


def read_response(response, expected_size=None):
    head = response.read(PROBE_BYTES + 1)
    headers = response.headers
    match = re.fullmatch(r'bytes 0-(\d+)/(\d+)', headers.get('Content-Range', '').strip(), re.I)
    if response.status != 206 or not match:
        return None
    end, total = map(int, match.groups())
    length = min(PROBE_BYTES, total)
    if (total <= 0 or end != length - 1 or len(head) != length
            or headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity')
            or (headers.get('Content-Length') is not None
                and headers['Content-Length'].strip() != str(length))
            or (expected_size is not None and (type(expected_size) is not int or expected_size < 0
                                              or (expected_size > 0 and expected_size != total)))):
        return None
    content_type = headers.get('Content-Type', '').lower()
    stripped = head.lstrip(b'\xef\xbb\xbf \t\r\n')
    if (any(value in content_type for value in ('text/', 'html', 'json', 'xml'))
            or stripped.startswith((b'<', b'{', b'['))):
        return None
    non_media = (b'%PDF-', b'PK\x03\x04', b'Rar!\x1a\x07', b'7z\xbc\xaf\x27\x1c',
                 b'\x1f\x8b', b'fLaC', b'MZ', b'SQLite format 3\x00',
                 b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF87a', b'GIF89a',
                 b'BM', b'ID3', b'OggS')
    if head.startswith(non_media):
        # Preserve the repository's explicit poisoned-PNG compatibility case:
        # the actual Matroska/MP4 signature follows the 8-byte fake prefix.
        if not (is_poisoned_fake_header(head) and detect_video_magic(head[8:])):
            return None
    # Unknown binary containers may be readable. Printable error messages are
    # insufficient evidence even when an upstream labels them octet-stream.
    try:
        text = head.decode('utf-8-sig')
    except UnicodeError:
        pass
    else:
        if text and all(char.isprintable() or char in '\t\r\n' for char in text):
            return None
    return head
