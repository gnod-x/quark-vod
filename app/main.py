#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quark-VOD API, playback proxy and authenticated administration.
"""

import hmac
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from quark_vod import __version__, cleaner, cleanup, config, db, search as search_mod, selfheal, server as legacy_srv, strm_manager
from quark_vod.transfer import QuarkTransfer
from quark_vod.drives import (
    DriveError, driver_for_row, driver_for_share, parse_share, require_drive_id,
)
from quark_vod import coordination
from quark_vod.drive_plugins import DrivePluginError
from quark_vod import media_cache, admin_assets
from quark_vod import search_plugins, search_status
from quark_vod import download_http, prefetch, notifier, notification_settings, runtime_settings, quark_official_oauth
from quark_vod.admin_auth import require_admin
from quark_vod.automation_api import router as automation_router
from quark_vod.cinema_api import create_router as create_cinema_router
from quark_vod.workbench_api import create_router as create_workbench_router
from quark_vod.workbench_settings_api import create_router as create_workbench_settings_router


class MediaResponse(StreamingResponse):
    """Release capacity even when send(), the client or the iterator fails."""
    def __init__(self,chunks,close_stream=None,**kwargs):
        super().__init__(chunks,**kwargs)
        self.chunks=chunks
        self.close_stream=close_stream

    async def __call__(self,scope,receive,send):
        try:
            await super().__call__(scope,receive,send)
        finally:
            try:
                try:
                    self.chunks.close()
                finally:
                    if self.close_stream:
                        self.close_stream()
            finally:
                media_cache.stream_slots.release()


class DummyHandler:
    """适配器：将旧版 Handler._handle_pending / _handle_preheat 的返回无损桥接为 FastAPI Response。"""

    def __init__(self, headers: dict):
        self.headers = headers
        self.status_code = 200
        self.body = b""
        self.ctype = "application/json"
        self.resp_headers = {}

    def _send(self, code, body=b"", ctype="application/json", headers=None):
        self.status_code = code
        self.body = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.ctype = ctype
        self.resp_headers = {}
        for k, v in (headers or {}).items():
            if isinstance(v, str) and any(ord(c) > 127 for c in v):
                v = urllib.parse.quote(v, safe=":/?#[]@!$&'()*+,;=%")
            self.resp_headers[k] = v
        return self.to_fastapi_response()

    def _json(self, code, obj, headers=None):
        return self._send(
            code,
            json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            ctype="application/json",
            headers=headers,
        )

    def to_fastapi_response(self) -> Response:
        return Response(
            content=self.body,
            status_code=self.status_code,
            media_type=self.ctype,
            headers=self.resp_headers,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """服务启动期自愈与后台守护线程初始化（对齐原 server.main()）。"""
    config.ensure_dirs()
    config.apply_runtime_settings()
    try:
        search_plugins.seed_default_pansou_if_missing()
    except OSError:
        pass
    # Initialize and, when needed, upgrade the state schema before any startup
    # cleanup or background task can observe partially migrated data.
    db.init_db()
    legacy_srv._cleanup_stale_transfers()

    def _bg_scan():
        try:
            n = strm_manager.scan_and_register()
            print(f"[{config.SERVICE_NAME}] strm 登记完成: {n} 个", flush=True)
        except Exception as e:
            print(f"[{config.SERVICE_NAME}] strm 登记异常: {e}", flush=True)

    if config.VOD_STARTUP_SCAN:
        threading.Thread(target=_bg_scan, daemon=True, name="strm-scan").start()

    stop_event = threading.Event()
    if config.SELFHEAL_ENABLED:
        threading.Thread(target=selfheal.heal_loop, kwargs={"stop_event": stop_event},
                         daemon=True, name="selfheal").start()
        print(
            f"[{config.SERVICE_NAME}] 自愈线程已启动（间隔 {config.SELFHEAL_INTERVAL}s，"
            f"首次延迟 {config.SELFHEAL_INITIAL_DELAY}s）",
            flush=True,
        )

    # Starting an unconfigured instance never logs into a drive or writes a probe.
    if config.VOD_STARTUP_WRITE_PROBE:
        _probe_capability()

    print(f"[{config.SERVICE_NAME}] Cookie: {config.redact_cookie(config.get_quark_cookie())}", flush=True)
    media_cache.cache.start()
    if os.getenv("VOD_PREFETCH_ENABLED","0")=="1":
        prefetch.prefetcher.start()
    try:
        yield
    finally:
        prefetch.prefetcher.close()
        media_cache.cache.close()
        stop_event.set()
        db.close()


app = FastAPI(
    title="Quark VOD",
    description="可独立部署的夸克点播服务，支持搜索源热加载和可选媒体库集成。",
    version=__version__,
    lifespan=lifespan,
)


app.include_router(automation_router)
app.include_router(create_cinema_router(require_admin))
app.include_router(create_workbench_router(require_admin))
app.include_router(create_workbench_settings_router(require_admin))


@app.middleware("http")
async def admin_auth(request: Request, call_next):
    path = request.scope.get("path", request.url.path)
    root_path = request.scope.get("root_path", "").rstrip("/")
    if root_path and path.startswith(root_path + "/"):
        path = path[len(root_path):]
    protected = path.startswith("/api/admin/") or path in {"/stats", "/capability", "/preheat"}
    if protected:
        token = config.get_admin_token()
        if not token:
            return JSONResponse(status_code=503, content={"error": "admin_not_configured"},
                                headers={"Cache-Control": "no-store"})
        authorization = request.headers.get("authorization", "")
        scheme, _, supplied = authorization.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.encode(), token.encode()):
            return JSONResponse(status_code=401, content={"error": "unauthorized"},
                                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
    response = await call_next(request)
    if path == "/admin" or path.startswith("/api/admin/") or path.startswith("/api/setup/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(coordination.Busy)
async def maintenance_busy(request, exc):
    return JSONResponse(status_code=409,content={'error':str(exc),'code':'busy'})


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


@app.get("/api/admin/notifications", tags=["Administration"])
def admin_notifications_get():
    try:
        return notification_settings.get_settings()
    except notification_settings.SettingsError as exc:
        return _notification_error(exc)


@app.put("/api/admin/notifications", tags=["Administration"])
async def admin_notifications_put(request: Request):
    try:
        value = await _notification_body(request)
        return await run_in_threadpool(notification_settings.update_settings, value)
    except notification_settings.SettingsError as exc:
        return _notification_error(exc)


@app.post("/api/admin/notifications/test", tags=["Administration"])
async def admin_notifications_test(request: Request):
    try:
        value = await _notification_body(request)
        revision = notification_settings.validate_test(value)
        return await run_in_threadpool(notification_settings.send_test, revision)
    except notification_settings.SettingsError as exc:
        return _notification_error(exc)


def _runtime_error(exc):
    return JSONResponse(status_code=exc.status, content={"error": exc.code, "code": exc.code})


async def _runtime_body(request: Request, *, max_bytes: int = runtime_settings.MAX_BYTES, error_code: str = "runtime_settings_invalid"):
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdecimal() or len(length) > 8 or int(length) > max_bytes:
            raise runtime_settings.RuntimeSettingsError(error_code, 400)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise runtime_settings.RuntimeSettingsError(error_code, 400)
    raw = bytearray()
    async for chunk in request.stream():
        if len(chunk) > max_bytes - len(raw):
            raise runtime_settings.RuntimeSettingsError(error_code, 400)
        raw.extend(chunk)
    return runtime_settings.parse_json_bytes(bytes(raw), max_bytes=max_bytes, error_code=error_code)


@app.get("/api/setup/status", tags=["Setup"])
def setup_status():
    """Return whether initial operator admin-token setup is still required."""
    return {"needs_setup": not bool(config.get_admin_token())}


@app.post("/api/setup/admin-token", tags=["Setup"])
async def setup_admin_token(request: Request):
    """One-time first-boot admin token initialization; returns 409 once configured."""
    try:
        body = await _runtime_body(request, max_bytes=1024, error_code="invalid_admin_token")
        if set(body) != {"token"}:
            raise runtime_settings.RuntimeSettingsError("invalid_admin_token", 400)
        return await run_in_threadpool(runtime_settings.bootstrap_admin_token, body["token"])
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@app.get("/api/admin/runtime-settings", tags=["Administration"])
def admin_runtime_settings_get():
    try:
        return runtime_settings.public_view()
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@app.put("/api/admin/runtime-settings", tags=["Administration"])
async def admin_runtime_settings_put(request: Request):
    try:
        value = await _runtime_body(request)
        return await run_in_threadpool(runtime_settings.update_settings, value)
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@app.post("/api/admin/runtime-settings/test", tags=["Administration"])
def admin_runtime_settings_test():
    return runtime_settings.test_connections()


@app.get("/api/admin/drive-plugins", tags=["Administration"])
def admin_drive_plugins():
    from quark_vod import drive_plugins, drive_plugin_bundle
    try:
        return drive_plugins.public_view()
    except (drive_plugins.DrivePluginError, drive_plugin_bundle.PluginBundleError):
        return JSONResponse(status_code=503, content={
            "code": "drive_plugin_invalid", "error": "驱动状态无法安全读取"})


@app.put("/api/admin/drive-plugins/{drive_id}", tags=["Administration"])
async def admin_drive_plugin_update(drive_id: str, request: Request):
    from quark_vod import drive_plugins, drive_plugin_bundle
    try:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                raise drive_plugins.DrivePluginError()
        payload = runtime_settings.parse_json_bytes(bytes(raw), max_bytes=8192)
        return await run_in_threadpool(drive_plugins.update, drive_id, payload)
    except (drive_plugins.DrivePluginError, drive_plugin_bundle.PluginBundleError,
            runtime_settings.RuntimeSettingsError) as exc:
        return JSONResponse(status_code=getattr(exc, "status", 400), content={
            "code": "drive_plugin_invalid", "error": "驱动操作未完成，请重新发现并核对状态"})


@app.get("/api/admin/drives", tags=["Administration"])
def admin_drives():
    from quark_vod import drive_settings
    try:
        return drive_settings.public_view()
    except (drive_settings.DriveSettingsError, runtime_settings.RuntimeSettingsError) as exc:
        return JSONResponse(status_code=getattr(exc, "status", 503),
                            content={"code":"drive_settings_invalid","error":"网盘配置读取失败"})


@app.put("/api/admin/drives/{drive_id}", tags=["Administration"])
async def admin_drive_update(drive_id: str, request: Request):
    from quark_vod import drive_settings
    try:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > drive_settings.MAX_BYTES:
                raise drive_settings.DriveSettingsError()
        payload = runtime_settings.parse_json_bytes(bytes(raw), max_bytes=drive_settings.MAX_BYTES)
        return await run_in_threadpool(drive_settings.update, drive_id, payload)
    except (drive_settings.DriveSettingsError, runtime_settings.RuntimeSettingsError) as exc:
        return JSONResponse(status_code=getattr(exc,"status",400),
                            content={"code":"drive_settings_invalid","error":"网盘配置保存失败"})


@app.post("/api/admin/drives/{drive_id}/test", tags=["Administration"])
def admin_drive_test(drive_id: str):
    from quark_vod.drives import driver_for_row
    try:
        service = driver_for_row({"pan_type":drive_id}, legacy_srv.get_openlist())
        service.check_write_ready()
        service.ensure_root()
        return {"ok":True,"drive_id":drive_id,"detail":"账号与点播目录只读核验通过"}
    except Exception:
        return JSONResponse(status_code=503,content={
            "ok":False,"code":"drive_not_ready","error":"账号、授权或点播目录未通过核验"})


@app.get("/api/admin/quark-official/oauth", tags=["Administration"])
def admin_quark_official_oauth_status():
    return quark_official_oauth.status()


@app.post("/api/admin/quark-official/oauth/start", tags=["Administration"])
def admin_quark_official_oauth_start():
    try:
        return quark_official_oauth.start()
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)
    except Exception:
        return JSONResponse(status_code=502, content={"error": "oauth_unavailable", "code": "oauth_unavailable"})


@app.post("/api/admin/quark-official/oauth/poll", tags=["Administration"])
async def admin_quark_official_oauth_poll(request: Request):
    try:
        body = await _runtime_body(request, max_bytes=1024, error_code="oauth_session_invalid")
        if set(body) != {"session_id"}:
            raise runtime_settings.RuntimeSettingsError("oauth_session_invalid", 400)
        return await run_in_threadpool(quark_official_oauth.poll, body["session_id"])
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


@app.post("/api/admin/quark-official/oauth/cancel", tags=["Administration"])
async def admin_quark_official_oauth_cancel(request: Request):
    try:
        body = await _runtime_body(request, max_bytes=1024, error_code="oauth_session_invalid")
        if set(body) != {"session_id"}:
            raise runtime_settings.RuntimeSettingsError("oauth_session_invalid", 400)
        return await run_in_threadpool(quark_official_oauth.cancel, body["session_id"])
    except runtime_settings.RuntimeSettingsError as exc:
        return _runtime_error(exc)


# ==============================================================================
# 1. 核心流媒体兼容接口（100% 兼容原有客户端、custom-ffmpeg 探针与验证脚本）
# ==============================================================================


@app.get("/health", tags=["Core VOD"])
@app.head("/health", tags=["Core VOD"])
async def health(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return {
        "status": "ok",
        "service": config.SERVICE_NAME,
        "engine": "fastapi-v3",
        "version": __version__,
        "needs_setup": not bool(config.get_admin_token()),
    }


@app.get("/stats", tags=["Core VOD"])
@app.head("/stats", tags=["Core VOD"])
def stats(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return db.stats()


@app.get("/capability", tags=["Core VOD"])
@app.head("/capability", tags=["Core VOD"])
def capability(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    registry = search_plugins.get_registry().status()
    checked = getattr(app.state, "capability_probe", {})
    return {
        "cookie_ready": bool(config.get_quark_cookie()),
        "cookie_hint": config.redact_cookie(config.get_quark_cookie()),
        "cookie_alive": checked.get("cookie_alive"),
        "cookie_status": checked.get("cookie_status", "尚未执行连接验证"),
        "openlist_write": checked.get("openlist_write"),
        "openlist_reason": checked.get("openlist_reason", "尚未执行连接验证"),
        "panshare_ready": bool(registry.get("enabled_count")),
        "ready": bool(checked.get("ready") and registry.get("enabled_count")),
        "probe_time": checked.get("probe_time"),
        "plugins": registry,
    }


def _probe_capability():
    from quark_vod.drive_plugins import operation
    write_ok, write_reason = False, "夸克驱动未接单"
    cookie_alive, cookie_status = False, "夸克驱动未接单"
    try:
        transfer = driver_for_row({"pan_type": "quark"})
        with operation(transfer):
            ol = legacy_srv.get_openlist()
            write_reason = legacy_srv._ol_err or "未初始化"
            if ol:
                try:
                    write_ok, write_reason = ol.check_write_capable()
                except Exception as exc:
                    write_reason = type(exc).__name__
            cookie_alive, cookie_status = transfer.check_cookie_alive()
    except (DriveError, DrivePluginError):
        pass
    cur_cookie = config.get_quark_cookie()
    registry = search_plugins.get_registry().status()
    result = {
        "cookie_ready": bool(cur_cookie),
        "cookie_alive": cookie_alive,
        "cookie_status": cookie_status,
        "cookie_hint": config.redact_cookie(cur_cookie),
        "openlist_write": write_ok,
        "openlist_reason": write_reason,
        "panshare_ready": bool(registry.get("enabled_count")),
        "ready": bool(cookie_alive and write_ok and registry.get("enabled_count")),
        "probe_time": int(time.time()),
    }
    app.state.capability_probe = result
    return result


@app.post("/api/admin/capability/probe", tags=["Administration"])
def admin_probe_capability():
    """Explicit authenticated probe; may create and remove a unique drive probe."""
    return _probe_capability()


@app.get("/api/admin/plugins", tags=["Administration"])
def admin_plugins():
    registry = search_plugins.get_registry()
    snapshot = registry.snapshot()
    from quark_vod.panshare_matrix import node_health
    return {
        **registry.status(refresh=False),
        "health": node_health(),
        "sidecars": search_status.sidecar_health(snapshot),
        "freshness": search_status.freshness_status(),
    }


@app.post("/api/admin/plugins/reload", tags=["Administration"])
def admin_reload_plugins():
    try:
        return search_plugins.get_registry().reload()
    except search_plugins.PluginConfigError:
        return JSONResponse(status_code=422, content={"error": "invalid_plugin_configuration",
                                                     "active": search_plugins.get_registry().status()})


@app.api_route("/play", methods=["GET", "HEAD"], tags=["Core VOD"])
@app.api_route("/pending", methods=["GET", "HEAD"], tags=["Core VOD"])
def pending(
    request: Request,
    cat: str = Query("", description="媒体库分类，如 国产电影 / 国产剧集"),
    t: str = Query("", description="影片标题"),
    s: int = Query(0, description="季数 (电影为 0)"),
    e: int = Query(0, description="集数 (电影为 0)"),
    variant: str = "",
):
    ua = request.headers.get("user-agent", "")
    client_ip = request.client.host if request.client else "unknown"
    print(f"[{config.SERVICE_NAME}] {request.method} {request.url.path} S{s}E{e}", flush=True)

    if request.method == "HEAD":
        row = db.find_done_transfer(cat, t, s, e, **({"variant":variant} if variant else {}))
        if row and row["remote_path"]:
            try:
                url = legacy_srv.saved_url(row)
            except legacy_srv.PlaybackUnavailable as exc:
                return JSONResponse(status_code=503, content={"error": str(exc), "code": exc.code})
            url = media_cache.bind_clean_url(row, cleaner.clean_url_if_obfuscated(url))
            if row['remote_path'].lower().endswith(('.mp4','.m4v','.mov','.mp41')):
                skip=int((urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('skip') or ['0'])[0]) if '/clean?' in url else 0
                url=media_cache.playback_url(row,skip)
            h = DummyHandler(dict(request.headers))
            return h._send(302, b"", ctype="text/plain", headers={"Location": url})
        return Response(content=b"", status_code=200, media_type="video/mp4", headers={"Accept-Ranges": "bytes"})

    try:
        from quark_vod.identity import Work
        work = Work(cat,t,s,e,variant)
        if not work.cat:
            raise ValueError('missing cat')
        result = legacy_srv.resolve_playback(work)
        if os.getenv("VOD_PREFETCH_ENABLED","0")=="1":
            prefetch.prefetcher.schedule(work)
        return RedirectResponse(result.url,status_code=302,headers={'Cache-Control':'no-store'})
    except ValueError as exc:
        return JSONResponse(status_code=400,content={'error':str(exc)})
    except legacy_srv.PlaybackUnavailable as exc:
        return JSONResponse(status_code=503,content={'error':str(exc),'code':exc.code},
                            headers={'Retry-After':'5','Cache-Control':'no-store'})


@app.api_route('/media/{transfer_id}',methods=['GET','HEAD'],tags=['Core VOD'])
def cached_media(request: Request,transfer_id: int,v: str='',skip: int=0):
    row=db.get_transfer_by_id(transfer_id)
    if not row or row['status']!='done' or not row['remote_path']:
        return Response(status_code=404)
    try:
        from quark_vod.drive_plugins import operation
        service = legacy_srv.playback_driver(row, local_only=True)
        with operation(service):
            return _cached_media_owned(request, transfer_id, v, skip, row)
    except (legacy_srv.PlaybackUnavailable, RuntimeError, DrivePluginError):
        return JSONResponse(status_code=503, content={"error": "网盘驱动尚未就绪", "code": "drive_not_ready"})


def _cached_media_owned(request, transfer_id, v, skip, row):
    if v!=media_cache.version(row) or skip not in (0,8):
        return Response(status_code=409,headers={'Cache-Control':'no-store'})
    if not media_cache.stream_slots.acquire(timeout=10):
        return Response(status_code=503,headers={'Retry-After':'2'})
    try:
        with coordination.playback_lease():
            status,headers,chunks=media_cache.cache.open(v,legacy_srv.saved_url(row),skip,request.headers.get('range',''))
            if request.method!='HEAD':_record_access_throttled(transfer_id)
        if request.method=='HEAD':
            chunks.close();media_cache.stream_slots.release()
            return Response(status_code=status,headers=headers)
        return MediaResponse(chunks,status_code=status,headers=headers)
    except legacy_srv.PlaybackUnavailable as exc:
        media_cache.stream_slots.release()
        return JSONResponse(status_code=503, content={'error': str(exc), 'code': exc.code})
    except cleaner.CleanStreamError as exc:
        media_cache.stream_slots.release()
        return JSONResponse(status_code=exc.status,content={'error':str(exc)},headers=exc.headers)
    except Exception:
        media_cache.stream_slots.release()
        raise


@app.get("/preheat", tags=["Core VOD"])
def preheat(
    cat: str = Query("", description="媒体库分类"),
    t: str = Query("", description="影片标题"),
    s: int = Query(0, description="季数"),
    e: int = Query(0, description="集数"),
):
    try:
        ok,status = legacy_srv.trigger_preheat_task(cat,t,s,e)
        return JSONResponse(status_code=202,content={'ok':ok,'status':status})
    except ValueError as exc:
        return JSONResponse(status_code=400,content={'error':str(exc)})
    except legacy_srv.PlaybackUnavailable as exc:
        return JSONResponse(status_code=503,content={'error':str(exc),'code':exc.code})


def media_url_allowed(url: str) -> bool:
    """Only configured OpenList download origins may enter the public proxy."""
    return download_http.allowed_openlist_url(url)


@app.api_route("/clean", methods=["GET", "HEAD"], tags=["Core VOD"])
def clean_stream(
    request: Request,
    url: str = Query(..., description="原始 OpenList 直链 URL"),
    skip: int = Query(8, ge=0, le=4096, description="需剥离的前导混淆字节数（默认 8 字节 PNG 头）"),
    transfer_id: Optional[int] = Query(None, ge=1),
    v: str = "",
):
    """流式剥离前导字节，统一处理完整请求、单区间和后缀 Range。"""
    if not url:
        return JSONResponse(status_code=400, content={"error": "missing url"})
    if not media_url_allowed(url):
        return JSONResponse(status_code=403, content={"error": "media_origin_not_allowed"})
    if type(transfer_id) is int:
        row = db.get_transfer_by_id(transfer_id)
        if not row or row["status"] != "done" or not row["remote_path"]:
            return Response(status_code=404)
        try:
            from quark_vod.drive_plugins import operation
            service = legacy_srv.playback_driver(row, local_only=True)
            with operation(service):
                expected = config.OPENLIST_PUBLIC + "/d" + urllib.parse.quote(service.paths.play(row["remote_path"]))
                if v != media_cache.version(row) or url != expected:
                    return Response(status_code=409, headers={"Cache-Control": "no-store"})
                return _clean_stream_open(request, url, skip)
        except (legacy_srv.PlaybackUnavailable, RuntimeError, DrivePluginError):
            return JSONResponse(status_code=503, content={"error": "网盘驱动尚未就绪", "code": "drive_not_ready"})
    return _clean_stream_open(request, url, skip)


def _clean_stream_open(request, url, skip):
    if not media_cache.stream_slots.acquire(timeout=10):
        return Response(status_code=503, headers={"Retry-After": "2"})
    stream = None
    handed_off = False
    try:
        stream = cleaner.open_clean_stream(url, skip, request.headers.get("range", ""), request.headers,
                                          opener=download_http.urlopen)
        if request.method == "HEAD":
            return Response(status_code=stream.status, headers=stream.headers)
        response = MediaResponse(stream.chunks(), close_stream=stream.close,
                                 status_code=stream.status, headers=stream.headers)
        handed_off = True
        return response
    except cleaner.CleanStreamError as exc:
        return JSONResponse(status_code=exc.status, content={"error": str(exc)}, headers=exc.headers)
    except Exception as exc:
        return JSONResponse(status_code=502, content={"error": "clean proxy stream error", "type": type(exc).__name__})
    finally:
        if not handed_off:
            try:
                if stream is not None:
                    stream.close()
            finally:
                media_cache.stream_slots.release()


# ==============================================================================
# 2. 白盒可视化管理台 API (/admin & /api/admin/*)
# ==============================================================================


class CookieUpdateReq(BaseModel):
    cookie: str = Field(max_length=32768)


@app.get("/", include_in_schema=False)
def root_redirect():
    return RedirectResponse(url="admin")


@app.api_route("/admin", methods=["GET", "HEAD"], response_class=HTMLResponse, tags=["Whitebox Admin"])
def admin_page():
    return admin_assets.page_response()


@app.api_route("/admin-assets/{name}", methods=["GET", "HEAD"], include_in_schema=False)
def admin_asset(name: str):
    return admin_assets.asset_response(name)


@app.get("/api/admin/overview", tags=["Whitebox Admin"])
def admin_overview():
    """获取管理台全景概览：能力状态 + 统计数据 + 最近转存 + 最近播放 + 锁源统计。"""
    cap = capability(Request({"type": "http", "method": "GET", "headers": []}))
    st = db.stats()
    con = db._conn()

    recent_transfers = [
        dict(r)
        for r in con.execute(
            "SELECT t.id, t.cat, t.title, t.season, t.episode, t.status, t.share_url, t.remote_path, "
            "ROUND(COALESCE(t.file_size, 0)/1073741824.0, 2) AS size_gb, t.error, t.created_at, t.updated_at, "
            "(SELECT COUNT(*) FROM plays p WHERE p.transfer_id = t.id) AS play_count "
            "FROM transfers t ORDER BY t.updated_at DESC LIMIT 30"
        ).fetchall()
    ]

    recent_plays = [
        dict(r)
        for r in con.execute(
            "SELECT id, cat, title, season, episode, transfer_id, played_at "
            "FROM plays ORDER BY id DESC LIMIT 20"
        ).fetchall()
    ]

    audit_summary = {}
    try:
        for st_name, cnt in con.execute(
            "SELECT check_status, COUNT(*) FROM source_audits GROUP BY check_status"
        ).fetchall():
            audit_summary[st_name or "unknown"] = cnt
    except Exception:
        pass

    live_strm_count = 0
    total_strm_map = 0
    try:
        total_strm_map = con.execute("SELECT COUNT(*) FROM strm_map").fetchone()[0]
        live_strm_count = con.execute("SELECT COUNT(*) FROM transfers WHERE status='done'").fetchone()[0]
    except Exception:
        pass

    return {
        "capability": cap,
        "stats": st,
        "audit_summary": audit_summary,
        "strm_summary": {"registered": total_strm_map, "active_done": live_strm_count},
        "recent_transfers": recent_transfers,
        "recent_plays": recent_plays,
        "playback_metric": "access_sessions",
        "server_time": int(time.time()),
    }


@app.get("/api/admin/search-debug", tags=["Whitebox Admin"])
def admin_search_debug(
    title: str = Query(..., description="要测试搜索的片名"),
    cat: str = Query("", description="专区分类（可选，用于判断电影/剧集/动漫）"),
    season: int = Query(0, description="季数 (0=电影)"),
    episode: int = Query(0, description="集数 (0=电影)"),
    aliases: list[str] = Query(default=[]),
):
    """白盒搜索与五维打分调试器：展示所有盘搜候选、得分高低与淘汰原因。"""
    t0 = time.time()
    clean_t = search_mod.sanitize_title(title) or title
    locked_url, is_4k, l_title = db.get_locked_4k_share(cat, title, season, episode)

    candidates = []
    identity_title, library_aliases = strm_manager.library_search_identity(cat,title,season)
    report = search_mod.search_report(identity_title, aliases=tuple(dict.fromkeys([*library_aliases,*(aliases if isinstance(aliases,list) else [])])), season=season, episode=episode, deadline_seconds=7.5)
    raw_results = report['results']
    for r in raw_results:
        sc = search_mod.score_search_result(r, title, season=season, episode=episode)
        candidates.append(
            {
                "name": r.name,
                "source": r.source,
                "engine": r.engine,
                "year": r.year,
                "share_url": r.share_url,
                "score": round(sc, 2),
                "qualified": sc >= 30.0,
                "is_4k_hint": legacy_srv.is_4k_candidate(r.name or ""),
            }
        )
    candidates.sort(key=lambda x: (-x["score"], -int(x["is_4k_hint"])))
    elapsed = round(time.time() - t0, 3)
    return {
        "query": {"raw_title": title, "clean_title": clean_t, "cat": cat, "season": season, "episode": episode},
        "elapsed_sec": elapsed,
        "configured": report.get("configured", True),
        "partial": report.get("partial", False),
        "locked_share": {"url": locked_url, "is_4k": bool(is_4k), "title": l_title} if locked_url else None,
        "total_candidates": len(candidates),
        "qualified_count": sum(1 for c in candidates if c["qualified"]),
        "nodes": report.get("nodes", []),
        "query_reports": report.get("query_reports", []),
        "unexecuted_queries": report.get("unexecuted_queries", []),
        "candidates": candidates,
    }


@app.post("/api/admin/cookie", tags=["Whitebox Admin"])
def admin_update_cookie(req: CookieUpdateReq):
    """在线热更新 QUARK_COOKIE 并立即校验有效性。"""
    try:
        config.set_quark_cookie(req.cookie)
    except ValueError:
        return JSONResponse(status_code=422, content={"error": "invalid_cookie_header"})
    except OSError:
        return JSONResponse(status_code=503, content={"error": "cookie_persistence_failed"})
    # 重置转存器缓存以应用新 Cookie
    legacy_srv.reset_clients()
    alive, status_msg = runtime_settings.check_quark_cookie()
    return {
        "ok": alive,
        "cookie_hint": config.redact_cookie(config.get_quark_cookie()),
        "cookie_alive": alive,
        "cookie_status": status_msg,
    }


@app.post("/api/admin/selfheal", tags=["Whitebox Admin"])
def admin_trigger_selfheal():
    """手动触发一次全库 live strm 自愈巡检。"""
    if not config.VOD_MAINTENANCE_ENABLED:
        return JSONResponse(status_code=409, content={"error": "maintenance_disabled"})
    t0 = time.time()
    res = selfheal.scan_and_heal(verbose=True)
    return {"ok": True, "elapsed_sec": round(time.time() - t0, 2), "result": res}


@app.get("/api/admin/quota", tags=["Whitebox Admin"])
def admin_check_quota():
    """实时递归统计网盘 `/点播` 目录占用容量。"""
    ol = legacy_srv.get_openlist()
    if not ol:
        return JSONResponse(status_code=503, content={"error": "OpenList 未就绪", "code": "openlist_not_ready"})
    try:
        total_bytes, items = cleanup.get_vod_disk_usage(ol)
        trigger, target, account_total, account_used = cleanup.resolve_quotas()
        return {
            "total_gb": round(total_bytes / (1024**3), 2),
            "quota_limit_gb": round(trigger / (1024**3), 2),
            "quota_target_gb": round(target / (1024**3), 2),
            "quota_scope": "account" if account_total else "vod_fallback",
            "account_total_gb": round(account_total / (1024**3), 2),
            "account_used_gb": round(account_used / (1024**3), 2),
            "folder_count": len(items),
            "top_folders": [
                {"name": it["name"], "size_gb": round(it["size"] / (1024**3), 2), "modified": it.get("modified", "")}
                for it in sorted(items, key=lambda x: x["size"], reverse=True)[:15]
            ],
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e), "code": "quota_lookup_failed"})


@app.delete("/api/admin/transfer/{transfer_id}", tags=["Whitebox Admin"])
@coordination.maintenance
def admin_reset_transfer(transfer_id: int, force: int = 0):
    """重置可确认的记录；未决保存意图必须先核对，避免重复提交。"""
    row = db.get_transfer_by_id(transfer_id)
    if row is None:
        return JSONResponse(status_code=404, content={"error":"记录不存在", "code":"transfer_not_found"})
    with coordination.file_lock(coordination.work_lock_name(
            row['cat'], row['title'], row['season'], row['variant'] or ''), timeout=2):
        return _reset_transfer_locked(transfer_id, force)


def _reset_protection(row):
    from quark_vod import cleanup
    try:
        if db.is_pinned(row['title'], row['cat']) or db.recently_accessed(row['id']):
            return JSONResponse(status_code=409, content={"error":"条目已置顶或近期访问，已保留", "code":"transfer_protected"})
        if config.VOD_JELLYFIN_ENABLED:
            protected = cleanup.get_protected_titles()
            if cleanup.protected_title(row['title'], protected):
                return JSONResponse(status_code=409, content={"error":"条目受观看或收藏保护，已保留", "code":"transfer_protected"})
    except Exception:
        return JSONResponse(status_code=409, content={"error":"条目保护状态无法确认，已保留", "code":"transfer_protection_unknown"})
    return None


def _reset_entry(row, transfer=None):
    """A historical transfer never owns its successor's shared entry or audit."""
    options = {'variant': row['variant']} if row['variant'] else {}
    others = db._conn().execute(
        "SELECT id FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? "
        "AND variant=? AND id<>? AND status='done' AND remote_path IS NOT NULL",
        (row['cat'],row['title'],row['season'],row['episode'],row['variant'] or '',row['id']),
    ).fetchone()
    latest = db.get_transfer(row['cat'], row['title'], row['season'], row['episode'], **options)
    historical = row['status'] == 'cleaned' or others or latest and latest['id'] != row['id']
    if row['status'] == 'cleaned':
        return False, False
    audit = db.get_source_audit(row['cat'],row['title'],row['season'],row['episode'],**options)
    owns_audit = bool(audit and row['share_url'] and audit['best_share_url'] == row['share_url'])
    sp = db.get_strm_path(row['cat'],row['title'],row['season'],row['episode'],**options)
    if sp and os.path.isfile(sp):
        with coordination.strm_write_lock(sp):
            current = strm_manager.read_strm(sp)
            if strm_manager.is_pending(current):
                return False, owns_audit and not historical
            remote = strm_manager.parse_live_remote_path(current)
            target = row['remote_path'] or row['save_target']
            canonical = transfer.paths.write if transfer is not None else config.write_path
            if not remote or not target or canonical(remote) != canonical(target):
                if historical:
                    return False, False
                raise RuntimeError('entry is not owned by this transfer')
            restored = strm_manager.restore_pending(
                sp,row['cat'],row['title'],row['season'],row['episode'],**options)
            if not strm_manager.is_pending(strm_manager.read_strm(sp)):
                raise RuntimeError('STRM is still live')
            return restored, owns_audit and not historical
    if historical and transfer is None:
        return False, False
    if config.VOD_JELLYFIN_ENABLED:
        raise RuntimeError('mapped STRM missing')
    return False, owns_audit


