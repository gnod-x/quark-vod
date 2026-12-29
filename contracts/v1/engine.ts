/**
 * Platform-independent contract. Adapters validate untrusted data before
 * exposing it here. References are opaque and scoped, not paths or drive IDs.
 */
export type Evidence = 'probe' | 'metadata' | 'filename' | 'directory' | 'share_title';
export type Hint = Readonly<{ value: string; evidence: Evidence }> | null;
export type MediaSpec = Readonly<{ resolution: Hint; dynamic_range: Hint; video_codec: Hint }>;

export type { ContractError, ContractErrorCode, DeviceErrorResponse, RecoveryAction } from './errors.ts';

export interface WorkIdentity {
  readonly category: string;
  readonly title: string;
  readonly season: number;
  readonly episode: number;
  readonly variant: '' | 'hdr' | 'sdr' | 'dubbed' | 'remux';
}

/** A saved record is neither a selection handle nor proof that the media still exists. */
export interface SavedEntry extends WorkIdentity {
  readonly entry_ref: string;
  readonly size_bytes: number | null;
  readonly spec: MediaSpec;
}

interface LibraryPageBase {
  readonly contract_version: 1;
  readonly scope: string;
  readonly items: readonly SavedEntry[];
}

/** Only offset-only v1 servers may omit the cursor. Null explicitly ends traversal. */
export type SavedPage = LibraryPageBase & { readonly offset: number } & (
  | { readonly next_offset: null; readonly next_cursor?: null }
  | { readonly next_offset: number; readonly next_cursor?: string }
);

/** A cursor resumes below the last entry. It carries no absolute row position. */
export interface CursorSavedPage extends LibraryPageBase {
  readonly offset: null;
  readonly next_offset: null;
  readonly next_cursor: string | null;
}

export type LibraryPage = SavedPage | CursorSavedPage;

export interface Choice {
  readonly choice_ref: string;
  readonly display_name: string;
  readonly size_bytes: number | null;
  readonly spec: MediaSpec;
  readonly availability: 'selectable' | 'needs_confirmation' | 'unavailable';
}

export type ChoicePage = Readonly<{
  contract_version: 1;
  source_ref: string;
  inventory_complete: boolean;
  choices: readonly Choice[];
}> & (
  | { readonly has_more: false; readonly next_cursor: null }
  | { readonly has_more: true; readonly next_cursor: string }
);

// No display metadata, raw file ID, URL or inferred fallback in this command.
export interface PlaybackIntent {
  readonly operation_id: string;
  readonly choice_ref: string;
}

export type PendingState = 'accepted' | 'checking' | 'saving' | 'saved';
export type ReasonState = 'preserved' | 'needs_review' | 'failed';
export type PlaybackState = PendingState | ReasonState | 'ready';

export type PlaybackJob = PlaybackIntent & { readonly job_id: string } & (
  | { readonly state: PendingState; readonly reason?: never; readonly media_revision?: never }
  | { readonly state: ReasonState; readonly reason: string; readonly media_revision?: never }
  | { readonly state: 'ready'; readonly media_revision: string; readonly reason?: never }
);

export interface PlaybackTarget {
  readonly job_id: string;
  readonly media_revision: string;
}

export interface PlaybackSession extends PlaybackTarget {
  readonly session_ref: string;
}

/** The device wire response includes scope. In-process engines expose it separately. */
export interface DeviceCapabilities {
  readonly contract_version: 1;
  readonly scope: string;
  readonly browse_saved: boolean;
  readonly exact_choice: boolean;
}

export type EngineCapabilities = Omit<DeviceCapabilities, 'scope'>;

/** Only expose the ports an execution mode actually implements. */
export interface VodEngine {
  /** Stable across restarts; changes with mode, instance, profile or device. Not a credential. */
  readonly scope: string;
  /** Adapters can negotiate a newer version. v1 use cases validate it before use. */
  capabilities(): Promise<Readonly<{ contract_version: number; browse_saved: boolean; exact_choice: boolean }>>;
}

export interface LibraryEngine extends VodEngine {
  listSaved(offset: number): Promise<SavedPage>;
  listSavedAfter?(cursor: string): Promise<CursorSavedPage>;
}

export interface PlaybackEngine extends VodEngine {
  listChoices(query: { source_ref: string; cursor: string | null }): Promise<ChoicePage>;
  preparePlayback(intent: PlaybackIntent): Promise<PlaybackJob>;
  /** Null means not observed, never permission to submit again. */
  getOperation(operationId: string): Promise<PlaybackJob | null>;
  openPlayback(target: PlaybackTarget): Promise<PlaybackSession>;
}
