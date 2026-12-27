import { number } from '../settings/pageSupport';
import { formatDuration, formatQualityCounts, formatSeasons, getQualityBadge } from './quality';
import type { QualityCounts, QualityHint, ShareSummary, TreeDirGroup } from './types';

export function QualityChip({ quality, reuseSaved, fullLabel = false }: {
  quality?: QualityHint; reuseSaved?: boolean; fullLabel?: boolean;
}) {
  const badge = getQualityBadge(quality, reuseSaved);
  if (!badge) return null;
  const className = 'chip quality-chip' + (badge.tone === '4k' ? '' : ` quality-chip-${badge.tone}`);
  return <span class={className} title={badge.title}>{fullLabel ? quality?.label?.trim() || badge.text : badge.text}</span>;
}

export function QualityCountsChips({ counts }: { counts?: QualityCounts }) {
  return <span class="source-inventory-counts">{formatQualityCounts(counts).map(badge =>
    <span key={badge.tier} class={'chip inventory-count' + (badge.tone === '4k' ? ' inventory-count-4k' : '')}>{badge.text}</span>)}</span>;
}

export function InventoryMeta({ summary }: { summary?: ShareSummary }) {
  if (!summary) return null;
  const seasons = (summary.seasons || []).filter(item => item.season > 0).map(item => item.season).sort((a, b) => a - b);
  const label = (season: number) => `S${String(season).padStart(2, '0')}`;
  const consecutive = seasons.every((season, index) => index === 0 || season === seasons[index - 1] + 1);
  const coverage = seasons.length > 1 && consecutive ? `${label(seasons[0])}–${label(seasons.at(-1)!)}`
    : seasons.slice(0, 5).map(label).join(' · ') + (seasons.length > 5 ? ` 等 ${seasons.length} 季` : '');
  return <div class="source-inventory-meta">
    <QualityCountsChips counts={summary.quality_counts} />
    {coverage && <small class="muted">含 {coverage}</small>}
    {summary.truncated && <span class="chip partial">部分扫描</span>}
  </div>;
}

export function ShareProfileSummary({ summary, television = false }: { summary: ShareSummary; television?: boolean }) {
  const seasons = formatSeasons(summary.seasons);
  const ai = summary.ai_identity;
  const reasons = summary.reasons || [];
  const platform = reasons.some(row => row.code === 'unknown_platform');
  const edition = reasons.some(row => row.code === 'ambiguous_edition');
  return <section class="cinema-profile-summary" aria-label="分享包内汇总">
    <p class="cinema-profile-totals">视频 {summary.total_videos} · 目录 {summary.dir_count} · 最深 {summary.max_depth_seen} 层
      {summary.banned_videos > 0 && <span> · 已封禁 {summary.banned_videos}</span>}
      {summary.archive_count > 0 && <span> · 压缩包 {summary.archive_count}</span>}
      {summary.subtitle_count > 0 && <span> · 字幕 {summary.subtitle_count}</span>}
    </p>
    {summary.truncated && <p class="warning" role="status">部分扫描尚未完成，未列出不代表不存在。{summary.truncation_reason && `（${summary.truncation_reason}）`}</p>}
    {(summary.pending_count ?? 0) > 0 && <p class="warning" role="status">
      有 {summary.pending_count} 个文件待确认。{platform && '发行平台尚未识别。'}{edition && '版本标注不明确。'}
      请在全部文件树中核对原因。
    </p>}
    {(summary.duration_warnings ?? 0) > 0 && <p class="warning" role="status">
      有 {summary.duration_warnings} 个匹配文件与参考片长 {summary.runtime_minutes} 分钟相差较大，请核对版本。
    </p>}
    <div class="cinema-profile-counts"><span class="muted">全包清晰度</span><QualityCountsChips counts={summary.quality_counts} /></div>
    {television && <div class="cinema-profile-counts"><span class="muted">本季清晰度</span><QualityCountsChips counts={summary.scope_quality_counts} /></div>}
    {seasons && <p class="muted">覆盖季：{seasons}</p>}
    {ai && <p class="cinema-ai-identity" role="status">
      <span class="chip found">{ai.mode === 'auto' ? 'AI 自动识别' : 'AI 建议核对'}</span>
      <span class="muted">目录：{ai.matched_dir || '根目录'} · {ai.reason || ai.anti_censor_note || '反审核命名已纳入判断'}</span>
    </p>}
  </section>;
}

export function ShareFileTree({ tree }: { tree: TreeDirGroup[] }) {
  return <div class="cinema-file-tree" aria-label="只读分享目录树">
    {tree.map((group, index) => <details open key={`${group.dir}-${index}`}>
      <summary><span class="cinema-tree-dir">{group.dir || '根目录'}</span><span class="muted cinema-tree-count">（{group.files.length}）</span></summary>
      {group.files.length ? <ul>{group.files.map((file, fileIndex) => <li key={`${file.relative_path}-${fileIndex}`}>
        <strong>{file.name}</strong>
        <div class="cinema-tree-file-meta">
          <QualityChip quality={file.quality} />
          <span class="muted">{number(file.size / 1073741824, 2)} GiB</span>
          {formatDuration(file.duration) && <span class="muted">{formatDuration(file.duration)}</span>}
          {file.matched ? <span class="chip found">当前集匹配</span>
            : file.filter_reason && <span class="chip inventory-reason">{file.filter_reason}</span>}
        </div>
      </li>)}</ul> : <p class="muted">此目录无已列出的视频或字幕。</p>}
    </details>)}
  </div>;
}