def _reset_transfer_locked(transfer_id, force=0):
    if force:
        return _force_reset(transfer_id)
    con = db._conn()
    row = con.execute(
        "SELECT * FROM transfers WHERE id=?", (transfer_id,)
    ).fetchone()
    if not row:
        return JSONResponse(status_code=404, content={"error": "记录不存在", "code": "transfer_not_found"})
    if (row["status"] == "saving" or row["save_target"] or row["save_task_id"]
            or row["save_started_at"] or row["save_file_fid"]):
        return JSONResponse(status_code=409, content={
            "error": "原转存意图结果未知，已保留原任务和播放入口；请先通过原转存流程恢复并确认终态，待保存意图清除后再重置",
            "code": "save_intent_unconfirmed",
        })
    cat, title, s, e = row["cat"], row["title"], row["season"], row["episode"]
    denied = _reset_protection(row)
    if denied is not None:
        return denied
    try:
        restored, clear_audit = _reset_entry(row)
    except Exception:
        return JSONResponse(status_code=409, content={"error":"无法确认或还原本任务入口，数据库未修改", "code":"strm_restore_failed"})
    con.execute(
        "UPDATE transfers SET status='cleaned', remote_path=NULL, save_target=NULL, "
        "save_task_id=NULL, save_started_at=NULL, save_file_fid=NULL, error='[管理台手动重置]', updated_at=? WHERE id=?",
        (int(time.time()), transfer_id),
    )
    con.commit()
    if clear_audit:
        db.clear_source_audit(cat,title,s,e,**({"variant":row["variant"]} if row["variant"] else {}))
    legacy_srv.invalidate_transfer_cache(transfer_id)
    return {"ok": True, "id": transfer_id, "strm_restored": restored}


