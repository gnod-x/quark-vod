"""Exhaustive capability inventory with explicit scope and verification boundaries."""
import json
from pathlib import Path
from . import config
from .workbench_operations import all_specs

DEPENDENCY_TITLES={
    'tmdb':'TMDB API',
    'search_sources':'已配置搜索源',
    'quark_auth':'夸克授权',
    'openlist':'OpenList',
    'airing_chase':'追更任务',
    'airing_calendar':'追更日历',
    'quality_upgrade':'画质升级任务',
    'mapped_library':'已登记片库映射',
    'nfo':'作品 NFO 文件',
    'filename_ai':'文件名识别配置',
    'jellyfin_metadata':'Jellyfin2 元数据',
    'ai_provider':'AI 模型配置',
    'jellyfin2':'Jellyfin2 保护集成',
    'night_maintenance':'夜间维护阶段',
    'metadata_provider':'Jellyfin 元数据提供器',
    'openlist_source_mount':'OpenList 源文件只读挂载',
    'mkv_adapter':'受控 MKV 适配器',
    'intro_skipper':'Intro Skipper API',
    'aniskip':'AniSkip API',
    'danmaku_plugin':'Jellyfin 弹幕插件',
    'maintenance_gate':'维护保护开关',
    'state_database':'Quark-VOD 状态库',
    'worker':'独立任务 worker',
    'settings_store':'私密设置存储',
    'search_registry':'搜索源注册表',
    'notification_transport':'通知服务配置',
    'rss_feed':'RSS Feed 配置',
    'douban_feed':'豆瓣官方 Feed 配置',
    'wishlist_bot':'心愿单机器人配置',
    'iptv_service':'独立 IPTV/EPG 服务',
    'host_link':'宿主同源入口',
    'legacy_jellyfin':'旧 Jellyfin 同步（已退役）',
    'scan_state':'Jellyfin 扫描状态',
}

FEATURE_DOMAINS = {
    "cinema": "cinema",
    "subscription": "cinema",
    "quality_upgrade": "cinema",
    "identity": "metadata",
    "metadata_audit": "metadata",
    "ai_plot": "metadata",
    "artwork": "metadata",
    "people": "people",
    "subtitle_sidecar": "subtitles",
    "subtitle_extract": "subtitles",
    "subtitle_convert": "subtitles",
    "subtitle_clean": "subtitles",
    "metadata_cleanup": "metadata",
    "skip": "playback",
    "danmaku": "playback",
    "playback": "playback",
    "quota": "storage",
    "pin": "storage",
    "audit_selfheal": "audit",
    "automation": "tasks",
    "models": "tasks",
    "sources": "settings",
    "notifications": "settings",
    "rss": "settings",
    "douban": "settings",
    "wishlist": "settings",
    "iptv": "settings",
    "auto_sync": "tasks",
    "operation_metadata_orphan_cleanup": "metadata"
}

FEATURE_DEPENDENCIES={
    'cinema':('tmdb','search_sources','quark_auth','openlist'),
    'subscription':('tmdb','airing_chase','airing_calendar'),
    'quality_upgrade':('search_sources','quark_auth','openlist','quality_upgrade'),
    'identity':('mapped_library','nfo','filename_ai'),
    'metadata_audit':('mapped_library','jellyfin_metadata'),
    'ai_plot':('ai_provider','jellyfin2','night_maintenance'),
    'artwork':('jellyfin2','metadata_provider','night_maintenance'),
    'people':('jellyfin2','ai_provider','night_maintenance'),
    'subtitle_sidecar':('quark_auth','openlist'),
    'subtitle_extract':('mapped_library','openlist_source_mount','mkv_adapter'),
    'subtitle_convert':('mapped_library',),
    'subtitle_clean':('mapped_library',),
    'metadata_cleanup':('jellyfin_metadata','scan_state','maintenance_gate'),
    'skip':('jellyfin2','intro_skipper','aniskip'),
    'danmaku':('jellyfin2','danmaku_plugin'),
    'playback':('mapped_library','openlist'),
    'quota':('jellyfin2','openlist','maintenance_gate'),
    'pin':('state_database','jellyfin2'),
    'audit_selfheal':('worker','jellyfin2','maintenance_gate'),
    'automation':('worker','settings_store'),
    'models':('ai_provider','settings_store'),
    'sources':('search_registry','settings_store'),
    'notifications':('notification_transport','settings_store'),
    'rss':('rss_feed','worker'),
    'douban':('douban_feed','worker'),
    'wishlist':('wishlist_bot','notification_transport'),
    'iptv':('iptv_service','host_link'),
    'auto_sync':('legacy_jellyfin',),
    'operation_metadata_orphan_cleanup':('jellyfin_metadata','scan_state','maintenance_gate'),
    'subtitle_extract':('mapped_library','openlist_source_mount','mkv_adapter'),
    'subtitle_clean':('mapped_library',),
}

