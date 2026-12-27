import type { PlaybackSession } from '../../../contracts/v1/engine.ts';

/** The host resolves the scoped session, never a drive URL supplied by a view. */
export interface MediaPlayer {
  open(session: PlaybackSession, positionMs: number): Promise<void>;
  close(): Promise<void>;
}