_access_touch_ts = {}
_access_touch_lock = threading.Lock()

def _record_access_throttled(transfer_id):
    key=(config.STATE_DB,transfer_id)
    timestamp=time.monotonic()
    with _access_touch_lock:
        if timestamp-_access_touch_ts.get(key,-1e9)<120:
            return
        db.record_access(transfer_id)
        _access_touch_ts[key]=timestamp
        if len(_access_touch_ts)>4096:
            for old,ts in list(_access_touch_ts.items()):
                if ts<timestamp-120: _access_touch_ts.pop(old,None)


def _force_reset(transfer_id):
    row=db.get_transfer_by_id(transfer_id)
    if not row:
        return JSONResponse(status_code=404,content={"error":"记录不存在", "code": "transfer_not_found"})
    row=dict(row); options={"variant":row["variant"]} if row["variant"] else {}
    # Without a task identity, neither an empty target nor elapsed time proves
    # that a submitted save cannot create an object after this reset returns.
    if (row.get("save_started_at") or row["status"]=="saving") and not row.get("save_task_id"):
        return JSONResponse(status_code=409,content={"error":"保存提交结果未知且缺少可确认终态的任务标识；已保留原任务和播放入口","code":"save_intent_unconfirmed"})
    denied = _reset_protection(row)
    if denied is not None:
        return denied
    try:
        drive_id = row.get("pan_type") or "quark"
        require_drive_id(drive_id, "remove")
        if row.get("save_task_id"):
            require_drive_id(drive_id, "resume")
        transfer = driver_for_row(row, legacy_srv.get_openlist(), "remove",
            preferred=legacy_srv.get_transfer() if drive_id == "quark" else None)
    except DriveError:
        return JSONResponse(status_code=422, content={
            "error": "原记录所属网盘当前不支持清理", "code": "unsupported_drive"})
    from quark_vod.drive_plugins import operation
    with operation(transfer):
        return _force_reset_owned(transfer_id, row, options, transfer)


