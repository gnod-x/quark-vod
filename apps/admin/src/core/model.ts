export const groups: Array<[string, string, string[]]> = [
  ['desk', '工作台', ['admin', 'staging', 'enhance']],
  ['ops', '任务与资源', ['automation', 'transfers', 'overview', 'lifecycle']],
  ['access', '接入与偏好', ['configuration', 'sources', 'notifications', 'tools']],
];
export function routeTab(hash: string = '') {
  const value = hash.replace(/^#/, '').split('/')[0];
  const aliases: Record<string, string> = {
    tasks: 'automation',
    storage: 'overview',
    settings: 'configuration',
    today: 'cinema',
    library: 'cinema',
    discover: 'cinema',
    following: 'cinema',
  };
  if (aliases[value]) return aliases[value];
  if (value === 'cinema') return 'cinema';
  return groups.flatMap((g) => g[2]).find((x) => x === value) || 'cinema';
}
export const groupFor = (tab: string) =>
  groups.find((g) => g[2].includes(tab))?.[0] || 'cinema';
export const featureStates: Record<string, string> = {
  available: '当前可用',
  disabled: '已关闭',
  unconfigured: '待配置',
  unsupported: '当前不支持',
  retired: '已退役',
};
export const runStates: Record<string, string> = {
  queued: '排队中',
  running: '运行中',
  complete: '已完成',
  partial: '部分完成',
  dry_run: '演练完成（未执行业务）',
  busy: '保护或锁冲突，暂缓执行',
  failed: '失败',
  timeout: '运行超时',
  timed_out: '运行超时',
  interrupted: '执行中断',
  cancelled: '已取消',
  unknown: '结果待确认',
  skipped: '已跳过',
};
export const terminal = (status: string) => !['queued', 'running'].includes(status);
export { cleanText } from './format';
export function newRequestKey() {
  return (
    globalThis.crypto?.randomUUID?.() ||
    Date.now().toString(36) + '-' + Math.random().toString(36).slice(2)
  );
}
export function runIdFromHash(hash: string) {
  const match = hash.match(/^#tasks\/([A-Za-z0-9_-]{1,100})$/);
  return match?.[1] || '';
}

export const operationNames: Record<string, string> = {
  calendar_backfill: '追更日历补齐',
  people_orphan_entities: '孤立人物实体清理',
  people_orphan_images: '未引用人物头像清理',
  people_reconcile: '未确认人员写入核验',
  work_audit: '作品元数据与保护检查',
  nfo_identity: 'NFO季集校准',
  subtitle_clean: '字幕广告清理',
  subtitle_convert: 'ASS/SSA字幕转换',
  subtitle_extract: '单集字幕提取',
  skip_rule: '片头片尾规则写入',
  skip_aniskip: 'AniSkip规则写入',
  night_plot: 'AI剧情与标签维护',
  night_people: '演职员知识补全',
  night_subtitle_ai: 'AI字幕广告复核',
  night_artwork: '海报与分集图补全',
  night_playback_selfheal: '播放异常自愈',
  night_source_audit: '片源巡检',
  people_inspect: '演职员与头像检查',
  people_governance: '幕后角色映射治理',
  people_avatar_recover: '缺失演员头像恢复',
  metadata_orphan_cleanup: '孤立元数据图片清理',
};
export const stageNames: Record<string, string> = {
  queued: '已排队',
  starting: '正在启动',
  verify: '核验身份与文件',
  write: '保存本地文件',
  complete: '执行完成',
  finished: '执行结束',
  cancel_requested: '已请求安全取消',
  cancelled: '已取消',
  preview: '预检',
  inspect: '只读检查',
  audit: '巡检',
  protection: '核验播放保护',
  running: '执行中',
  failed: '执行失败',
  result: '汇总结果',
  prepare: '准备执行',
  airing_item_failure: '追更条目未完成',
};

export const taskErrorNames: Record<string, string> = {
  upstream_unavailable: '上游服务暂时不可用',
  resource_busy: '点播或维护资源正忙',
  metadata_invalid: '剧集元数据无效',
  source_incomplete: '片源检查或保存未完成',
  source_search_partial: '部分搜索节点未完成',
  source_not_configured: '未配置可用搜索节点',
  source_candidate_limit: '已达到候选核查上限',
  source_budget: '本轮核查已超时',
  source_unavailable: '暂时无法读取分享',
  source_drive_unavailable: '网盘暂不可用',
  source_inventory_partial: '分享目录未完整读取',
  source_identity_pending: '文件身份需确认',
  source_inspection_failed: '分享核查失败',
  source_missing: '本轮未找到匹配文件',
  source_partial_coverage: '片源只覆盖部分分集',
  season_incomplete: '本季仍有缺集',
  entry_conflict: '播放入口与当前作品不一致',
  operation_failed: '条目处理未完成',
  airing_execution_failed: '追更任务未完成，请核对任务配置与日历状态',
};

export const stateNames: Record<string, string> = {
  checking: '核对文件',
  preparing: '准备播放',
  submitted: '等待转存结果',
  preserved: '保留原入口',
  pending: '待处理',
  searching: '搜索中',
  found: '已找到',
  saving: '保存中',
  done: '已保存',
  failed: '失败',
  cleaned: '已清理',
  no_source: '暂未出源',
  staging: '待验源',
  ready: '可上架',
  live: '已上架',
  archived: '已归档',
  watching: '在看',
  OPEN: '冷却中',
  HALF_OPEN: '探测中',
  CLOSED: '正常',
};
export const state = (value: unknown) =>
  stateNames[String(value)] || runStates[String(value)] || String(value ?? '—');

export const pageInfo: Record<string, [string, string]> = {
  cinema: ['作品点播', '从片库找到作品，核对季集，再选择片源。'],
  admin: ['总览', '把需要处理的事放在前面，其余工作可以随时查看。'],
  staging: ['待上架与追更', '已找到的候选、等待播出的剧集和缺集状态集中管理。'],
  enhance: ['作品维护', '选择已登记范围，核对冻结预检后执行。'],
  automation: ['任务中心', '任务状态、执行报告和计划分开查看。'],
  transfers: ['转存任务', '每条记录都有明确的作品、季集和恢复入口。'],
  overview: ['运行与空间', '核对服务能力、最近动态与存储水位。'],
  lifecycle: ['到期与保护', '管理到期队列、保护作品与坏源黑名单。'],
  configuration: ['集成与网盘', '按用途接入服务，保存后可以单独检查连接。'],
  sources: ['搜索源', '配置可信节点，检查搜索表现。'],
  notifications: ['通知', '管理接收方、通知渠道与发送状态。'],
  tools: ['账号与诊断', '按需更新凭据，验证连接与检查片源。'],
};
