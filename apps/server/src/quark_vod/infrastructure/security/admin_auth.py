"""Shared bearer authentication and revocable, sliding browser sessions."""

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response

from quark_vod.infrastructure.config import config, runtime_settings

SESSION_COOKIE = "qv_admin_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
SESSION_PATH = "/"

_LEDGER_FILE = "admin-session-revocations.json"
_LEDGER_LIMIT = 512
_LEDGER_BYTES = 64 * 1024
_SESSION_FORMAT = re.compile(
    r"([0-9]{1,18})\.([A-Za-z0-9_-]{32})(?:\.([0-9]{1,18}))?\.([A-Za-z0-9_-]{43})"
)
_NONCE_DIGEST = re.compile(r"[0-9a-f]{64}")


def _now(now: int | None) -> int:
    return int(time.time() if now is None else now)


def _signature(secret: str, payload: str) -> str:
    digest = hmac.digest(secret.encode("utf-8"), payload.encode("ascii"), "sha256")
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class _Session:
    expires_at: int
    nonce: str
    issued_at: int

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.nonce.encode("ascii")).hexdigest()

    def signed(self, secret: str) -> str:
        payload = f"{self.expires_at}.{self.nonce}"
        # Fresh logins keep the original wire format. Renewals also sign the
        # original login time so that sliding expiry cannot move a cutoff.
        if self.issued_at != self.expires_at - SESSION_TTL_SECONDS:
            payload += f".{self.issued_at}"
        return f"{payload}.{_signature(secret, payload)}"

    @classmethod
    def verify(cls, value: str | None, secret: str, current: int) -> "_Session | None":
        """Authenticate the wire value before doing any revocation I/O."""
        if not secret or not isinstance(value, str):
            return None
        match = _SESSION_FORMAT.fullmatch(value)
        if match is None:
            return None
        expiry, nonce, issued, signature = match.groups()
        expires_at = int(expiry)
        if expires_at <= current:
            return None
        if not hmac.compare_digest(signature, _signature(secret, value.rsplit(".", 1)[0])):
            return None
        issued_at = int(issued) if issued is not None else expires_at - SESSION_TTL_SECONDS
        return cls(expires_at, nonce, issued_at)


def issue_session(secret: str, now: int | None = None) -> tuple[str, int]:
    """Issue a fresh login without reading or writing any server state."""
    issued = _now(now)
    session = _Session(issued + SESSION_TTL_SECONDS, secrets.token_urlsafe(24), issued)
    return session.signed(secret), session.expires_at


def _timestamp(value: object) -> bool:
    return type(value) is int and 0 <= value < 10**18


