import type { ComponentChildren } from 'preact';
import { redactText } from '../core/format';
import { ResponsiveTable } from './ResponsiveTable';

const labels: Record<string, string> = {
  work: '作品', diagnostics: '检查结果', title: '片名', tmdb_id: 'TMDB ID',
  media_type: '类型', year: '年份', season: '季号', episode: '集号', variant: '版本',
  count: '数量', files: '文件', files_checked: '已检查文件', files_changed: '计划变更文件',
  counts: '分类计数', missing_nfo: '缺失 NFO', rules: '规则', intents: '未确认写入',
  revision: '版本', status: '状态', scope: '范围', parameters: '参数', file: '文件',
  action: '计划动作', bytes: '字节', changed: '已修改', changes: '变更数',
  missing: '缺失', warnings: '警告', protection: '播放保护', available: '可用',
  configured: '已配置', summary: '摘要', reason: '原因', person_id: '演员 ID',
  name: '名称', intro_start: '片头起点', intro_end: '片头结束', outro_duration: '片尾时长',
  strm: '播放入口', metadata: '元数据', subtitles: '字幕', images: '图片',
  kind: '类型', field: '字段', before: '变更前', after: '变更后', line: '行号',
  diff: '差异', diff_truncated: '差异已截断', error: '错误', code: '错误码',
  message: '说明', total: '总数', processed: '已处理', skipped: '已跳过',
  created: '已创建', updated: '已更新', deleted: '已删除', remaining: '剩余',
  completed: '已完成', failed: '失败', partial: '部分完成', unknown: '结果待确认',
  operation_id: '维护操作', run_id: '任务 ID', exit_code: '退出码', dry_run: '演练',
  elapsed_seconds: '耗时（秒）', duration_seconds: '耗时（秒）', checked: '已检查',
  candidates: '候选项', locked: '锁定', enabled: '已开启', matched: '已匹配',
  orphan_images: '未引用图片', orphan_entities: '孤立人物实体', source: '来源',
  target: '目标', fingerprint: '文件指纹', protected: '受保护', complete: '完成',
  required: '必需', details: '详情', verified: '已核验', last_verified: '最近验证'
};

const actions: Record<string, string> = {
  blank_ad_dialogue: '清空广告对白，保留时间轴', update: '更新', create: '创建',
  delete: '删除', apply: '应用规则', inspect: '只读检查', skip: '跳过'
};


const scalar = (value: unknown): string => value == null || value === '' ? '（空）'
  : typeof value === 'boolean' ? value ? '是' : '否' : redactText(value);
const record = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);
export const reportLabel = (key: string): string => labels[key] ?? key;
export const diffRows = (change: unknown): Array<Record<string, unknown>> =>
  record(change) && Array.isArray(change.diff) ? change.diff.filter(record) : [];

function Changes({ changes }: { changes: unknown[] }) {
  if (!changes.length) return <p className="help">没有计划中的文件差异。</p>;
  return <div className="change-list report-changes">
    {changes.slice(0, 200).map((change, index) => {
      if (!record(change)) return <p key={index}>{scalar(change)}</p>;
      const diff = diffRows(change);
      const fields = diff.some((row) => Object.hasOwn(row, 'field'));
      const lines = diff.some((row) => Object.hasOwn(row, 'line'));
      return <section className="report-file" key={index}>
        {Boolean(change.file) && <h4>{scalar(change.file)}</h4>}
        {fields ? <div className="report-diff"><ResponsiveTable rows={diff} rowKey={(row) => String(row.field)} columns={[
          { key: 'field', label: '字段', render: (row) => reportLabel(String(row.field)) },
          { key: 'before', label: '变更前', render: (row) => <span className="diff-before">{scalar(row.before)}</span> },
          { key: 'after', label: '变更后', render: (row) => <span className="diff-after">{scalar(row.after)}</span> },
        ]} /></div> : lines ? <div className="subtitle-diff report-subtitle-diff"><ResponsiveTable rows={diff}
          rowKey={(row) => String(row.line)} columns={[
            { key: 'line', label: '行号', render: (row) => scalar(row.line) },
            { key: 'before', label: '命中文本', render: (row) => <del>{scalar(row.before)}</del> },
            { key: 'action', label: '动作', render: (row) => actions[String(row.action)] ?? '清空广告对白，保留时间轴' },
          ]} /></div> : <ReportNode value={change} depth={1} />}
        {Boolean(change.diff_truncated) && <p className="notice warning">差异已截断。请缩小范围后重新预检。</p>}
      </section>;
    })}
    {changes.length > 200 && <p className="notice warning">文件列表已截断，仅显示前 200 项。</p>}
  </div>;
}
function ReportNode({ value, depth }: { value: unknown; depth: number }): ComponentChildren {
  if (value == null || typeof value !== 'object') return <span>{scalar(value)}</span>;
  if (depth > 5) return <pre className="json-report">{redactText(JSON.stringify(value, null, 2))}</pre>;
  if (Array.isArray(value)) return <ul className="report-list">
    {value.slice(0, 200).map((item, i) => <li key={i}><ReportNode value={item} depth={depth + 1} /></li>)}
    {value.length > 200 && <li>仅显示前 200 条，请缩小范围查看。</li>}
  </ul>;
  return <dl className="structured-report">{Object.entries(value).map(([key, item]) =>
    <div key={key}><dt>{reportLabel(key)}</dt><dd>
      {key === 'changes' && Array.isArray(item) ? <Changes changes={item} /> : <ReportNode value={item} depth={depth + 1} />}
    </dd></div>)}</dl>;
}
export function ReportViewer({ value }: { value: unknown }) {
  return <div className="report-viewer"><ReportNode value={value} depth={0} /></div>;
}
export default ReportViewer;