OPERATION_DEPENDENCIES={
    'calendar_backfill':('mapped_library','tmdb','airing_calendar'),
    'subtitle_extract':('mapped_library','openlist_source_mount','mkv_adapter'),
    'skip_aniskip':('jellyfin2','intro_skipper','aniskip'),
    'skip_rule':('mapped_library','jellyfin2','intro_skipper'),
    'metadata_orphan_cleanup':('jellyfin_metadata','scan_state','maintenance_gate'),
    'people_orphan_images':('jellyfin_metadata','scan_state','maintenance_gate'),
    'night_subtitle_ai':('mapped_library','jellyfin2','night_maintenance','ai_provider'),
    'night_source_audit':('search_sources','night_maintenance'),
}

def _dependencies(ids):
    return [{'id':key,'title':DEPENDENCY_TITLES.get(key,key)} for key in ids]

def _settings():
    # Pure read: unlike get_settings(), never mkdir/lock/migrate on capability GET.
    path=Path(config.DATA_DIR)/'automation-settings.json'
    try:
        if path.is_symlink() or path.stat().st_size>65536:return {}
        value=json.loads(path.read_text())
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):return {}

def catalog():
    SPECS=all_specs()
    settings=_settings();ai=settings.get('ai',{});tasks=settings.get('tasks',{})
    items=[]
    def add(id,title,group,*,tab='tools',task='',ops=(),configured=True,enabled=True,reason='',scope='global',status=None):
        if task:enabled=bool(settings.get('enabled') and tasks.get(task,{}).get('enabled'))
        actual=status or ('unconfigured' if not configured else 'available' if enabled else 'disabled')
        if not reason and actual=='disabled':reason='当前计划或集成开关关闭；人工运行仍需满足执行保护'
        if not reason and actual=='unconfigured':reason='外部依赖尚未配置，请在服务器配置后重新读取'
        dependencies=_dependencies(FEATURE_DEPENDENCIES.get(id,()))
        operations=[]
        for op in ops:
            spec=SPECS[op];op_status=spec.get('status','available')
            op_dependencies=OPERATION_DEPENDENCIES.get(op,FEATURE_DEPENDENCIES.get(spec.get('feature_id'),FEATURE_DEPENDENCIES.get(id,())))
            op_reason=spec.get('reason','')
            operations.append({'id':op,'title':spec['title'],'scopes':spec.get('scopes',['work','season','episode']),'preview':True,'execute':True,'cancellable':spec.get('cancellable',False),'status':op_status,'enabled':op_status=='available','available':op_status not in ('unsupported','retired'),'reason':op_reason,'dependencies':_dependencies(op_dependencies),'configuration':{'instructions':op_reason or '执行前按本次预检确认当前配置与保护状态。'},'parameters':spec.get('parameters',{'type':'object','properties':{},'additionalProperties':False})})
        item={'id':id,'title':title,'group':group,'domain':FEATURE_DOMAINS.get(id,group),'status':actual,'enabled':enabled,'available':actual not in ('unsupported','retired'),'configured':configured,'reason':reason,'dependencies':dependencies,'configuration':{'instructions':reason or '执行前按本次预检确认当前配置与保护状态。'},'operations':operations,'links':[{'title':'打开'+title,'tab':tab,'href':'#'+tab}],'scope':scope,'last_verified':None,'verification':'离线fixture覆盖；外部真实设备状态不在GET中探测'}
        if task:item['task_id']=task
        items.append(item)
    add('cinema','作品点播、多版本与换源','cinema',tab='cinema',scope='work')
    add('subscription','作品订阅与连载追更','cinema',tab='staging',task='airing_chase')
    add('quality_upgrade','画质升级','cinema',tab='automation',task='quality_upgrade')
    add('identity','识别记忆与NFO季集校准','enhance',tab='enhance',ops=('nfo_identity',),scope='work',reason='NFO校准以映射季集为准；文件名AI识别配置在任务与模型，记忆由现有点播识别引擎管理')
    add('metadata_audit','NFO、图片与字幕缺失检查','enhance',ops=('work_audit',),scope='work')
    add('ai_plot','AI剧情、看点与标签','enhance',tab='automation',task='ai_night_worker',configured=bool(ai.get('base_url') and ai.get('primary_model')),reason='由夜间维护全库阶段执行，共享检查点；人工执行也受AI开关及保护控制')
    add('artwork','海报、分集图与图片补全','enhance',tab='automation',task='ai_night_worker',configured=config.VOD_JELLYFIN_ENABLED,reason='本地缺图检查可按作品预览；外部补图由全库夜间维护及Jellyfin元数据提供器执行')
    add('people','演职员知识、角色与头像治理','enhance',tab='automation',task='ai_night_worker',configured=config.VOD_JELLYFIN_ENABLED,reason='知识增强、人物治理与头像恢复由独立受控操作处理；配置、范围与保护见各操作原因',status='unsupported')
    add('subtitle_sidecar','中文字幕侧车恢复','enhance',tab='transfers',reason='随精确源文件转存引擎自动恢复，继承保存intent；不重复发起任意URL下载')
    add('subtitle_extract','MKV Range字幕提取','enhance',tab='tools',configured=False,status='unsupported',reason='已接精确宿主MKV受控单集适配，默认显式开关关闭；不接受浏览器路径或URL')
    add('subtitle_convert','ASS/SSA转SRT','enhance',ops=('subtitle_convert',),scope='work')
    add('subtitle_clean','字幕广告清理','enhance',ops=('subtitle_clean',),scope='work',reason='作品操作仅清明确导流规则；保留原时间轴，不调用AI；疑似对白AI仲裁属于夜间全库阶段')
    add('skip','片头片尾规则与AniSkip','enhance',tab='tools',status='unsupported',reason='片头片尾规则与AniSkip均有独立预检/执行；插件写入及外部查询默认关闭')
    add('danmaku','弹幕插件适配','enhance',tab='tools',configured=False,reason='第三方插件及播放器能力需在Jellyfin侧配置；此服务没有插件凭据或已验证宿主适配')
    add('playback','播放包装、Range与预取诊断','settings',tab='tools',ops=('work_audit',),scope='work',reason='检查本地作品映射与侧车；Range/预取/QSV运行指标见现有诊断，GET不请求媒体URL')
    add('quota','空间配额、到期和保护','storage',tab='lifecycle',enabled=config.VOD_MAINTENANCE_ENABLED,configured=config.VOD_JELLYFIN_ENABLED)
    add('pin','置顶与保留策略','storage',tab='transfers',scope='work')
    add('audit_selfheal','巡检与STRM自愈','tasks',tab='automation',task='ai_night_worker',ops=('work_audit',),reason='只读作品审计可独立运行；播放自愈复用现有受保护引擎；全库巡检复用夜间维护')
    add('automation','任务队列、进度与安全取消','tasks',tab='automation')
    add('models','AI模型与推理配置','settings',tab='automation')
    add('sources','搜索节点与源健康','settings',tab='sources')
    add('notifications','通知与投递记录','settings',tab='notifications')
    add('rss','RSS影视推荐','tasks',tab='automation',task='rss_subscriber')
    add('douban','豆瓣片单同步','tasks',tab='automation',task='douban_watchlist_sync')
    add('wishlist','心愿单机器人','tasks',tab='automation',task='wishlist_bot')
    add('iptv','IPTV、TVBox与EPG','settings',tab='tools',configured=False,reason='属于独立宿主服务；未配置受控适配，不在点播服务中执行宿主命令',status='unsupported')
    add('auto_sync','旧Jellyfin传统影院同步（退役）','tasks',tab='automation',enabled=False,status='retired',reason='旧实例及auto_sync已退役，无恢复入口')
    for op,spec in SPECS.items():
        if op in {entry['id'] for item in items for entry in item['operations']}:continue
        target=next((item for item in items if item['id']==spec.get('feature_id')),None)
        if target is None:
            add('operation_'+op,spec['title'],spec.get('group','enhance'),ops=(op,),scope='global' if spec.get('scopes')==['global'] else 'work')
        else:
            op_status=spec.get('status','available');op_reason=spec.get('reason','')
            op_dependencies=OPERATION_DEPENDENCIES.get(op,FEATURE_DEPENDENCIES.get(spec.get('feature_id'),FEATURE_DEPENDENCIES.get(target['id'],())))
            target['operations'].append({'id':op,'title':spec['title'],'scopes':spec.get('scopes',['work','season','episode']),'preview':True,'execute':True,'cancellable':spec.get('cancellable',False),'status':op_status,'enabled':op_status=='available','available':op_status not in ('unsupported','retired'),'reason':op_reason,'dependencies':_dependencies(op_dependencies),'configuration':{'instructions':op_reason or target['reason'] or '执行前按本次预检确认当前配置与保护状态。'},'parameters':spec.get('parameters',{'type':'object','properties':{},'additionalProperties':False})})
            if target['status']=='unsupported' or spec.get('status'):
                op_status=spec.get('status','available')
                target.update(status=op_status,enabled=op_status=='available',available=op_status not in ('unsupported','retired'),configured=op_status!='unconfigured',reason=spec.get('reason','执行前将重新核验外部配置与保护'))
    for item in items:
        if item['operations']:
            states=[op.get('status','available') for op in item['operations']]
            item.update(status='available' if 'available' in states else 'unconfigured' if all(state=='unconfigured' for state in states) else 'disabled',enabled='available' in states,available=any(op.get('available',False) for op in item['operations']))
    from .workbench_settings import execution_snapshot
    integrations=execution_snapshot()['integrations']
    for feature_id,field in (('iptv','iptv_href'),('danmaku','danmaku_href')):
        item=next(item for item in items if item['id']==feature_id)
        href=integrations.get(field,'')
        item.update(status='available' if href else 'unconfigured',configured=bool(href),enabled=bool(href),available=True,scope='external',reason='宿主集成外链；第三方/设备真实能力需在目标服务核验' if href else '尚未配置同源宿主入口，请在设置中填写',links=[{'title':'打开'+item['title'],'href':href,'external':True}] if href else [{'title':'配置宿主入口','tab':'configuration','href':'#configuration'}])
    for item in items:
        if item['id'] in ('rss','douban','wishlist','danmaku','iptv'):
            item['links'].append({'title':'配置集成','tab':'configuration','href':'#configuration'})
    for item in items:
        item['configuration']={'instructions':item['reason'] or '执行前按本次预检确认当前配置与保护状态。'}
    if integrations.get('jellyfin_href'):
        next(item for item in items if item['id']=='cinema')['links'].append({'title':'打开Jellyfin','href':integrations['jellyfin_href'],'external':True})
    for item in items:
        scopes = {scope for op in item['operations'] for scope in op.get('scopes', ())}
        work = bool(scopes & {'work', 'season', 'episode'})
        if item['status'] == 'retired':
            mode = 'retired'
        elif item['scope'] == 'external':
            mode = 'external'
        elif work and 'global' in scopes:
            mode = 'mixed'
        elif 'global' in scopes:
            mode = 'global'
        elif work or item['scope'] == 'work':
            mode = 'work'
        else:
            mode = 'global'
        item['scope_mode'] = mode
    return {'version':1,'features':items}
