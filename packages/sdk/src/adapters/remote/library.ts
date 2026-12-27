import type { Hint, LibraryEngine, SavedEntry } from '../../engine/index.ts';
import type { DeviceGet } from '../../ports/http.ts';

// Responses are untrusted. Project only contract fields; never forward an
// upstream error body, a URL, or an unexpected property to the application.
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('invalid_response');
  return value as Record<string, unknown>;
}

function integer(value: unknown) {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) {
    throw new Error('invalid_response');
  }
  return value;
}

function label(value: unknown) {
  if (typeof value !== 'string' || !value.trim() || value.length > 512 ||
      /[\\/\u0000-\u001f]/.test(value)) throw new Error('invalid_response');
  return value;
}

function reference(value: unknown) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(value)) {
    throw new Error('invalid_response');
  }
  return value;
}

function hint(value: unknown): Hint {
  if (value === null) return null;
  const data = record(value);
  const { evidence } = data;
  if (evidence !== 'filename' && evidence !== 'metadata' && evidence !== 'probe' &&
      evidence !== 'directory' && evidence !== 'share_title') throw new Error('invalid_response');
  return { value: label(data.value), evidence };
}

function entry(value: unknown): SavedEntry {
  const data = record(value);
  const spec = record(data.spec);
  const { variant } = data;
  if (variant !== '' && variant !== 'hdr' && variant !== 'sdr' &&
      variant !== 'dubbed' && variant !== 'remux') throw new Error('invalid_response');
  return {
    entry_ref: reference(data.entry_ref),
    category: data.category === '' ? '' : label(data.category),
    title: label(data.title),
    season: integer(data.season),
    episode: integer(data.episode),
    variant,
    size_bytes: data.size_bytes === null ? null : integer(data.size_bytes),
    spec: {
      resolution: hint(spec.resolution),
      dynamic_range: hint(spec.dynamic_range),
      video_codec: hint(spec.video_codec),
    },
  };
}

async function request(get: DeviceGet, path: string) {
  let response;
  try {
    response = await get('/api/client/v1/' + path);
  } catch {
    throw new Error('server_unavailable');
  }
  if (response.status === 401 || response.status === 403) throw new Error('device_unauthorized');
  if (response.status === 404) throw new Error('client_api_unavailable');
  if (response.status !== 200) throw new Error('server_unavailable');
  try {
    return record(await response.json());
  } catch {
    throw new Error('invalid_response');
  }
}

/**
 * Connect once per authenticated binding. This adapter implements browsing
 * only, even if a newer service also offers playback or cloud writes.
 */
export async function connectRemoteLibrary(get: DeviceGet): Promise<LibraryEngine> {
  const caps = await request(get, 'capabilities');
  if (caps.contract_version !== 1 || caps.browse_saved !== true) throw new Error('library_unavailable');
  if (typeof caps.exact_choice !== 'boolean') throw new Error('invalid_response');
  const scope = reference(caps.scope);
  return {
    scope,
    async capabilities() {
      return { contract_version: 1, browse_saved: true, exact_choice: false };
    },
    async listSaved(offset) {
      if (!Number.isSafeInteger(offset) || offset < 0 || offset > 2147483647) throw new Error('invalid_offset');
      const page = await request(get, 'library?offset=' + offset);
      if (page.scope !== scope) throw new Error('scope_changed');
      if (page.contract_version !== 1 || page.offset !== offset ||
          !Array.isArray(page.items) || page.items.length > 50) throw new Error('invalid_response');
      const items = page.items.map(entry);
      const next = page.next_offset === null ? null : integer(page.next_offset);
      if ((next !== null && (!items.length || next > 2147483647 || next !== offset + items.length)) ||
          new Set(items.map(item => item.entry_ref)).size !== items.length) {
        throw new Error('invalid_response');
      }
      return { contract_version: 1, scope, offset, next_offset: next, items };
    },
  };
}
