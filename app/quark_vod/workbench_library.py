"""Bounded read-only work identities; browser paths and media URLs never cross this API."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from urllib.parse import quote
import xml.etree.ElementTree as ET
from . import config
from .identity import split_title, media_kind

class WorkbenchError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status

MAX_FILE = 8 * 1024 * 1024
MAX_ROWS = 20000

def readonly():
    path = Path(config.STATE_DB)
    if not path.is_file() or path.is_symlink():
        raise WorkbenchError('workbench_library_unconfigured', 503)
    con = sqlite3.connect('file:' + quote(str(path.absolute()), safe='/') + '?mode=ro', uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA query_only=ON')
    return con

def rows():
    try:
        con = readonly()
        try:
            found = con.execute('SELECT cat,title,season,episode,variant,strm_path FROM strm_map ORDER BY cat,title,season,episode,variant LIMIT ?', (MAX_ROWS+1,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise WorkbenchError('workbench_library_unavailable', 503) from exc
    if len(found) > MAX_ROWS:
        raise WorkbenchError('workbench_library_limit', 409)
    return [dict(row) for row in found]

def work_key(row):
    data = [row['cat'], row['title'], row['variant']]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()[:32]

def checked(path, *, missing=False):
    root = Path(config.CINEMA2_DIR).absolute()
    path = Path(path).absolute()
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise WorkbenchError('workbench_path_rejected', 409) from None
    # Reject symlinks in every component, including the configured root itself.
    for item in [root, *[root.joinpath(*relative.parts[:n]) for n in range(1, len(relative.parts)+1)]]:
        if item.is_symlink():
            raise WorkbenchError('workbench_symlink_rejected', 409)
    if not root.is_dir() or path.resolve(strict=False) != path:
        raise WorkbenchError('workbench_path_rejected', 409)
    if not missing and not path.is_file():
        raise WorkbenchError('workbench_file_missing', 409)
    return path

def content(path):
    path = checked(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
            raise WorkbenchError('workbench_file_limit', 409)
        data = stream.read(MAX_FILE+1)
        if len(data)>MAX_FILE:
            raise WorkbenchError('workbench_file_limit', 409)
    return data

def fingerprint(path):
    path = checked(path, missing=True)
    if not path.exists():
        return {'missing': True}
    data = content(path)
    st = path.stat(follow_symlinks=False)
    attrs = {name: hashlib.sha256(os.getxattr(path,name,follow_symlinks=False)).hexdigest() for name in os.listxattr(path,follow_symlinks=False)}
    return {'sha256':hashlib.sha256(data).hexdigest(), 'dev':st.st_dev,'ino':st.st_ino,'size':st.st_size,'mtime_ns':st.st_mtime_ns,'ctime_ns':st.st_ctime_ns,'mode':st.st_mode,'uid':st.st_uid,'gid':st.st_gid,'attrs':attrs}

def resolve(key):
    if not isinstance(key,str) or len(key)!=32 or any(c not in '0123456789abcdef' for c in key):
        raise WorkbenchError('workbench_invalid_work')
    found = [row for row in rows() if work_key(row)==key]
    if not found:
        raise WorkbenchError('workbench_work_not_found',404)
    return _resolve_rows(found)


def _resolve_rows(found):
    # Reuse the same registered-row identity checks for a bounded read snapshot.
    directories={Path(row['strm_path']).relative_to(Path(config.CINEMA2_DIR).absolute()).parts[1] for row in found if Path(row['strm_path']).is_relative_to(Path(config.CINEMA2_DIR).absolute()) and len(Path(row['strm_path']).relative_to(Path(config.CINEMA2_DIR).absolute()).parts)>1}
    for row in found:
        path=checked(row['strm_path'])
        rel=path.relative_to(Path(config.CINEMA2_DIR).absolute())
        actual_title=rel.parts[1] if len(rel.parts)>1 else ''
        base,year=split_title(row['title']);actual_base,actual_year=split_title(actual_title)
        legacy=not year and actual_year and base.casefold()==actual_base.casefold() and len(directories)==1
        if len(rel.parts)<3 or rel.parts[0]!=row['cat'] or (actual_title!=row['title'] and not legacy) or path.suffix.lower()!='.strm':
            raise WorkbenchError('workbench_identity_conflict',409)
        from .strm_manager import strm_path_for
        if path != Path(strm_path_for(row['cat'],actual_title,row['season'],row['episode'],variant=row['variant'])).absolute():
            raise WorkbenchError('workbench_identity_conflict',409)
        if legacy:row['library_title']=actual_title
    return found

def metadata(found):
    first=found[0]
    title,year=split_title(first.get('library_title',first['title']))
    root=Path(config.CINEMA2_DIR)/first['cat']/first.get('library_title',first['title'])
    nfo=root/('tvshow.nfo' if any(row['episode'] for row in found) else Path(first['strm_path']).with_suffix('.nfo').name)
    tmdb_id=None
    if nfo.exists() or nfo.is_symlink():
        try:
            xml=ET.fromstring(content(nfo))
            ids={int(node.text) for node in xml.findall("uniqueid[@type='tmdb']") if node.text and node.text.isdigit()}
            legacy=xml.findtext('tmdbid')
            if legacy and legacy.isdigit():ids.add(int(legacy))
            if len(ids)>1:raise WorkbenchError('workbench_identity_conflict',409)
            tmdb_id=next(iter(ids),None)
        except ET.ParseError:
            pass
    return {'key':work_key(first),'title':title,'tmdb_id':tmdb_id,'media_type':'tv' if any(r['episode'] for r in found) else 'movie','year':int(year) if year else None,'season':0,'variant':first['variant']}

def works(query='',limit=40):
    if not isinstance(query,str) or len(query)>200 or type(limit) is not int or not 1<=limit<=200:
        raise WorkbenchError('workbench_invalid_request')
    grouped, matched = {}, set()
    search = query.casefold()
    for row in rows():
        key = work_key(row)
        grouped.setdefault(key, []).append(row)
        if search in row['title'].casefold() or search in Path(row['strm_path']).name.casefold():
            matched.add(key)
    items = []
    for key in matched:
        try:
            found = _resolve_rows(grouped[key])
            item = metadata(found)
            episodes = {(row['season'], row['episode']) for row in found if row['episode'] > 0}
            item.update(cat=found[0]['cat'],
                        season_count=len({season for season, _ in episodes}),
                        episode_count=len(episodes))
            items.append(item)
        except (WorkbenchError, OSError):
            continue
    items.sort(key=lambda item: (item['title'].casefold(), item['year'] or 0,
                                 item['variant'] or '', item['key']))
    return {'items': items[:limit], 'total': len(matched)}

def selection(scope):
    if type(scope) is not dict or set(scope)-{'work_key','season','episode'} or 'work_key' not in scope:
        raise WorkbenchError('workbench_invalid_scope')
    for name in ('season','episode'):
        if name in scope and (type(scope[name]) is not int or not 0<=scope[name]<=10000):raise WorkbenchError('workbench_invalid_scope')
    if 'episode' in scope and 'season' not in scope:raise WorkbenchError('workbench_invalid_scope')
    found=resolve(scope['work_key'])
    selected=[r for r in found if all(r[n]==scope[n] for n in ('season','episode') if n in scope)]
    if not selected:raise WorkbenchError('workbench_scope_empty',404)
    if len(selected)>500:raise WorkbenchError('workbench_scope_limit',409)
    return selected

def associated(found):
    output={}
    for row in found:
        path=checked(row['strm_path'])
        output[str(path)]=('strm',row)
        nfo=path.with_suffix('.nfo')
        if nfo.exists() or nfo.is_symlink():output[str(checked(nfo))]=('nfo',row)
        siblings=list(path.parent.iterdir())
        if len(siblings)>5000:raise WorkbenchError('workbench_directory_limit',409)
        for sibling in siblings:
            if sibling.name.startswith(path.stem+'.') and sibling.suffix.lower() in ('.srt','.ass','.ssa','.vtt'):
                output[str(checked(sibling))]=('subtitle',row)
    if len(output)>2000:raise WorkbenchError('workbench_scope_limit',409)
    return output

def diagnostics(found):
    files=associated(found)
    counts={kind:sum(1 for value in files.values() if value[0]==kind) for kind in ('strm','nfo','subtitle')}
    images=0
    for parent in {Path(row['strm_path']).parent for row in found}:
        images+=sum(1 for p in parent.iterdir() if p.suffix.lower() in ('.jpg','.png','.webp') and not p.is_symlink())
    checks=[]
    from .strm_manager import is_pending,is_live
    for row in found:
        path=Path(row['strm_path']);nfo=path.with_suffix('.nfo')
        strm=content(path).decode('utf-8-sig').strip()
        entry={'season':row['season'],'episode':row['episode'],'variant':row['variant'],'entry_state':'pending' if is_pending(strm) else 'live' if is_live(strm) else 'unrecognized','nfo_exists':str(nfo) in files,'nfo_valid':False,'identity_matches':False,'plot_present':False,'tags_present':False}
        if entry['nfo_exists']:
            try:
                tree=ET.fromstring(content(nfo));entry['nfo_valid']=tree.tag==('episodedetails' if row['episode'] else 'movie')
                entry['identity_matches']=entry['nfo_valid'] and (not row['episode'] or tree.findtext('season')==str(row['season']) and tree.findtext('episode')==str(row['episode']))
                entry['plot_present']=bool((tree.findtext('plot') or '').strip());entry['tags_present']=bool(tree.findall('tag'))
            except ET.ParseError:pass
        checks.append(entry)
    return {'counts':dict(counts,images=images),'missing_nfo':len(found)-counts['nfo'],'checks':checks,'maintenance_enabled':config.VOD_MAINTENANCE_ENABLED,'jellyfin_enabled':config.VOD_JELLYFIN_ENABLED,'external_protection':'checked_at_execution','network_probe_performed':False,'prefetch_policy':{'verified_progress_minimum':0.45,'jellyfin_session_required':True,'mapped_next_episode_required':True}}
