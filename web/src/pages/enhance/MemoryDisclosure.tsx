import { useEffect, useRef, useState } from 'preact/hooks';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import InlineNotice from '../../components/InlineNotice';
import { errorText } from './types';

interface MemoryItem {
  raw_name: string;
  clean_title: string;
  media_type: 'movie' | 'tv' | 'collection';
  year: number | null;
  season: number | null;
  episode: number | null;
  tags: string[];
  is_ad: boolean;
  manual_override?: boolean;
}
interface MemoryList { revision: string; total?: number; items: MemoryItem[] }
interface Editor { item: MemoryItem; revision: string; existing: boolean; baseline: string }
const blank = (): MemoryItem => ({ raw_name: '', clean_title: '', media_type: 'movie', year: null, season: null, episode: null, tags: [], is_ad: false });
const numericFields = [{ key: 'year', title: '年份', min: 1800, max: 2200 }, { key: 'season', title: '季号', min: 0, max: 999 }, { key: 'episode', title: '集号', min: 0, max: 99999 }] as const;
export default function MemoryDisclosure() {
  const { request } = usePageScope();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [list, setList] = useState<MemoryList | null>(null);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState('展开后只读查询识别记忆。');
  const [failed, setFailed] = useState(false);
  const listGeneration = useRef(0);
  const mounted = useRef(true);
  const editorRef = useRef(editor);
  editorRef.current = editor;
  const dirty = Boolean(editor && JSON.stringify(editor.item) !== editor.baseline);
  useDirty('enhance', dirty);
  useEffect(() => () => { mounted.current = false; listGeneration.current++; }, []);
  async function load() {
    if (busy) return;
    const current = ++listGeneration.current;
    setLoading(true); setFailed(false);
    try {
      const data = await request<MemoryList>('/api/admin/workbench/memory?' + new URLSearchParams({ query: query.trim(), limit: '50' }), { sequenceKey: 'memory-list' });
      if (current !== listGeneration.current || !mounted.current) return;
      setList(data);
      // Only an unopened editor can inherit a list revision. Searches never rebase an open editor.
      if (!editorRef.current) {
        const item = blank();
        setEditor({ item, revision: data.revision, existing: false, baseline: JSON.stringify(item) });
      }
      setMessage(`共 ${data.total ?? data.items.length} 条，显示前 ${data.items.length} 条。当前记录的编辑版本独立保留。`);
    } catch (error) { const text = errorText(error); if (text && current === listGeneration.current) { setMessage(text); setFailed(true); } }
    finally { if (current === listGeneration.current && mounted.current) setLoading(false); }
  }
  async function select(item: MemoryItem | null) {
    if (busy || !list) return;
    if (dirty && !await confirmDialog({ title: item ? '切换识别记忆？' : '新增识别记忆？', body: '当前记录有未保存输入，切换将放弃这些修改。', details: [{ label: '当前文件名', value: editor?.item.raw_name || '新记录' }], confirmText: '放弃修改并切换' })) return;
    if (!mounted.current) return;
    const next = item ? { ...blank(), ...item, tags: [...(item.tags || [])] } : blank();
    setEditor({ item: next, revision: list.revision, existing: Boolean(item), baseline: JSON.stringify(next) });
    setFailed(false); setMessage(item ? '正在编辑所选记录。保存仅影响未来识别。' : '新增记忆不会启动 AI、刮削或同步。');
  }
  function update<K extends keyof MemoryItem>(key: K, value: MemoryItem[K]) {
    setEditor(current => current ? { ...current, item: { ...current.item, [key]: value } } : current);
  }
  async function mutate(remove = false) {
    const target = editorRef.current;
    if (!target || busy) return;
    if (remove && !await confirmDialog({ title: '删除这条识别记忆？', body: '后续识别将不再使用这条覆盖。媒体文件与已经完成的识别不会回退。', details: [{ label: '原始文件名', value: target.item.raw_name }, { label: '识别片名', value: target.item.clean_title }], confirmText: '删除识别记忆', tone: 'danger' })) return;
    if (!mounted.current || editorRef.current !== target) return;
    ++listGeneration.current; setLoading(false); setBusy(true); setFailed(false);
    try {
      const normalized: MemoryItem = {
        raw_name: target.item.raw_name.trim(), clean_title: target.item.clean_title.trim(),
        media_type: target.item.media_type, year: target.item.year,
        season: target.item.season, episode: target.item.episode,
        tags: target.item.tags.map(value => value.trim()).filter(Boolean), is_ad: target.item.is_ad,
      };
const data = await request<{ revision: string }>('/api/admin/workbench/memory', { method: remove ? 'DELETE' : 'PUT', sequenceKey: 'memory-mutation', body: JSON.stringify(remove ? { revision: target.revision, raw_name: target.item.raw_name } : {
        revision: target.revision, item: normalized }) });
      if (!mounted.current) return;
      const next = remove ? blank() : normalized;
      setEditor({ item: next, revision: data.revision, existing: !remove, baseline: JSON.stringify(next) });
      setList(current => current ? { ...current, revision: data.revision, items: remove ? current.items.filter(item => item.raw_name !== target.item.raw_name) : [next, ...current.items.filter(item => item.raw_name !== next.raw_name)] } : null);
      let refreshFailed = false;
      try {
        const refreshed = await request<MemoryList>('/api/admin/workbench/memory?' +
          new URLSearchParams({ query: query.trim(), limit: '50' }), { sequenceKey: 'memory-list' });
        if (!mounted.current) return;
        // The authoritative list may advance again. Keep the successful editor's revision separate.
        setList(refreshed);
      } catch (error) {
        if (!errorText(error)) return;
        refreshFailed = true;
      }
      setMessage((remove ? '识别记忆已删除，没有删除媒体文件。' : '识别记忆已保存，没有触发任务。') +
        (refreshFailed ? ' 列表刷新失败，请重新查询。' : ''));
      setFailed(refreshFailed);
      notify(remove ? '识别记忆已删除。' : '识别记忆已保存。', 'success');
    } catch (error) { const text = errorText(error); if (text) { setMessage(text + ' 当前输入已保留，编辑版本未变化；请先复制修改，再查询并选择最新记录合并。'); setFailed(true); } }
    finally { if (mounted.current) setBusy(false); }
  }
  return <details id="memoryDisclosure" class="surface section maintenance-disclosure" open={open} onToggle={event => { const value = event.currentTarget.open; setOpen(value); if (value && !list && !loading) void load(); }}>
    <summary>识别记忆 · 单条查询与编辑{dirty ? ' · 有未保存修改' : ''}</summary>
    <p class="muted">仅影响未来文件名识别，不修改已有 STRM / NFO，不启动 AI、刮削或旧同步。</p>
    <div id="memoryMessage"><InlineNotice message={message} tone={failed ? 'error' : undefined} /></div>
<form id="memorySearch" class="toolbar" onSubmit={event => { event.preventDefault(); void load(); }}><label class="field">文件名或片名<input id="memoryQuery" type="search" maxLength={160} value={query} onInput={event => setQuery(event.currentTarget.value)}
      /></label><button type="submit" class="button-secondary" disabled={busy || loading}>查询记忆</button><button id="memoryNew" type="button" class="button-secondary" disabled={!list || busy} onClick={() => void select(null)}>新增记忆</button></form>
<div id="memoryList" class="work-results" aria-busy={loading}>{list?.items.map(item => <button key={item.raw_name} type="button" class="work-result" disabled={busy} onClick={() => void select(item)}>{item.raw_name} → {item.clean_title || '未命名'}{
      item.manual_override ? ' · 手动覆盖' : ''}</button>)}{list?.items.length === 0 && <p class="empty-state">没有匹配的识别记忆，可调整关键词或新增一条。</p>}</div>
    <form id="memoryForm" onSubmit={event => { event.preventDefault(); void mutate(); }}>
      <fieldset id="memoryFields" class="plain-fieldset" disabled={!editor || busy}><div class="form-grid">
        <label class="field field-wide">原始文件名<input id="memory-raw_name" required maxLength={500} readOnly={editor?.existing} value={editor?.item.raw_name || ''} onInput={event => update('raw_name', event.currentTarget.value)} /></label>
        <label class="field">识别片名<input id="memory-clean_title" required maxLength={200} value={editor?.item.clean_title || ''} onInput={event => update('clean_title', event.currentTarget.value)} /></label>
<label class="field">媒体类型<select id="memory-media_type" value={editor?.item.media_type || 'movie'} onChange={event => update('media_type', event.currentTarget.value as MemoryItem['media_type'])}><option value="movie">电影</option>
          <option value="tv">剧集</option><option value="collection">合集</option></select></label>
{numericFields.map(field => <label key={field.key} class="field">{field.title}<input id={'memory-' + field.key} type="number" min={field.min} max={field.max} value={editor?.item[field.key] ?? ''} onInput={event => update(field.key,
          event.currentTarget.value === '' ? null : Number(event.currentTarget.value))} /></label>)}
        <label class="field">标签（每行一个）<textarea id="memory-tags" value={editor?.item.tags.join('\n') || ''} onInput={event => update('tags', event.currentTarget.value.split('\n'))} /></label>
        <label class="check"><input id="memory-is_ad" type="checkbox" checked={editor?.item.is_ad || false} onChange={event => update('is_ad', event.currentTarget.checked)} />明确标记为广告</label>
</div><div class="toolbar save-bar"><button type="submit" class="button" disabled={busy}>保存这条记忆</button><button id="memoryDelete" type="button" class="button-danger" hidden={!editor?.existing} disabled={busy} onClick={() => void mutate(true)}>
        删除这条记忆</button><span class={dirty ? 'dirty-indicator' : 'muted'} role="status">{dirty ? '当前有未保存的修改' : '当前输入与编辑版本一致'}</span></div></fieldset>
    </form>
  </details>;
}
