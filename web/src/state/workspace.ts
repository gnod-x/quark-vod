import { signal } from '@preact/signals';
import { navigate } from './router';

export type CinemaSection = 'today' | 'library' | 'discover' | 'following';
export const cinemaSection = signal<CinemaSection>('today');
export const cinemaHeroVisible = signal(false);
export const cinemaSearchRequested = signal(0);
export const cinemaDetailRequested = signal(0);
export const launcherOpenRequested = signal(0);
export const adminAttentionCount = signal(0);

export interface PlaybackDockInfo {
  title: string;
  subtitle: string;
  status: string;
  poster?: string;
  mediaType?: 'movie' | 'tv';
  workId?: number;
  jellyfinUrl?: string | null;
  playUrl?: string | null;
  failed?: boolean;
  running?: boolean;
  onPrimary?: () => void;
  onDismiss?: () => void;
}
export const playbackDock = signal<PlaybackDockInfo | null>(null);

export const maintenanceQuery = signal('');
export async function maintainWork(title: string): Promise<boolean> {
  if (!await navigate('#enhance')) return false;
  maintenanceQuery.value = title;
  return true;
}
