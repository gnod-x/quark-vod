"""Explicit manual adapters for reviewed night stages and Jellyfin2 people APIs.

No schedules are created here. Preview is read-only; writes require separate
server opt-ins, an immutable preview and the existing library/session lease.
"""
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config, automation_settings as settings
from quark_vod.infrastructure.storage import job_store
from quark_vod.infrastructure.database.coordination import maintenance_window, Busy
from quark_vod.application.library.workbench_library import WorkbenchError

STAGES = {
 'night_plot':('AI剧情与标签单次维护','ai_plot','run_refine_movie_plots_and_tags',True),
 'night_people':('AI演职员百科单次补全','people','run_enrich_peoples_knowledge',True),
 'night_subtitle_ai':('AI字幕广告单次复核','subtitle_clean','run_clean_all_subtitles',True),
 'night_artwork':('缺失海报与分集图片补全','artwork','run_library_integrity_check',False),
 'night_playback_selfheal':('昨日播放异常单次自愈','audit_selfheal','run_yesterday_playback_selfheal',False),
 'night_source_audit':('精确源与锁源单次巡检','audit_selfheal','run_vod_source_audit_and_lock',False),
}
PARAMETERS={'type':'object','properties':{'max_items':{'type':'integer','minimum':1,'maximum':200,'default':50}},'additionalProperties':False}
SPECS={key:{'title':value[0],'feature_id':value[1],'cancellable':True,'timeout_seconds':900,
            'scopes':['global'],'requires_maintenance':True,'parameters':PARAMETERS}
       for key,value in STAGES.items()}
SPECS.update({
 'people_inspect':{'title':'只读演职员角色与头像检查','feature_id':'people','cancellable':True,
                   'timeout_seconds':300,'scopes':['global'],'requires_maintenance':False,
                   'parameters':{'type':'object','properties':{'start_index':{'type':'integer','minimum':0,'maximum':100000,'default':0},'limit':{'type':'integer','minimum':1,'maximum':100,'default':50}},'additionalProperties':False}},
 'people_governance':{'title':'仅通过Jellyfin2 API清理明确幕后角色映射','feature_id':'people','cancellable':True,
                   'timeout_seconds':900,'scopes':['global'],'requires_maintenance':True,
                   'parameters':{'type':'object','properties':{'start_index':{'type':'integer','minimum':0,'maximum':100000,'default':0},'limit':{'type':'integer','minimum':1,'maximum':100,'default':50}},'additionalProperties':False}},
 'people_avatar_recover':{'title':'提交缺失演员头像刷新（可指定预览中的单人ID）','feature_id':'people','cancellable':True,
                   'timeout_seconds':900,'scopes':['global'],'requires_maintenance':True,
                   'parameters':{'type':'object','properties':{'start_index':{'type':'integer','minimum':0,'maximum':100000,'default':0},'limit':{'type':'integer','minimum':1,'maximum':100,'default':50},
                      'person_id':{'type':'string','maxLength':64}},'additionalProperties':False}},
})
SPECS['people_orphan_entities']={'title':'注销精确未引用Person实体（保留所有头像文件）',
 'feature_id':'people','cancellable':True,'timeout_seconds':900,'scopes':['global'],'requires_maintenance':True,
 'parameters':{'type':'object','properties':{'limit':{'type':'integer','minimum':1,'maximum':100,'default':50}},'additionalProperties':False}}
SPECS['people_reconcile']={'title':'只读核验未确认人员写入收据（不重发写请求）','feature_id':'people',
 'cancellable':True,'timeout_seconds':300,'scopes':['global'],'requires_maintenance':False,
 'parameters':{'type':'object','properties':{},'additionalProperties':False}}
READ_ONLY={'people_inspect','people_reconcile'}
MAX_TREE=20000
RECEIPTS='workbench-people-receipts.json'
KEEP_TYPES={'Actor','GuestStar','Director'}
DROP_TYPES={'Writer','Producer','Creator'}