def _force_reset_owned(transfer_id, row, options, transfer):
    # A running remote task may create an object after deletion; prove terminal first.
    if row.get("save_task_id"):
        try: transfer.drive.wait_task(row["save_task_id"])
        except Exception:
            return JSONResponse(status_code=409,content={"error":"远端保存任务尚不能确认终态","code":"save_intent_unconfirmed"})
    target=row.get("remote_path") or row.get("save_target")
    if not target and (row.get("save_started_at") or row["status"]=="saving"):
        return JSONResponse(status_code=409,content={"error":"保存意图没有可确认的精确目标","code":"save_intent_unconfirmed"})
    if target:
        target=transfer.paths.write(target)
        if len(transfer.paths.leaf_parts(target)) != 2:
            return JSONResponse(status_code=409,content={"error":"远端对象不属于点播专用槽位", "code": "transfer_target_rejected"})
        def overlap(path):
            path=transfer.paths.write(path or "").rstrip("/")
            return path and (path==target or path.startswith(target+"/") or target.startswith(path+"/"))
        others=db._conn().execute("SELECT * FROM transfers WHERE id<>? AND status<>'cleaned'",(transfer_id,))
        if any(overlap(other["remote_path"]) or overlap(other["save_target"]) for other in others):
            return JSONResponse(status_code=409,content={"error":"目标仍被其他转存记录引用，已保留", "code": "transfer_target_in_use"})
        from quark_vod.cleanup import _exact_file
        if not _exact_file(transfer, target, row['file_size'], fid=row.get('save_file_fid')):
            return JSONResponse(status_code=409,content={"error":"远端文件类型或大小已变化或无法确认，已保留", "code":"transfer_target_unconfirmed"})
    try:
        restored, clear_audit = _reset_entry(row, transfer)
    except Exception:
        return JSONResponse(status_code=409,content={"error":"无法确认或还原本任务入口，已停止远端删除", "code":"strm_restore_failed"})
    if target:
        try:
            if not _exact_file(transfer, target, row['file_size'], fid=row.get('save_file_fid')):
                raise RuntimeError('remote identity changed')
            if transfer.delete_remote(target) is not True:
                raise RuntimeError("remote deletion unconfirmed")
        except Exception:
            return JSONResponse(status_code=503,content={"error":"远端未确认删除；保存状态保留，可重试", "code": "transfer_delete_unconfirmed"})
    with db._conn() as con:
        con.execute("UPDATE transfers SET status='cleaned',remote_path=NULL,save_target=NULL,save_task_id=NULL,save_started_at=NULL,save_file_fid=NULL,error='管理员确认清理',updated_at=? WHERE id=?",(db.now(),transfer_id))
        con.execute("UPDATE cleanup_queue SET cleaned=1 WHERE transfer_id=?",(transfer_id,))
    if clear_audit:
        db.clear_source_audit(row["cat"],row["title"],row["season"],row["episode"],**options)
    legacy_srv.invalidate_transfer_cache(transfer_id)
    return {"ok":True,"id":transfer_id,"strm_restored":restored}


