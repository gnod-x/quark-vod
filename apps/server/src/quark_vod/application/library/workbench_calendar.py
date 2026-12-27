"""Manual, insert-only calendar backfill from verified local works and frozen TMDB data."""
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import quote, urlencode
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database.coordination import file_lock
from quark_vod.application.library.workbench_library import WorkbenchError, work_groups, work_key, resolve, checked, content, fingerprint, readonly

SPECS = {
    'calendar_backfill': {
        'title':'补齐已入库剧集的追更日历', 'feature_id':'subscription',
        'scopes':['global'], 'cancellable':True, 'timeout_seconds':900,
        'requires_maintenance':False,
        'parameters': {
            'type':'object',
            'properties': {
                'limit': {'title':'本次最多补齐季数', 'type':'integer',
                          'minimum':1, 'maximum':20, 'default':10},
                'start_index': {'title':'从第几季继续核验（从 0 计）', 'type':'integer',
                                'minimum':0, 'maximum':10000000, 'default':0},
            },
            'required':['limit'], 'additionalProperties':False,
        },
        'reason':'人工只新增缺失日历；is_user_watching=false，不置顶、不预热、不触发追更',
    },
}

def _key():
    from quark_vod.integrations.hometheater.tmdb_populate import read_tmdb_key
    try:key=read_tmdb_key()
    except Exception:raise WorkbenchError('workbench_tmdb_unconfigured',409) from None
    if not key:raise WorkbenchError('workbench_tmdb_unconfigured',409)
    return key

def capability(operation_id):
    try:_key();return {'status':'available'}
    except WorkbenchError:return {'status':'unconfigured','reason':'TMDB凭据尚未显式配置；不会查询或自动新增日历'}

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,request,fp,code,msg,headers,newurl):
        return None

def _api(path,key):
    if not path.startswith('/tv/') or any(c not in '/0123456789tvseason' for c in path):raise WorkbenchError('workbench_calendar_api_invalid')
    url='https://api.themoviedb.org/3'+path+'?'+urlencode({'api_key':key,'language':'zh-CN'})
    request=urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'QuarkVOD-Workbench'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request,timeout=10) as response:
            raw=response.read(1024**2+1)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise WorkbenchError('workbench_tmdb_request_rejected',409) from None
    if len(raw)>1024**2:raise WorkbenchError('workbench_tmdb_response_limit',409)
    value=json.loads(raw)
    if type(value) is not dict or value.get('success') is False:raise WorkbenchError('workbench_tmdb_invalid',409)
    return value

def _db_id():
    info=Path(config.STATE_DB).stat(follow_symlinks=False)
    return [info.st_dev,info.st_ino]

def _existing(con,tmdb_id,season):
    return con.execute('SELECT 1 FROM airing_calendar WHERE tmdb_id=? AND season=?',(tmdb_id,season)).fetchone() is not None

def _identity(found,season):
    selected=[row for row in found if row['season']==season and row['episode']>0]
    if not selected:raise WorkbenchError('workbench_calendar_identity_missing',409)
    first=selected[0];nfo=checked(Path(config.CINEMA2_DIR)/first['cat']/first.get('library_title',first['title'])/'tvshow.nfo')
    try:tree=ET.fromstring(content(nfo))
    except ET.ParseError:raise WorkbenchError('workbench_calendar_nfo_invalid',409) from None
    if tree.tag!='tvshow':raise WorkbenchError('workbench_calendar_nfo_invalid',409)
    ids=[node.text for node in tree.findall("uniqueid[@type='tmdb']")]+[node.text for node in tree.findall('tmdbid')]
    if not ids or any(not isinstance(value,str) or not value.isdecimal() or not 0<int(value)<2**53 for value in ids) or len(set(int(value) for value in ids))!=1:raise WorkbenchError('workbench_calendar_tmdb_identity_conflict',409)
    tmdb_id=int(ids[0]);files={str(nfo):fingerprint(nfo)}
    for row in selected:files[row['strm_path']]=fingerprint(row['strm_path'])
    return tmdb_id,selected,files

