"""Opt-in host adapters: exact Matroska source and Intro Skipper API, never browser paths."""
from contextlib import redirect_stdout, redirect_stderr, contextmanager
import io
import builtins
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import urllib.request
from urllib.parse import quote, unquote, urlsplit
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database.coordination import maintenance_window, file_lock
from quark_vod.application.library.workbench_library import WorkbenchError, checked, content, fingerprint, associated

RULE_FIELDS={'intro_start':{'title':'片头开始（秒）','type':'number','minimum':0,'maximum':3600,'default':0},'intro_end':{'title':'片头结束（秒）','type':'number','minimum':0,'maximum':3600,'default':90},'outro_duration':{'title':'片尾时长（秒）','type':'number','minimum':0,'maximum':3600,'default':90},'revision':{'title':'规则版本','type':'integer','minimum':0,'default':0}}
SPECS={
 'skip_aniskip':{'title':'按已确认MAL编号导入AniSkip','feature_id':'skip','cancellable':True,'timeout_seconds':900,'scopes':['season','episode'],'parameters':{'type':'object','properties':{'revision':RULE_FIELDS['revision'],'mal_id':{'title':'此季已确认的MyAnimeList编号','type':'integer','minimum':1,'maximum':10000000,'default':1}},'required':['revision','mal_id'],'additionalProperties':False},'reason':'按所选季与人工确认的MAL编号只读查询AniSkip；不使用标题猜测匹配'},
 'subtitle_extract':{'title':'提取MKV内封中文字幕（精确宿主源）','feature_id':'subtitle_extract','cancellable':True,'timeout_seconds':900,'scopes':['episode'],'reason':'需显式VOD_WORKBENCH_MKV_ENABLED=1与精确只读宿主挂载；预览不读取媒体正文'},
 'skip_rule':{'title':'预览并应用片头片尾规则','feature_id':'skip','cancellable':True,'timeout_seconds':900,'scopes':['work','season','episode'],'parameters':{'type':'object','properties':RULE_FIELDS,'required':['revision','intro_start','intro_end','outro_duration'],'additionalProperties':False},'reason':'通过Intro Skipper受控API写入；默认关闭，规则带revision和持久intent'},
}

def capability(operation_id):
    flag='VOD_WORKBENCH_MKV_ENABLED' if operation_id=='subtitle_extract' else 'INTRO_SKIPPER_WRITE_ENABLED'
    return {'status':'available' if _enabled(flag) and (operation_id!='skip_aniskip' or _enabled('VOD_WORKBENCH_ANISKIP_ENABLED')) and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED else 'disabled'}

def _enabled(name):return config._value(name,'0')=='1'
def _file_snapshot(found):return {name:fingerprint(name) for name in associated(found)}
def _stat(path):
    info=path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):raise WorkbenchError('workbench_media_not_regular',409)
    return [info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns]

def _source(row):
    from quark_vod.integrations.hometheater import paths
    parsed=urlsplit(content(row['strm_path']).decode().strip());allowed=urlsplit(config.OPENLIST_PUBLIC)
    if (parsed.scheme,parsed.netloc)!=(allowed.scheme,allowed.netloc) or parsed.scheme not in ('http','https') or not parsed.path.startswith('/d/') or parsed.username or parsed.password or parsed.fragment:raise WorkbenchError('workbench_mkv_source_rejected',409)
    root=Path(paths.SOURCE_DIR).absolute();relative=unquote(parsed.path[3:]);path=root/relative
    if Path(relative).is_absolute() or '..' in Path(relative).parts:raise WorkbenchError('workbench_mkv_source_rejected',409)
    for item in (root,*[root.joinpath(*Path(relative).parts[:i]) for i in range(1,len(Path(relative).parts)+1)]):
        if item.is_symlink():raise WorkbenchError('workbench_mkv_source_rejected',409)
    if root.resolve()!=root or path.suffix.lower()!='.mkv':raise WorkbenchError('workbench_mkv_source_rejected',409)
    return path

def _rules_path():return Path(config.DATA_DIR)/'workbench-skip-rules.json'
def rules():
    path=_rules_path()
    if not path.exists():return {'revision':0,'rules':[]}
    if path.is_symlink() or path.stat().st_size>1024**2:raise WorkbenchError('workbench_skip_rules_unavailable',409)
    try:
        value=json.loads(path.read_text())
        if type(value.get('revision')) is not int or type(value.get('rules')) is not list:raise ValueError()
        return value
    except (ValueError,OSError):raise WorkbenchError('workbench_skip_rules_unavailable',409) from None

