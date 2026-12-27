import {
  bindScope, type Choice, type PlaybackEngine, type PlaybackIntent, type PlaybackJob, type PlaybackSession,
} from '../engine/index.ts';
import type { IntentJournal } from '../ports/storage.ts';

type Ready = Extract<PlaybackJob, { state: 'ready' }>;
type NotReady = Exclude<PlaybackJob, Ready>;
export type PlaybackResult =
  | { state: 'unconfirmed'; operation_id: string }
  | { state: NotReady['state']; job: NotReady }
  | { state: 'ready'; job: Ready; open(): Promise<PlaybackSession> };

/**
 * One instance per authenticated scope. The host supplies storage and an
 * engine. There is no mode fallback, transport, ranking or player dependency.
 */
export function createPlayback(engine: PlaybackEngine, journal: IntentJournal) {
  const { scope, checkScope, dispose } = bindScope(engine);
  let previewRevision = 0;

  function checkPreview(revision: number) {
    checkScope();
    if (revision !== previewRevision) throw new Error('selection_stale');
  }

  function bindResult(intent: PlaybackIntent, job: PlaybackJob | null, revision: number): PlaybackResult {
    checkPreview(revision);
    if (!job) return { state: 'unconfirmed', operation_id: intent.operation_id };
    if (!job.job_id || job.operation_id !== intent.operation_id || job.choice_ref !== intent.choice_ref) {
      throw new Error('operation_conflict');
    }
    // In particular, 'saved' and 'preserved' are not proof of media readiness.
    if (job.state !== 'ready') return { state: job.state, job };
    const target = Object.freeze({ job_id: job.job_id, media_revision: job.media_revision });
    if (!target.media_revision) throw new Error('target_changed');
    return {
      state: job.state,
      job,
      async open() {
        checkPreview(revision);
        const session = await engine.openPlayback(target);
        checkPreview(revision);
        if (!session.session_ref || session.job_id !== target.job_id ||
            session.media_revision !== target.media_revision) {
          throw new Error('target_changed');
        }
        return session;
      },
    };
  }

  async function recover(operationId: string) {
    checkScope();
    const revision = previewRevision;
    const intent = await journal.read(scope, operationId);
    checkPreview(revision);
    if (!intent || intent.operation_id !== operationId) throw new Error('unknown_operation');
    return bindResult(intent, await engine.getOperation(operationId), revision);
  }

  async function preview(sourceRef: string, cursor: string | null = null) {
    checkScope();
    const revision = ++previewRevision;
    const caps = await engine.capabilities();
    checkPreview(revision);
    if (caps.contract_version !== 1 || caps.exact_choice !== true) {
      throw new Error('exact_choice_unavailable');
    }
    const page = await engine.listChoices({ source_ref: sourceRef, cursor });
    checkPreview(revision);
    if (page.contract_version !== 1 || !sourceRef || page.source_ref !== sourceRef) {
      throw new Error('selection_stale');
    }
    // Bind to this page's references, not mutable presentation order or labels.
    const choices = new Map<string, Choice['availability']>();
    for (const { choice_ref, availability } of page.choices) {
      if (!choice_ref || choices.has(choice_ref)) throw new Error('selection_stale');
      choices.set(choice_ref, availability);
    }
    return {
      page,
      async confirm(choiceRef: string, operationId: string) {
        checkPreview(revision);
        if (choices.get(choiceRef) !== 'selectable') throw new Error('selection_stale');
        if (!operationId) throw new Error('invalid_operation');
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
        if (reservation !== 'created') throw new Error('operation_conflict');
        // A lost reply keeps the reservation. Recovery only queries this ID.
        return bindResult(intent, await engine.preparePlayback(intent), revision);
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