class ResolveRequest(BaseModel):
    cat: str = Field(max_length=100)
    title: str = Field(max_length=200)
    season: int = Field(default=0,ge=0,le=1000)
    episode: int = Field(default=0,ge=0,le=10000)
    variant: str = Field(default="",pattern="^(hdr|sdr|dubbed|remux)?$")
    share_url: str = Field(max_length=500)
    selected_fid: str = Field(default="",max_length=200)
    apply_season: bool = False
    reason: str = Field(default="corrupted",pattern="^(dv_color_issue|wrong_audio|wrong_episode|hardcoded_ad|corrupted|quality_upgrade)$")


def _resolve_selected(req):
    from quark_vod.identity import Work
    work=Work(req.cat,req.title,req.season,req.episode,req.variant)
    try:
        ref = parse_share(req.share_url)
        require_drive_id(ref.drive_id, "save")
        transfer = driver_for_share(ref, legacy_srv.get_openlist(), "save",
            preferred=legacy_srv.get_transfer() if ref.drive_id == "quark" else None)
    except DriveError:
        return JSONResponse(status_code=422, content={
            "error": "分享所属网盘当前不支持转存", "code": "unsupported_drive"})
    options={"variant":req.variant} if req.variant else {}
    if req.selected_fid: options["selected_fid"]=req.selected_fid
    try:
        from quark_vod.drive_plugins import operation
        with operation(transfer):
            tid,remote=transfer.transfer(*work.args,req.share_url,**options)
            legacy_srv._finish(work,tid,remote)
        return {"ok":True,"transfer_id":tid,"state":"ready"}
    except Exception as exc:
        return JSONResponse(status_code=503,content={"error":"所选文件保存或读取尚未就绪","type":type(exc).__name__, "code": "transfer_not_ready"})


