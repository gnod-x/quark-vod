"""Bounded read-only work identities; browser paths and media URLs never cross this API."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from urllib.parse import quote
import xml.etree.ElementTree as ET
from quark_vod.infrastructure.config import config
from quark_vod.engine.matching.identity import split_title, media_kind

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
    con.create_function('work_key', 3, lambda cat, title, variant:
                        work_key({'cat':cat,'title':title,'variant':variant}), deterministic=True)
    con.create_function('fold', 1, lambda value: str(value or '').casefold(), deterministic=True)
    con.create_function('basename', 1, lambda value: Path(value).name, deterministic=True)
    con.create_function('sort_title', 1, lambda value: split_title(value)[0].casefold(), deterministic=True)
    con.create_function('sort_year', 1, lambda value: int(split_title(value)[1] or 0), deterministic=True)
    return con

def rows():
    """Stream a complete read snapshot in bounded batches, without truncation."""
    try:
        con = readonly()
        try:
            cursor = con.execute('SELECT cat,title,season,episode,variant,strm_path FROM strm_map ORDER BY cat,title,season,episode,variant')
            while batch := cursor.fetchmany(512):
                yield from (dict(row) for row in batch)
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise WorkbenchError('workbench_library_unavailable', 503) from exc


def work_groups(*, seasons=False, query=''):
    """Group/filter in SQLite; never materialize all episode mappings in Python."""
    extra = ',season' if seasons else ''
    where = 'WHERE season>0 AND episode>0' if seasons else ''
    sql = (f'SELECT cat,title,variant{extra} FROM strm_map {where} '
           f'GROUP BY cat,title,variant{extra} '
           'HAVING MAX(instr(fold(title),?)>0 OR instr(fold(basename(strm_path)),?)>0) '
           f'ORDER BY sort_title(title),sort_year(title),variant,work_key(cat,title,variant){extra}')
    try:
        con = readonly()
        try:
            cursor = con.execute(sql, (query.casefold(), query.casefold()))
            while batch := cursor.fetchmany(256):
                yield from (dict(row) for row in batch)
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise WorkbenchError('workbench_library_unavailable', 503) from exc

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
    try:
        con = readonly()
        try:
            groups = con.execute('SELECT cat,title,variant FROM strm_map '
                                 'GROUP BY cat,title,variant HAVING work_key(cat,title,variant)=? LIMIT 2',
                                 (key,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise WorkbenchError('workbench_library_unavailable',503) from exc
    if not groups:
        raise WorkbenchError('workbench_work_not_found',404)
    if len(groups) != 1:
        raise WorkbenchError('workbench_identity_conflict',409)
    return _group_rows(groups[0])


def _group_rows(group):
    try:
        con = readonly()
        try:
            found = [dict(row) for row in con.execute(
                'SELECT cat,title,season,episode,variant,strm_path FROM strm_map '
                'WHERE cat=? AND title=? AND variant=? ORDER BY season,episode LIMIT ?',
                (group['cat'],group['title'],group['variant'],MAX_ROWS+1))]
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise WorkbenchError('workbench_library_unavailable',503) from exc
    if len(found)>MAX_ROWS:
        raise WorkbenchError('workbench_scope_limit',409)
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
        from quark_vod.integrations.strm.strm_manager import strm_path_for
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
    items, total = [], 0
    for group in work_groups(query=query):
        total += 1
        if len(items) >= limit:
            continue
        try:
            found = _group_rows(group)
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
    return {'items': items[:limit], 'total': total}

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
    from quark_vod.integrations.strm.strm_manager import is_pending,is_live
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