def _intent_path(key):return Path(config.DATA_DIR)/('workbench-skip-intent-'+key+'.json')
def _write_json(path,value):
    if path.is_symlink():raise WorkbenchError('workbench_symlink_rejected',409)
    fd,temporary=tempfile.mkstemp(prefix='.workbench-',dir=path.parent)
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'w') as stream:json.dump(value,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)

def assert_jellyfin2_target():
    from quark_vod.integrations.hometheater import skip_manager as manager
    if manager.JELLYFIN_API_BASE.rstrip('/')!=config.JELLYFIN2_API.rstrip('/'):
        raise WorkbenchError('workbench_jellyfin2_endpoint_mismatch',409)

def _skip_items(found,parameters):
    from quark_vod.integrations.hometheater import skip_manager as manager
    assert_jellyfin2_target()
    path=Path(config.JELLYFIN2_DB)
    if path.is_symlink() or not path.is_file():raise WorkbenchError('workbench_jellyfin_unconfigured',409)
    con=sqlite3.connect('file:'+quote(str(path),safe='/')+'?mode=ro',uri=True,timeout=2)
    try:
        result=[]
        for row in found:
            local=checked(row['strm_path']);relative=local.relative_to(Path(config.CINEMA2_DIR).absolute())
            container=str(Path(config.JELLYFIN_LIBRARY_ROOT)/relative)
            matches=con.execute('SELECT Id FROM BaseItems WHERE Path=?',(container,)).fetchall()
            if len(matches)!=1:raise WorkbenchError('workbench_skip_identity_conflict',409)
            item_id=str(matches[0][0])
            if not item_id or len(item_id)>128:raise WorkbenchError('workbench_skip_identity_conflict',409)
            info=manager._api('GET','/Items/'+quote(item_id,safe=''))
            if info.get('Path')!=container or info.get('ParentIndexNumber')!=row['season'] or info.get('IndexNumber')!=row['episode']:raise WorkbenchError('workbench_skip_identity_conflict',409)
            duration=info.get('RunTimeTicks')
            if type(duration) not in (int,float) or not math.isfinite(duration) or duration<=0:raise WorkbenchError('workbench_skip_duration_unknown',409)
            seconds=duration/10000000
            intro=[parameters['intro_start'],parameters['intro_end']] if parameters['intro_end']>parameters['intro_start'] else None
            outro=[seconds-parameters['outro_duration'],seconds] if parameters['outro_duration'] else None
            if (intro and intro[1]>=seconds) or (outro and outro[0]<0):raise WorkbenchError('workbench_skip_interval_invalid',409)
            segments=manager._segments(item_id)
            for kind,interval in (('Intro',intro),('Outro',outro)):
                if not interval:continue
                expected=[round(x*10000000) for x in interval]
                if any(s.get('Type')==kind and [s.get('StartTicks'),s.get('EndTicks')]!=expected for s in segments):raise WorkbenchError('workbench_skip_segment_conflict',409)
            result.append({'id':item_id,'intro':intro,'outro':outro,'segments':segments,'season':row['season'],'episode':row['episode'],'duration':duration})
        return result
    finally:con.close()

