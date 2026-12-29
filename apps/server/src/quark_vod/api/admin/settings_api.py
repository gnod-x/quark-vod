"""First-run setup, notification profiles, drive configuration and OAuth."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from quark_vod.application import connections
from quark_vod.infrastructure.logging import notifier
from quark_vod.infrastructure.config import drive_accounts, runtime_document
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.security import admin_auth
from quark_vod.infrastructure.config import config, notification_settings, runtime_settings
from quark_vod.engine.drives import drive_plugins
from quark_vod.infrastructure.drives.manifest import PluginBundleError
from quark_vod.engine.drives.providers import quark_official_oauth
from quark_vod.api.dependencies import PlaybackDep

router = APIRouter()


def _notification_error(exc):
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
    return JSONResponse(status_code=exc.status, content={"error": exc.code}, headers=headers)


async def _notification_body(request):
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdecimal() or len(length) > 8 or int(length) > notification_settings.MAX_BYTES:
            notification_settings.invalid()
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        notification_settings.invalid()
    raw = bytearray()
    async for chunk in request.stream():
        if len(chunk) > notification_settings.MAX_BYTES - len(raw):
            notification_settings.invalid()
        raw.extend(chunk)
    return notification_settings.parse_request(bytes(raw))


@router.get("/api/admin/notifications", tags=["Administration"])
def admin_notifications_get():
    try:
        return notification_settings.get_settings()
    except notification_settings.SettingsError as exc:
        return _notification_error(exc)


@router.put("/api/admin/notifications", tags=["Administration"])
async def admin_notifications_put(request: Request):
    try:
        value = await _notification_body(request)
        return await run_in_threadpool(notification_settings.update_settings, value)
    except notification_settings.SettingsError as exc:
        return _notification_error(exc)


@router.post("/api/admin/notifications/test", tags=["Administration"])
async def admin_notifications_test(request: Request):
    try:
        value = await _notification_body(request)
        revision = notification_settings.validate_test(value)
        return await run_in_threadpool(notifier.send_test, revision)
    except notification_settings.SettingsError as exc:
        return _notification_error(exc)


def _runtime_error(exc):
    return JSONResponse(status_code=exc.status, content={"error": exc.code, "code": exc.code})


async def _runtime_body(
    request: Request,
    *,
    max_bytes: int = runtime_document.MAX_BYTES,
    error_code: str = "runtime_settings_invalid",
    allow_missing_type: bool = False,
):
    if len(request.headers.getlist("content-length")) > 1 or len(request.headers.getlist("content-type")) > 1:
        raise runtime_settings.RuntimeSettingsError(error_code, 400)
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdecimal() or len(length) > 8 or int(length) > max_bytes:
            raise runtime_settings.RuntimeSettingsError(error_code, 400)
    default_type = "application/json" if allow_missing_type else ""
    if request.headers.get("content-type", default_type).split(";", 1)[0].strip().lower() != "application/json":
        raise runtime_settings.RuntimeSettingsError(error_code, 400)
    raw = bytearray()
    async for chunk in request.stream():
        if len(chunk) > max_bytes - len(raw):
            raise runtime_settings.RuntimeSettingsError(error_code, 400)
        raw.extend(chunk)
    return _settings_object(raw, max_bytes, error_code)


def _settings_object(raw, limit, code="runtime_settings_invalid"):
    try:
        return private.parse_json(bytes(raw), limit)
    except private.StateError:
        raise runtime_settings.RuntimeSettingsError(code, 400) from None


@router.get("/api/setup/status", tags=["Setup"])
def setup_status():
    """Return whether initial operator admin-token setup is still required."""
    return {"needs_setup": not bool(config.get_admin_token())}


@router.post("/api/setup/admin-token", tags=["Setup"])
async def setup_admin_token(request: Request):
    """One-time first-boot admin token initialization; returns 409 once configured."""
    try:
        body = await _runtime_body(request, max_bytes=1024, error_code="invalid_admin_token")
        if not isinstance(body, dict) or set(body) != {"token"}:
            raise runtime_settings.RuntimeSettingsError("invalid_admin_token", 400)
        result = await run_in_threadpool(runtime_settings.bootstrap_admin_token, body["token"])
        response = JSONResponse(result)
        token = config.get_admin_token()
        if token:
            value, _expires_at = admin_auth.issue_session(token)
            if admin_auth.valid_session(value, token):
                admin_auth.set_session_cookie(response, value, request)
        response.headers["Cache-Control"] = "no-store"
        return response
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@router.get("/api/admin/runtime-settings", tags=["Administration"])
def admin_runtime_settings_get():
    try:
        return connections.public_view()
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@router.put("/api/admin/runtime-settings", tags=["Administration"])
async def admin_runtime_settings_put(request: Request, *, playback: PlaybackDep):
    try:
        value = await _runtime_body(request)
        return await run_in_threadpool(
            connections.update_settings, value, reset_clients=playback.reset_clients,
        )
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@router.post("/api/admin/runtime-settings/test", tags=["Administration"])
def admin_runtime_settings_test():
    return connections.test_connections()


def _plugin_versions(view, version):
    for item in view["plugins"]:
        if item["origin"] == "builtin":
            item["version"] = version
    return view


@router.get("/api/admin/drive-plugins", tags=["Administration"])
def admin_drive_plugins(request: Request):
    from quark_vod.infrastructure.drives import runtime as drive_runtime

    try:
        return _plugin_versions(drive_plugins.public_view(), request.app.version)
    except (drive_runtime.DrivePluginError, PluginBundleError):
        return JSONResponse(
            status_code=503, content={"code": "drive_plugin_invalid", "error": "驱动状态无法安全读取"}
        )


@router.put("/api/admin/drive-plugins/{drive_id}", tags=["Administration"])
async def admin_drive_plugin_update(drive_id: str, request: Request, *, playback: PlaybackDep):
    from quark_vod.infrastructure.drives import runtime as drive_runtime

    try:
        payload = await _runtime_body(
            request, max_bytes=8192, error_code="drive_plugin_invalid", allow_missing_type=True
        )
        result = await run_in_threadpool(
            connections.update_plugin, drive_id, payload, reset_clients=playback.reset_clients,
        )
        return _plugin_versions(result, request.app.version)
    except (
        drive_runtime.DrivePluginError,
        PluginBundleError,
        runtime_settings.RuntimeSettingsError,
    ) as exc:
        return JSONResponse(
            status_code=getattr(exc, "status", 400),
            content={"code": "drive_plugin_invalid", "error": "驱动操作未完成，请重新发现并核对状态"},
        )


@router.get("/api/admin/drives", tags=["Administration"])
def admin_drives():
    from quark_vod.engine.drives import drive_settings

    try:
        return drive_settings.public_view()
    except (drive_settings.DriveSettingsError, runtime_settings.RuntimeSettingsError) as exc:
        return JSONResponse(
            status_code=getattr(exc, "status", 503),
            content={"code": "drive_settings_invalid", "error": "网盘配置读取失败"},
        )


@router.put("/api/admin/drives/{drive_id}", tags=["Administration"])
async def admin_drive_update(drive_id: str, request: Request, *, playback: PlaybackDep):
    from quark_vod.engine.drives import drive_settings

    try:
        payload = await _runtime_body(
            request, max_bytes=drive_accounts.MAX_BYTES, error_code="drive_settings_invalid",
            allow_missing_type=True,
        )
        return await run_in_threadpool(
            connections.update_drive, drive_id, payload, reset_clients=playback.reset_clients,
        )
    except (drive_settings.DriveSettingsError, runtime_settings.RuntimeSettingsError) as exc:
        return JSONResponse(
            status_code=getattr(exc, "status", 400),
            content={"code": "drive_settings_invalid", "error": "网盘配置保存失败"},
        )


@router.post("/api/admin/drives/{drive_id}/test", tags=["Administration"])
def admin_drive_test(drive_id: str, *, playback: PlaybackDep):
    from quark_vod.engine.drives.sessions import DriveSession

    try:
        service = DriveSession.for_row({"pan_type": drive_id}, playback.backend.get_openlist())
        from quark_vod.infrastructure.drives.runtime import operation

        with operation(service):
            service.drive.check_write_ready()
            service.drive.ensure_root()
        return {"ok": True, "drive_id": drive_id, "detail": "账号与点播目录只读核验通过"}
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"ok": False, "code": "drive_not_ready", "error": "账号、授权或点播目录未通过核验"},
        )


@router.get("/api/admin/quark-official/oauth", tags=["Administration"])
def admin_quark_official_oauth_status():
    return quark_official_oauth.status()


@router.post("/api/admin/quark-official/oauth/start", tags=["Administration"])
def admin_quark_official_oauth_start():
    try:
        return quark_official_oauth.start()
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)
    except Exception:
        return JSONResponse(
            status_code=502, content={"error": "oauth_unavailable", "code": "oauth_unavailable"}
        )


@router.post("/api/admin/quark-official/oauth/poll", tags=["Administration"])
async def admin_quark_official_oauth_poll(request: Request):
    try:
        body = await _runtime_body(request, max_bytes=1024, error_code="oauth_session_invalid")
        if set(body) != {"session_id"}:
            raise runtime_settings.RuntimeSettingsError("oauth_session_invalid", 400)
        return await run_in_threadpool(quark_official_oauth.poll, body["session_id"])
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@router.post("/api/admin/quark-official/oauth/cancel", tags=["Administration"])
async def admin_quark_official_oauth_cancel(request: Request):
    try:
        body = await _runtime_body(request, max_bytes=1024, error_code="oauth_session_invalid")
        if set(body) != {"session_id"}:
            raise runtime_settings.RuntimeSettingsError("oauth_session_invalid", 400)
        return await run_in_threadpool(quark_official_oauth.cancel, body["session_id"])
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)
