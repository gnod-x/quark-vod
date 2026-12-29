import {
  bindScope, type Choice, type PlaybackEngine, type PlaybackIntent, type PlaybackJob, type PlaybackSession,
} from '../engine/index.ts';
import { failure } from '../engine/errors.ts';
import {
  hasBadRevision, isChoicePage, isEngineCapabilities, isPlaybackIntent, isPlaybackJob,
  isPlaybackSession, isRecord, isReference, requiresReason,
} from '../engine/validation.ts';
import type { IntentBinding, IntentJournal } from '../ports/storage.ts';

type Ready = Extract<PlaybackJob, { state: 'ready' }>;
type NotReady = Exclude<PlaybackJob, Ready>;
export type PlaybackResult =
  | { state: 'unconfirmed'; operation_id: string }
  | { state: NotReady['state']; job: NotReady }
  | { state: 'ready'; job: Ready; open(): Promise<PlaybackSession> };

function journalInvalid(): never {
  throw failure('journal_invalid');
}

/**
 * One instance per authenticated scope. The host supplies storage and an
 * engine. There is no mode fallback, transport, ranking or player dependency.
 */
export function createPlayback(engine: PlaybackEngine, journal: IntentJournal) {
  const { scope, checkScope, dispose } = bindScope(engine);
  let previewRevision = 0;

  function checkPreview(revision: number) {
    checkScope();
    if (revision !== previewRevision) throw failure('selection_stale');
  }

  async function bindResult(
    intent: PlaybackIntent, response: PlaybackJob | null, revision: number,
  ): Promise<PlaybackResult> {
    checkPreview(revision);
    // Snapshot the response before yielding to storage. Even a malformed ready
    // revision must not let a later lookup substitute a different job.
    if (response !== null && !isRecord(response)) throw failure('invalid_response');
    const job = response === null ? null : { ...response };
    if (job && (!isReference(job.job_id) || job.operation_id !== intent.operation_id ||
        job.choice_ref !== intent.choice_ref)) {
      throw failure('operation_conflict');
    }
    const badRevision = job !== null && hasBadRevision(job);
    if (job !== null && !badRevision && !isPlaybackJob(job)) throw failure('invalid_response');
    const observed: IntentBinding | null = job && {
      job_id: job.job_id,
      media_revision: job.state === 'ready' && !badRevision ? job.media_revision : null,
    };
    const bound = await journal.bind(scope, intent, observed).catch(journalInvalid);
    checkPreview(revision);
    if (bound !== null && (!isReference(bound?.job_id) ||
        (bound.media_revision !== null && !isReference(bound.media_revision)))) journalInvalid();
    if (job === null) {
      if (bound) throw failure('operation_conflict');
      return { state: 'unconfirmed', operation_id: intent.operation_id };
    }
    if (!bound) journalInvalid();
    if (job.job_id !== bound.job_id) throw failure('operation_conflict');
    if (job.state !== 'ready') {
      if (bound.media_revision !== null && !requiresReason(job.state)) throw failure('target_changed');
      return { state: job.state, job };
    }
    if (badRevision || bound.media_revision !== job.media_revision) {
      throw failure('target_changed');
    }
    const target = Object.freeze({ job_id: job.job_id, media_revision: job.media_revision });
    return {
      state: job.state,
      job,
      async open() {
        checkPreview(revision);
        const response = await engine.openPlayback(target);
        checkPreview(revision);
        if (!isRecord(response)) throw failure('target_changed');
        const session = { ...response };
        if (!isPlaybackSession(session) || session.job_id !== target.job_id ||
            session.media_revision !== target.media_revision) {
          throw failure('target_changed');
        }
        return session;
      },
    };
  }

  async function recover(operationId: string) {
    checkScope();
    if (!isReference(operationId)) throw failure('invalid_operation');
    const revision = previewRevision;
    const intent = await journal.read(scope, operationId).catch(journalInvalid);
    checkPreview(revision);
    if (intent === null) throw failure('unknown_operation');
    if (!isPlaybackIntent(intent) || intent.operation_id !== operationId || !isReference(intent.choice_ref)) {
      journalInvalid();
    }
    return bindResult(intent, await engine.getOperation(operationId), revision);
  }

  async function preview(sourceRef: string, cursor: string | null = null) {
    checkScope();
    if (!isReference(sourceRef)) throw failure('selection_stale');
    if (cursor !== null && !isReference(cursor)) throw failure('invalid_cursor');
    const revision = ++previewRevision;
    const caps = await engine.capabilities();
    checkPreview(revision);
    if (!isEngineCapabilities(caps) || !caps.exact_choice) {
      throw failure('exact_choice_unavailable');
    }
    const page = await engine.listChoices({ source_ref: sourceRef, cursor });
    checkPreview(revision);
    if (!isChoicePage(page) || page.source_ref !== sourceRef ||
        (cursor !== null && page.next_cursor === cursor)) {
      throw failure('selection_stale');
    }
    // Bind to this page's references, not mutable presentation order or labels.
    const choices = new Map<string, Choice['availability']>();
    for (const { choice_ref, availability } of page.choices) {
      choices.set(choice_ref, availability);
    }
    return {
      page,
      async confirm(choiceRef: string, operationId: string) {
        checkPreview(revision);
        if (choices.get(choiceRef) !== 'selectable') throw failure('selection_stale');
        if (!isReference(operationId)) throw failure('invalid_operation');
        const intent = Object.freeze({ choice_ref: choiceRef, operation_id: operationId });
        const reservation = await journal.reserve(scope, intent);
        try {
          checkPreview(revision);
        } catch (error) {
          // No engine call has started. Only this reservation's owner can release it.
          if (reservation === 'created') await journal.markUnsent(scope, intent);
          throw error;
        }
        if (reservation === 'existing') return recover(operationId);
        if (reservation !== 'created') throw failure('operation_conflict');
        // A lost reply keeps the reservation. Recovery only queries this ID.
        const response = await engine.preparePlayback(intent);
        checkPreview(revision);
        if (response === null) throw failure('invalid_response');
        return bindResult(intent, response, revision);
      },
    };
  }

  async function recentOperations() {
    checkScope();
    const ids = await journal.recent(scope);
    checkScope();
    return ids;
  }

  // Discard late responses on logout or mode change. Never undo a submitted write.
  return { preview, recover, recentOperations, dispose };
}
