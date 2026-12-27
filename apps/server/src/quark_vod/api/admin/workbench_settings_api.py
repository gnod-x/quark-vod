"""Authenticated configuration and manual-memory APIs; no implicit media writes."""
from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from quark_vod.api.admin.workbench_api import _body, _response, _error
from quark_vod.infrastructure.security.admin_auth import require_admin as _auth
from quark_vod.application.library import workbench_settings as settings, workbench_memory as memory


def create_router(require_admin=None):
    router = APIRouter(prefix="/api/admin/workbench", tags=["Workbench preferences"],
                       dependencies=[Depends(require_admin or _auth)])

    @router.get("/settings")
    def get_settings():
        try:
            return _response(settings.public())
        except Exception as exc:
            return _error(exc)

    @router.put("/settings")
    async def put_settings(request: Request):
        try:
            value = await _body(request)
            return _response(await run_in_threadpool(settings.update, value))
        except Exception as exc:
            return _error(exc)

    @router.get("/memory")
    def get_memory(query: str = "", limit: int = 100):
        try:
            return _response(memory.list_items(query, limit))
        except Exception as exc:
            return _error(exc)

    @router.put("/memory")
    async def put_memory(request: Request):
        try:
            value = await _body(request)
            return _response(await run_in_threadpool(memory.mutate, value))
        except Exception as exc:
            return _error(exc)

    @router.delete("/memory")
    async def delete_memory(request: Request):
        try:
            value = await _body(request)
            return _response(await run_in_threadpool(memory.mutate, value, True))
        except Exception as exc:
            return _error(exc)

    return router
