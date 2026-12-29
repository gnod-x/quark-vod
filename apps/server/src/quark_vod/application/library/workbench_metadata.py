"""Frozen, opt-in orphan library-image cleanup using existing fail-closed reference audit."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from urllib.parse import quote
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.library import metadata_cleanup
from quark_vod.infrastructure.database.coordination import maintenance_window, file_lock
from quark_vod.application.library.workbench_library import WorkbenchError

SPECS={'metadata_orphan_cleanup':{'title':'预览并清理孤儿海报/剧照','feature_id':'metadata_cleanup','group':'storage','scopes':['global'],'cancellable':True,'timeout_seconds':900,'reason':'仅处理显式映射metadata/library；People外部引用须明确映射，扫描必须完成且空闲'}}

def _enabled():return config._value('VOD_WORKBENCH_METADATA_CLEANUP_ENABLED','0')=='1'
def capability(operation_id):return {'status':'available' if _enabled() and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED else 'disabled'}

def _root():
    raw=config.JELLYFIN_METADATA_LIBRARY_DIR
    if not raw or not config.JELLYFIN_METADATA_LIBRARY_PREFIX:raise WorkbenchError('workbench_metadata_unconfigured',409)
    path=Path(raw).absolute()
    if not path.is_dir() or path.resolve()!=path or str(path)=='/':raise WorkbenchError('workbench_metadata_root_rejected',409)
    return path

def _scan_state():
    from quark_vod.application.library.workbench_media import assert_jellyfin2_target
    assert_jellyfin2_target()
    from quark_vod.integrations.hometheater.skip_manager import _api
    tasks=_api('GET','/ScheduledTasks')
    if not isinstance(tasks,list):raise WorkbenchError('workbench_scan_state_unknown',409)
    matches=[task for task in tasks if isinstance(task,dict) and task.get('Key')=='RefreshLibrary']
    if len(matches)!=1:raise WorkbenchError('workbench_scan_state_unknown',409)
    task=matches[0]
    result=task.get('LastExecutionResult')
    if task.get('State')!='Idle' or type(result) is not dict or result.get('Status')!='Completed' or not result.get('EndTimeUtc'):raise WorkbenchError('workbench_scan_not_completed_idle',409)
    return {'id':task.get('Id'),'state':'Idle','status':'Completed','completed':result['EndTimeUtc']}

def _connection():
    path=Path(config.JELLYFIN2_DB)
    if path.is_symlink() or not path.is_file():raise WorkbenchError('workbench_jellyfin_unconfigured',409)
    return sqlite3.connect('file:'+quote(str(path.absolute()),safe='/')+'?mode=ro',uri=True,timeout=2)

def _references(root):
    con=_connection()
    try:return metadata_cleanup._metadata_references(con,str(root))
    finally:con.close()

def _digest(references):return hashlib.sha256(json.dumps(sorted(references),ensure_ascii=False).encode()).hexdigest()

def _snapshot(path,root):
    path=Path(path)
    try:relative=path.relative_to(root)
    except ValueError:raise WorkbenchError('workbench_metadata_escape',409) from None
    for item in (root,*[root.joinpath(*relative.parts[:n]) for n in range(1,len(relative.parts)+1)]):
        if item.is_symlink():raise WorkbenchError('workbench_metadata_symlink',409)
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size>32*1024**2:raise WorkbenchError('workbench_metadata_file_limit',409)
        digest=hashlib.sha256()
        while True:
            chunk=stream.read(65536)
            if not chunk:break
            digest.update(chunk)
        after=os.fstat(stream.fileno())
        if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise WorkbenchError('workbench_metadata_changed',409)
    attrs={name:hashlib.sha256(os.getxattr(path,name,follow_symlinks=False)).hexdigest() for name in os.listxattr(path,follow_symlinks=False)}
    return {'identity':[before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns,before.st_mode,before.st_uid,before.st_gid],'sha256':digest.hexdigest(),'attrs':attrs}

def _audit():
    root=_root();state=_scan_state()
    try:
        # The authority also verifies explicit People/non-library roots, the
        # complete >=100 reference sample, missing files and unsafe tree entries.
        candidates=metadata_cleanup._plan_orphan_metadata(str(root))
        references=_references(root)
    except metadata_cleanup.MetadataCleanupError as exc:raise WorkbenchError('workbench_metadata_'+exc.code,409) from exc
    if len(candidates)>10000 or sum(size for _,size in candidates)>1024**3:raise WorkbenchError('workbench_metadata_plan_limit',409)
    return root,state,references,{name:_snapshot(name,root) for name,_ in candidates}

def prepare(operation_id,scope,parameters,found):
    if parameters!={} or scope!={'kind':'global'}:raise WorkbenchError('workbench_invalid_parameters')
    warnings=[]
    if not _enabled():
        return {'snapshot':{},'changes':[],'executable':False,'warnings':['需显式VOD_WORKBENCH_METADATA_CLEANUP_ENABLED=1；未扫描或删除元数据目录'],'files_checked':0}
    root,state,references,candidates=_audit()
    enabled=config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED
    if not enabled:warnings.append('维护或Jellyfin保护开关关闭')
    return {'snapshot':{'root':str(root),'scan':state,'references':_digest(references),'candidates':candidates,'external_roots':config.JELLYFIN_METADATA_EXTERNAL_ROOTS,'prefix':config.JELLYFIN_METADATA_LIBRARY_PREFIX},'changes':[{'file':str(Path(name).relative_to(root)),'kind':'orphan_image','action':'delete','changes':1,'bytes':info['identity'][2]} for name,info in candidates.items()],'executable':bool(enabled and candidates),'warnings':warnings,'files_checked':len(references)+len(candidates)}

def validate(operation_id,scope,parameters,found,snapshot):
    if not _enabled() or not snapshot:raise WorkbenchError('workbench_metadata_disabled',409)
    root=_root()
    if str(root)!=snapshot['root'] or config.JELLYFIN_METADATA_EXTERNAL_ROOTS!=snapshot['external_roots'] or config.JELLYFIN_METADATA_LIBRARY_PREFIX!=snapshot['prefix']:raise WorkbenchError('workbench_metadata_mapping_changed',409)
    if _scan_state()!=snapshot['scan']:raise WorkbenchError('workbench_metadata_scan_changed',409)
    if _digest(_references(root))!=snapshot['references']:raise WorkbenchError('workbench_metadata_references_changed',409)
    for path,expected in snapshot['candidates'].items():
        if _snapshot(path,root)!=expected:raise WorkbenchError('workbench_metadata_changed',409)

def execute(operation_id,scope,parameters,found,snapshot,*,emit,cancelled):
    removed=0;released=0
    with maintenance_window(),file_lock('workbench:global'):
        validate(operation_id,scope,parameters,found,snapshot)
        root=_root();total=len(snapshot['candidates'])
        for path,expected in snapshot['candidates'].items():
            if cancelled():return {'status':'cancelled','changed':removed,'total':total}
            if _scan_state()!=snapshot['scan']:return {'status':'partial','changed':removed,'reason':'扫描状态已变化，停止清理'}
            references=_references(root)
            if _digest(references)!=snapshot['references']:return {'status':'partial','changed':removed,'reason':'图片引用已变化，停止清理'}
            if path in references or _snapshot(path,root)!=expected:return {'status':'partial','changed':removed,'reason':'候选文件已变化，停止清理'}
            _unlink_frozen(path,root,expected);removed+=1;released+=expected['identity'][2]
            emit({'stage':'delete','count':removed,'total':total,'progress':removed/max(total,1),'message':'已删除一个经过双重引用核验的孤儿图片'})
    return {'status':'complete','changed':removed,'total':total,'result':{'released_bytes':released}}


def _unlink_frozen(path,root,expected):
    relative=Path(path).relative_to(root)
    descriptor=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=descriptor)
            os.close(descriptor);descriptor=child
        info=os.stat(relative.name,dir_fd=descriptor,follow_symlinks=False)
        identity=[info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_mode,info.st_uid,info.st_gid]
        if identity!=expected['identity'] or not stat.S_ISREG(info.st_mode):raise WorkbenchError('workbench_metadata_changed',409)
        os.unlink(relative.name,dir_fd=descriptor)
    finally:os.close(descriptor)
