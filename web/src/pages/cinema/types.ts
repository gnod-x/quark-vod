export interface CinemaItem {
  id: number;
  media_type: 'movie' | 'tv';
  title: string;
  variety?: boolean;
  season?: number;
  cat?: string;
  year?: number | string;
  overview?: string;
  poster?: string;
  rating?: number;
  saved?: boolean;
  in_library?: boolean;
  source_status?: 'saved' | 'in_library' | 'unchecked';
  next_air_date?: string
}
export interface LibraryPage {
  items: CinemaItem[];
  total: number;
  offset: number;
  limit: number;
  has_more: boolean;
}
export interface Work {
  id: number;
  media_type: 'movie' | 'tv';
  variant: string;
  season?: number;
  episode?: number
}
export type ProgrammeKind = 'main' | 'bonus' | 'behind' | 'preview' | 'special';
export type FollowScope = 'main' | 'bonus' | 'all';
export interface Segment {
  label?: string;
  tracked?: boolean;
  issue?: number | null;
  part?: string;
  air_date?: string;
  kind?: ProgrammeKind;
}
export interface Programme {
  subscribed: boolean;
  follow: FollowScope;
  status: 'specials' | 'unbound' | 'ok' | 'partial' | 'unavailable' | 'uncached';
  pending: Segment[];
}
export interface Episode extends Segment {
  local?: boolean;
  number: number;
  name?: string;
  aired: boolean;
  saved?: boolean;
  in_library?: boolean;
  strm_state?: 'live' | 'pending' | 'none';
  locked_tier?: string;
}
export interface SeasonLock {
  has_lock: boolean;
  share_title?: string;
  share_url?: string;
  preferred_tier?: string;
  quality_label?: string;
  dir_prefix?: string;
  source?: string;
  locked_episodes?: number;
  library_episodes?: number;
  saved_episodes?: number;
  aired_episodes?: number;
  updated_at?: number;
}
export interface Catalogue {
  item: CinemaItem;
  subscribed?: boolean;
  season: number;
  seasons: Array<{
    number: number;
    name?: string
  }
  >;
  episodes: Episode[];
  season_lock?: SeasonLock | null;
  programme?: Programme;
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
  tier?: QualityTier;
  width?: number;
  height?: number;
  duration?: number;
  fps?: number;
}
export type QualityTier = '4k' | '2k' | '1080p' | '720p' | 'sd' | 'unknown';
export type QualityCounts = Record<QualityTier, number>;
export interface SeasonInventory {
  season: number;
  videos: number;
  episodes: number;
  quality_counts: QualityCounts;
}
export interface ShareSummary {
  status: 'ok' | 'truncated' | 'dead' | 'zip_only' | 'empty_media' | 'error';
  quality_counts: QualityCounts;
  scope_quality_counts: QualityCounts;
  best_quality: QualityHint;
  scope_best_quality: QualityHint;
  matched_best_quality: QualityHint;
  seasons: SeasonInventory[];
  match_count: number;
  total_videos: number;
  banned_videos: number;
  archive_count: number;
  subtitle_count: number;
  dir_count: number;
  max_depth_seen: number;
  truncated: boolean;
  truncation_reason: string;
  checked_at: number;
  ai_identity?: AIIdentity;
  can_auto_select?: boolean;
  pending_count?: number;
  runtime_minutes?: number;
  duration_warnings?: number;
  coverage?: string;
  reasons?: { code: string; count: number }[];
}
export interface AIIdentity {
  mode: 'auto' | 'hint';
  matched_dir: string;
  confidence: number;
  anti_censor_note?: string;
  reason?: string;
}
export interface TreeFileItem {
  name: string;
  relative_path: string;
  size: number;
  duration?: number;
  quality?: QualityHint;
  ban?: boolean;
  matched?: boolean;
  filter_reason?: string;
  season_hint?: number;
  episode_hint?: number;
}
export interface TreeDirGroup { dir: string; files: TreeFileItem[] }
export type InspectionState = 'checking' | 'matched' | 'missing' | 'needs_resolution' | 'conflict' | 'incomplete' | 'dead' | 'zip_only' | 'empty_media' | 'error';
export interface IdentityOption {
  token: string;
  directory: string;
  files: number;
  name?: string;
  bound: boolean;
  stale: boolean;
  ai_recommended?: boolean;
}
export interface IdentityPreview {
  preview_token: string;
  title: string;
  year: string;
  season: number;
  directory: string;
  files: Array<{ name: string; episode: number; size: number }>;
  excluded: Array<{ name: string; reason: string }>;
  expires_in: number;
}
export interface CandidateInspection {
  state: InspectionState;
  matchCount: number;
  summary?: ShareSummary;
  tree?: TreeDirGroup[];
  files?: Source[];
  identity_options?: IdentityOption[];
  error?: string;
}
export interface BatchInspectResultItem {
  token: string;
  state: InspectionState;
  match_count: number;
  quality?: QualityHint;
  summary?: ShareSummary;
  error?: string;
}
export interface RawInspection {
  token: string;
  name: string;
  share_url: string;
  state: InspectionState;
  quality?: QualityHint;
  summary?: ShareSummary;
  tree?: TreeDirGroup[];
  error?: string;
}
export interface Source {
  sources?: string[];
  share_url?: string;
  token: string;
  name: string;
  score?: number;
  locked?: boolean;
  season_locked?: boolean;
  quality?: QualityHint;
  size?: number;
  reuse_saved?: boolean;
  path?: string;
  duration?: number;
  summary?: ShareSummary;
  inspection_state?: InspectionState;
  match_count?: number;
  ai_reason?: string;
  ai_verified?: boolean
}
export type SourceLookupState = 'idle' | 'searching' | 'found' | 'partial' | 'empty' | 'error';
export interface SourceInspection extends CandidateInspection {
  source: Source;
}
export interface SearchMeta {
  original_query?: string;
  corrected_query?: string | null;
  correction_source?: string | null;
  reason?: string;
  ai_enabled?: boolean
}
export interface RawPanItem {
  token?: string;
  name: string;
  share_url: string;
  sources?: string[];
  quality?: QualityHint;
  published_at?: string;
  summary?: ShareSummary;
  inspection_state?: InspectionState;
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
  jellyfin_url?: string;
  season_sync?: { populated_count: number; locked_count: number; preferred_tier?: string };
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
  kind: 'smart' | 'sources' | 'files' | 'add' | 'replace' | 'subscribe' | 'unsubscribe' | 'populate';
  phase: 'searching' | 'submitting' | 'expanding' | 'subscribing' | 'unsubscribing' | 'confirming' | 'populating';
  startedAt: number;
  sourceName?: string;
}


export interface SourcesResponse {
  candidates: Source[];
  saved_unconfirmed?: boolean;
  partial?: boolean;
  batch_inspect_available?: boolean;
  can_deep_search?: boolean;
  deep_searched?: boolean;
}