def prepare(operation_id,scope,parameters,found):
    if type(parameters) is not dict:raise WorkbenchError('workbench_invalid_parameters')
    if operation_id=='skip_aniskip':return _prepare_aniskip(scope,parameters,found)
    snapshot={'files':_file_snapshot(found)};warnings=[];changes=[]
    enabled=config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED
    if operation_id=='subtitle_extract':
        if parameters or len(found)!=1:raise WorkbenchError('workbench_extract_select_one_episode')
        if not _enabled('VOD_WORKBENCH_MKV_ENABLED'):
            warnings.append('需显式设置VOD_WORKBENCH_MKV_ENABLED=1并提供只读宿主源挂载');enabled=False
        else:
            source=_source(found[0]);snapshot['source']=str(source);snapshot['source_stat']=_stat(source)
            target=checked(Path(found[0]['strm_path']).with_suffix('.zh.default.srt'),missing=True)
            if target.exists():raise WorkbenchError('workbench_subtitle_already_exists',409)
            snapshot['files'][str(target)]=fingerprint(target);snapshot['target']=str(target)
            changes=[{'file':target.name,'action':'create','kind':'subtitle','changes':1}]
    elif operation_id=='skip_rule':
        if set(parameters)!=set(RULE_FIELDS) or type(parameters['revision']) is not int or parameters['revision']<0:raise WorkbenchError('workbench_invalid_parameters')
        for name in ('intro_start','intro_end','outro_duration'):
            value=parameters[name]
            if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=3600:raise WorkbenchError('workbench_invalid_parameters')
        if parameters['intro_end']<parameters['intro_start'] or any(row['episode']==0 for row in found):raise WorkbenchError('workbench_skip_episode_required')
        current=rules();snapshot['revision']=current['revision']
        if current['revision']!=parameters['revision']:raise WorkbenchError('workbench_revision_conflict',409)
        intent=_intent_path(scope['work_key'])
        if intent.exists() or intent.is_symlink():raise WorkbenchError('workbench_skip_unresolved_intent',409)
        if not _enabled('INTRO_SKIPPER_WRITE_ENABLED'):
            warnings.append('INTRO_SKIPPER_WRITE_ENABLED未开启，未请求外部插件');enabled=False;snapshot['items']=[]
        else:
            snapshot['items']=_skip_items(found,parameters)
            changes=[{'kind':'skip_segments','season':i['season'],'episode':i['episode'],'action':'apply','changes':int(i['intro'] is not None)+int(i['outro'] is not None)} for i in snapshot['items']]
    else:raise WorkbenchError('workbench_unknown_operation')
    if not config.VOD_MAINTENANCE_ENABLED:warnings.append('本地维护开关关闭')
    if not config.VOD_JELLYFIN_ENABLED:warnings.append('Jellyfin保护集成未启用')
    return {'snapshot':snapshot,'changes':changes,'executable':bool(enabled and changes),'warnings':warnings,'files_checked':len(snapshot['files'])}

def validate(operation_id,scope,parameters,found,snapshot):
    for name,expected in snapshot['files'].items():
        if fingerprint(name)!=expected:raise WorkbenchError('workbench_preview_changed',409)
    if _file_snapshot(found)!={key:value for key,value in snapshot['files'].items() if not value.get('missing')}:raise WorkbenchError('workbench_preview_changed',409)
    if operation_id=='subtitle_extract':
        if not _enabled('VOD_WORKBENCH_MKV_ENABLED') or 'source' not in snapshot:raise WorkbenchError('workbench_extract_disabled',409)
        source=_source(found[0])
        if str(source)!=snapshot['source'] or _stat(source)!=snapshot['source_stat']:raise WorkbenchError('workbench_preview_changed',409)
    else:
        if not _enabled('INTRO_SKIPPER_WRITE_ENABLED'):raise WorkbenchError('workbench_skip_disabled',409)
        if rules()['revision']!=snapshot['revision'] or _intent_path(scope['work_key']).exists():raise WorkbenchError('workbench_revision_conflict',409)
        actual=_skip_items(found,_zero_rule(parameters['revision']) if operation_id=='skip_aniskip' else parameters)
        if operation_id=='skip_aniskip':
            if not _enabled('VOD_WORKBENCH_ANISKIP_ENABLED'):raise WorkbenchError('workbench_aniskip_disabled',409)
            for item,expected in zip(actual,snapshot['items']):item.update(intro=expected['intro'],outro=expected['outro'])
        if actual!=snapshot['items']:raise WorkbenchError('workbench_preview_changed',409)