def _date(value):
    if not isinstance(value,str) or len(value)!=10:raise WorkbenchError('workbench_calendar_date_invalid',409)
    try:return dt.date.fromisoformat(value).isoformat()
    except ValueError:raise WorkbenchError('workbench_calendar_date_invalid',409) from None

def _calendar_row(tmdb_id,first,season,detail,season_detail):
    if detail.get('id')!=tmdb_id or type(detail.get('id')) is not int or type(detail.get('seasons')) is not list or not any(item.get('season_number')==season for item in detail['seasons'] if isinstance(item,dict)):raise WorkbenchError('workbench_calendar_remote_identity_conflict',409)
    if season_detail.get('season_number')!=season or type(season_detail.get('season_number')) is not int or type(season_detail.get('episodes')) is not list:raise WorkbenchError('workbench_calendar_remote_identity_conflict',409)
    today=dt.date.today();dates=[]
    for episode in season_detail['episodes']:
        if type(episode) is not dict or episode.get('season_number')!=season or type(episode.get('episode_number')) is not int or episode['episode_number']<1:raise WorkbenchError('workbench_calendar_remote_identity_conflict',409)
        if episode.get('air_date'):
            date=_date(episode['air_date'])
            if date>=today.isoformat():dates.append(date)
    # Ended is not proof that the last aired episodes exist in this library.
    next_date=min(dates) if dates else today.isoformat()
    item={key:detail[key] for key in ('id','name','original_name','first_air_date','popularity') if key in detail}
    # Preserve the existing chase engine's required item/detail contract. These
    # official public API objects contain no credential or signed media URL.
    return {'tmdb_id':tmdb_id,'cat':first['cat'],'title':first.get('library_title',first['title']),'season':season,'next_air_date':next_date,'typical_air_hour':18,'is_user_watching':0,'metadata_json':json.dumps({'item':item,'detail':detail,'calendar_backfill':True},ensure_ascii=False,allow_nan=False)}

def prepare(operation_id,scope,parameters,found):
    if (scope!={'kind':'global'} or type(parameters) is not dict
            or not {'limit'} <= set(parameters) <= {'limit','start_index'}
            or type(parameters['limit']) is not int or not 1<=parameters['limit']<=20
            or type(parameters.get('start_index',0)) is not int
            or not 0<=parameters.get('start_index',0)<=10000000):
        raise WorkbenchError('workbench_invalid_parameters')
    try:key=_key()
    except WorkbenchError:return {'snapshot':{},'changes':[],'warnings':['TMDB凭据未配置；没有查询外部API或写日历'],'executable':False,'files_checked':0}
    grouped={}
    for row in work_groups(seasons=True):
        grouped.setdefault((work_key(row),row['season']),None)
    con=readonly();sources=[];inserts=[];warnings=[];failures=0;seen=set();checked_count=0
    next_index = None
    try:
        # Establish the table contract without creating a missing calendar table.
        con.execute('SELECT tmdb_id,season,is_user_watching FROM airing_calendar LIMIT 0')
        for index,(identity,season) in enumerate(sorted(grouped)):
            if index < parameters.get('start_index',0):continue
            if len(inserts)>=parameters['limit'] or checked_count>=500:
                next_index = index
                warnings.append(f'本次达到核验或新增预算；下次将起始位置设为 {index} 继续')
                break
            checked_count+=1
            try:
                registered=resolve(identity);tmdb_id,selected,files=_identity(registered,season)
                calendar_key=(tmdb_id,season)
                if calendar_key in seen:continue
                seen.add(calendar_key)
                if _existing(con,tmdb_id,season):continue
                detail=_api(f'/tv/{tmdb_id}',key);season_detail=_api(f'/tv/{tmdb_id}/season/{season}',key)
                row=_calendar_row(tmdb_id,selected[0],season,detail,season_detail)
                # Validate again after remote reads so preview cannot bind stale
                # identities while files/mappings are concurrently replaced.
                tmdb_now,selected_now,files_now=_identity(resolve(identity),season)
                if (tmdb_now,selected_now,files_now)!=(tmdb_id,selected,files) or _existing(con,tmdb_id,season):raise WorkbenchError('workbench_calendar_preview_changed',409)
                sources.append({'work_key':identity,'season':season,'rows':selected,'files':files,'tmdb_id':tmdb_id});inserts.append(row)
            except Exception as exc:
                failures+=1
                code=exc.code if isinstance(exc,WorkbenchError) else 'workbench_calendar_source_unavailable'
                warnings.append(f'作品 {identity[:8]} / S{season:02d}: {code}')
    finally:con.close()
    return {
        'snapshot': {'db_id':_db_id(), 'sources':sources, 'inserts':inserts,
                     'failed':failures, 'next_index':next_index},
        'changes': [
            {'kind':'airing_calendar', 'action':'insert', 'title':row['title'],
             'tmdb_id':row['tmdb_id'], 'season':row['season'],
             'next_air_date':row['next_air_date'], 'is_user_watching':False}
            for row in inserts
        ],
        'warnings':warnings, 'executable':bool(inserts),
        'files_checked':sum(len(source['files']) for source in sources),
    }

