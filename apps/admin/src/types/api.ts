export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonValue[] | { [key: string]: JsonValue };
export interface ApiFailure { code?: string; error?: string; detail?: unknown }
export interface WorkSummary {
  key: string; title: string; year?: number | null; media_type?: string; variant?: string;
  cat?: string; season_count?: number; episode_count?: number;
}
export interface Feature {
  id: string; title: string; group: string; status: string; enabled: boolean;
  available: boolean; configured: boolean; reason?: string; operations: string[];
  domain: string; scope_mode: 'work' | 'global' | 'mixed' | 'external' | 'retired';
  scope?: unknown; links?: unknown; last_verified?: unknown; verification?: unknown;
}
export interface AutomationRun {
  id: string; task: string; status: string; operation_title?: string; scope_summary?: string;
  started_at?: number | null; finished_at?: number | null; result?: unknown;
}