def execute(operation_id,scope,parameters,found,snapshot,*,emit,cancelled):
    from quark_vod.application.library.workbench_operations import _protected
    with maintenance_window(),file_lock('workbench:'+scope['work_key']),file_lock('workbench-skip-rules' if operation_id in ('skip_rule','skip_aniskip') else 'workbench-mkv'):
        validate(operation_id,scope,parameters,found,snapshot);_protected(found)
        if cancelled():return {'status':'cancelled','changed':0}
        if operation_id in ('skip_rule','skip_aniskip'):
            from quark_vod.integrations.hometheater import skip_manager as manager
            intent=_intent_path(scope['work_key']);done=0
            _write_json(intent,{'status':'submitting','work_key':scope['work_key'],'revision':snapshot['revision'],'scope':scope,'parameters':parameters,'items':snapshot['items']})
            try:
                for item in snapshot['items']:
                    if cancelled():return {'status':'partial','changed':done,'reason':'取消请求到达；已有插件写入，请核对持久intent后处理'}
                    manager.write_episode_timestamps(item['id'],item['intro'],item['outro'],provider='WorkbenchRules')
                    done+=1;emit({'stage':'write','count':done,'total':len(snapshot['items']),'message':'已核验并保存一集跳过片段'})
                current=rules();current['revision']+=1
                current['rules']=[row for row in current['rules'] if row.get('scope')!=scope]+[{'scope':scope,'parameters':parameters}]
                _write_json(_rules_path(),current);intent.unlink()
                return {'status':'complete','changed':done,'revision':current['revision']}
            except Exception:
                _write_json(intent,{'status':'unknown','work_key':scope['work_key'],'revision':snapshot['revision'],'completed':done,'scope':scope,'parameters':parameters,'items':snapshot['items']})
                return {'status':'unknown','changed':done,'reason':'插件写入结果未完全核验；持久intent阻止盲目重试'}
        from quark_vod.integrations.hometheater import mkv_sub_extractor as engine
        from quark_vod.integrations.hometheater.host_atomic import atomic_write_text
        source=Path(snapshot['source']);source_stat=snapshot['source_stat'];target=Path(snapshot['target'])
        with tempfile.TemporaryDirectory(prefix='workbench-mkv-',dir=config.DATA_DIR) as temporary:
            # Existing engine owns EBML/Cues and subtitle parsing. Never execute
            # the generated curl config; read bounded exact ranges from the mount.
            with _bounded_parser_source(engine,source),redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):count=engine.prepare_cues(found[0]['strm_path'],temporary)
            if not count or count>20000:raise WorkbenchError('workbench_mkv_cues_unavailable',409)
            metadata=json.loads((Path(temporary)/'meta.json').read_text())
            total_read=0
            descriptor=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
            with os.fdopen(descriptor,'rb') as stream:
                for index,(_,cluster,relative,_) in enumerate(metadata['cues']):
                    if cancelled():return {'status':'cancelled','changed':0}
                    if _stat(source)!=source_stat:raise WorkbenchError('workbench_preview_changed',409)
                    offset=metadata['seg_start']+cluster+relative
                    if type(offset) is not int or offset<0 or offset>=source_stat[2]:raise WorkbenchError('workbench_mkv_cues_invalid',409)
                    chunk=_complete_block(stream,offset,source_stat[2])
                    total_read+=len(chunk)
                    if total_read>64*1024**2:raise WorkbenchError('workbench_mkv_total_limit',409)
                    (Path(temporary)/f'{index:05d}.bin').write_bytes(chunk)
                    if index%100==0:emit({'stage':'extract','count':index,'total':count,'progress':index/count,'message':'正在读取精确字幕索引范围'})
            output=Path(temporary)/'result.srt'
            with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):engine.assemble_subtitles(temporary,str(output))
            if not output.is_file() or not 0<output.stat().st_size<=8*1024**2:raise WorkbenchError('workbench_mkv_no_subtitle',409)
            validate(operation_id,scope,parameters,found,snapshot)
            if cancelled():return {'status':'cancelled','changed':0}
            atomic_write_text(str(target),output.read_text())
            return {'status':'complete','changed':1,'count':count}


def intent_status():
    result=[]
    for path in sorted(Path(config.DATA_DIR).glob('workbench-skip-intent-*.json')):
        if len(result)>=256:break
        if path.is_symlink() or path.stat().st_size>1024**2:continue
        try:
            value=json.loads(path.read_text())
            result.append({key:value[key] for key in ('status','work_key','revision','completed') if key in value})
        except (ValueError,OSError):continue
    return result

def reconcile_intent(work_key,revision):
    assert_jellyfin2_target()
    from quark_vod.application.library.workbench_library import resolve
    from quark_vod.integrations.hometheater import skip_manager as manager
    resolve(work_key)
    if type(revision) is not int or revision<0:raise WorkbenchError('workbench_invalid_parameters')
    with file_lock('workbench-skip-rules'),file_lock('workbench:'+work_key):
        current=rules()
        if current['revision']!=revision:raise WorkbenchError('workbench_revision_conflict',409)
        path=_intent_path(work_key)
        if path.is_symlink() or not path.is_file() or path.stat().st_size>1024**2:raise WorkbenchError('workbench_skip_intent_unavailable',409)
        value=json.loads(path.read_text())
        for item in value['items']:
            segments=manager._segments(item['id'])
            for kind,interval in (('Intro',item['intro']),('Outro',item['outro'])):
                if interval and not any(row.get('Type')==kind and [row.get('StartTicks'),row.get('EndTicks')]==[round(t*10000000) for t in interval] for row in segments):raise WorkbenchError('workbench_skip_still_unconfirmed',409)
        # Only a fully projected previous write can be acknowledged; never send
        # a second plugin write or erase an ambiguous/partially applied intent.
        current['revision']+=1
        current['rules']=[row for row in current['rules'] if row.get('scope')!=value['scope']]+[{'scope':value['scope'],'parameters':value['parameters']}]
        _write_json(_rules_path(),current);path.unlink()
        return {'status':'complete','revision':current['revision'],'work_key':work_key}