@app.post("/api/admin/resolve")
def admin_resolve(req: ResolveRequest):
    return _resolve_selected(req)


@app.post("/api/admin/replace")
@coordination.maintenance
def admin_replace(req: ResolveRequest):
    from quark_vod.replacement import replace, ReplacementUnavailable
    transfer=legacy_srv.get_transfer()
    try:
        return replace(req,transfer,legacy_srv._finish,legacy_srv.invalidate_transfer_cache)
    except ReplacementUnavailable as exc:
        return JSONResponse(status_code=exc.status,content={"error":str(exc),"code":exc.code})
    except Exception as exc:
        return JSONResponse(status_code=503,content={"error":"新源保存或激活尚未完成；旧文件已保留，可重试原选择","type":type(exc).__name__, "code": "replacement_not_ready"})


class RecoveryRequest(BaseModel):
    preview_id: str = Field(min_length=16, max_length=128)
    revision: str = Field(min_length=64, max_length=64)
    idempotency_key: str = Field(min_length=8, max_length=128)
    accept_duplicate_risk: bool = False


def _recovery_call(callback):
    from quark_vod.transfer_recovery import RecoveryUnavailable
    from quark_vod.replacement import ReplacementUnavailable
    from quark_vod.transfer import _request_context
    prior = getattr(_request_context, 'deadline', None)
    _request_context.deadline = time.monotonic() + config.TRANSFER_TIMEOUT
    try:
        return callback()
    except (RecoveryUnavailable, ReplacementUnavailable) as exc:
        return JSONResponse(status_code=exc.status, content={'error': str(exc), 'code': exc.code})
    except coordination.Busy:
        raise
    except Exception as exc:
        return JSONResponse(status_code=503, content={
            'error': '核验或恢复尚未完成，原任务和已有恢复任务均已保留，请重新核验后继续',
            'code': 'recovery_not_ready', 'type': type(exc).__name__})
    finally:
        _request_context.deadline = prior


