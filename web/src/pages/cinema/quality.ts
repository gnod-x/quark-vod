import type { QualityHint } from './types';

export interface QualityBadge {
  text: string;
  title: string;
  tone: '4k' | 'hd' | 'unknown';
}

export function getQualityBadge(quality?: QualityHint, reuseSaved = false): QualityBadge | null {
  const level = quality?.level?.trim().toLowerCase();
  const label = quality?.label?.trim();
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
  const text = resolution ? `${resolution[1]}${resolution[2].toUpperCase()}`
    : dimensions ? `${dimensions[1]}×${dimensions[2]}` : level.toUpperCase();
  return { text, title: label || text, tone: 'hd' };
}