def _zero_rule(revision):return {'revision':revision,'intro_start':0,'intro_end':0,'outro_duration':0}

def _fetch_aniskip(mal_id,episode):
    # Fixed public authority and bounded response, no caller-provided URL.
    url=f'https://api.aniskip.com/v2/skip-times/{mal_id}/{episode}?types=op&types=ed&episodeLength=0'
    request=urllib.request.Request(url,headers={'User-Agent':'QuarkVOD-Workbench','Accept':'application/json'})
    with urllib.request.urlopen(request,timeout=10) as response:
        data=response.read(1024**2+1)
    if len(data)>1024**2:raise WorkbenchError('workbench_aniskip_response_limit',409)
    value=json.loads(data)
    if type(value) is not dict or value.get('found') is not True or type(value.get('results')) is not list:raise WorkbenchError('workbench_aniskip_not_found',409)
    intervals={}
    for row in value['results']:
        kind=row.get('skipType')
        if kind not in ('op','ed'):continue
        interval=row.get('interval',{});start=interval.get('startTime');end=interval.get('endTime')
        if kind in intervals or any(type(t) not in (int,float) or not math.isfinite(t) for t in (start,end)) or start<0 or end<=start:raise WorkbenchError('workbench_aniskip_invalid',409)
        intervals[kind]=[start,end]
    if not intervals:raise WorkbenchError('workbench_aniskip_not_found',409)
    return intervals

def _prepare_aniskip(scope,parameters,found):
    if set(parameters)!={'revision','mal_id'} or type(parameters['mal_id']) is not int or not 1<=parameters['mal_id']<=10000000 or type(parameters['revision']) is not int or parameters['revision']<0:raise WorkbenchError('workbench_invalid_parameters')
    if 'season' not in scope or len({row['season'] for row in found})!=1 or len(found)>50:raise WorkbenchError('workbench_aniskip_select_one_season')
    if not _enabled('VOD_WORKBENCH_ANISKIP_ENABLED'):
        return {'snapshot':{},'changes':[],'executable':False,'warnings':['需显式VOD_WORKBENCH_ANISKIP_ENABLED=1，未查询外部AniSkip；MAL编号须人工确认对应所选季'],'files_checked':0}
    prepared=prepare('skip_rule',scope,_zero_rule(parameters['revision']),found)
    if not prepared['snapshot'].get('items'):return prepared
    changes=[]
    for item in prepared['snapshot']['items']:
        intervals=_fetch_aniskip(parameters['mal_id'],item['episode'])
        item['intro']=intervals.get('op');item['outro']=intervals.get('ed')
        for kind,interval in (('Intro',item['intro']),('Outro',item['outro'])):
            if not interval:continue
            if interval[1]>item['duration']/10000000:raise WorkbenchError('workbench_aniskip_duration_conflict',409)
            expected=[round(t*10000000) for t in interval]
            if any(row.get('Type')==kind and [row.get('StartTicks'),row.get('EndTicks')]!=expected for row in item['segments']):raise WorkbenchError('workbench_skip_segment_conflict',409)
        changes.append({'kind':'skip_segments','action':'apply','season':item['season'],'episode':item['episode'],'intro':item['intro'],'outro':item['outro'],'provider':'AniSkip','mal_id':parameters['mal_id']})
    prepared['changes']=changes;prepared['executable']=bool(changes and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED)
    prepared['warnings'].append('MAL编号由管理员确认；预览冻结AniSkip片段，执行不重新猜测标题或媒体身份')
    return prepared


MAX_ELEMENT=1024*1024

