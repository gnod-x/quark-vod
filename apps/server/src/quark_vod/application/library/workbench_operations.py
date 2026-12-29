"""Fixed workbench operations with immutable previews and cooperative cancellation."""
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import importlib
import os
from pathlib import Path
import re
import secrets
import stat
import time
import xml.etree.ElementTree as ET
from quark_vod.domain.transfer_state import pending_save
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.database.coordination import maintenance_window, file_lock, Busy
from quark_vod.application.library.workbench_library import WorkbenchError, selection, associated, checked, content, fingerprint, diagnostics, metadata

SPECS={
 'work_audit':{'title':'元数据、字幕、图片与播放保护检查','cancellable':True,'timeout_seconds':300},
 'nfo_identity':{'title':'校准现有NFO季集身份','cancellable':True,'timeout_seconds':300},
 'subtitle_clean':{'title':'清理字幕明确导流广告（不调用AI）','cancellable':True,'timeout_seconds':300},
 'subtitle_convert':{'title':'ASS/SSA转换为SRT侧车','cancellable':True,'timeout_seconds':300},
}

EXTENSION_MODULES = (
    "quark_vod.application.library.workbench_calendar",
    "quark_vod.application.library.workbench_media",
    "quark_vod.application.library.workbench_metadata",
    "quark_vod.application.library.workbench_people_images",
    "quark_vod.application.library.workbench_legacy",
)

def extensions():
    result=[]
    for name in EXTENSION_MODULES:
        try:result.append(importlib.import_module(name))
        except ModuleNotFoundError as exc:
            if exc.name!=name:raise
    return result

def all_specs():
    result={key:dict(value,status='available' if key=='work_audit' or config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED else 'disabled',reason='' if key=='work_audit' else '执行需启用维护与Jellyfin保护，并核验会话/收藏/未完播/保存intent') for key,value in SPECS.items()}
    for module in extensions():
        for key,value in module.SPECS.items():
            if key in result:raise RuntimeError('duplicate operation')
            result[key]=dict(value,**(module.capability(key) if hasattr(module,'capability') else {}))
    return result

def extension(operation_id):
    return next((module for module in extensions() if operation_id in module.SPECS),None)

def operation_spec(operation_id):
    specs=all_specs()
    if operation_id not in specs:raise WorkbenchError('workbench_unknown_operation')
    return dict(specs[operation_id])

def _found(operation_id,scope):
    spec=operation_spec(operation_id)
    if spec.get('scopes')==['global']:
        if scope!={'kind':'global'}:raise WorkbenchError('workbench_invalid_scope')
        return []
    return selection(scope)

def _srt_time(value):
    match=re.fullmatch(r'(\d+):(\d{2}):(\d{2})[.](\d{1,2})',value.strip())
    if not match:raise WorkbenchError('workbench_subtitle_invalid',409)
    h,m,s,cs=match.groups()
    if int(m)>59 or int(s)>59:raise WorkbenchError('workbench_subtitle_invalid',409)
    return f'{int(h):02d}:{m}:{s},{int(cs.ljust(2,"0"))*10:03d}'

def convert_ass(text):
    events=False;fields=[];cues=[]
    for line in text.splitlines():
        stripped=line.strip()
        if stripped.startswith('['):events=stripped.lower()=='[events]'
        elif events and stripped.lower().startswith('format:'):fields=[x.strip().lower() for x in stripped.split(':',1)[1].split(',')]
        elif events and stripped.lower().startswith('dialogue:'):
            if not fields or fields[-1]!='text' or not all(x in fields for x in ('start','end')):raise WorkbenchError('workbench_subtitle_invalid',409)
            parts=stripped.split(':',1)[1].split(',',len(fields)-1)
            if len(parts)!=len(fields):raise WorkbenchError('workbench_subtitle_invalid',409)
            row=dict(zip(fields,parts))
            # Drawing-mode dialogue cannot be faithfully converted to text.
            if re.search(r'\\p[1-9]',row['text']):continue
            dialogue=re.sub(r'\{[^}]*\}','',row['text']).replace(r'\N','\n').replace(r'\n','\n').replace(r'\h',' ')
            if dialogue.strip():cues.append(f'{len(cues)+1}\n{_srt_time(row["start"])} --> {_srt_time(row["end"])}\n{dialogue}\n')
    if not cues:raise WorkbenchError('workbench_subtitle_empty',409)
    return '\n'.join(cues)+'\n'

