export const groups=[['cinema','影视',['cinema','staging']],['enhance','增强维护',['enhance']],['tasks','任务中心',['automation','transfers']],['storage','空间与保护',['overview','lifecycle']],['settings','设置与诊断',['configuration','sources','notifications','tools']]];
export function routeTab(hash=''){const value=hash.replace(/^#/,'').split('/')[0];const aliases={tasks:'automation',storage:'overview',settings:'configuration'};return aliases[value]||groups.flatMap(g=>g[2]).find(x=>x===value)||'cinema';}
export const groupFor=tab=>groups.find(g=>g[2].includes(tab))?.[0]||'cinema';
export const featureStates={available:'当前可用',disabled:'已关闭',unconfigured:'待配置',unsupported:'当前不支持',retired:'已退役'};
export const runStates={queued:'排队中',running:'运行中',complete:'已完成',partial:'部分完成',dry_run:'演练完成（未执行业务）',busy:'保护或锁冲突，暂缓执行',failed:'失败',timeout:'运行超时',timed_out:'运行超时',interrupted:'执行中断',cancelled:'已取消',unknown:'结果待确认',skipped:'已跳过'};
export const terminal=status=>!['queued','running'].includes(status);
export function cleanText(value){return String(value??'').replace(/https?:\/\/[^\s"'<>]+/gi,'[地址已隐藏]').replace(/(?:Bearer\s+|__puus=|__pus=)[^\s,;]+/gi,'[凭据已隐藏]');}
export function newRequestKey(){return globalThis.crypto?.randomUUID?.()||Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);}
export function runIdFromHash(hash){const match=hash.match(/^#tasks\/([A-Za-z0-9_-]{1,100})$/);return match?.[1]||'';}

export const operationNames={work_audit:'作品元数据与保护检查',nfo_identity:'NFO季集校准',subtitle_clean:'字幕广告清理',subtitle_convert:'ASS/SSA字幕转换',subtitle_extract:'单集字幕提取',skip_rule:'片头片尾规则写入',skip_aniskip:'AniSkip规则写入',night_plot:'AI剧情与标签维护',night_people:'演职员知识补全',night_subtitle_ai:'AI字幕广告复核',night_artwork:'海报与分集图补全',night_playback_selfheal:'播放异常自愈',night_source_audit:'片源巡检',people_inspect:'演职员与头像检查',people_governance:'幕后角色映射治理',people_avatar_recover:'缺失演员头像恢复',metadata_orphan_cleanup:'孤立元数据图片清理'};
export const stageNames={queued:'已排队',starting:'正在启动',verify:'核验身份与文件',write:'保存本地文件',complete:'执行完成',finished:'执行结束',cancel_requested:'已请求安全取消',cancelled:'已取消',preview:'预检',inspect:'只读检查',audit:'巡检',protection:'核验播放保护',running:'执行中',failed:'执行失败',result:'汇总结果',prepare:'准备执行'};
