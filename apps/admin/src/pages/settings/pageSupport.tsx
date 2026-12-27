import type {
  ComponentChildren
} from 'preact';
import { InlineNotice } from '../../components/InlineNotice';
export type NoticeState = {
  text: string;
  tone?: 'info' | 'success' | 'warning' | 'error'
};
export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '请求未完成，请稍后重试。';
}
export function isAbort(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError';
}
export function number(value: number | null | undefined,
  digits = 1): string {
  return typeof value === 'number' && Number.isFinite(value)
  ? value.toLocaleString('zh-CN',
    {
      maximumFractionDigits: digits
    }) : '—';
}
export function date(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return '尚无记录';
  const parsed = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString('zh-CN',
    {
      hour12: false
    });
}
const states: Record<string,
string> = {
  checking: '正在核对文件',
  preparing: '正在准备播放',
  submitted: '等待转存结果',
  submitting: '正在提交',
  idle: '空闲',
  pending: '等待处理',
  searching: '正在搜索',
  found: '已找到',
  saving: '正在转存',
  done: '已保存',
  failed: '失败',
  cleaned: '已清理',
  queued: '已排队',
  running: '正在执行',
  ready: '就绪',
  preserved: '保留原源',
  complete: '已完成',
  partial: '部分完成',
  unknown: '待核实',
  closed: '正常',
  open: '熔断中',
  half_open: '恢复探测',
  ok: '核验通过',
  healthy: '健康',
  missing: '片源缺失',
  invalid: '身份或片源无效',
  locked: '已锁定',
};
export function state(value?: string): string {
  return value ? states[value] || value : '待核实';
}
export function splitList(value: string): string[] {
  return [...new Set(value.split(/[,\n，、]+/).map(item => item.trim()).filter(Boolean))];
}
export function LocalNotice({
    id,
    value
  }
  : {
    id: string;
    value: NoticeState
  }) {
  return <div id={
    id
  }
  tabIndex={
    -1
  }
  hidden={!value.text}>
  <InlineNotice message={
    value.text
  }
  tone={
    value.tone
  }
  />
  </div>;
}
export function PageHeading({
    title,
    children,
    actions
  }
  : {
    title: string;
    children?: ComponentChildren;
    actions?: ComponentChildren
  }) {
  return <header class="page-heading">
  <div>
  <h1>{
    title
  }
  </h1>{
    children && <p class="muted">{
      children
    }
    </p>
  }
  </div>{
    actions && <div class="toolbar">{
      actions
    }
    </div>
  }
  </header>;
}
export function safePublicUrl(value: string | undefined): string | undefined {
  if (!value) return undefined;
  try {
    const url = new URL(value,
      location.href);
    return ['http:',
      'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : undefined;
  }
  catch {
    return undefined;
  }
}
