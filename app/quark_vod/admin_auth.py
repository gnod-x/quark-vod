"""Shared Bearer authentication and persistent browser sessions."""

import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from . import config

SESSION_COOKIE = "qv_admin_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
SESSION_PATH = "/"


def _signature(secret: str, payload: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def issue_session(secret: str, now: int | None = None) -> tuple[str, int]:
    """Create a signed opaque session without storing the administrator token."""
    issued_at = int(time.time() if now is None else now)
    expires_at = issued_at + SESSION_TTL_SECONDS
    payload = f"{expires_at}.{secrets.token_urlsafe(24)}"
    return f"{payload}.{_signature(secret, payload)}", expires_at


def valid_session(value: str | None, secret: str, now: int | None = None) -> bool:
    if not value or len(value) > 512:
        return False
    parts = value.split(".")
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1] or not parts[2]:
        return False
    try:
        expires_at = int(parts[0])
    except ValueError:
        return False
    current = int(time.time() if now is None else now)
    if expires_at <= current:
        return False
    payload = f"{parts[0]}.{parts[1]}"
    expected = _signature(secret, payload)
    return hmac.compare_digest(parts[2], expected)


def _bearer_valid(request: Request, secret: str) -> bool:
    authorization = request.headers.get("authorization", "")
    scheme, separator, value = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.encode("utf-8"), secret.encode("utf-8"))


def authentication_mode(request: Request, secret: str | None = None) -> str | None:
    """Return ``bearer`` or ``cookie`` for a valid request, otherwise ``None``."""
    expected = config.get_admin_token() if secret is None else secret
    if not expected:
        return None
    authorization = request.headers.get("authorization", "")
    if authorization:
        return "bearer" if _bearer_valid(request, expected) else None
    return "cookie" if valid_session(request.cookies.get(SESSION_COOKIE), expected) else None


def same_origin_request(request: Request) -> bool:
    """Check a browser Origin against the request origin for cookie-auth writes."""
    origin = request.headers.get("origin", "")
    host = request.headers.get("host", "")
    scheme = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    if scheme not in {"http", "https"}:
        scheme = request.url.scheme.lower()
    if not origin or not host or scheme not in {"http", "https"}:
        return False

    def origin_key(value: str):
        try:
            parsed = urlsplit(value)
            if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.path or parsed.query or parsed.fragment):
                return None
            port = parsed.port
        except ValueError:
            return None
        return (
            parsed.scheme.lower(),
            parsed.hostname.lower().rstrip("."),
            port if port is not None else (443 if parsed.scheme.lower() == "https" else 80),
        )

    origin_value = origin_key(origin)
    request_value = origin_key(f"{scheme}://{host}")
    return origin_value is not None and origin_value == request_value


def cookie_request_allowed(request: Request) -> bool:
    """Cookie-authenticated requests may change state only from this origin."""
    path = request.scope.get("path", request.url.path)
    root_path = request.scope.get("root_path", "").rstrip("/")
    if root_path and path.startswith(root_path + "/"):
        path = path[len(root_path) :]
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"} and path != "/preheat":
        return True
    return same_origin_request(request)


def is_authenticated(request: Request, secret: str | None = None) -> bool:
    return authentication_mode(request, secret) is not None


def _secure_cookie(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme.lower() == "https" or forwarded == "https"


def set_session_cookie(response, value: str, request: Request):
    response.set_cookie(
        SESSION_COOKIE,
        value=value,
        max_age=SESSION_TTL_SECONDS,
        path=SESSION_PATH,
        secure=_secure_cookie(request),
        httponly=True,
        samesite="strict",
    )
    return response


def clear_session_cookie(response, request: Request):
    response.set_cookie(
        SESSION_COOKIE,
        value="",
        max_age=0,
        expires=0,
        path=SESSION_PATH,
        secure=_secure_cookie(request),
        httponly=True,
        samesite="strict",
    )
    return response


def require_admin(request: Request):
    token = config.get_admin_token()
    if not token:
        raise HTTPException(503, detail="admin_not_configured")
    mode = authentication_mode(request, token)
    if mode is None:
        raise HTTPException(401, detail="unauthorized", headers={"WWW-Authenticate": "Bearer"})
    if mode == "cookie" and not cookie_request_allowed(request):
        raise HTTPException(403, detail="csrf_rejected")
