export type * from './engine/index.ts';
export { contractError } from './engine/errors.ts';
export type { DeviceGet } from './ports/http.ts';
export type { DeviceDatabase, IntentBinding, IntentJournal } from './ports/storage.ts';
export { createLibrary, type LibraryView } from './usecases/library.ts';
export { createPlayback, type PlaybackResult } from './usecases/playback.ts';
export { connectRemoteLibrary } from './adapters/remote/library.ts';
export { openIntentJournal } from './state/sqlite-journal.ts';
