import type { Hint, LibraryEngine, SavedEntry } from '../../engine/index.ts';
import { failure } from '../../engine/errors.ts';
import {
  isDeviceCapabilities, isIndex, isLibraryCursor, isLibraryPage, isRecord,
} from '../../engine/validation.ts';
import type { DeviceGet } from '../../ports/http.ts';

// Keep the host's mutable response out of the validated view, including nested evidence.
function snapshotEntry({ spec, ...entry }: SavedEntry): SavedEntry {
  const copy = (hint: Hint) => hint === null ? null : { ...hint };
  return {
    ...entry,
    spec: {
      resolution: copy(spec.resolution),
      dynamic_range: copy(spec.dynamic_range),
      video_codec: copy(spec.video_codec),
    },
  };
}

// Error bodies can come from an intermediary. Only use the status and the
// requested route, never a message, path, redirect or other response data.
async function request(get: DeviceGet, path: string) {
  let response;
  try {
    response = await get('/api/client/v1/' + path);
  } catch {
    throw failure('server_unavailable');
  }
  if (response.status === 401 || response.status === 403) throw failure('device_unauthorized');
  if (response.status === 400 && path.startsWith('library?cursor=')) throw failure('invalid_cursor');
  if (response.status === 400 && path.startsWith('library?offset=')) throw failure('invalid_offset');
  if (response.status === 503 && path.startsWith('library?')) throw failure('library_unavailable');
  if (response.status === 404) throw failure('client_api_unavailable');
  if (response.status !== 200) throw failure('server_unavailable');
  try {
    const body: unknown = await response.json();
    if (isRecord(body)) return body;
  } catch {
    // Do not propagate a parser exception containing the original body.
  }
  throw failure('invalid_response');
}

/** This adapter implements browsing only, even if a newer service also offers playback. */
export async function connectRemoteLibrary(get: DeviceGet): Promise<Required<LibraryEngine>> {
  const caps = await request(get, 'capabilities');
  if (caps.contract_version !== 1 || caps.browse_saved !== true) throw failure('library_unavailable');
  if (!isDeviceCapabilities(caps)) throw failure('invalid_response');
  const { scope } = caps;

  async function readPage(query: string) {
    const page = await request(get, 'library?' + query);
    if (!isLibraryPage(page)) throw failure('invalid_response');
    if (page.scope !== scope) throw failure('scope_changed');
    return { ...page, items: page.items.map(snapshotEntry) };
  }

  return {
    scope,
    async capabilities() {
      return { contract_version: 1, browse_saved: true, exact_choice: false };
    },
    async listSaved(offset) {
      if (!isIndex(offset)) throw failure('invalid_offset');
      const page = await readPage('offset=' + offset);
      if (page.offset === null || page.offset !== offset) throw failure('invalid_response');
      return page;
    },
    async listSavedAfter(cursor) {
      if (!isLibraryCursor(cursor)) throw failure('invalid_cursor');
      const page = await readPage('cursor=' + cursor);
      if (page.offset !== null || page.next_cursor === cursor) throw failure('invalid_response');
      return page;
    },
  };
}