@dataclass
class _Revocations:
    revoked_before: int = 0
    revoked: dict[str, int] = field(default_factory=dict)

    @classmethod
    def read(cls, directory: int) -> "_Revocations":
        raw = runtime_settings._read_regular_bytes(directory, _LEDGER_FILE, _LEDGER_BYTES)
        if raw is runtime_settings._MISSING:
            return cls()
        data = runtime_settings.parse_json_bytes(raw, max_bytes=_LEDGER_BYTES)
        entries = data.get("revoked")
        if (
            set(data) != {"version", "revoked_before", "revoked"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or not _timestamp(data["revoked_before"])
            or not isinstance(entries, dict)
            or len(entries) > _LEDGER_LIMIT
            or any(
                not _NONCE_DIGEST.fullmatch(digest) or not _timestamp(expiry) or expiry == 0
                for digest, expiry in entries.items()
            )
        ):
            raise runtime_settings.RuntimeSettingsError()
        return cls(data["revoked_before"], entries)

    @classmethod
    def snapshot(cls) -> "_Revocations":
        # Atomic replacement gives readers one complete snapshot, even on a
        # read-only mount. A missing directory and a refused open are distinct.
        directory = runtime_settings._open_dir_readonly(config.DATA_DIR)
        if directory is None:
            try:
                os.lstat(config.DATA_DIR)
            except FileNotFoundError:
                return cls()
            raise runtime_settings.RuntimeSettingsError()
        try:
            return cls.read(directory)
        finally:
            os.close(directory)

    def allows(self, session: _Session) -> bool:
        return session.issued_at >= self.revoked_before and session.digest not in self.revoked

    def revoke(self, session: _Session, current: int) -> None:
        # An older cookie can log out the same login as a later renewal. Keep
        # its digest through the last possible renewal issued before logout.
        until = max(session.expires_at, current + SESSION_TTL_SECONDS)
        self.revoked[session.digest] = max(until, self.revoked.get(session.digest, 0))

    def save(self, directory: int, current: int) -> None:
        live = {key: expiry for key, expiry in self.revoked.items() if expiry > current}
        if len(live) > _LEDGER_LIMIT:
            # A cutoff after the earliest logout covers every renewal of that
            # login, including all ties. Later logins can still be accepted.
            oldest = min(live.values())
            self.revoked_before = max(self.revoked_before, oldest - SESSION_TTL_SECONDS + 1)
        entries = {
            key: expiry for key, expiry in live.items()
            if expiry - SESSION_TTL_SECONDS >= self.revoked_before
        }
        data = {"version": 1, "revoked_before": self.revoked_before, "revoked": entries}
        raw = json.dumps(data, separators=(",", ":")).encode("ascii")
        runtime_settings._write_atomic(directory, _LEDGER_FILE, raw)


def revoke_session(value: str | None, secret: str | None = None, now: int | None = None) -> bool:
    """Revoke an authentic, unexpired cookie. Persistence failures propagate."""
    current = _now(now)
    expected = config.get_admin_token() if secret is None else secret
    session = _Session.verify(value, expected, current)
    if session is None:
        return False
    with runtime_settings._locked() as directory:
        ledger = _Revocations.read(directory)
        current = _now(now)
        ledger.revoke(session, current)
        ledger.save(directory, current)
    return True


def revoke_all_sessions(now: int | None = None) -> None:
    """Invalidate logins before this second without rolling back a newer cutoff."""
    current = _now(now)
    with runtime_settings._locked() as directory:
        ledger = _Revocations.read(directory)
        ledger.revoked_before = max(ledger.revoked_before, current)
        ledger.save(directory, current)


def _active_session(value: str | None, secret: str, current: int) -> _Session | None:
    session = _Session.verify(value, secret, current)
    if session is None:
        return None
    try:
        return session if _Revocations.snapshot().allows(session) else None
    except (runtime_settings.RuntimeSettingsError, OSError):
        return None


def valid_session(value: str | None, secret: str, now: int | None = None) -> bool:
    return _active_session(value, secret, _now(now)) is not None


def matches_admin_token(supplied: object, expected: str) -> bool:
    """Login and bearer requests use the same byte comparison."""
    if not expected or not isinstance(supplied, str):
        return False
    try:
        return hmac.compare_digest(supplied.encode(), expected.encode())
    except UnicodeEncodeError:
        return False


@dataclass(frozen=True)
class AdminAccess:
    """A bearer grant has no browser renewal. Cookie grants keep their login ID."""

    renewal: _Session | None = None


def authenticate_admin(request: Request, secret: str | None = None) -> AdminAccess | None:
    """An explicit Authorization header takes precedence over browser cookies."""
    expected = config.get_admin_token() if secret is None else secret
    if not expected:
        return None
    authorization = request.headers.get("authorization", "")
    if authorization:
        scheme, separator, value = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer":
            return None
        return AdminAccess() if matches_admin_token(value, expected) else None

    current = _now(None)
    session = _active_session(request.cookies.get(SESSION_COOKIE), expected, current)
    if session is None:
        return None
    # Freeze the renewal timestamp at admission. A slow response cannot extend
    # the session beyond the revocation horizon of a concurrent logout.
    return AdminAccess(_Session(current + SESSION_TTL_SECONDS, session.nonce, session.issued_at))


def _forwarded_scheme(request: Request) -> str:
    return request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()


def _origin_key(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if (
            scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment
        ):
            return None
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, parsed.hostname.lower().rstrip("."), port


def same_origin_request(request: Request) -> bool:
    """Check a browser Origin against the request origin for cookie-auth writes."""
    origin = _origin_key(request.headers.get("origin", ""))
    scheme = _forwarded_scheme(request)
    if scheme not in {"http", "https"}:
        scheme = request.url.scheme.lower()
    return origin is not None and origin == _origin_key(f"{scheme}://{request.headers.get('host', '')}")


def cookie_path(request: Request) -> str:
    root = request.scope.get("root_path", "").rstrip("/")
    return root if root.startswith("/") else SESSION_PATH


def cookie_request_allowed(request: Request) -> bool:
    """Cookie-authenticated requests may change state only from this origin."""
    path = request.scope.get("path", request.url.path)
    prefix = cookie_path(request).rstrip("/")
    if prefix and path.startswith(prefix + "/"):
        path = path[len(prefix):]
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"} and path != "/preheat":
        return True
    return same_origin_request(request)


def is_authenticated(request: Request, secret: str | None = None) -> bool:
    return authenticate_admin(request, secret) is not None


def _session_cookie(response: Response, request: Request, value: str | None) -> Response:
    response.set_cookie(
        SESSION_COOKIE,
        value=value or "",
        max_age=SESSION_TTL_SECONDS if value else 0,
        expires=None if value else 0,
        path=cookie_path(request),
        secure=request.url.scheme.lower() == "https" or _forwarded_scheme(request) == "https",
        httponly=True,
        samesite="strict",
    )
    return response


def set_session_cookie(response: Response, value: str, request: Request) -> Response:
    return _session_cookie(response, request, value)


def clear_session_cookie(response: Response, request: Request) -> Response:
    return _session_cookie(response, request, None)


def require_admin(request: Request):
    token = config.get_admin_token()
    if not token:
        raise HTTPException(503, detail="admin_not_configured")
    access = authenticate_admin(request, token)
    if access is None:
        raise HTTPException(401, detail="unauthorized", headers={"WWW-Authenticate": "Bearer"})
    if access.renewal is not None and not cookie_request_allowed(request):
        raise HTTPException(403, detail="csrf_rejected")