def clean_subtitle(text,suffix):
    # Reuse the authority's exact high-confidence rules, never its AI path.
    from quark_vod.integrations.hometheater.subtitle_ad_cleaner import DEFINITE_AD_PATTERNS
    patterns=[re.compile(p) for p in DEFINITE_AD_PATTERNS]
    lines=text.splitlines(keepends=True);changed=0;in_cue=False;events=False;fields=[]
    for i,line in enumerate(lines):
        stripped=line.strip();dialogue=None;prefix=''
        if suffix in ('.ass','.ssa'):
            if stripped.startswith('['):events=stripped.lower()=='[events]'
            elif events and stripped.lower().startswith('format:'):fields=[x.strip().lower() for x in stripped.split(':',1)[1].split(',')]
            elif events and stripped.lower().startswith('dialogue:') and fields and fields[-1]=='text':
                parts=line.rstrip('\r\n').split(':',1)[1].split(',',len(fields)-1)
                if len(parts)==len(fields):dialogue=parts[-1];prefix=line.rstrip('\r\n')[:-len(dialogue)] if dialogue else line.rstrip('\r\n')
        else:
            if not stripped:in_cue=False
            elif re.match(r'^\s*(?:\d+:)?\d{2}:\d{2}[,.]\d{3}\s+-->\s+',line):in_cue=True
            elif in_cue:dialogue=stripped
        if dialogue and any(p.search(dialogue) for p in patterns):
            ending='\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''
            lines[i]=prefix+('\u200b' if not prefix else '')+ending;changed+=1
    return ''.join(lines),changed

