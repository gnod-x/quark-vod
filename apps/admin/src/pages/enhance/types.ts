export type ScopeKind = 'work' | 'season' | 'episode' | 'global';
export type ParameterValue = string | number | boolean;
export interface ParameterField {
  name: string;
  type?: string;
  title?: string;
  label?: string;
  required?: boolean;
  default?: ParameterValue;
  minimum?: number;
  maximum?: number;
  min?: number;
  max?: number;
  enum?: ParameterValue[];
  options?: Array<ParameterValue | { label: string; value: ParameterValue }>;
}
export interface Operation {
  id: string;
  title: string;
  scopes?: ScopeKind[];
  preview?: boolean;
  reason?: string;
  status?: string;
  parameters?: ParameterField[] | {
    type?: string;
    properties?: Record<string, Omit<ParameterField, 'name'>>;
    required?: string[];
  };
  fields?: ParameterField[];
}
export interface Feature {
  id: string;
  title: string;
  domain?: string;
  scope_mode?: string;
  scope?: string;
  group?: string;
  status: string;
  available?: boolean;
  configured?: boolean;
  enabled?: boolean;
  reason?: string;
  description?: string;
  last_verified?: string | null;
  verification?: string;
  dependencies?: Array<string | { id: string; title: string }>;
  operations?: Operation[];
  links?: Array<string | { href?: string; url?: string; title?: string; label?: string }>;
}
export interface Work {
  key: string;
  title: string;
  media_type?: string;
  year?: number | null;
  tmdb_id?: string | number;
  variant?: string;
  season?: number;
}
export interface Episode { season?: number; episode?: number; number?: number }
export interface ScopeState {
  work: Work | null;
  seasons: Map<number, number[]>;
  season: string;
  episode: string;
}
export interface PreviewChange {
  person_id?: string | number;
  name?: string;
  [key: string]: unknown;
}
export interface Preview {
  preview_id: string;
  operation_id?: string;
  summary?: unknown;
  changes?: PreviewChange[];
  warnings?: unknown[];
  executable: boolean;
  expires_at?: string;
}
export const scopeNames: Record<ScopeKind, string> = {
  work: '整部作品', season: '指定季', episode: '指定集', global: '全库（显式维护）',
};
export const emptyScope = (): ScopeState => ({ work: null, seasons: new Map(), season: '', episode: '' });
export function normalizeEpisodes(work: Work, episodes: Array<number | Episode>): Map<number, number[]> {
  const result = new Map<number, Set<number>>();
  for (const item of episodes) {
    const season = Number(typeof item === 'number' ? work.season ?? 1 : item.season ?? work.season ?? 1);
    const episode = Number(typeof item === 'number' ? item : item.episode ?? item.number);
    if (!Number.isSafeInteger(season) || season < 0 || season > 999 ||
      !Number.isSafeInteger(episode) || episode < 0 || episode > 99999) continue;
    if (!result.has(season)) result.set(season, new Set());
    result.get(season)?.add(episode);
  }
  return new Map([...result].sort(([a], [b]) => a - b).map(([s, values]) => [s, [...values].sort((a, b) => a - b)]));
}
export function registeredScope(kind: ScopeKind, state: ScopeState, allowed: ScopeKind[]) {
  if (!allowed.includes(kind)) throw Error('当前操作不支持此维护范围，请重新选择。');
  if (kind === 'global') return { kind: 'global' };
  if (!state.work?.key) throw Error('请先选择服务端已登记作品。');
  if (kind === 'work') return { work_key: state.work.key };
  const season = state.season === '' ? NaN : Number(state.season);
  if (!state.seasons.has(season)) throw Error('请选择服务端已登记季号。');
  if (kind === 'season') return { work_key: state.work.key, season };
  const episode = state.episode === '' ? NaN : Number(state.episode);
  if (!state.seasons.get(season)?.includes(episode)) throw Error('请在当前季选择服务端已登记集数。');
  return { work_key: state.work.key, season, episode };
}
export function scopeSummary(kind: ScopeKind, state: ScopeState): string {
  if (kind === 'global') return '全库范围 · 以冻结预检清单为准';
  if (!state.work) return '尚未选择已登记作品';
  return [state.work.title, state.work.year, state.work.variant || '标准版',
    kind !== 'work' ? `第 ${state.season || '未选'} 季` : '整部作品',
    kind === 'episode' ? `第 ${state.episode || '未选'} 集` : ''].filter(Boolean).join(' · ');
}
export function parameterFields(op: Operation): ParameterField[] {
  if (Array.isArray(op.parameters)) return op.parameters;
  if (op.fields) return op.fields;
  const schema = op.parameters;
  return Object.entries(schema?.properties || {}).map(([name, field]) => ({
    ...field, name, required: schema?.required?.includes(name),
    min: field.minimum ?? field.min, max: field.maximum ?? field.max,
    options: field.enum || field.options,
  }));
}
export function secondsRemaining(expiresAt?: string, now = Date.now()): number | null {
  if (!expiresAt) return null;
  const expires = Date.parse(expiresAt);
  return Number.isFinite(expires) ? Math.max(0, Math.ceil((expires - now) / 1000)) : null;
}
export function errorText(error: unknown): string | null {
  if (error instanceof Error && error.name === 'AbortError') return null;
  return error instanceof Error ? error.message : '请求未完成，请重新读取状态。';
}
