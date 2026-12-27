import { useEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { errorMessage, isAbort, LocalNotice } from '../settings/pageSupport';
import type { Envelope, IdentityOption, IdentityPreview } from './types';

export function SourceIdentityPanel({ sourceToken, options, disabled, onRefresh }: {
  sourceToken: string;
  options: IdentityOption[];
  disabled: boolean;
  onRefresh: () => void;
}) {
  const { request } = usePageScope();
  const [choice, setChoice] = useState(options[0]?.token || '');
  const [preview, setPreview] = useState<IdentityPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [polling, setPolling] = useState(false);
  const [notice, setNotice] = useState({ text: '', tone: 'info' as 'info' | 'error' | 'success' });
  const current = useRef(0);
  const selected = options.find(option => option.token === choice);
  const expires = useRef(0);
  const [expired, setExpired] = useState(false);

  useEffect(() => () => { current.current++; }, []);
  useEffect(() => {
    if (!preview) return;
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, expires.current - Date.now()));
    return () => window.clearTimeout(timer);
  }, [preview]);

  async function post<T>(operation: string, token: string): Promise<T & Envelope> {
    const response = await request<T & Envelope>(`/api/admin/cinema/identity-${operation}`, {
      method: 'POST', body: JSON.stringify({ token }), sequenceKey: 'cinema:identity',
    });
    if (response.code === 1) throw new Error(response.msg || '确认未完成，请重新预览。');
    return response;
  }

  useEffect(() => {
    if (!polling) return;
    let active = true;
    let timer = 0;
    const deadline = Date.now() + 30000;
    async function poll() {
      try {
        const result = await post<{ state: string; message: string }>('status', sourceToken);
        if (!active) return;
        setNotice({ text: result.message, tone: result.state === 'error' ? 'error' : 'info' });
        if (result.state === 'running' && Date.now() < deadline) timer = window.setTimeout(() => void poll(), 1000);
        else {
          setPolling(false);
          setBusy(false);
          if (result.state === 'running') setNotice({ text: '解析仍在处理中，可稍后重新检查。', tone: 'info' });
        }
      } catch (error) {
        if (active && !isAbort(error)) {
          setNotice({ text: errorMessage(error), tone: 'error' });
          setPolling(false);
          setBusy(false);
        }
      }
    }
    timer = window.setTimeout(() => void poll(), 500);
    return () => { active = false; window.clearTimeout(timer); };
  }, [polling, sourceToken]);

  async function run(operation: 'preview' | 'confirm' | 'revoke' | 'resolve') {
    if (busy || polling || disabled) return;
    const version = ++current.current;
    setBusy(true);
    setNotice({ text: operation === 'confirm' ? '正在重新核对目录并保存确认…' : '正在核对…', tone: 'info' });
    try {
      if (operation === 'preview') {
        const result = await post<IdentityPreview>('preview', choice);
        if (version !== current.current) return;
        expires.current = Date.now() + result.expires_in * 1000;
        setExpired(false);
        setPreview(result);
        setNotice({ text: '请核对下方作品、目录和分集。确认不会转存或开始播放。', tone: 'info' });
      } else if (operation === 'resolve') {
        const result = await post<{ state: string; message: string }>('resolve', sourceToken);
        if (version !== current.current) return;
        setNotice({ text: result.message, tone: 'info' });
        setPolling(result.state === 'running');
        if (result.state === 'running') return;
      } else {
        await post(operation, operation === 'confirm' ? preview!.preview_token : choice);
        if (version !== current.current) return;
        setPreview(null);
        setNotice({ text: operation === 'confirm' ? '已保存目录确认。' : '已撤销目录确认。', tone: 'success' });
        onRefresh();
      }
    } catch (error) {
      if (version === current.current && !isAbort(error)) setNotice({ text: errorMessage(error), tone: 'error' });
    } finally {
      if (version === current.current && !polling) setBusy(false);
    }
  }

  return <section class="source-identity-panel stack" aria-label="确认分享作品身份">
    <div><h3>确认作品与分集</h3>
      <p class="muted">命名不清楚时，可确认这个分享目录属于当前作品。同目录换集会复用确认，文件变化后重新核验。</p></div>
    <label class="field">待确认目录或文件<select id="cinemaIdentityChoice" value={choice}
      disabled={busy || polling || disabled} onChange={event => {
        current.current++;
        setChoice(event.currentTarget.value);
        setPreview(null);
        setNotice({ text: '', tone: 'info' });
      }}>
      {options.map(option => <option key={option.token} value={option.token}>
        {option.ai_recommended ? 'AI 建议核对 · ' : ''}
        {option.name ? `单文件：${option.name}` : `${option.directory}（${option.files} 个文件）`}
        {option.bound ? ' · 已确认' : option.stale ? ' · 文件已变化' : ''}
      </option>)}
    </select></label>
    {selected?.ai_recommended && <p class="cinema-ai-identity" role="status">
      <span class="chip found">AI 建议核对</span><span class="muted">已高亮推荐目录，可继续使用现有预览和确认。</span>
    </p>}
    <div class="toolbar">
      <button type="button" id="cinemaIdentityPreview" class="button-secondary" disabled={busy || polling || disabled || !choice}
        onClick={() => void run('preview')}>预览分集映射</button>
      <button type="button" class="button-secondary" disabled={busy || polling || disabled}
        onClick={() => void run('resolve')}>智能解析命名</button>
      {selected && (selected.bound || selected.stale) && <button type="button" class="button-secondary"
        disabled={busy || polling || disabled} onClick={() => void run('revoke')}>撤销目录确认</button>}
    </div>
    <LocalNotice id="cinemaIdentityNotice" value={notice} />
    {preview && <div class="stack source-identity-preview">
      <p><strong>{preview.title} {preview.year && `（${preview.year}）`}</strong>
        {preview.season > 0 && ` · 第 ${preview.season} 季`}</p>
      <p class="muted">目录：{preview.directory}</p>
      <ul class="source-identity-mapping">{preview.files.map((file, index) => <li key={`${file.name}-${index}`}>
        <span>{file.episode > 0 ? `第 ${file.episode} 集` : '电影正片'}</span><span>{file.name}</span>
      </li>)}</ul>
      {preview.excluded.length > 0 && <details><summary>未纳入确认的 {preview.excluded.length} 个文件</summary>
        <ul>{preview.excluded.map((file, index) => <li key={index}>{file.name}：{file.reason}</li>)}</ul>
      </details>}
      {expired && <p class="warning" role="status">预览已过期，请重新预览后确认。</p>}
      <button type="button" id="cinemaIdentityConfirm" disabled={busy || polling || disabled || expired}
        aria-busy={busy} onClick={() => void run('confirm')}>确认并记住此映射</button>
    </div>}
  </section>;
}
