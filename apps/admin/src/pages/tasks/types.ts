export interface Run {
  id?: string;
  run_id?: string;
  task?: string;
  job?: string;
  operation_id?: string;
  operation_title?: string;
  scope_summary?: string;
  scope_label?: string;
  status: string;
  started_at?: string;
  finished_at?: string;
  queued_at?: string;
  settings_revision?: number;
  dry_run?: boolean;
  error?: string;
  exit_code?: number | null;
  cancel_requested?: boolean;
  progress?: number | Record<string, unknown>;
  result?: unknown;
}
export interface RunEvent {
  cursor?: number;
  stage?: string;
  at?: string;
  timestamp?: string;
  created_at?: string;
  time?: string;
  message?: string;
  error?: string;
  error_code?: string;
  count?: number;
  total?: number;
}
export interface RunDetail {
  run: Run;
  progress?: number | Record<string, unknown>;
  result?: unknown;
  cancel_requested?: boolean;
  cancellable?: boolean;
}
export interface JobSettings { enabled: boolean; schedules: string[]; timeout_seconds: number }
export interface AiSettings {
  enabled: boolean;
  base_url: string;
  primary_model: string;
  fallback_models: string[];
  reasoning: Record<string, string>;
}
export interface AutomationSettings {
  revision: number;
  source?: string;
  enabled: boolean;
  timezone: string;
  ai: AiSettings;
  tasks: Record<string, JobSettings>;
}
export interface Job { id: string; label: string; description?: string }
export interface RunsResponse {
  runs: Run[];
  worker?: { status?: string; updated_at?: string };
  max_active?: number;
}
export function taskError(error: unknown): string | null {
  return error instanceof Error && error.name === 'AbortError' ? null : error instanceof Error ? error.message : '请求未完成，请重新读取状态。';
}
export function activeRun(run: Run): boolean { return run.status === 'queued' || run.status === 'running'; }
