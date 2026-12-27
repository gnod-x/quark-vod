#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quark-VOD API, playback proxy and authenticated administration.
"""

import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import (
    JSONResponse,
)
from quark_vod import __version__
from quark_vod.api.client import client_api
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.api.media import media_api
from quark_vod.infrastructure.cache import media_cache
from quark_vod.api.admin import operations_api, settings_api
from quark_vod.application.playback import prefetch
from quark_vod.engine.search import search_plugins
from quark_vod.api.middleware import session_api
from quark_vod.workers.maintenance import selfheal
from quark_vod.integrations.strm import strm_manager
from quark_vod.application.playback import server as playback
from quark_vod.infrastructure.security.admin_auth import (
    authenticate_admin,
    cookie_request_allowed,
    require_admin,
    set_session_cookie,
)
from quark_vod.api.admin.automation_api import router as automation_router
from quark_vod.api.admin.cinema_api import create_router as create_cinema_router
from quark_vod.api.admin.transfer_admin_api import router as transfer_admin_router
from quark_vod.api.admin.workbench_api import create_router as create_workbench_router
from quark_vod.api.admin.workbench_settings_api import (
    create_router as create_workbench_settings_router,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """服务启动期自愈与后台守护线程初始化。"""
    config.ensure_dirs()
    config.apply_runtime_settings()
    try:
        search_plugins.seed_default_pansou_if_missing()
    except OSError:
        pass
    # Initialize and, when needed, upgrade the state schema before any startup
    # cleanup or background task can observe partially migrated data.
    db.init_db()
    playback._cleanup_stale_transfers()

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
        threading.Thread(
            target=selfheal.heal_loop, kwargs={"stop_event": stop_event}, daemon=True, name="selfheal"
        ).start()
        print(
            f"[{config.SERVICE_NAME}] 自愈线程已启动（间隔 {config.SELFHEAL_INTERVAL}s，"
            f"首次延迟 {config.SELFHEAL_INITIAL_DELAY}s）",
            flush=True,
        )

    # Starting an unconfigured instance never logs into a drive or writes a probe.
    if config.VOD_STARTUP_WRITE_PROBE:
        operations_api.probe_capability(app)

    print(
        f"[{config.SERVICE_NAME}] Cookie: {config.redact_cookie(config.get_quark_cookie())}", flush=True
    )
    media_cache.cache.start()
    if os.getenv("VOD_PREFETCH_ENABLED", "0") == "1":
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


app.include_router(operations_api.router)
app.include_router(client_api.router)
app.include_router(settings_api.router)
app.include_router(session_api.router)
app.include_router(media_api.router)
app.include_router(automation_router)
app.include_router(transfer_admin_router)
app.include_router(create_cinema_router(require_admin))
app.include_router(create_workbench_router(require_admin))
app.include_router(create_workbench_settings_router(require_admin))


@app.middleware("http")
async def admin_auth(request: Request, call_next):
    path = request.scope.get("path", request.url.path)
    root_path = request.scope.get("root_path", "").rstrip("/")
    if root_path and path.startswith(root_path + "/"):
        path = path[len(root_path) :]
    protected = path.startswith("/api/admin/") or path in {"/stats", "/capability", "/preheat"}
    access = None
    if protected:
        token = config.get_admin_token()
        if not token:
            return JSONResponse(
                status_code=503,
                content={"error": "admin_not_configured"},
                headers={"Cache-Control": "no-store"},
            )
        access = authenticate_admin(request, token)
        if access is None:
            return JSONResponse(
                status_code=401,
                content={"error": "unauthorized"},
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
        if access.renewal is not None and not cookie_request_allowed(request):
            return JSONResponse(
                status_code=403,
                content={"error": "csrf_rejected", "code": "csrf_rejected"},
                headers={"Cache-Control": "no-store"},
            )
    response = await call_next(request)
    if access is not None and access.renewal is not None and response.status_code != 401:
        set_session_cookie(response, access.renewal.signed(token), request)
    if protected or path == "/admin" or path.startswith("/api/session/") or path.startswith("/api/setup/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(coordination.Busy)
async def maintenance_busy(request, exc):
    return JSONResponse(status_code=409, content={"error": str(exc), "code": "busy"})
