"""Exhaustive capability inventory with explicit scope and verification boundaries."""
import json
from pathlib import Path
from . import config
from .workbench_operations import all_specs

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
        operations=[{'id':op,'title':SPECS[op]['title'],'scopes':SPECS[op].get('scopes',['work','season','episode']),'preview':True,'execute':True,'cancellable':SPECS[op]['cancellable'],'status':SPECS[op].get('status','available'),'enabled':SPECS[op].get('status','available')=='available','available':True,'reason':SPECS[op].get('reason',''),'parameters':SPECS[op].get('parameters',{'type':'object','properties':{},'additionalProperties':False})} for op in ops]
        item={'id':id,'title':title,'group':group,'status':actual,'enabled':enabled,'available':actual not in ('unsupported','retired'),'configured':configured,'reason':reason,'operations':operations,'links':[{'title':'打开'+title,'tab':tab,'href':'#'+tab}],'scope':scope,'last_verified':None,'verification':'离线fixture覆盖；外部真实设备状态不在GET中探测'}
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
            target['operations'].append({'id':op,'title':spec['title'],'scopes':spec.get('scopes',['work','season','episode']),'preview':True,'execute':True,'cancellable':spec.get('cancellable',False),'status':spec.get('status','available'),'enabled':spec.get('status','available')=='available','available':True,'reason':spec.get('reason',''),'parameters':spec.get('parameters',{'type':'object','properties':{},'additionalProperties':False})})
            if target['status']=='unsupported' or spec.get('status'):
                target.update(status=spec.get('status','available'),enabled=spec.get('status','available')=='available',available=True,configured=spec.get('status')!='unconfigured',reason=spec.get('reason','执行前将重新核验外部配置与保护'))
    for item in items:
        if item['operations']:
            states=[op.get('status','available') for op in item['operations']]
            item.update(status='available' if 'available' in states else 'unconfigured' if all(state=='unconfigured' for state in states) else 'disabled',enabled='available' in states,available=True)
    from .workbench_settings import execution_snapshot
    integrations=execution_snapshot()['integrations']
    for feature_id,field in (('iptv','iptv_href'),('danmaku','danmaku_href')):
        item=next(item for item in items if item['id']==feature_id)
        href=integrations.get(field,'')
        item.update(status='available' if href else 'unconfigured',configured=bool(href),enabled=bool(href),available=True,scope='external',reason='宿主集成外链；第三方/设备真实能力需在目标服务核验' if href else '尚未配置同源宿主入口，请在设置中填写',links=[{'title':'打开'+item['title'],'href':href,'external':True}] if href else [{'title':'配置宿主入口','tab':'configuration','href':'#configuration'}])
    for item in items:
        if item['id'] in ('rss','douban','wishlist','danmaku','iptv'):
            item['links'].append({'title':'配置集成','tab':'configuration','href':'#configuration'})
    if integrations.get('jellyfin_href'):
        next(item for item in items if item['id']=='cinema')['links'].append({'title':'打开Jellyfin','href':integrations['jellyfin_href'],'external':True})
    return {'version':1,'features':items}
