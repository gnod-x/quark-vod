import type { QualityCounts, QualityHint, QualityTier, SeasonInventory } from './types';

export interface QualityBadge {
  text: string;
  title: string;
  tone: '4k' | 'hd' | 'unknown';
}

export function getQualityBadge(quality?: QualityHint, reuseSaved = false): QualityBadge | null {
  const declared = quality?.level?.trim().toLowerCase();
  const label = quality?.label?.trim();
  const twoKLabel = /(?<![a-z0-9])2k(?![a-z0-9])/i.test(label || '');
  const level = (!declared || declared === 'unknown') ? quality?.tier || (twoKLabel ? '2k' : declared) : declared;
  if (!level || level === 'unknown') {
    return reuseSaved ? null : {
      text: '未标注', title: label || '分辨率未标注', tone: 'unknown',
    };
  }
  if (level === '4k') {
    return { text: '4K', title: label || '4K 标注·待实测', tone: '4k' };
  }
  const resolution = label?.match(/(?<!\d)(2160|1080|720|576|480)\s*([pi])(?![a-z])/i);
  const dimensions = label?.match(/(?<!\d)(\d{3,5})\s*[xX×]\s*(\d{3,5})(?!\d)/);
  const named = label?.match(/(?<![a-z0-9])(4k|2k|sd)(?![a-z0-9])/i)?.[1]?.toUpperCase();
  if (named && label?.includes('夸克信息') && !resolution) {
    return { text: named, title: label, tone: named === '4K' ? '4k' : 'hd' };
  }
  if (!resolution && !dimensions && (level === '2k' || quality?.tier === '2k' || named === '2K')) {
    return { text: '2K', title: label || '2K 标注', tone: 'hd' };
  }
  const text = resolution ? `${resolution[1]}${resolution[2].toUpperCase()}`
    : dimensions ? `${dimensions[1]}×${dimensions[2]}` : level.toUpperCase();
  return { text, title: label || text, tone: 'hd' };
}

export const qualityTiers: QualityTier[] = ['4k', '2k', '1080p', '720p', 'sd', 'unknown'];
export function formatQualityCounts(counts?: QualityCounts): Array<{ tier: QualityTier; text: string; tone: QualityBadge['tone'] }> {
  return qualityTiers.filter(tier => Number.isFinite(counts?.[tier]) && counts![tier] > 0).map(tier => ({
    tier, text: `${tier === 'unknown' ? '未标注' : tier.toUpperCase()}×${counts![tier]}`,
    tone: tier === '4k' ? '4k' : tier === 'unknown' ? 'unknown' : 'hd',
  }));
}
export function formatDuration(seconds?: number): string {
  return seconds && Number.isFinite(seconds) && seconds > 0 ? `${Math.max(1, Math.round(seconds / 60))} 分钟` : '';
}
export function formatSeasons(seasons?: SeasonInventory[]): string {
  const sorted = (seasons || []).filter(item => item.season > 0).slice().sort((a, b) => a.season - b.season);
  const label = (season: number) => `S${String(season).padStart(2, '0')}`;
  if (sorted.length > 5) {
    const consecutive = sorted.every((item, index) => index === 0 || item.season === sorted[index - 1].season + 1);
    return consecutive ? `${label(sorted[0].season)}–${label(sorted.at(-1)!.season)}（${sorted.length} 季）`
      : `${sorted.slice(0, 3).map(item => label(item.season)).join(' · ')} 等 ${sorted.length} 季`;
  }
  return sorted.map(item => `${label(item.season)}(${item.videos})`).join(' · ');
}
