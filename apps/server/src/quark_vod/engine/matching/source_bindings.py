"""Private, revisioned directory identity confirmations; independent of the main SQLite schema."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from quark_vod.domain.identity import aliases_from_detail, confirmation_aliases, split_title
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private
from quark_vod.engine.matching.source_identity import PARSER_VERSION, file_key, fingerprint

FILE = "source-bindings.json"
LOCK = ".source-bindings.lock"
MAX_BINDINGS = 1000
MAX_BYTES = 2 * 1024 * 1024


class BindingConflict(ValueError):
    pass


def _read(directory):
    value = None if directory is None else private.read_json(directory, FILE, MAX_BYTES)
    if value is None:
        return {"version": 1, "items": []}
    if (not isinstance(value, dict) or set(value) != {'version', 'items'}
            or type(value['version']) is not int or value['version'] != 1 or not isinstance(value['items'], list)
            or len(value['items']) > MAX_BINDINGS):
        raise ValueError('身份记忆损坏，请检查后重试')
    for row in value['items']:
        if (not isinstance(row, dict) or set(row) != {'id', 'scope', 'work', 'parser', 'directory', 'tmdb_id',
                'snapshot', 'files', 'updated_at', 'context_revision', 'metadata'} or not isinstance(row['files'], list)
                or len(row['files']) > 500 or not isinstance(row['directory'], str)):
            raise ValueError('身份记忆损坏，请检查后重试')
        metadata = row['metadata']
        if (not isinstance(row['context_revision'], str)
                or not re.fullmatch('[0-9a-f]{64}', row['context_revision'])
                or not isinstance(metadata, dict)
                or set(metadata) != {'title', 'names', 'media_type', 'season', 'variant', 'episodes', 'complete'}
                or not isinstance(metadata['title'], str)
                or metadata['media_type'] not in ('movie', 'tv')
                or type(metadata['season']) is not int or not isinstance(metadata['variant'], str)
                or type(metadata['complete']) is not bool
                or not isinstance(metadata['names'], list) or len(metadata['names']) > 80
                or any(not isinstance(name, str) or len(name) > 500 for name in metadata['names'])
                or not isinstance(metadata['episodes'], list) or len(metadata['episodes']) > 2000):
            raise ValueError('身份记忆损坏，请检查后重试')
        for episode in metadata['episodes']:
            if (not isinstance(episode, list) or len(episode) != 3
                    or type(episode[0]) is not int or not 1 <= episode[0] <= 10000
                    or any(not isinstance(field, str) or len(field) > 500 for field in episode[1:])):
                raise ValueError('身份记忆损坏，请检查后重试')
        for mapping in row['files']:
            if (not isinstance(mapping, dict) or set(mapping) != {'signature', 'episode'}
                    or not isinstance(mapping['signature'], str)
                    or not re.fullmatch('[0-9a-f]{64}', mapping['signature'])
                    or type(mapping['episode']) is not int or not 0 <= mapping['episode'] <= 10000):
                raise ValueError('身份记忆损坏，请检查后重试')
    return value


def _revision(value):
    return fingerprint(value)


def share_scope(share_url):
    from quark_vod.infrastructure.drives.catalogue import parse_share
    from quark_vod.engine.drives.admission import share_scope as drive_share_scope
    from quark_vod.engine.drives.drive_settings import account_key
    ref = parse_share(share_url)
    if ref.drive_id == "quark":
        from quark_vod.engine.drives.providers.quark_accounts import account_identity
        account = account_identity(config.get_quark_cookie())
    else:
        account = account_key(ref.drive_id)
    return fingerprint([ref.drive_id, drive_share_scope(ref), account])


def work_key(context):
    core, year = split_title(context.title)
    return fingerprint([_media_type(context), core.casefold(), year, context.season, context.variant])


def _normalize(value):
    return ' '.join(unicodedata.normalize('NFKC', value or '').casefold().split())


def _media_type(context):
    return context.media_type or ('tv' if context.episode else 'movie')


def _date(value):
    from quark_vod.engine.matching.episode_rules import air_date_markers
    dates = air_date_markers(value or '')
    return dates[0][1] if len(dates) == 1 and dates[0][1] else _normalize(value)


def _metadata_snapshot(context):
    episodes = [[int(row[0]), _normalize(row[1]), _date(row[2])]
                for row in context.episode_table]
    if not episodes and context.episode and (context.episode_title or context.aired):
        episodes = [[context.episode, _normalize(context.episode_title), _date(context.aired)]]
    return {'title': _normalize(context.title),
            'names': sorted({_normalize(name) for name in context.names if name}),
            'media_type': _media_type(context), 'season': context.season,
            'variant': context.variant, 'episodes': sorted(episodes),
            'complete': bool(context.episode_table)}


def _metadata_matches(stored, context):
    current = _metadata_snapshot(context)
    if any(stored[key] != current[key] for key in ('title', 'media_type', 'season', 'variant')):
        return False
    # A worker may only have locally persisted aliases. New unrelated trusted
    # names invalidate confirmation; missing aliases are an incomplete view.
    if not set(current['names']).issubset(stored['names']):
        return False
    if current['complete']:
        return stored['complete'] and current['episodes'] == stored['episodes']
    if not context.episode:
        return True
    expected = next((row for row in stored['episodes'] if row[0] == context.episode), None)
    if expected is None:
        return not stored['complete']
    # Compare the exact current episode rather than requiring every season NFO
    # to exist before a later episode has been added to the library.
    return expected[1:] == [_normalize(context.episode_title), _date(context.aired)]


def signature(item):
    return fingerprint([item.get('fid'), item.get('parent_fid'), item.get('file_name'),
        item.get('relative_path') or item.get('file_name'), item.get('size'),
        item.get('ban') is True, item.get('bad_content') is True])


def scope_files(files, directory):
    from quark_vod.engine.transfer.transfer_runtime import is_candidate_video
    return [item for item in files if (item.get('relative_path') or item.get('file_name', '')).rpartition('/')[0]
            == directory and is_candidate_video(item.get('file_name', ''), item.get('size') or 0)]


def directory_snapshot(files, directory):
    return fingerprint(sorted(signature(item) for item in scope_files(files, directory)))


def _library_confirmation(context):
    """Rebuild the WebUI view from the same local TMDB record, without changing file matching."""
    from contextlib import closing
    from dataclasses import replace

    if not context.library_location or not context.tmdb_id or context.episode_table:
        return None
    cat, folder = context.library_location
    name, year = split_title(context.title)
    core, folder_year = split_title(folder)
    if not year or core.casefold() != name.casefold() or folder_year not in ('', year):
        return None
    kind = _media_type(context)
    try:
        uri = Path(config.STATE_DB).absolute().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as con:
            row = con.execute(
                """SELECT metadata_json FROM staging_media
                   WHERE tmdb_id=? AND media_type=? AND cat=? AND title=? AND year=?
                     AND length(CAST(metadata_json AS BLOB)) <= 1048576""",
                (context.tmdb_id, kind, cat, folder, year)).fetchone()
        if not row:
            return None
        metadata = json.loads(row[0])
        detail = metadata['detail']
        key, date = ('name', 'first_air_date') if kind == 'tv' else ('title', 'release_date')
        for record in (metadata['item'], detail):
            if (type(record.get('id')) is not int or record['id'] != context.tmdb_id
                    or _normalize(record[key]) != _normalize(name) or record[date][:4] != year):
                return None
        # Discovery writes more aliases than the cinema shows. Only discard
        # differences explained by this exact record, never an unknown NFO alias.
        known = {_normalize(value) for value in aliases_from_detail(detail)}
        known.add(_normalize(name))
        if not {_normalize(value) for value in context.names} <= known:
            return None
        original = detail.get('original_title') or detail.get('original_name') or ''
        aliases = confirmation_aliases(detail, name, original, context.season)
        # Cinema retains the release year for movie matching even when the
        # physical folder is undated. Never drop it during alias reconciliation.
        return replace(context, title=context.title if kind == "movie" else folder, aliases=aliases)
    except (OSError, sqlite3.Error, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def binding_status(share_url, context, files):
    try:
        with private.directory(config.DATA_DIR) as directory:
            value = _read(directory)
    except private.StateError:
        raise ValueError("身份记忆文件无法安全读取") from None
    scope, work = share_scope(share_url), work_key(context)
    scoped = [row for row in value['items'] if row['scope'] == scope]
    if getattr(context, 'library_location', ()) and any(row['tmdb_id'] == context.tmdb_id for row in scoped):
        exact = [row for row in scoped if row['work'] == work]
        if not exact or not any(_metadata_matches(row['metadata'], context) for row in exact):
            view = _library_confirmation(context)
            if view and (not exact or work_key(view) == work):
                context, work = view, work_key(view)
    result = []
    for row in scoped:
        if row['work'] == work:
            valid = (row['parser'] == PARSER_VERSION and row['tmdb_id'] == context.tmdb_id and
                     _metadata_matches(row['metadata'], context) and
                     directory_snapshot(files, row['directory']) == row['snapshot'])
            result.append(dict(row, valid=valid))
    return _revision(value), result


def get_bindings(share_url, context, files):
    _, rows = binding_status(share_url, context, files)
    actual = {signature(item): item for item in files}
    result = {}
    for row in rows:
        if not row['valid']:
            continue
        for mapping in row['files']:
            item = actual.get(mapping['signature'])
            if item is not None:
                result[file_key(item)] = {'episode': mapping['episode'], 'binding_id': row['id']}
    return result


@contextmanager
def _edit():
    try:
        with private.locked(config.DATA_DIR, LOCK) as directory:
            value = _read(directory)
            previous = _revision(value)
            yield value
            if _revision(value) == previous:
                return
            if len(value["items"]) > MAX_BINDINGS:
                raise private.TooLarge()
            private.write_json(directory, FILE, value, MAX_BYTES)
    except private.LockBusy:
        raise BindingConflict("身份记忆正在更新，请重试") from None
    except private.TooLarge:
        raise ValueError("身份记忆已满，请先撤销不再使用的目录确认") from None
    except private.StateError:
        raise ValueError("身份记忆文件无法安全更新") from None


def confirm(share_url, context, files, directory, mapping, revision):
    if not mapping or len(mapping) > 500:
        raise ValueError('没有可确认的分集映射')
    scoped = {signature(item) for item in scope_files(files, directory)}
    if any(row['signature'] not in scoped or type(row['episode']) is not int
           or not 0 <= row['episode'] <= 10000 for row in mapping):
        raise ValueError('文件或分集映射无效')
    scope, work = share_scope(share_url), work_key(context)
    ident = fingerprint([scope, work, directory])
    with _edit() as value:
        prior = next((row for row in value['items'] if row['id'] == ident), None)
        snapshot = directory_snapshot(files, directory)
        metadata = _metadata_snapshot(context)
        requested_mapping = mapping
        compatible = (prior and prior['snapshot'] == snapshot and prior['parser'] == PARSER_VERSION
                      and prior['tmdb_id'] == context.tmdb_id
                      and _metadata_matches(prior['metadata'], context))
        if compatible:
            remembered = {row['signature']: row['episode'] for row in prior['files']}
            if any(row['signature'] in remembered and remembered[row['signature']] != row['episode']
                   for row in mapping):
                raise BindingConflict('文件已有不同分集映射，请先撤销目录确认后重新预览')
            combined = {row['signature']: row for row in prior['files']}
            combined.update((row['signature'], row) for row in mapping)
            mapping = list(combined.values())
            if len(mapping) > 500:
                raise ValueError('目录分集映射已达上限，请分目录确认')
        if _revision(value) != revision:
            if compatible and prior['files'] == requested_mapping:
                return ident
            raise BindingConflict('身份记忆已更新，请重新预览确认')
        # An exact local episode view must not replace the complete metadata
        # snapshot captured by the original directory confirmation.
        keep_complete = compatible and prior['metadata']['complete'] and not metadata['complete']
        row = {'id': ident, 'scope': scope, 'work': work, 'parser': PARSER_VERSION,
               'tmdb_id': context.tmdb_id,
               'context_revision': prior['context_revision'] if keep_complete else context.revision,
               'metadata': prior['metadata'] if keep_complete else metadata,
               'directory': directory, 'snapshot': snapshot,
               'files': mapping, 'updated_at': int(time.time())}
        value['items'] = [item for item in value['items'] if item['id'] != ident]+[row]
    return ident


def revoke(share_url, context, ident, revision):
    scope, work = share_scope(share_url), work_key(context)
    with _edit() as value:
        if _revision(value) != revision:
            raise BindingConflict('身份记忆已更新，请重新读取')
        rows = [row for row in value['items'] if row['id'] == ident and row['scope'] == scope and row['work'] == work]
        if len(rows) != 1:
            raise ValueError('目录确认不存在或范围不符')
        value['items'].remove(rows[0])
