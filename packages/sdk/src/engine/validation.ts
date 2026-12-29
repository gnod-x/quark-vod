/** v1 wire checks. Binding, cursor authentication and expected target checks need caller context. */
import type {
  Choice, ChoicePage, ContractError, DeviceCapabilities, DeviceErrorResponse, EngineCapabilities,
  Hint, LibraryPage, MediaSpec, PendingState, PlaybackIntent, PlaybackJob, PlaybackSession,
  PlaybackTarget, ReasonState, SavedEntry, WorkIdentity,
} from './index.ts';
import { contractError, isErrorCode } from './errors.ts';

type Fields = Record<string, unknown>;
const pageSize = 50;

export function isRecord(value: unknown): value is Fields {
  return value !== null && typeof value === 'object' && !Array.isArray(value) &&
    (Object.getPrototypeOf(value) === Object.prototype || Object.getPrototypeOf(value) === null);
}

function shape(value: unknown, required: string[], optional: string[] = []): value is Fields {
  return isRecord(value) && required.every(key => Object.hasOwn(value, key)) &&
    Object.keys(value).every(key => required.includes(key) || optional.includes(key));
}

export function isIndex(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 2 ** 31 - 1;
}

export function isReference(value: unknown): value is string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value);
}

export function isLibraryCursor(value: unknown): value is string {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{76}$/.test(value);
}

function label(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 512 && value.trim().length > 0 &&
    !/[\\/\u0000-\u001f\u007f-\u009f\u2028\u2029\ud800-\udfff]/u.test(value) &&
    [...value].length <= 256;
}

function size(value: unknown) {
  return value === null || (typeof value === 'number' && Number.isSafeInteger(value) && value > 0);
}

function hint(value: unknown): value is Hint {
  return value === null || (shape(value, ['value', 'evidence']) && label(value.value) &&
    (value.evidence === 'filename' || value.evidence === 'metadata' || value.evidence === 'probe' ||
     value.evidence === 'directory' || value.evidence === 'share_title'));
}

export function isMediaSpec(value: unknown): value is MediaSpec {
  return shape(value, ['resolution', 'dynamic_range', 'video_codec']) &&
    hint(value.resolution) && hint(value.dynamic_range) && hint(value.video_codec);
}

const identity = ['category', 'title', 'season', 'episode', 'variant'];

function identityFields({ category, title, season, episode, variant }: Fields) {
  return (category === '' || label(category)) && label(title) && isIndex(season) && isIndex(episode) &&
    (variant === '' || variant === 'hdr' || variant === 'sdr' || variant === 'dubbed' || variant === 'remux');
}

export function isWorkIdentity(value: unknown): value is WorkIdentity {
  return shape(value, identity) && identityFields(value);
}

export function isSavedEntry(value: unknown): value is SavedEntry {
  return shape(value, [...identity, 'entry_ref', 'size_bytes', 'spec']) && identityFields(value) &&
    isReference(value.entry_ref) && size(value.size_bytes) && isMediaSpec(value.spec);
}

export function isLibraryPage(value: unknown): value is LibraryPage {
  if (!shape(value, ['contract_version', 'scope', 'offset', 'next_offset', 'items'], ['next_cursor']) ||
      value.contract_version !== 1 || !isReference(value.scope)) return false;
  const { items, offset, next_offset: next, next_cursor: cursor } = value;
  if (!Array.isArray(items) || items.length > pageSize) return false;
  const refs = new Set<string>();
  for (const row of items) {
    if (!isSavedEntry(row) || refs.has(row.entry_ref)) return false;
    refs.add(row.entry_ref);
  }
  const legacy = !Object.hasOwn(value, 'next_cursor');
  if (!legacy && cursor !== null && (!isLibraryCursor(cursor) || items.length !== pageSize)) return false;
  if (offset === null) return !legacy && next === null;
  return isIndex(offset) && (legacy || (cursor === null) === (next === null)) &&
    (next === null || (isIndex(next) && items.length > 0 && next === offset + items.length));
}

