#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quark-VOD API, playback proxy and authenticated administration.
"""

import os
import threading
from contextlib import ExitStack, asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import (
    JSONResponse,
)

from quark_vod import __version__
from quark_vod.api.admin import operations_api, settings_api
from quark_vod.api.admin.automation_api import router as automation_router
from quark_vod.api.admin.cinema_api import create_router as create_cinema_router
from quark_vod.api.admin.transfer_admin_api import router as transfer_admin_router
from quark_vod.api.admin.workbench_api import create_router as create_workbench_router
from quark_vod.api.admin.workbench_settings_api import (
    create_router as create_workbench_settings_router,
)
from quark_vod.api.client import client_api
from quark_vod.api.media import media_api
from quark_vod.api.middleware import session_api
from quark_vod.application.playback.coordinator import Playback
from quark_vod.domain.playback import PlaybackUnavailable
from quark_vod.engine.search import search_plugins
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.security.admin_auth import (
    authenticate_admin,
    cookie_request_allowed,
    require_admin,
    set_session_cookie,
)
from quark_vod.integrations.strm import strm_manager
from quark_vod.workers.maintenance import selfheal


def _scan():
    try:
        count = strm_manager.scan_and_register()
        print(f"[{config.SERVICE_NAME}] strm 登记完成: {count} 个", flush=True)
    except Exception as exc:
        print(f"[{config.SERVICE_NAME}] strm 登记异常: {type(exc).__name__}", flush=True)
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """One owner for startup, failed startup, normal drain and later restarts."""
    with ExitStack() as resources:
        if not app.state.lifespan_lock.acquire(blocking=False):
            raise RuntimeError("application lifespan is already running")
        resources.callback(app.state.lifespan_lock.release)
        config.ensure_dirs()
        config.apply_runtime_settings()
        try:
            search_plugins.seed_default_pansou_if_missing()
        except OSError:
            pass
        resources.callback(db.close)
        db.init_db()
        db.transfers().interrupt_stale_searches()

        playback = resources.enter_context(Playback(heal_remote=selfheal.heal_remote))
        app.state.playback = playback
        resources.callback(delattr, app.state, "playback")
        if config.VOD_STARTUP_WRITE_PROBE:
            playback.probe_capability(operations_api.probe_capability)
        print(
            f"[{config.SERVICE_NAME}] Cookie: {config.redact_cookie(config.get_quark_cookie())}", flush=True
        )

        if config.VOD_STARTUP_SCAN:
            scan = threading.Thread(target=_scan, daemon=True, name="strm-scan")
            scan.start()
            resources.callback(scan.join)
        if config.SELFHEAL_ENABLED:
            stop = threading.Event()
            worker = threading.Thread(
                target=selfheal.heal_loop,
                name="selfheal",
                daemon=True,
                kwargs={"stop_event": stop, "schedule_pending": playback.subtitles.schedule},
            )
            worker.start()
            resources.callback(worker.join)
            resources.callback(stop.set)
        if os.getenv("VOD_PREFETCH_ENABLED", "0") == "1":
            playback.prefetch.start()
        yield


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
    # Starlette's 405 uses only the first matching route after a method split.
    if response.status_code == 405:
        allowed = getattr(request.scope.get("endpoint"), "allowed_methods", None)
        if allowed and request.method not in allowed:
            response.headers["Allow"] = ", ".join(allowed)
    if access is not None and access.renewal is not None and response.status_code != 401:
        set_session_cookie(response, access.renewal.signed(token), request)
    if protected or path == "/admin" or path.startswith(("/api/session/", "/api/setup/", "/api/client/")):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


async def maintenance_busy(request, exc):
    return JSONResponse(status_code=409, content={"error": str(exc), "code": "busy"})


async def playback_unavailable(request, exc):
    # Some admin routes obtain a client before entering the operation's
    # error mapper. A concurrently replaced backend must still fail closed.
    return JSONResponse(
        status_code=503,
        content={"error": "播放后端暂不可用，请稍后重试", "code": exc.code},
        headers={"Cache-Control": "no-store"},
    )


def create_app() -> FastAPI:
    """ASGI factory used by the CLI, tests and non-editable installations."""
    app = FastAPI(
        title="Quark VOD",
        description="可独立部署的夸克点播服务，支持搜索源热加载和可选媒体库集成。",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.lifespan_lock = threading.Lock()
    app.middleware("http")(admin_auth)
    app.add_exception_handler(coordination.Busy, maintenance_busy)
    app.add_exception_handler(PlaybackUnavailable, playback_unavailable)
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
    return app