def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def _flag(name):
    return config._value(name,'0').strip().lower() in {'1','true','yes','on'}

def _parameters(op,scope,params):
    if op not in SPECS or scope != {'kind':'global'} or type(params) is not dict:
        raise WorkbenchError('workbench_invalid_parameters')
    allowed=set() if op=='people_reconcile' else {'max_items'} if op in STAGES else {'limit','start_index','person_id'} if op=='people_avatar_recover' else {'limit'} if op=='people_orphan_entities' else {'limit','start_index'}
    if set(params)-allowed: raise WorkbenchError('workbench_invalid_parameters')
    key='max_items' if op in STAGES else 'limit'
    limit=params.get(key,50)
    if type(limit) is not int or not 1 <= limit <= (200 if op in STAGES else 100):
        raise WorkbenchError('workbench_invalid_parameters')
    if 'start_index' in params and (type(params['start_index']) is not int or not 0 <= params['start_index'] <= 100000):
        raise WorkbenchError('workbench_invalid_parameters')
    if 'person_id' in params and (type(params['person_id']) is not str or not re.fullmatch('[A-Za-z0-9_-]{1,64}',params['person_id'])):
        raise WorkbenchError('workbench_invalid_person')
    return limit

def _gate(op):
    reasons=[]
    if not config.VOD_JELLYFIN_ENABLED or not config.get_jellyfin2_key():
        reasons.append('Jellyfin2保护集成或凭据未配置')
    if op not in READ_ONLY and not config.VOD_MAINTENANCE_ENABLED:
        reasons.append('维护写入开关关闭')
    if op in STAGES:
        if not _flag('VOD_WEB_NIGHT_STAGE_ENABLED'):reasons.append('人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭')
        if not Path(config.JELLYFIN2_DB).is_file():reasons.append('Jellyfin2只读保护数据库不可用')
        if STAGES[op][3]:
            ai=settings.get_ai_config()
            if not ai['enabled'] or not settings.ai_models(ai) or not config.load_cliproxy_token():
                reasons.append('AI模型或显式密钥未配置')
    elif op=='people_orphan_entities':
        if not _flag('VOD_WEB_PEOPLE_CLEANUP_ENABLED'):reasons.append('人工Person实体清理开关 VOD_WEB_PEOPLE_CLEANUP_ENABLED 关闭')
        if not Path(config.JELLYFIN2_DB).is_file():reasons.append('Jellyfin2只读保护数据库不可用')
    elif op not in READ_ONLY:
        if not _flag('VOD_WEB_PEOPLE_WRITE_ENABLED'):reasons.append('人工人员写入开关 VOD_WEB_PEOPLE_WRITE_ENABLED 关闭')
        if not Path(config.JELLYFIN2_DB).is_file():reasons.append('Jellyfin2只读保护数据库不可用')
    return reasons

def capability(op):
    try:reasons=_gate(op)
    except (job_store.AutomationError,OSError,ValueError):
        return {'status':'unconfigured','reason':'无法安全读取阶段配置或凭据存在状态'}
    status='available' if not reasons else 'unconfigured' if any('未配置' in r or '不可用' in r for r in reasons) else 'disabled'
    return {'status':status,'reason':'；'.join(reasons) if reasons else '独立手动适配可用；执行前重新核验预览、保护与锁'}

def _tree(root):
    root=Path(root).absolute()
    if not root.is_dir() or any(p.is_symlink() for p in [root,*root.parents]):
        raise WorkbenchError('workbench_stage_root_unavailable',409)
    entries=[]
    for parent,dirs,files in os.walk(root,followlinks=False):
        for name in sorted(dirs+files):
            path=Path(parent)/name;info=path.lstat()
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise WorkbenchError('workbench_stage_nonregular',409)
            entries.append((str(path.relative_to(root)),info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_mode))
            if len(entries)>MAX_TREE:raise WorkbenchError('workbench_stage_inventory_limit',409)
    return {'root':str(root),'digest':_hash(sorted(entries)),'count':len(entries)}

