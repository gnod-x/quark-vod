"""Short-lived, authenticated library positions for the single API process."""

import base64
import hmac
import re
import secrets

# The grant and its public scope are both known to the device. Neither alone
# can protect the position. Restarting the API intentionally expires cursors.
_PROCESS_KEY = secrets.token_bytes(32)
_VERSION = b"\x01"
# 1 version + 16 nonce + 8 masked ID + 32 MAC = 57 bytes, no padding or spare bits.
PATTERN = r"^[A-Za-z0-9_-]{76}$"


def _key(scope: str, purpose: bytes) -> bytes:
    return hmac.digest(_PROCESS_KEY, b"client-v1:library:" + purpose + b":" + scope.encode(), "sha256")


def _mask(scope: str, nonce: bytes) -> int:
    stream = hmac.digest(_key(scope, b"mask"), nonce, "sha256")
    return int.from_bytes(stream[:8], "big")


def encode(scope: str, before_id: int) -> str:
    if type(before_id) is not int or not 0 < before_id < 2**63:
        raise ValueError("invalid library position")
    nonce = secrets.token_bytes(16)
    masked = (before_id ^ _mask(scope, nonce)).to_bytes(8, "big")
    body = _VERSION + nonce + masked
    tag = hmac.digest(_key(scope, b"auth"), body, "sha256")
    return base64.urlsafe_b64encode(body + tag).decode("ascii")


def decode(scope: str, cursor: str) -> int:
    if not re.fullmatch(PATTERN, cursor):
        raise ValueError("invalid cursor encoding")
    raw = base64.urlsafe_b64decode(cursor)
    body, tag = raw[:-32], raw[-32:]
    expected = hmac.digest(_key(scope, b"auth"), body, "sha256")
    if not hmac.compare_digest(tag, expected) or body[:1] != _VERSION:
        raise ValueError("cursor authentication failed")
    before_id = int.from_bytes(body[17:], "big") ^ _mask(scope, body[1:17])
    if not 0 < before_id < 2**63:
        raise ValueError("invalid library position")
    return before_id
