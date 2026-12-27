"""Browser session endpoints for the management WebUI."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from quark_vod.infrastructure.security import admin_auth
from quark_vod.infrastructure.config import config, runtime_settings

router = APIRouter()
_MAX_BYTES = 8192


def _response(content: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})


def _error(code: str, status: int) -> JSONResponse:
    return _response({"error": code, "code": code}, status)


async def _body(request: Request) -> dict:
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
    return _response({
        "authenticated": admin_auth.is_authenticated(request, token),
        "needs_setup": not bool(token),
    })


@router.post("/api/session/logout", tags=["Session"])
def session_logout(request: Request):
    value = request.cookies.get(admin_auth.SESSION_COOKIE)
    if value and not admin_auth.same_origin_request(request):
        return _error("csrf_rejected", 403)
    try:
        admin_auth.revoke_session(value, config.get_admin_token())
        response = _response({"ok": True})
    except (runtime_settings.RuntimeSettingsError, OSError):
        response = _error("session_store_unavailable", 503)
    return admin_auth.clear_session_cookie(response, request)


@router.post("/api/session/login", tags=["Session"])
async def session_login(request: Request):
    token = config.get_admin_token()
    if not token:
        return _error("admin_not_configured", 503)
    try:
        body = await _body(request)
    except runtime_settings.RuntimeSettingsError as exc:
        return _error(exc.code, exc.status)
    supplied = body.get("token") if isinstance(body, dict) and set(body) == {"token"} else None
    if not admin_auth.matches_admin_token(supplied, token):
        response = _error("unauthorized", 401)
        response.headers["WWW-Authenticate"] = "Bearer"
        return response
    value, _ = admin_auth.issue_session(token)
    if not admin_auth.valid_session(value, token):
        return _error("session_store_unavailable", 503)
    response = _response({"ok": True, "expires_in": admin_auth.SESSION_TTL_SECONDS})
    return admin_auth.set_session_cookie(response, value, request)