@app.get('/api/admin/transfer/{transfer_id}/recovery')
def admin_recovery_preview(transfer_id: int):
    from quark_vod.transfer_recovery import preview
    transfer = legacy_srv.get_transfer()
    return _recovery_call(lambda: preview(transfer_id, transfer))


@app.post('/api/admin/transfer/{transfer_id}/recovery')
@coordination.maintenance
def admin_recovery_execute(transfer_id: int, req: RecoveryRequest):
    from quark_vod.transfer_recovery import execute
    transfer = legacy_srv.get_transfer()
    return _recovery_call(lambda: execute(transfer_id, req, transfer, legacy_srv._finish, legacy_srv.invalidate_transfer_cache))


@app.get("/api/admin/transfers")
def admin_transfers(status: str="", q: str="", page: int=Query(1,ge=1), size: int=Query(30,ge=1,le=100)):
    where=[];args=[]
    if status:
        if status not in ("pending","searching","found","saving","done","failed","cleaned"):
            return JSONResponse(status_code=422,content={"error":"未知任务状态", "code": "invalid_transfer_status"})
        where.append("status=?");args.append(status)
    if q: where.append("instr(title,?)>0");args.append(q[:200])
    clause=(" WHERE "+" AND ".join(where)) if where else ""
    con=db._conn()
    total=con.execute("SELECT COUNT(*) FROM transfers"+clause,args).fetchone()[0]
    rows=con.execute("SELECT id,cat,title,season,episode,variant,status,error,file_size,created_at,updated_at,(save_started_at IS NOT NULL AND save_started_at<>0) AS recovery_available,(SELECT COUNT(*) FROM plays p WHERE p.transfer_id=transfers.id) AS play_count FROM transfers"+clause+" ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",[*args,size,(page-1)*size])
    from quark_vod.transfer_recovery import recovery_origin
    items = []
    for row in rows:
        item = dict(row)
        origin = recovery_origin(item)
        if origin is not None:
            item['recovery_origin_id'] = origin
            item['recovery_available'] = True
        items.append(item)
    return {"items":items,"total":total,"page":page,"size":size}


