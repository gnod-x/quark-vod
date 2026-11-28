import { useEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import InlineNotice from '../../components/InlineNotice';
import { maintenanceQuery } from '../../state/workspace';
import { emptyScope, errorText, normalizeEpisodes, type Episode, type ScopeState, type Work } from './types';

interface Props { value: ScopeState; onChange: (value: ScopeState) => void; collapsed: boolean }
function identity(work: Work) {
  return [work.media_type === 'tv' ? '剧集' : work.media_type === 'movie' ? '电影' : work.media_type,
    work.year, work.tmdb_id ? `TMDB ${work.tmdb_id}` : '', work.variant || '标准版'].filter(Boolean).join(' · ');
}
export default function WorkScopeBar({ value, onChange, collapsed }: Props) {
  const { request } = usePageScope();
  const selection = useRef(0);
  const [query, setQuery] = useState('');
  const [items, setItems] = useState<Work[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  async function search(value = query) {
    setBusy(true);
    try {
      const data = await request<{ items: Work[] }>('/api/admin/workbench/works?' + new URLSearchParams({ query: value.trim(), limit: '40' }), { sequenceKey: 'works' });
      setItems(data.items || []);
      setMessage('');
    } catch (error) { const message = errorText(error); if (message) setMessage(message); }
    finally { setBusy(false); }
  }
  const incoming = maintenanceQuery.value;
  useEffect(() => {
    if (!incoming) return;
    setQuery(incoming);
    maintenanceQuery.value = '';
    void search(incoming);
  }, [incoming]);
  async function choose(key: string) {
    const generation = ++selection.current;
    onChange(emptyScope());
    setBusy(true);
    try {
      const data = await request<{ work: Work; episodes: Array<number | Episode>; diagnostics?: { summary?: string } }>(
        '/api/admin/workbench/works/' + encodeURIComponent(key), { sequenceKey: 'work-detail' });
      if (generation !== selection.current) return;
      if (!data.work?.key) throw Error('服务端未返回已登记作品身份，请重新查询。');
      const seasons = normalizeEpisodes(data.work, data.episodes || []);
      onChange({ work: data.work, seasons, season: String([...seasons.keys()][0] ?? ''), episode: '' });
      setMessage(data.diagnostics?.summary || '范围来自服务端登记身份，不接受文件路径或手填季集。');
    } catch (error) { const message = errorText(error); if (message) setMessage(message); }
    finally { if (generation === selection.current) setBusy(false); }
  }
  return <section id="workScopeCard" class="surface section" data-scope={collapsed ? 'global' : 'work'}>
    <div id="workGlobalHint" hidden={!collapsed} class="toolbar"><strong>全库维护</strong><span class="muted">不使用作品筛选，实际范围由本次只读预检冻结。</span></div>
    <div id="workScopeContent" hidden={collapsed}>
      <div class="section-head"><h2>作品范围</h2><span class="muted">先选已登记作品，再选择季集</span></div>
      <form id="workSearch" class="toolbar" onSubmit={event => { event.preventDefault(); void search(); }}>
        <label class="field">片名或年份<input id="workQuery" type="search" value={query} maxLength={160} onInput={event => setQuery(event.currentTarget.value)} /></label>
        <button type="submit" class="button-secondary" disabled={busy} aria-busy={busy}>查找已登记作品</button>
      </form>
      <div id="workResults" class="work-results" aria-busy={busy}>
        {items?.map(work => <button type="button" key={work.key} class="work-result" onClick={() => void choose(work.key)}>{work.title}<small>{identity(work)}</small></button>)}
        {items?.length === 0 && <p class="empty-state">没有匹配的已登记作品。可先在影视页点播，维护不能接受手填文件路径。</p>}
      </div>
      <div id="workDetail" hidden={!value.work}>
        <div class="section-head"><div><h3 id="workTitle">{value.work?.title}</h3><p id="workIdentity" class="muted">{value.work && identity(value.work)}</p></div>
          <button id="workClear" type="button" class="button-secondary" onClick={() => { ++selection.current; onChange(emptyScope()); }}>清除作品</button></div>
        <div class="form-grid">
          <label id="workSeasonLabel" class="field" hidden={!value.seasons.size}>登记季号<select id="workSeason" value={value.season} onChange={event => onChange({ ...value, season: event.currentTarget.value, episode: '' })}>
            {[...value.seasons.keys()].map(season => <option key={season} value={season}>第 {season} 季</option>)}
          </select></label>
          <label id="workEpisodeLabel" class="field" hidden={!value.seasons.size}>登记集号<select id="workEpisode" value={value.episode} onChange={event => onChange({ ...value, episode: event.currentTarget.value })}>
            <option value="">请选择具体集数</option>{(value.seasons.get(Number(value.season)) || []).map(episode => <option key={episode} value={episode}>第 {episode} 集</option>)}
          </select></label>
        </div>
      </div>
      <p id="workDiagnostics" class="muted">{message}</p>
      {message && <InlineNotice message={message} />}
    </div>
  </section>;
}
