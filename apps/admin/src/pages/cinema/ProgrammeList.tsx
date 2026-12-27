import type { Catalogue, Episode, Programme, ProgrammeKind, Segment } from './types';

const names: Record<ProgrammeKind, string> = {
  main: '正片', bonus: '加更', behind: '花絮', preview: '预告', special: '特别篇',
};
const messages: Record<Programme['status'], string> = {
  ok: '已核对同季片源',
  unbound: '选定片源后可检查本季新内容',
  partial: '部分同季片源未完成检查',
  unavailable: '片源暂时不可读，稍后可重试',
  uncached: '点击“检查新一期”可读取同季片源',
  specials: '按特别篇原始编号展示，不计入正片进度',
};
export function programmeLabel(ep: Segment) {
  const kind = names[ep.kind ?? 'main'];
  return ep.issue ? `第${ep.issue}期${ep.part || ''}${ep.kind === 'main' ? '' : ' · ' + kind}` : kind;
}

interface Props {
  catalogue: Catalogue;
  programme: Programme;
  current?: number;
  disabled: boolean;
  saved: (episode: Episode) => boolean;
  pending: (episode: Episode) => boolean;
  onChoose: (episode: Episode) => void;
}

export function ProgrammeList({ catalogue, programme, current, disabled, saved, pending, onChoose }: Props) {
  const groups = new Map<number, Episode[]>();
  for (const ep of catalogue.episodes) {
    const issue = ep.issue || 0;
    const group = groups.get(issue) || [];
    group.push(ep);
    groups.set(issue, group);
  }
  const latest = catalogue.episodes.filter(ep => ep.aired && ep.kind === 'main').at(-1);
  const sections = [...groups].sort(([a], [b]) => b - a);
  const recent = programme.pending.filter(ep => ep.kind === 'main');
  const extras = programme.pending.filter(ep => ep.kind !== 'main');
  const otherExtras = extras.filter(ep => !ep.issue || !groups.has(ep.issue));
  const showExtra = (ep: Segment, i: number) => <li key={i}>
    {ep.air_date} · {ep.label || programmeLabel(ep)} · {ep.tracked ? '追更已发现' : '待确认'}
  </li>;
  const button = (ep: Episode) => {
    const state = !ep.aired ? '未播' : saved(ep) ? '已转存' : pending(ep) ? '已入库' : '未入库';
    const label = ep.issue ? (ep.kind === 'main' ? ep.part || '正片' : names[ep.kind ?? 'special'] + (ep.part || ''))
      : ep.name || `${programmeLabel(ep)} ${ep.number}`;
    return <button key={ep.number} type="button" aria-pressed={current === ep.number}
      disabled={disabled || !ep.aired} class={saved(ep) ? 'episode-saved' : pending(ep) ? 'episode-in-library' : ''}
      aria-label={`${programmeLabel(ep)} ${ep.name || ''} ${state}`}
      title={[ep.name, ep.air_date, state].filter(Boolean).join(' · ')} onClick={() => onChoose(ep)}>
      <strong>{label}</strong>
      <small>{[ep.air_date?.slice(5), ep.local ? '本地已确认' : state].filter(Boolean).join(' · ')}</small>
    </button>;
  };

  return <div class="programme">
    {latest?.issue && <strong>更新至{programmeLabel(latest)}</strong>}
    <p role="status" class="muted">{messages[programme.status]}</p>
    {recent.map(ep => <p key={programmeLabel(ep) + ep.air_date} class="programme-new">
      {programmeLabel(ep)} · {ep.air_date} · {ep.tracked ? '追更' : '网盘'}已发现，待确认分集
    </p>)}
    <div id="cinemaEpisodes" class="programme-list" aria-label="选择节目期数">
      {sections.map(([issue, entries]) => {
        const active = entries.some(ep => ep.number === current);
        const main = entries.filter(ep => ep.kind === 'main');
        const other = entries.filter(ep => ep.kind !== 'main');
        const tentative = extras.filter(ep => ep.issue === issue);
        const extraCount = other.length + tentative.length;
        const label = issue ? `第${issue}期` : main.length ? '其他节目' : '其他内容';
        const parts = main.map(ep => ep.part || '正片').join(' / ');
        return <details class="programme-row" key={issue} open={active}>
          <summary><strong>{label}</strong>
            <span class="muted">{[parts, extraCount ? `${extraCount} 条附加内容` : ''].filter(Boolean).join(' · ')}</span>
          </summary>
          {main.length > 0 && <div class="programme-clips">{main.map(button)}</div>}
          {other.length > 0 && <div class="programme-clips extras">{other.map(button)}</div>}
          {tentative.length > 0 && <ul>{tentative.map(showExtra)}</ul>}
        </details>;
      })}
    </div>
    {otherExtras.length > 0 && <details class="programme-row">
      <summary><strong>网盘附加内容</strong><span class="muted">{otherExtras.length} 条待确认</span></summary>
      <p class="muted">尚未对应到正式分集，不影响正片进度。</p>
      <ul>{otherExtras.map(showExtra)}</ul>
    </details>}
  </div>;
}