class _BoundedReader:
    def __init__(self,stream,size):self.stream=stream;self.size=size;self.read_bytes=0;self.calls=0
    def __enter__(self):return self
    def __exit__(self,*args):self.stream.close()
    def tell(self):return self.stream.tell()
    def seek(self,offset,whence=0):
        self.calls+=1
        if self.calls>200000:raise WorkbenchError('workbench_mkv_parse_limit',409)
        position=offset if whence==0 else self.tell()+offset if whence==1 else self.size+offset if whence==2 else -1
        if type(position) is not int or not 0<=position<=self.size:raise WorkbenchError('workbench_mkv_element_bounds',409)
        return self.stream.seek(position)
    def read(self,size=-1):
        self.calls+=1
        if type(size) is not int or size<0 or size>MAX_ELEMENT or self.calls>200000 or self.read_bytes+size>32*1024**2 or self.tell()+size>self.size:raise WorkbenchError('workbench_mkv_element_limit',409)
        data=self.stream.read(size);self.read_bytes+=len(data)
        if len(data)!=size:raise WorkbenchError('workbench_mkv_truncated',409)
        return data

@contextmanager
def _bounded_parser_source(engine,source):
    previous=engine.__dict__.get('open');present='open' in engine.__dict__
    def safe_open(filename,mode='r',*args,**kwargs):
        if 'b' in mode and 'r' in mode:
            if Path(filename)!=source:raise WorkbenchError('workbench_mkv_source_rejected',409)
            fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
            stream=os.fdopen(fd,'rb');info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):stream.close();raise WorkbenchError('workbench_media_not_regular',409)
            return _BoundedReader(stream,info.st_size)
        return builtins.open(filename,mode,*args,**kwargs)
    engine.open=safe_open
    try:yield
    finally:
        if present:engine.open=previous
        else:del engine.open

def _element_header(stream):
    first=stream.read(1)
    if len(first)!=1 or first[0]==0:raise WorkbenchError('workbench_mkv_truncated',409)
    length=1;mask=0x80
    while not first[0]&mask:mask>>=1;length+=1
    if length>4:raise WorkbenchError('workbench_mkv_element_invalid',409)
    ident=first+stream.read(length-1)
    if len(ident)!=length:raise WorkbenchError('workbench_mkv_truncated',409)
    first=stream.read(1)
    if len(first)!=1 or first[0]==0:raise WorkbenchError('workbench_mkv_truncated',409)
    length=1;mask=0x80
    while not first[0]&mask:mask>>=1;length+=1
    if length>8:raise WorkbenchError('workbench_mkv_element_invalid',409)
    encoded=first+stream.read(length-1)
    if len(encoded)!=length:raise WorkbenchError('workbench_mkv_truncated',409)
    size=int.from_bytes(encoded,'big')&((1<<(7*length))-1)
    if size==(1<<(7*length))-1 or size>MAX_ELEMENT:raise WorkbenchError('workbench_mkv_element_limit',409)
    return int.from_bytes(ident,'big'),size,ident+encoded

def _complete_block(stream,offset,total):
    stream.seek(offset);identifier,size,header=_element_header(stream)
    if stream.tell()+size>total:raise WorkbenchError('workbench_mkv_truncated',409)
    data=stream.read(size)
    if len(data)!=size:raise WorkbenchError('workbench_mkv_truncated',409)
    if identifier==0xa1:block=header+data;payload=data;duration=b''
    elif identifier==0xa0:
        group=io.BytesIO(data);block=None;duration=b'';payload=b''
        while group.tell()<len(data):
            kind,length,head=_element_header(group)
            if group.tell()+length>len(data):raise WorkbenchError('workbench_mkv_truncated',409)
            body=group.read(length)
            if kind==0xa1:
                if block is not None:raise WorkbenchError('workbench_mkv_block_invalid',409)
                block=head+body;payload=body
            elif kind==0x9b:
                if length>8:raise WorkbenchError('workbench_mkv_block_invalid',409)
                duration=head+body
        if block is None:raise WorkbenchError('workbench_mkv_block_invalid',409)
    else:raise WorkbenchError('workbench_mkv_block_unsupported',409)
    track=io.BytesIO(payload)
    from quark_vod.integrations.hometheater.mkv_sub_extractor import read_vint
    number,_=read_vint(track)
    if number is None or len(track.read(2))!=2:raise WorkbenchError('workbench_mkv_block_invalid',409)
    flags=track.read(1)
    if not flags or flags[0]&6:raise WorkbenchError('workbench_mkv_lacing_unsupported',409)
    # Pass a verified complete Block and optional duration to the authority's
    # assembler. No search/truncated-prefix heuristic chooses payload bytes.
    return block+duration
