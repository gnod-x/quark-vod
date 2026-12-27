"""Bearer-protected workbench routes; preview and queue are separate actions."""
import json
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from quark_vod.infrastructure.security.admin_auth import require_admin as _auth
from quark_vod.application.library.workbench_library import WorkbenchError, works, resolve, metadata, diagnostics
from quark_vod.application.library.workbench_features import catalog
from quark_vod.application.library import workbench_operations as operations

async def _body(request):
    if request.headers.get('content-type','').split(';',1)[0].strip().lower()!='application/json':raise WorkbenchError('workbench_json_required',415)
    raw=bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk)>16384:raise WorkbenchError('workbench_body_limit',413)
        raw.extend(chunk)
    def pairs(values):
        out={}
        for key,value in values:
            if key in out:raise WorkbenchError('workbench_duplicate_key')
            out[key]=value
        return out
    try:value=json.loads(raw,object_pairs_hook=pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError,UnicodeError,RecursionError):raise WorkbenchError('workbench_invalid_json') from None
    if type(value) is not dict:raise WorkbenchError('workbench_invalid_request')
    return value

def _response(value,status=200):
    return JSONResponse(value,status_code=status,headers={'Cache-Control':'no-store'})

def _error(exc):
    if isinstance(exc,WorkbenchError):return _response({'error':exc.code},exc.status)
    from quark_vod.infrastructure.database.coordination import Busy
    from quark_vod.infrastructure.config.automation_settings import AutomationError
    if isinstance(exc,AutomationError):return _response({'error':exc.code},exc.status)
    if isinstance(exc,Busy):return _response({'error':'workbench_busy'},409)
    return _response({'error':'workbench_unavailable'},503)

def create_router(require_admin=None):
    router=APIRouter(prefix='/api/admin/workbench',tags=['Workbench'],dependencies=[Depends(require_admin or _auth)])
    @router.get('/features')
    def features():
        try:return _response(catalog())
        except Exception as exc:return _error(exc)
    @router.get('/skip-rules')
    def skip_rules():
        try:
            from quark_vod.application.library.workbench_media import rules, intent_status
            return _response(dict(rules(),intents=intent_status()))
        except Exception as exc:return _error(exc)
    @router.post('/skip-rules/reconcile')
    async def reconcile(request:Request):
        try:
            value=await _body(request)
            if set(value)!={'work_key','revision'}:raise WorkbenchError('workbench_invalid_request')
            from quark_vod.application.library.workbench_media import reconcile_intent
            return _response(await run_in_threadpool(reconcile_intent,value['work_key'],value['revision']))
        except Exception as exc:return _error(exc)
    @router.get('/works')
    def list_works(query:str='',limit:int=40):
        try:return _response(works(query,limit))
        except Exception as exc:return _error(exc)
    @router.get('/works/{key}')
    def detail(key:str):
        try:
            found=resolve(key)
            return _response({'work':metadata(found),'episodes':[{'season':r['season'],'episode':r['episode'],'variant':r['variant']} for r in found],'features':[f for f in catalog()['features'] if f['operations']],'diagnostics':diagnostics(found)})
        except Exception as exc:return _error(exc)
    @router.post('/preview')
    async def preview(request:Request):
        try:
            value=await _body(request)
            if set(value)!={'operation_id','scope','parameters'} or type(value['operation_id']) is not str:raise WorkbenchError('workbench_invalid_request')
            return _response(await run_in_threadpool(operations.preview,value['operation_id'],value['scope'],value['parameters']))
        except Exception as exc:return _error(exc)
    @router.post('/run',status_code=202)
    async def run(request:Request):
        try:
            value=await _body(request)
            if set(value)!={'preview_id','revision','idempotency_key'} or type(value['revision']) is not int or value['revision']<0 or not isinstance(value['idempotency_key'],str) or not 8<=len(value['idempotency_key'])<=128:raise WorkbenchError('workbench_invalid_request')
            operation,scope,parameters=await run_in_threadpool(operations.queued_payload,value['preview_id'])
            from quark_vod.workers.scheduler.automation_runner import enqueue_operation
            result=await run_in_threadpool(enqueue_operation,operation,scope,parameters,value['revision'],preview_id=value['preview_id'],idempotency_key=value['idempotency_key'])
            return _response(result,202)
        except Exception as exc:return _error(exc)
    return router