export function isChoice(value: unknown): value is Choice {
  return shape(value, ['choice_ref', 'display_name', 'size_bytes', 'spec', 'availability']) &&
    isReference(value.choice_ref) && label(value.display_name) && size(value.size_bytes) &&
    isMediaSpec(value.spec) && (value.availability === 'selectable' ||
      value.availability === 'needs_confirmation' || value.availability === 'unavailable');
}

export function isChoicePage(value: unknown): value is ChoicePage {
  if (!shape(value, ['contract_version', 'source_ref', 'inventory_complete', 'choices', 'has_more', 'next_cursor']) ||
      value.contract_version !== 1 || !isReference(value.source_ref) ||
      typeof value.inventory_complete !== 'boolean' || !Array.isArray(value.choices) ||
      value.choices.length > 100) return false;
  const refs = new Set<string>();
  for (const choice of value.choices) {
    if (!isChoice(choice) || refs.has(choice.choice_ref)) return false;
    refs.add(choice.choice_ref);
  }
  return value.has_more === true ? isReference(value.next_cursor)
    : value.has_more === false && value.next_cursor === null;
}

// The Rust-derived transport schema only asserts two strings. Dispatch additionally
// requires valid references, a live selection and a reservation in this scope.
export function isPlaybackIntent(value: unknown): value is PlaybackIntent {
  return shape(value, ['operation_id', 'choice_ref']) &&
    typeof value.operation_id === 'string' && typeof value.choice_ref === 'string';
}

function pending(state: unknown): state is PendingState {
  return state === 'accepted' || state === 'checking' || state === 'saving' || state === 'saved';
}

export function requiresReason(state: unknown): state is ReasonState {
  return state === 'preserved' || state === 'needs_review' || state === 'failed';
}

const jobKeys = ['operation_id', 'choice_ref', 'job_id', 'state'];

export function isPlaybackJob(value: unknown): value is PlaybackJob {
  if (!isRecord(value) || !isReference(value.operation_id) || !isReference(value.choice_ref) ||
      !isReference(value.job_id)) return false;
  if (pending(value.state)) return shape(value, jobKeys);
  if (requiresReason(value.state)) return shape(value, [...jobKeys, 'reason']) && label(value.reason);
  return value.state === 'ready' && shape(value, [...jobKeys, 'media_revision']) &&
    isReference(value.media_revision);
}

/** The only malformed observation allowed to pin a job, never a media target. */
export function hasBadRevision(value: unknown): boolean {
  return shape(value, jobKeys, ['media_revision']) && value.state === 'ready' &&
    isReference(value.operation_id) && isReference(value.choice_ref) && isReference(value.job_id) &&
    !isReference(value.media_revision);
}

export function isPlaybackTarget(value: unknown): value is PlaybackTarget {
  return shape(value, ['job_id', 'media_revision']) &&
    isReference(value.job_id) && isReference(value.media_revision);
}

export function isPlaybackSession(value: unknown): value is PlaybackSession {
  return shape(value, ['job_id', 'media_revision', 'session_ref']) &&
    isReference(value.job_id) && isReference(value.media_revision) && isReference(value.session_ref);
}

const capabilities = ['contract_version', 'browse_saved', 'exact_choice'];

function versionOne(value: Fields) {
  return value.contract_version === 1 && typeof value.browse_saved === 'boolean' &&
    typeof value.exact_choice === 'boolean';
}

export function isEngineCapabilities(value: unknown): value is EngineCapabilities {
  return shape(value, capabilities) && versionOne(value);
}

export function isDeviceCapabilities(value: unknown): value is DeviceCapabilities {
  return shape(value, [...capabilities, 'scope']) && versionOne(value) && isReference(value.scope);
}

export function isContractError(value: unknown): value is ContractError {
  if (!shape(value, ['code', 'recovery_action', 'retryable']) || !isErrorCode(value.code)) return false;
  const expected = contractError(value.code);
  return value.recovery_action === expected.recovery_action && value.retryable === expected.retryable;
}

export function isDeviceErrorResponse(value: unknown): value is DeviceErrorResponse {
  return shape(value, ['detail']) && (value.detail === 'device_unauthorized' ||
    value.detail === 'invalid_cursor' || value.detail === 'invalid_offset' || value.detail === 'library_unavailable');
}
