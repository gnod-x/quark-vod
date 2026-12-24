"""Browser session endpoints for the management WebUI."""

import hmac

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import admin_auth, config, runtime_settings

router = APIRouter()
_MAX_BYTES = 8192


def _error(code: str, status: int, request: Request | None = None):
    response = JSONResponse(status_code=status, content={"error": code, "code": code})
    response.headers["Cache-Control"] = "no-store"
    return response


async def _body(request: Request):
    length = request.headers.get("content-length")
    if length is not None and (not length.isdecimal() or len(length) > 8 or int(length) > _MAX_BYTES):
        raise runtime_settings.RuntimeSettingsError("invalid_admin_token", 400)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise runtime_settings.RuntimeSettingsError("invalid_admin_token", 400)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_BYTES:
            raise runtime_settings.RuntimeSettingsError("invalid_admin_token", 400)
        raw.extend(chunk)
    return runtime_settings.parse_json_bytes(bytes(raw), max_bytes=_MAX_BYTES, error_code="invalid_admin_token")


@router.get("/api/session/status", tags=["Session"])
def session_status(request: Request):
    token = config.get_admin_token()
    response = JSONResponse({
        "authenticated": bool(token and admin_auth.is_authenticated(request, token)),
        "needs_setup": not bool(token),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/session/logout", tags=["Session"])
def session_logout(request: Request):
    if request.cookies.get(admin_auth.SESSION_COOKIE) and not admin_auth.same_origin_request(request):
        return _error("csrf_rejected", 403, request)
    response = JSONResponse({"ok": True})
    admin_auth.clear_session_cookie(response, request)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/session/login", tags=["Session"])
async def session_login(request: Request):
    token = config.get_admin_token()
    if not token:
        return _error("admin_not_configured", 503, request)
    try:
        body = await _body(request)
    except runtime_settings.RuntimeSettingsError as exc:
        return _error(exc.code, exc.status, request)
    supplied = body.get("token") if isinstance(body, dict) and set(body) == {"token"} else None
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied, token):
        response = _error("unauthorized", 401, request)
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    value, _expires_at = admin_auth.issue_session(token)
    response = JSONResponse({"ok": True, "expires_in": admin_auth.SESSION_TTL_SECONDS})
    admin_auth.set_session_cookie(response, value, request)
    response.headers["Cache-Control"] = "no-store"
    return response