def _validate_sources(snapshot):
    if not snapshot or _db_id()!=snapshot['db_id']:raise WorkbenchError('workbench_calendar_database_changed',409)
    for source in snapshot['sources']:
        current_id,current_rows,current_files=_identity(resolve(source['work_key']),source['season'])
        if (current_id,current_rows,current_files)!=(source['tmdb_id'],source['rows'],source['files']):raise WorkbenchError('workbench_calendar_preview_changed',409)

def validate(operation_id,scope,parameters,found,snapshot):
    _key();_validate_sources(snapshot)
    con=readonly()
    try:
        if any(_existing(con,row['tmdb_id'],row['season']) for row in snapshot['inserts']):raise WorkbenchError('workbench_calendar_row_conflict',409)
    finally:con.close()

def execute(operation_id,scope,parameters,found,snapshot,*,emit,cancelled):
    # This operation only inserts scheduling metadata. No scheduler, media job,
    # pin, cloud request or playback preheat is started by this transaction.
    _key();changed=0;conflicts=0
    with file_lock('workbench:global'),file_lock('workbench-calendar'):
        _validate_sources(snapshot)
        if cancelled():return {'status':'cancelled','changed':0}
        con=sqlite3.connect('file:'+quote(str(Path(config.STATE_DB).absolute()),safe='/')+'?mode=rw',uri=True,timeout=2)
        try:
            con.execute('BEGIN IMMEDIATE')
            _validate_sources(snapshot)
            for row in snapshot['inserts']:
                if cancelled():
                    con.commit();return {'status':'cancelled','changed':changed,'skipped':conflicts}
                values=[row[name] for name in ('tmdb_id','cat','title','season','next_air_date','typical_air_hour','is_user_watching','metadata_json')]+[int(time.time())]
                cursor=con.execute('INSERT INTO airing_calendar(tmdb_id,cat,title,season,next_air_date,typical_air_hour,is_user_watching,metadata_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(tmdb_id,season) DO NOTHING',values)
                if cursor.rowcount==1:changed+=1
                else:conflicts+=1
            con.commit()
        except Exception:
            con.rollback();raise
        finally:con.close()
    failed=snapshot.get('failed',0)
    emit({'stage':'complete','changed':changed,'skipped':conflicts,'failed':failed,'message':'仅新增缺失日历记录，未启动追更或预热'})
    return {'status':'partial' if failed or conflicts else 'complete','changed':changed,'skipped':conflicts,'failed':failed,'total':len(snapshot['inserts'])}