@app.get("/api/admin/lifecycle")
def admin_lifecycle():
    con=db._conn()
    return {"pins":[dict(row) for row in con.execute("SELECT * FROM user_pinned ORDER BY pinned_at DESC LIMIT 500")],
            "queue":[dict(row) for row in con.execute("SELECT q.id,q.transfer_id,q.due_at,t.title,t.cat FROM cleanup_queue q JOIN transfers t ON t.id=q.transfer_id WHERE cleaned=0 ORDER BY due_at LIMIT 500")],
            "bans":[dict(row) for row in con.execute("SELECT source_url,reason,expires_at FROM dead_sources WHERE expires_at>? ORDER BY created_at DESC LIMIT 500",(db.now(),))]}


class LifecycleRequest(BaseModel):
    action: str
    cat: str = ""
    title: str = Field(default="",max_length=200)
    id: int = 0
    source_url: str = Field(default="",max_length=500)

@app.post("/api/admin/lifecycle")
def admin_lifecycle_update(req: LifecycleRequest):
    con=db._conn()
    if req.action=="pin": db.pin_item(req.cat,req.title,reason="manual")
    elif req.action=="unpin":
        with con: con.execute("DELETE FROM user_pinned WHERE cat=? AND (title=? OR title=?)",(req.cat,req.title,req.title.rsplit(" (",1)[0]))
    elif req.action=="extend":
        with con: con.execute("UPDATE cleanup_queue SET due_at=MAX(due_at,?)+? WHERE id=? AND cleaned=0",(db.now(),7*86400,req.id))
    elif req.action=="ban": db.mark_dead_source(req.source_url,reason="manual")
    elif req.action=="unban":
        with con: con.execute("DELETE FROM dead_sources WHERE source_url=?",(db._canonical_source(req.source_url),))
    else: return JSONResponse(status_code=422,content={"error":"未知操作", "code": "invalid_lifecycle_action"})
    return {"ok":True}


@app.get("/api/admin/plugins/config")
def admin_plugin_config():
    snapshot=search_plugins.get_registry().snapshot()
    return {"version": 1, "revision": snapshot.fingerprint,
            "nodes": [{k: v for k, v in node.as_dict().items()
                       if k not in {"key", "_spider_rule_sha256"}}
                      for node in snapshot.nodes]}


@app.put("/api/admin/plugins/config")
def admin_save_plugin_config(document: dict):
    registry = search_plugins.get_registry()
    if not registry.path:
        return JSONResponse(status_code=409, content={"error": "搜索配置文件未设置", "code": "search_config_not_set"})
    try:
        if set(document) - {'version', 'nodes', 'revision'} or not {'version', 'nodes'} <= set(document):
            raise search_plugins.PluginConfigError('invalid_plugin_configuration')
        payload = {key: document[key] for key in ('version', 'nodes')}
        return registry.save(payload, revision=document.get('revision'))
    except search_plugins.PluginConfigError as exc:
        if exc.code == 'search_revision_conflict':
            return JSONResponse(status_code=409, content={"error": "搜索配置已被其他页面修改，请重新读取后核对", "code": exc.code})
        return JSONResponse(status_code=422, content={"error": exc.code, "code": exc.code})
    except OSError:
        return JSONResponse(status_code=503, content={"error": "配置目录不可写，请在宿主配置后重载", "code": "search_config_not_writable"})


@app.post("/api/admin/plugins/test-node")
def admin_test_node(payload: dict):
    from quark_vod.panshare_matrix import PanshareMatrix
    registry=search_plugins.get_registry(); snapshot=registry.snapshot()
    node=next((n for n in snapshot.nodes if n.id==payload.get("id")),None)
    keyword=str(payload.get("keyword") or "流浪地球")[:100]
    if not node: return JSONResponse(status_code=404,content={"error":"搜索节点不存在", "code": "plugin_node_not_found"})
    from dataclasses import replace
    node=replace(node,enabled=True)
    single=search_plugins.SearchSnapshot((node,),snapshot.fingerprint+"-"+node.id,snapshot.generation)
    started=time.monotonic()
    report=PanshareMatrix.search_report(keyword,use_cache=False,snapshot=single)
    return {"elapsed_ms":round((time.monotonic()-started)*1000),"count":len(report.get("items",[])),"nodes":report.get("nodes",[]),"partial":report.get("partial",False)}


@app.get("/api/admin/staging")
def admin_staging():
    return {"items":db.list_staging_media(status=None),"calendar":db.list_airing_calendar()}
