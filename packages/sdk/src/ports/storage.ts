import type { PlaybackIntent } from '../engine/index.ts';

/** Null revision means this job has not supplied a ready target yet. */
export interface IntentBinding {
  readonly job_id: string;
  readonly media_revision: string | null;
}

/** Device storage, not the engine's authoritative record of a cloud write. */
export interface IntentJournal {
  /**
   * 'created' grants the sole right to send, either on first confirmation
   * or after reclaiming an explicitly unsent reservation for the same choice.
   * 'existing' is query-only; 'conflict' means the ID names another choice.
   * A storage failure rejects: it must not be treated as a new reservation.
   */
  reserve(scope: string, intent: PlaybackIntent): Promise<'created' | 'existing' | 'conflict'>;
  /** Only the holder of 'created' may call this, strictly before invoking the engine. */
  markUnsent(scope: string, intent: PlaybackIntent): Promise<void>;
  read(scope: string, operationId: string): Promise<PlaybackIntent | null>;
  /**
   * For an existing exact intent, atomically claim the first job and fill
   * its revision once. Never overwrite either value. Return the committed
   * winner, including on conflict. A null observation only reads the winner.
   * Reject missing/mismatched reservations, corrupt rows and storage failures.
   */
  bind(scope: string, intent: PlaybackIntent, observed: IntentBinding | null): Promise<IntentBinding | null>;
  /** Most recent local operation IDs, not a list of confirmed or pending cloud writes. */
  recent(scope: string): Promise<readonly string[]>;
}

/** Each statement runs atomically; run resolves only after a durable commit. */
export interface DeviceDatabase {
  run(sql: string, params: readonly string[]): Promise<{ changes: number }>;
  all(sql: string, params: readonly string[]): Promise<readonly Record<string, unknown>[]>;
}