def _stage_snapshot(op):
    from quark_vod.integrations.hometheater import paths
    root=paths.JELLYFIN2_LOG_DIR if op=='night_playback_selfheal' else config.CINEMA2_DIR
    snapshot={'tree':_tree(root)}
    # Bind external identity without copying or writing the Jellyfin database.
    db=Path(config.JELLYFIN2_DB)
    if db.is_symlink():raise WorkbenchError('workbench_stage_database_symlink',409)
    if db.is_file():
        info=db.stat();snapshot['database']=[str(db.absolute()),info.st_dev,info.st_ino]
    return snapshot

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,request,fp,code,msg,headers,newurl):
        return None

def _api(method,path,payload=None,*,missing_ok=False):
    if not path.startswith('/') or '..' in path or any(ord(c)<32 for c in path):
        raise WorkbenchError('workbench_people_path_rejected',409)
    base=config.JELLYFIN2_API.rstrip('/')
    settings.valid_base_url(base)
    key=config.get_jellyfin2_key()
    if not config.VOD_JELLYFIN_ENABLED or not key:
        raise WorkbenchError('workbench_people_unconfigured',409)
    req=urllib.request.Request(base+path,method=method,
          data=None if payload is None else json.dumps(payload).encode(),
          headers={'Authorization':'MediaBrowser Token="'+key+'"','Content-Type':'application/json'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req,timeout=20) as response:
            raw=response.read(8*1024**2+1)
            if len(raw)>8*1024**2:raise WorkbenchError('workbench_people_response_large',409)
            if response.status not in (200,204):raise WorkbenchError('workbench_people_rejected',409)
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        missing=missing_ok and method=='GET' and exc.code==404
        exc.close()
        if missing:return None
        raise WorkbenchError('workbench_people_rejected',409) from None
    except (OSError,ValueError):
        raise WorkbenchError('workbench_people_unknown',409) from None

def _id(value):
    if type(value) is not str or not re.fullmatch('[A-Za-z0-9_-]{1,64}',value):
        raise WorkbenchError('workbench_people_identity_invalid',409)
    return value

def _people_snapshot(op,params,limit):
    if op=='people_avatar_recover':
        body=_api('GET','/Persons?'+urllib.parse.urlencode({'Limit':limit,'StartIndex':params.get('start_index',0),'Fields':'ImageTags'}))
    else:
        body=_api('GET','/Items?'+urllib.parse.urlencode({'Recursive':'true','IncludeItemTypes':'Movie,Series,Episode','Fields':'People','Limit':limit,'StartIndex':params.get('start_index',0)}))
    if type(body) is not dict or type(body.get('Items')) is not list or type(body.get('TotalRecordCount')) is not int:
        raise WorkbenchError('workbench_people_incomplete',409)
    items=body['Items']
    if len(items)>limit or body['TotalRecordCount']<len(items):
        raise WorkbenchError('workbench_people_incomplete',409)
    selected=[]
    for item in items:
        if type(item) is not dict:raise WorkbenchError('workbench_people_incomplete',409)
        pid=_id(item.get('Id'))
        if op=='people_avatar_recover':
            if params.get('person_id') and params['person_id']!=pid:continue
            if type(item.get('ImageTags',{})) is not dict:raise WorkbenchError('workbench_people_incomplete',409)
            if not item.get('ImageTags',{}).get('Primary'):
                selected.append({'id':pid,'name':str(item.get('Name',''))[:160],'hash':_hash(item.get('ImageTags',{}))})
        else:
            people=item.get('People')
            if type(people) is not list:raise WorkbenchError('workbench_people_incomplete',409)
            if any(type(p) is not dict for p in people):raise WorkbenchError('workbench_people_incomplete',409)
            # Unknown/missing role is always retained; no name fallback deletion.
            kept=[p for p in people if p.get('Type') not in DROP_TYPES]
            selected.append({'id':pid,'name':str(item.get('Name',''))[:160],'hash':_hash(people),
                             'kept':kept,'drop_count':len(people)-len(kept)})
    if params.get('person_id') and not any(i['id']==params['person_id'] for i in selected):
        raise WorkbenchError('workbench_person_not_in_missing_preview',409)
    return {'items':selected,'total':body['TotalRecordCount'],'scanned':len(items),
            'remaining':body['TotalRecordCount']>params.get('start_index',0)+len(items)}

def _orphan_db():
    path=Path(config.JELLYFIN2_DB).absolute()
    if not path.is_file() or path.resolve()!=path:raise WorkbenchError('workbench_people_database_unavailable',409)
    con=sqlite3.connect('file:'+urllib.parse.quote(str(path),safe='/')+'?mode=ro',uri=True,timeout=2)
    try:
        con.execute('PRAGMA query_only=ON');con.execute('BEGIN')
        names=con.execute('SELECT DISTINCT p.Name FROM Peoples p JOIN PeopleBaseItemMap m ON p.Id=m.PeopleId LIMIT 20001').fetchall()
        entities=con.execute("SELECT Id,Name FROM BaseItems WHERE Type='MediaBrowser.Controller.Entities.Person' LIMIT 20001").fetchall()
    except sqlite3.Error:
        raise WorkbenchError('workbench_people_references_unknown',409) from None
    finally:con.close()
    if len(names)>20000 or len(entities)>20000 or any(type(r[0]) is not str or not r[0].strip() for r in names):
        raise WorkbenchError('workbench_people_references_incomplete',409)
    active={r[0].strip().casefold() for r in names}
    if len(active)<100:raise WorkbenchError('workbench_people_reference_sample_small',409)
    valid=[]
    for pid,name in entities:
        if type(pid) is str and re.fullmatch('[A-Za-z0-9_-]{1,64}',pid) and type(name) is str and name.strip():
            valid.append([pid,name])
    return active,sorted(valid)

def _orphan_scan():
    from quark_vod.application.library.workbench_metadata import _scan_state
    return _scan_state()

def _orphan_snapshot(limit):
    scan=_orphan_scan()
    active,entities=_orphan_db()
    # Complete, stable pagination is required; a short/incomplete page cannot
    # become evidence that a Person is unreferenced.
    total=None;items=[];seen=set();start=0;deadline=time.monotonic()+45
    while total is None or start<total:
        if time.monotonic()>deadline:raise WorkbenchError('workbench_people_inventory_timeout',409)
        body=_api('GET','/Persons?'+urllib.parse.urlencode({'StartIndex':start,'Limit':100}))
        if (type(body) is not dict or type(body.get('Items')) is not list
                or type(body.get('TotalRecordCount')) is not int or not 0<=body['TotalRecordCount']<=20000
                or total is not None and body['TotalRecordCount']!=total):
            raise WorkbenchError('workbench_people_inventory_incomplete',409)
        total=body['TotalRecordCount'];page=body['Items']
        if not page and start<total or len(page)>100 or start+len(page)>total:
            raise WorkbenchError('workbench_people_inventory_incomplete',409)
        for item in page:
            if type(item) is not dict:raise WorkbenchError('workbench_people_inventory_incomplete',409)
            pid=_id(item.get('Id'))
            if pid in seen:raise WorkbenchError('workbench_people_inventory_incomplete',409)
            seen.add(pid);items.append({'id':pid,'name':item.get('Name'),'type':item.get('Type')})
        start+=len(page)
    by_id={item['id']:item for item in items}
    verified_active={item['name'].strip().casefold() for item in items
                     if type(item['name']) is str and item['name'].strip().casefold() in active
                     and item['type'] in ('Person','MediaBrowser.Controller.Entities.Person')}
    if len(verified_active)<100:raise WorkbenchError('workbench_people_api_database_mismatch',409)
    candidates=[]
    for pid,name in entities:
        item=by_id.get(pid)
        if name.strip().casefold() in active:continue
        if item and item['name']==name and item['type'] in ('Person','MediaBrowser.Controller.Entities.Person'):
            candidates.append({'id':pid,'name':name,'type':item['type']})
    return {'references':_hash(sorted(active)),'entities':_hash(entities),'inventory':_hash(items),'scan':scan,
            'items':candidates[:limit],'active_count':len(active),'total':len(candidates),
            'scanned':len(items),'remaining':len(candidates)>limit}

def _execute_orphans(snapshot,emit,cancelled):
    removed=failed=0
    for item in snapshot['items']:
        if cancelled():return {'status':'cancelled','changed':removed,'failed':failed}
        if _orphan_scan()!=snapshot['scan']:
            return {'status':'partial','changed':removed,'reason':'Jellyfin扫描状态已变化；停止注销'}
        active,entities=_orphan_db()
        if _hash(sorted(active))!=snapshot['references'] or [item['id'],item['name']] not in entities:
            return {'status':'partial','changed':removed,'reason':'人员引用或实体身份发生变化；停止注销'}
        if item['name'].strip().casefold() in active:
            return {'status':'partial','changed':removed,'reason':'人物已被引用；停止注销'}
        current=_api('GET','/Items/'+_id(item['id']))
        if (type(current) is not dict or current.get('Id')!=item['id']
                or current.get('Name')!=item['name'] or current.get('Type')!=item['type']):
            return {'status':'partial','changed':removed,'reason':'API人物类型或姓名不再匹配；停止注销'}
        key=_hash(['people_orphan_entities',item['id'],item['name']])
        _receipt(key,'unknown',operation_id='people_orphan_entities',item_id=item['id'])
        submitted=False
        try:
            _api('DELETE','/Items/'+item['id'])
            submitted=True
            if _api('GET','/Items/'+item['id'],missing_ok=True) is not None:
                return {'status':'unknown','changed':removed,'reason':'DELETE后尚未确认404；保留未知写收据'}
            _receipt(key,'confirmed');removed+=1
        except WorkbenchError as exc:
            if exc.code=='workbench_people_rejected' and not submitted:_receipt(key,'rejected')
            failed+=1;break
        emit({'stage':'people_orphan_entities','count':removed,'total':len(snapshot['items']),'message':'精确Person实体已确认404；未删除头像文件'})
    return {'status':'unknown' if _pending() else 'partial' if failed or snapshot['remaining'] else 'complete',
            'changed':removed,'failed':failed,'total':snapshot['total'],
            'message':'仅注销完整引用审计中未引用且API身份匹配的人物实体；所有磁盘头像保留'}

def _receipt_value(directory):
    value=job_store.read_json(directory,RECEIPTS)
    if value is None:return []
    if (type(value) is not list or len(value)>128
            or any(type(r) is not dict or type(r.get('key')) is not str
                   or not re.fullmatch('[a-f0-9]{64}',r['key'])
                   or r.get('state') not in {'unknown','accepted','confirmed','rejected'}
                   for r in value)):
        raise WorkbenchError('workbench_receipts_invalid',409)
    return value

def _receipts():
    with job_store.locked() as directory:return _receipt_value(directory)

def _pending():
    return any(row.get('state')=='unknown' for row in _receipts())

def _receipt(key,state,*,operation_id='',item_id='',expected_hash=''):
    with job_store.locked() as directory:
        value=_receipt_value(directory)
        old=next((r for r in value if r['key']==key),None)
        if old:old.update(state=state,updated_at=int(time.time()))
        else:value.append({'key':key,'state':state,'updated_at':int(time.time()),'operation_id':operation_id,'item_id':item_id,'expected_hash':expected_hash})
        while len(value)>128:
            index=next((i for i,r in enumerate(value) if r['state']!='unknown'),None)
            if index is None:raise WorkbenchError('workbench_receipt_queue_full',409)
            value.pop(index)
        job_store.write_json(directory,RECEIPTS,value)

def prepare(op,scope,params,found):
    limit=_parameters(op,scope,params)
    guards=_gate(op)
    warnings=list(guards)
    if op=='people_reconcile':
        unknown=[r for r in _receipts() if r['state']=='unknown']
        snapshot={'items':unknown}
        return {'changes':[{'action':'verify_remote_receipt','person_id':r.get('item_id',''),'title':r.get('operation_id','unknown')} for r in unknown],
                'snapshot':snapshot,'executable':not guards,'warnings':warnings+['仅GET核验；不能证明的收据继续保留，绝不重发POST或DELETE'],'files_checked':len(unknown)}
    if op=='people_orphan_entities' and not _flag('VOD_WEB_PEOPLE_CLEANUP_ENABLED'):
        return {'changes':[],'snapshot':{},'executable':False,'warnings':warnings,'files_checked':0}
    try:snapshot=_stage_snapshot(op) if op in STAGES else _orphan_snapshot(limit) if op=='people_orphan_entities' else _people_snapshot(op,params,limit)
    except WorkbenchError as exc:
        return {'changes':[],'snapshot':{},'executable':False,'warnings':warnings+[exc.code],'files_checked':0}
    if _pending():warnings.append('存在未确认Jellyfin写入收据；核验后再执行，禁止自动重复提交')
    if op in STAGES:
        changes=[{'action':'manual_stage','title':STAGES[op][0],'limit':limit}]
        count=snapshot['tree']['count']
    else:
        changes=[{'action':'inspect' if op=='people_inspect' else 'delete_unreferenced_person' if op=='people_orphan_entities' else 'refresh_avatar' if op=='people_avatar_recover' else 'remove_explicit_crew',
                  'person_id':i['id'] if op in ('people_avatar_recover','people_orphan_entities') else '', 'title':i['name'],'changes':i.get('drop_count',0)}
                 for i in snapshot['items'] if op!='people_governance' or i['drop_count']]
        count=snapshot['scanned']
        if snapshot['remaining']:warnings.append('预览仅覆盖当前有界批次；未检查条目不会被修改')
        if op=='people_avatar_recover':warnings.append('提交刷新只证明Jellyfin接受请求，不能证明头像已下载')
    # Batch warnings do not disable explicit bounded work; missing guards do.
    executable=not guards and (op in READ_ONLY or not _pending())
    return {'changes':changes,'snapshot':snapshot,'executable':executable,'warnings':warnings,'files_checked':count}

def validate(op,scope,params,found,snapshot):
    _parameters(op,scope,params)
    if not snapshot:raise WorkbenchError('workbench_stage_preview_unavailable',409)
    if op=='people_reconcile':
        if {'items':[r for r in _receipts() if r['state']=='unknown']}!=snapshot:raise WorkbenchError('workbench_receipt_changed',409)
    elif op in STAGES:
        if _stage_snapshot(op)!=snapshot:raise WorkbenchError('workbench_preview_changed',409)
    else:
        current=_orphan_snapshot(params.get('limit',50)) if op=='people_orphan_entities' else _people_snapshot(op,params,params.get('limit',50))
        if current!=snapshot:raise WorkbenchError('workbench_preview_changed',409)

@contextmanager
def _night_lock():
    from quark_vod.integrations.hometheater import paths
    root=Path(paths.DATA_DIR).absolute()
    if any(p.is_symlink() for p in [root,*root.parents]):raise WorkbenchError('workbench_stage_lock_invalid',409)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(str(root/'ai_night_worker.lock'),os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):raise WorkbenchError('workbench_stage_lock_invalid',409)
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise Busy('night_stage_busy') from None
        yield
    finally:os.close(fd)

@contextmanager
def _patched(obj,name,value):
    original=getattr(obj,name)
    setattr(obj,name,value)
    try:yield
    finally:setattr(obj,name,original)

def _execute_night(op, params, emit, cancelled, *, night):
    count={'changed':0,'completed':0}
    limit=params.get('max_items',50)
    original_timeout=night.is_timeout
    def timed_out():
        return cancelled() or count['completed']>=limit or original_timeout()
    def wrote(fn):
        def call(*args,**kw):
            if cancelled():raise Busy('cancel_requested')
            value=fn(*args,**kw)
            count['changed']+=1
            return value
        return call
    original_mark=night.mark_processed
    def marked(*args,**kw):
        original_mark(*args,**kw);count['completed']+=1
        emit({'stage':op,'count':count['completed'],'changed':count['changed']})
    from quark_vod.integrations.hometheater import tmdb_populate
    original_image=tmdb_populate.download_image
    def image(*args,**kw):
        if cancelled():return False
        value=original_image(*args,**kw)
        if value:count['changed']+=1;count['completed']+=1
        return value
    original_open=api_http.urlopen
    def protected_open(request,*args,**kw):
        url=getattr(request,'full_url',str(request))
        writing=getattr(request,'get_method',lambda:'GET')()=='POST' and url.startswith(config.JELLYFIN2_API.rstrip('/')+'/')
        if not writing:return original_open(request,*args,**kw)
        if _pending():raise WorkbenchError('workbench_remote_write_pending',409)
        key=_hash([op,urllib.parse.urlsplit(url).path,hashlib.sha256(request.data or b'').hexdigest()])
        _receipt(key,'unknown',operation_id=op,item_id=urllib.parse.urlsplit(url).path)
        try:
            response=original_open(request,*args,**kw)
            if response.status in (200,204):
                _receipt(key,'accepted');count['changed']+=1
            else:_receipt(key,'rejected');night.incomplete('jellyfin_write_rejected')
            return response
        except urllib.error.HTTPError:
            _receipt(key,'rejected');night.incomplete('jellyfin_write_rejected')
            raise
        except Exception:
            night.incomplete('jellyfin_write_unknown')
            raise
    night.START_TIME=time.time();night.NIGHT_ISSUES.clear()
    with _night_lock(), ExitStack() as stack:
        stack.enter_context(_patched(night,'is_timeout',timed_out))
        stack.enter_context(_patched(night,'log',lambda _:None))
        stack.enter_context(_patched(night,'mark_processed',marked))
        stack.enter_context(_patched(night,'_atomic_text_replace',wrote(night._atomic_text_replace)))
        stack.enter_context(_patched(tmdb_populate,'download_image',image))
        stack.enter_context(_patched(api_http,'urlopen',protected_open))
        night.init_state_db()
        emit({'stage':op,'message':'manual_stage_started'})
        if STAGES[op][3]:night.probe_free_models()
        getattr(night,STAGES[op][2])()
        status='unknown' if _pending() else 'cancelled' if cancelled() else 'partial' if night.NIGHT_ISSUES or _pending() or original_timeout() or count['completed']>=limit else 'complete'
        return {'status':status,**count,'warnings':list(night.NIGHT_ISSUES),
                'message':'阶段遵守检查点与预算；未确认条目保留重试，未修改定时开关'}

def _execute_people(op,params,snapshot,emit,cancelled):
    if op=='people_inspect':
        return {'status':'complete','count':snapshot['scanned'],'total':snapshot['total'],
                'items':[{'name':i['name'],'count':i['drop_count']} for i in snapshot['items']],
                'checks':[{'name':r.get('operation_id','legacy'),'status':r['state'],'message':r.get('item_id','')} for r in _receipts() if r['state']=='unknown'],
                'message':'只读检查未修改角色、头像或Jellyfin数据库'}
    changed=completed=failed=0
    for entry in snapshot['items']:
        if cancelled():return {'status':'cancelled','changed':changed,'completed':completed,'failed':failed}
        pid=_id(entry['id'])
        if op=='people_governance' and not entry['drop_count']:continue
        current=_api('GET','/Items/'+pid)
        if type(current) is not dict or current.get('Id')!=pid:raise WorkbenchError('workbench_people_identity_conflict',409)
        actual=current.get('People') if op=='people_governance' else current.get('ImageTags',{})
        if _hash(actual)!=entry['hash']:raise WorkbenchError('workbench_preview_changed',409)
        key=_hash([op,pid,entry['hash']])
        _receipt(key,'unknown',operation_id=op,item_id=pid,expected_hash=_hash(entry['kept']) if op=='people_governance' else '')  # Commit intent before remote POST.
        submitted=False
        try:
            if op=='people_governance':
                current['People']=entry['kept']
                _api('POST','/Items/'+pid,current)
                submitted=True
                verified=_api('GET','/Items/'+pid)
                if type(verified) is not dict or _hash(verified.get('People'))!=_hash(entry['kept']):
                    failed+=1;break
                changed+=1
            else:
                _api('POST','/Items/'+pid+'/Refresh',{'Recursive':False,'MetadataRefreshMode':'FullRefresh',
                     'ImageRefreshMode':'FullRefresh','ReplaceAllMetadata':False,'ReplaceAllImages':False})
            _receipt(key,'confirmed');completed+=1
        except WorkbenchError as exc:
            if exc.code=='workbench_people_rejected' and not submitted:_receipt(key,'rejected')
            failed+=1;break
        emit({'stage':op,'count':completed,'changed':changed,'total':len(snapshot['items'])})
    return {'status':'unknown' if _pending() else 'partial' if failed else 'complete','changed':changed,'completed':completed,'failed':failed,
            'message':'仅确认API接受头像刷新；请在Jellyfin核验实际头像' if op=='people_avatar_recover' else '仅修改明确Writer/Producer/Creator映射；保留未知角色与所有头像文件'}

def _execute_reconcile(snapshot,emit,cancelled):
    confirmed=remaining=0
    for receipt in snapshot['items']:
        if cancelled():return {'status':'cancelled','completed':confirmed,'failed':remaining}
        op=receipt.get('operation_id')
        if op not in {'people_orphan_entities','people_governance','people_avatar_recover'}:
            remaining+=1;continue
        try:
            current=_api('GET','/Items/'+_id(receipt.get('item_id')),missing_ok=True)
            verified=(op=='people_orphan_entities' and current is None)
            if op!='people_orphan_entities' and type(current) is dict and current.get('Id')==receipt['item_id']:
                if op=='people_governance':
                    verified=bool(receipt.get('expected_hash')) and _hash(current.get('People'))==receipt['expected_hash']
                else:
                    tags=current.get('ImageTags')
                    verified=(current.get('Type') in ('Person','MediaBrowser.Controller.Entities.Person')
                              and type(tags) is dict and type(tags.get('Primary')) is str and bool(tags['Primary']))
            if verified:
                _receipt(receipt['key'],'confirmed');confirmed+=1
            else:remaining+=1
        except WorkbenchError:
            remaining+=1
        emit({'stage':'reconcile','completed':confirmed,'failed':remaining,'total':len(snapshot['items'])})
    return {'status':'partial' if remaining else 'complete','completed':confirmed,'failed':remaining,
            'message':'仅以GET投影或明确404确认收据；未能证明者保持unknown，不重发任何远端写入'}

def execute(op, scope, params, found, snapshot, *, emit, cancelled, load_night=None):
    _parameters(op,scope,params)
    if _gate(op) or (op not in READ_ONLY and _pending()):raise WorkbenchError('workbench_stage_disabled_or_pending',409)
    if cancelled():return {'status':'cancelled','changed':0}
    # Read-only inspection does not require maintenance enablement.
    if op in READ_ONLY:
        validate(op,scope,params,found,snapshot)
        if op=='people_reconcile':return _execute_reconcile(snapshot,emit,cancelled)
        return _execute_people(op,params,snapshot,emit,cancelled)
    with maintenance_window():
        validate(op,scope,params,found,snapshot)
        if op in STAGES:
            if load_night is None:
                raise WorkbenchError('workbench_stage_disabled_or_pending', 409)
            return _execute_night(op, params, emit, cancelled, night=load_night())
        if op=='people_orphan_entities':return _execute_orphans(snapshot,emit,cancelled)
        return _execute_people(op,params,snapshot,emit,cancelled)
