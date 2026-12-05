export interface CinemaItem {
  id: number;
  media_type: 'movie' | 'tv';
  title: string;
  year?: number | string;
  overview?: string;
  poster?: string;
  rating?: number;
  next_air_date?: string
}
export interface Work {
  id: number;
  media_type: 'movie' | 'tv';
  variant: string;
  season?: number;
  episode?: number
}
export interface Episode {
  number: number;
  name?: string;
  aired: boolean
}
export interface Catalogue {
  item: CinemaItem;
  season: number;
  seasons: Array<{
    number: number;
    name?: string
  }
  >;
  episodes: Episode[]
}
export interface Discovery {
  saved: CinemaItem[];
  watching: CinemaItem[];
  trending: CinemaItem[];
  trending_error?: string
}
export interface QualityHint {
  level?: string;
  label?: string;
  evidence?: string;
  verified?: boolean;
}
export interface Source {
  sources?: string[];
  share_url?: string;
  token: string;
  name: string;
  score?: number;
  locked?: boolean;
  quality?: QualityHint;
  size?: number;
  reuse_saved?: boolean;
  ai_reason?: string;
  ai_verified?: boolean
}
export type SourceLookupState = 'idle' | 'searching' | 'found' | 'partial' | 'empty' | 'error';
export interface SourceInspection {
  source: Source;
  state: 'checking' | 'matched' | 'missing' | 'error';
  matchCount: number;
}
export interface SearchMeta {
  original_query?: string;
  corrected_query?: string | null;
  correction_source?: string | null;
  reason?: string;
  ai_enabled?: boolean
}
export interface RawPanItem {
  name: string;
  share_url: string;
  sources?: string[];
  quality?: QualityHint;
  published_at?: string
}
export interface RawPanResponse {
  query: string;
  corrected_query?: string | null;
  correction_source?: string | null;
  reason?: string;
  partial?: boolean;
  total?: number;
  items: RawPanItem[]
}
export interface JobData {
  state: string;
  message: string;
  cleanup_pending?: boolean;
  play_url?: string;
  jellyfin_url?: string
}
export interface Job {
  id: string;
  title: string;
  data: JobData | null;
  message: string;
  sourceName?: string;
  pollError?: string;
  startedAt?: number
}
export interface RetainedTask {
  work: Work;
  catalogue: Catalogue;
  job: Job
}
export interface Envelope {
  code?: number;
  msg?: string
}

export interface Activity {
  id: number;
  scope: number;
  kind: 'smart' | 'sources' | 'files' | 'add' | 'replace' | 'subscribe';
  phase: 'searching' | 'submitting' | 'expanding' | 'subscribing' | 'confirming';
  startedAt: number;
  sourceName?: string;
}