def _plans(operation_id,scope,parameters):
    module=extension(operation_id)
    if module:
        found=_found(operation_id,scope)
        value=module.prepare(operation_id,scope,parameters,found)
        return found,[],{'_extension':value}
    operation_spec(operation_id)
    if parameters!={}:raise WorkbenchError('workbench_invalid_parameters')
    found=selection(scope);files=associated(found);plans=[]
    initial={name:fingerprint(name) for name in files}
    for name,(kind,row) in sorted(files.items()):
        path=Path(name);data=None;count=0;target=path;diff=[]
        if operation_id=='nfo_identity' and kind=='nfo':
            try:tree=ET.fromstring(content(path),parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
            except ET.ParseError:raise WorkbenchError('workbench_nfo_invalid',409) from None
            expected={'season':str(row['season']),'episode':str(row['episode'])} if row['episode'] else {}
            expected_root='episodedetails' if row['episode'] else 'movie'
            if tree.tag!=expected_root:raise WorkbenchError('workbench_nfo_identity_conflict',409)
            for tag,value in expected.items():
                nodes=tree.findall(tag)
                if len(nodes)>1:raise WorkbenchError('workbench_nfo_identity_conflict',409)
                node=nodes[0] if nodes else ET.SubElement(tree,tag)
                if node.text!=value:
                    diff.append({'field':tag,'before':node.text if node.text is None or node.text.isdecimal() and len(node.text)<16 else '[invalid]','after':value})
                    node.text=value;count+=1
            if count:data=ET.tostring(tree,encoding='unicode')+'\n'
        elif operation_id=='subtitle_clean' and kind=='subtitle':
            try:text=content(path).decode('utf-8-sig')
            except UnicodeError:raise WorkbenchError('workbench_subtitle_encoding',409) from None
            data,count=clean_subtitle(text,path.suffix.lower())
            from quark_vod.application.automation.automation_events import clean
            diff=[{'line':index+1,'before':clean(before),'action':'blank_ad_dialogue'} for index,(before,after) in enumerate(zip(text.splitlines(),data.splitlines())) if before!=after][:200]
        elif operation_id=='subtitle_convert' and kind=='subtitle' and path.suffix.lower() in ('.ass','.ssa'):
            target=checked(path.with_suffix('.srt'),missing=True)
            if target.exists():continue
            try:data=convert_ass(content(path).decode('utf-8-sig'))
            except UnicodeError:raise WorkbenchError('workbench_subtitle_encoding',409) from None
            count=1
        if data is not None and count:
            plans.append({'source':str(path),'target':str(target),'text':data,'count':count,'kind':kind,'diff':diff})
    frozen={str(checked(name)):fingerprint(name) for name in files}
    if frozen!=initial or set(associated(found))!=set(files):raise WorkbenchError('workbench_preview_changed',409)
    for plan in plans:
        if plan['source']!=plan['target'] and Path(plan['target']).exists():raise WorkbenchError('workbench_preview_changed',409)
        frozen[plan['target']]=fingerprint(plan['target'])
    return found,plans,frozen

_PREVIEW_BYTES = 4 * 1024**2
_PREVIEW_NAME = re.compile(r"[0-9a-f]{48}\.json")


def _preview_root():
    return Path(config.DATA_DIR) / "workbench-previews"


def _check_permissions(directory):
    if stat.S_IMODE(os.fstat(directory).st_mode) & 0o077:
        raise WorkbenchError("workbench_preview_permissions", 503)


def _read_preview(directory, name):
    record = private.read_json(directory, name, _PREVIEW_BYTES)
    if record is None:
        return None
    if (set(record) != {"version", "operation_id", "scope", "parameters", "files", "expires"}
            or type(record["version"]) is not int or record["version"] != 1
            or type(record["expires"]) is not int or not isinstance(record["operation_id"], str)
            or any(not isinstance(record[key], dict) for key in ("scope", "parameters", "files"))):
        raise private.StateError()
    return record


def _prune_previews(directory, now):
    count = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if not _PREVIEW_NAME.fullmatch(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if now - info.st_mtime > 3600:
                    record = _read_preview(directory, entry.name)
                    if record and record["expires"] < now:
                        private.remove(directory, entry.name, expected=info)
                        continue
            except OSError:
                pass  # Preserve unknown entries and count them toward capacity.
            count += 1
            if count >= 256:
                raise WorkbenchError("workbench_preview_limit", 429)


def _private_store(record):
    try:
        with private.locked(_preview_root(), ".previews.lock", owned=True) as directory:
            _check_permissions(directory)
            _prune_previews(directory, time.time())
            ident = secrets.token_hex(24)
            private.write_json(directory, ident + ".json", record, _PREVIEW_BYTES, create_only=True)
            return ident
    except private.TooLarge:
        raise WorkbenchError("workbench_preview_limit", 413) from None
    except private.StateError:
        raise WorkbenchError("workbench_preview_unavailable", 503) from None


def preview(operation_id,scope,parameters):
    found,plans,frozen=_plans(operation_id,scope,parameters)
    ext=frozen.get('_extension')
    warnings=list(ext.get('warnings',[])) if ext else []
    if operation_id=='subtitle_convert':warnings.append('SRT保留时间轴与文本，ASS样式和矢量绘图不会进入转换结果')
    if operation_id!='work_audit' and operation_spec(operation_id).get('requires_maintenance',True) and not config.VOD_MAINTENANCE_ENABLED:warnings.append('维护写入开关关闭；执行时将拒绝，预览不改变开关')
    record={'version':1,'operation_id':operation_id,'scope':scope,'parameters':parameters,'files':frozen,'expires':int(time.time())+900}
    token=_private_store(record)
    return {'preview_id':token,'operation_id':operation_id,'scope':scope,'summary':{'work':metadata(found) if found else None,'files_checked':len(frozen) if not ext else ext.get('files_checked',0),'files_changed':len(plans) if not ext else len(ext.get('changes',[])),'diagnostics':diagnostics(found) if found else {}},'changes':ext.get('changes',[]) if ext else [{'file':Path(p['target']).name,'kind':p['kind'],'changes':p['count'],'diff':p['diff'],'diff_truncated':p['kind']=='subtitle' and bool(p['diff']) and p['count']>len(p['diff']),'action':'update' if p['source']==p['target'] else 'create'} for p in plans],'warnings':warnings,'executable':ext.get('executable',False) if ext else operation_id=='work_audit' or bool(plans) and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED,'expires_at':datetime.fromtimestamp(record['expires'],timezone.utc).isoformat()}

def load_preview(token):
    if not isinstance(token,str) or not re.fullmatch('[0-9a-f]{48}',token):raise WorkbenchError('workbench_invalid_preview')
    try:
        with private.directory(_preview_root(), owned=True) as directory:
            if directory is None:
                raise WorkbenchError("workbench_preview_not_found", 404)
            _check_permissions(directory)
            record = _read_preview(directory, token + ".json")
    except private.StateError:
        raise WorkbenchError("workbench_preview_unavailable", 409) from None
    if record is None:
        raise WorkbenchError("workbench_preview_not_found", 404)
    if record["expires"] < time.time():
        raise WorkbenchError("workbench_preview_expired", 409)
    return record


def validate_frozen(record):
    module=extension(record['operation_id'])
    if module:
        found=_found(record['operation_id'],record['scope'])
        module.validate(record['operation_id'],record['scope'],record['parameters'],found,record['files']['_extension']['snapshot'])
        return found,[]
    for name,expected in record['files'].items():
        if fingerprint(name)!=expected:raise WorkbenchError('workbench_preview_changed',409)
    found,plans,current=_plans(record['operation_id'],record['scope'],record['parameters'])
    if current!=record['files']:raise WorkbenchError('workbench_preview_changed',409)
    return found,plans

def queued_payload(token):
    record=load_preview(token);validate_frozen(record)
    if extension(record['operation_id']) and not record['files']['_extension'].get('executable'):raise WorkbenchError('workbench_operation_disabled',409)
    if record['operation_id']!='work_audit' and operation_spec(record['operation_id']).get('requires_maintenance',True) and not (config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED):raise WorkbenchError('workbench_maintenance_disabled',409)
    return record['operation_id'],record['scope'],{'_preview_id':token}

def _protected(found):
    from quark_vod.infrastructure.library.protection import get_protected_titles, title_protected
    from quark_vod.application.library.workbench_library import readonly

    with closing(readonly()) as con:
        for row in found:
            registrations = con.execute("""
                SELECT status,save_started_at,save_target,save_task_id,save_file_fid
                FROM transfers WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?
            """, (row["cat"], row["title"], row["season"], row["episode"], row["variant"]))
            if any(item["status"] == "searching" or pending_save(item)
                   or item["save_target"] is not None or item["save_task_id"] is not None
                   for item in registrations):
                raise Busy('该作品存在未决保存意图，暂缓维护')
    protected = get_protected_titles()
    if any(title_protected(row["title"], protected, row["cat"]) for row in found):
        raise Busy('该作品受到收藏、置顶或未完播保护')

def execute_operation(operation_id, scope, parameters, *, emit, cancelled, load_night=None):
    operation_spec(operation_id)
    if type(parameters) is not dict or set(parameters)!={'_preview_id'}:raise WorkbenchError('workbench_invalid_frozen_payload')
    record=load_preview(parameters['_preview_id'])
    if record['operation_id']!=operation_id or record['scope']!=scope:raise WorkbenchError('workbench_preview_conflict',409)
    module=extension(operation_id)
    if module:
        found,_=validate_frozen(record)
        options = {"emit": emit, "cancelled": cancelled}
        if module.__name__ == "quark_vod.application.library.workbench_media":
            options["check_protected"] = _protected
        elif module.__name__ == "quark_vod.application.library.workbench_legacy":
            options["load_night"] = load_night
        return module.execute(
            operation_id, scope, record["parameters"], found,
            record["files"]["_extension"]["snapshot"], **options,
        )
    emit({'stage':'verify','message':'重新核验作品身份与预览文件快照'})
    writing=operation_id!='work_audit'
    completed=0
    with maintenance_window() if writing else nullcontext():
        with file_lock('workbench:'+scope['work_key']):
            found,plans=validate_frozen(record)
            if writing:_protected(found)
            if cancelled():return {'status':'cancelled','changed':0}
            if not writing:
                report=diagnostics(found)
                result={'status':'complete','diagnostics':report,'count':len(record['files']),'result':{'checks':[{'name':str(key),'count':value} for key,value in report['counts'].items()]+[{'name':'missing_nfo','count':report['missing_nfo']}]}}
                emit({'stage':'complete','progress':1,'message':'作品检查完成'})
                return result
            from quark_vod.integrations.hometheater.host_atomic import atomic_write_text
            for index,plan in enumerate(plans):
                if cancelled():return {'status':'cancelled','changed':completed,'total':len(plans)}
                # Re-check *all* frozen files before each atomic commit. Own earlier
                # writes are reflected in this invocation's snapshot only.
                for name,expected in record['files'].items():
                    if fingerprint(name)!=expected:raise WorkbenchError('workbench_preview_changed',409)
                checked(plan['target'],missing=True)
                atomic_write_text(plan['target'],plan['text'])
                record['files'][plan['target']]=fingerprint(plan['target'])
                completed+=1
                emit({'stage':'write','count':completed,'progress':(index+1)/max(len(plans),1),'message':'已原子保存一个本地元数据文件'})
            return {'status':'complete','changed':completed,'total':len(plans)}
