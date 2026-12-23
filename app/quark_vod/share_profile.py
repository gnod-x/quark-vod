"""Read-only cloud inventories in a private, disposable cache independent of the main SQLite schema.

Only allowlisted file metadata is persisted. Share tokens, extraction passwords,
account cookies and raw upstream responses never enter the cache or public DTOs.
"""
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager

from . import config
from .quality import TIERS, _positive, quality_hint, video_quality_hint
from .drives import DriveError, parse_share as parse_drive_share
from .search import _extract_season_coverage, _extract_season_from_name
from .transfer import TransferService
from .transfer_runtime import _EXTRAS_RE, _request_context, is_candidate_video

_CACHE_LOCK = threading.RLock()
_ERROR_COOLDOWN = OrderedDict()
_CACHE_LIMIT = 2000
_TTLS = {'ok': 21600, 'dead': 21600, 'zip_only': 21600, 'empty_media': 21600, 'truncated': 3600}
_FILE_KEYS = ('fid', 'parent_fid', 'file_name', 'relative_path', 'size', 'video_width',
              'video_height', 'video_max_resolution', 'ban', 'bad_content', 'season_structure')


def _key(share_url):
    try:
        ref = parse_drive_share(share_url)
    except DriveError as exc:
        raise ValueError('invalid supported drive share URL') from exc
    from .drive_settings import account_key
    from .drive_plugins import fingerprint
    return ref.share_id, hashlib.sha256((ref.scope_key+account_key(ref.drive_id)+fingerprint(ref.drive_id)).encode()).hexdigest()


def _cache_path():
    path = Path(config.DATA_DIR).absolute() / 'share_profile_cache.db'
    if any(parent.is_symlink() for parent in path.parents):
        raise ValueError('unsafe share profile cache directory')
    return path


def _check_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('unsafe share profile cache file')
    return info


@contextmanager
def _connect(*, readonly=False):
    path = _cache_path()
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, (os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT) | os.O_NOFOLLOW, 0o600)
    con = None
    try:
        deadline = min(time.monotonic() + 2, getattr(_request_context, 'deadline', None) or float('inf'))
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError('share profile cache busy') from None
                time.sleep(0.01)
        before = _check_file(path)
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError('share profile cache identity changed')
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_symlink():
                raise ValueError('unsafe share profile cache sidecar')
            if sidecar.exists():
                _check_file(sidecar)
        # Our writers checkpoint under the same cross-process lock. After a
        # crash, pending WAL data is a cache miss until the next writer recovers
        # it. Immutable reads then need no sidecar creation or shm mutation.
        wal = Path(str(path) + '-wal')
        if readonly and (before.st_size == 0 or wal.exists() and wal.stat().st_size):
            yield None
            return
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError('share profile cache budget exhausted')
        con = sqlite3.connect(path.as_uri() + ('?mode=ro&immutable=1' if readonly else '?mode=rw'),
                              uri=True, timeout=min(2.0, max(0, deadline-time.monotonic())))
        after = _check_file(path)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError('share profile cache identity changed')
        con.row_factory = sqlite3.Row
        if readonly:
            con.execute('PRAGMA query_only=ON')
        else:
            con.execute('PRAGMA journal_mode=WAL')
            con.execute('''CREATE TABLE IF NOT EXISTS profiles (
                pwd_id TEXT NOT NULL, url_hash TEXT NOT NULL, profile TEXT NOT NULL,
                expires_at REAL NOT NULL, accessed_at REAL NOT NULL,
                PRIMARY KEY (pwd_id, url_hash))''')
        yield con
        if not readonly:
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    finally:
        if con is not None:
            con.close()
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def get_cached_profile(share_url):
    """Pure lookup: no cloud requests, file creation, or LRU writes."""
    key = _key(share_url)
    with _CACHE_LOCK:
        if not os.path.lexists(_cache_path()):
            return None
        with _connect(readonly=True) as con:
            if con is None:
                return None
            row = con.execute('SELECT profile, expires_at FROM profiles WHERE pwd_id=? AND url_hash=?', key).fetchone()
        if not row or row['expires_at'] <= time.time():
            return None
        try:
            profile = json.loads(row['profile'])
        except (ValueError, RecursionError):
            return None
        return profile if isinstance(profile, dict) and profile.get('status') in _TTLS else None


def _store_profile(share_url, profile):
    key = _key(share_url)
    profile = copy.deepcopy(profile)
    profile['files'] = [_clean_file(item) for item in profile.get('files', [])]
    profile.pop('error', None)
    expires = time.time() + _TTLS[profile['status']]
    with _CACHE_LOCK, _connect() as con, con:
        con.execute('INSERT OR REPLACE INTO profiles VALUES (?, ?, ?, ?, ?)',
                    (*key, json.dumps(profile, ensure_ascii=False, allow_nan=False), expires, time.time()))
        con.execute('DELETE FROM profiles WHERE expires_at<=?', (time.time(),))
        con.execute('''DELETE FROM profiles WHERE (pwd_id, url_hash) IN
                    (SELECT pwd_id, url_hash FROM profiles ORDER BY accessed_at DESC LIMIT -1 OFFSET ?)''', (_CACHE_LIMIT,))


def _touch(share_url):
    with _CACHE_LOCK, _connect() as con, con:
        con.execute('UPDATE profiles SET accessed_at=? WHERE pwd_id=? AND url_hash=?', (time.time(), *_key(share_url)))


def _hints(item):
    path = item.get('relative_path') or item.get('file_name', '')
    if _EXTRAS_RE.search(path):
        return 0, TransferService.extract_episode_num(item.get('file_name', ''), 0)
    season = _extract_season_from_name(item.get('file_name', ''))
    if season is None:
        for parent in path.split('/')[:-1][::-1]:
            covered = _extract_season_coverage(parent)
            if covered is not None and len(covered) == 1:
                season = next(iter(covered))
                break
    return season or 0, TransferService.extract_episode_num(item.get('file_name', ''), season or 1)


def _clean_file(item):
    clean = {key: copy.deepcopy(item[key]) for key in _FILE_KEYS if key in item}
    clean['file_name'] = str(clean.get('file_name') or item.get('name') or '')[:1024]
    clean['name'] = clean['file_name']
    clean['relative_path'] = str(clean.get('relative_path') or clean['file_name'])[:8192]
    clean['size'] = int(_positive(clean.get('size')))
    for key in ('duration', 'fps'):
        clean[key] = _positive(item.get(key) or item.get('video_' + key))
    clean['quality'] = video_quality_hint(clean, relative_path=clean['relative_path'])
    clean['season_hint'], clean['episode_hint'] = _hints(clean)
    return clean


def _empty(status):
    return {'status': status, 'files': [], 'other_counts': {'archives': 0, 'images': 0, 'other': 0},
            'dirs': [], 'dir_count': 0, 'max_depth_seen': 0, 'truncated': False,
            'truncation_reason': '', 'scan_season': None, 'checked_at': time.time()}


def _confirmed_dead(exc):
    codes = {41011, 41012, 41031, 41010}
    if getattr(exc, 'business_code', None) in codes or getattr(exc, 'code', None) in codes:
        return True
    if getattr(exc, 'diagnostic', {}).get('rejection') == 'share_unavailable':
        return True
    return bool(re.search(r'(?<!\d)(?:41011|41012|41031|41010)(?!\d)|分享链接内没有文件|已取消|已失效|已过期', str(exc)))


from .drive_plugins import protect_service


@protect_service
def inspect_share_profile(transfer, share_url, *, title='', aliases=(), season=None,
                          share_title='', force=False, timeout=12, allow_truncated=True):
    previous = getattr(_request_context, 'deadline', None)
    _request_context.deadline = min(previous or float('inf'), time.monotonic() + max(0.01, timeout))
    try:
        return _inspect_share_profile(transfer, share_url, title=title, aliases=aliases, season=season,
            share_title=share_title, force=force, timeout=timeout, allow_truncated=allow_truncated)
    finally:
        _request_context.deadline = previous


def _inspect_share_profile(transfer, share_url, *, title, aliases, season, share_title,
                           force, timeout, allow_truncated):
    key = (str(_cache_path()), *_key(share_url))
    if not force:
        cached = get_cached_profile(share_url)
        if cached and cached.get('scan_season') is None and (not cached.get('truncated') or allow_truncated):
            _touch(share_url)
            return cached
        with _CACHE_LOCK:
            cooldown = _ERROR_COOLDOWN.get(key)
            if cooldown and cooldown[0] > time.monotonic():
                return copy.deepcopy(cooldown[1])
            _ERROR_COOLDOWN.pop(key, None)
    previous = getattr(_request_context, 'deadline', None)
    previous_cookie = getattr(_request_context, 'read_cookie', None)
    _request_context.deadline = min(previous or float('inf'), time.monotonic() + max(0.01, timeout))
    try:
        if _request_context.deadline <= time.monotonic():
            from .transfer_runtime import TransferFailed
            raise TransferFailed('分享检查预算耗尽')
        stoken, pwd_id, roots = transfer.resolve_share(share_url)
        if force:
            from .transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK
            scope, account_hash = transfer.drive.inventory_scope(pwd_id)
            with _SHARE_TREE_CACHE_LOCK:
                for cache_key in list(_SHARE_TREE_CACHE):
                    if cache_key[:2] == (scope, account_hash):
                        _SHARE_TREE_CACHE.pop(cache_key)
        # Persist a work-agnostic FULL inventory; requested season only affects priority.
        priority = (title, *aliases, *((f'S{season:02d}',) if season is not None else ()))
        tree = transfer.walk_share_tree(stoken, pwd_id, roots, season=None,
                                        priority_terms=priority, allow_truncated=allow_truncated,
                                        include_extras=True)
        profile = _empty('ok')
        profile.update({key: tree[key] for key in ('other_counts', 'dirs', 'dir_count',
                        'max_depth_seen', 'truncated', 'truncation_reason')})
        profile['files'] = [_clean_file(item) for item in tree['files']]
        videos = [item for item in profile['files'] if is_candidate_video(item['file_name'], item['size'])]
        profile['status'] = ('truncated' if profile['truncated'] else 'ok' if videos else
                             'zip_only' if profile['other_counts']['archives'] else 'empty_media')
    except Exception as exc:
        if not _confirmed_dead(exc):
            profile = _empty('error')
            profile['error'] = '分享暂时不可读，请稍后重试'
            with _CACHE_LOCK:
                _ERROR_COOLDOWN[key] = (time.monotonic() + 30, profile)
                _ERROR_COOLDOWN.move_to_end(key)
                while len(_ERROR_COOLDOWN) > 128:
                    _ERROR_COOLDOWN.popitem(last=False)
            return copy.deepcopy(profile)
        profile = _empty('dead')
    finally:
        _request_context.deadline = previous
        _request_context.read_cookie = previous_cookie
    _store_profile(share_url, profile)
    with _CACHE_LOCK:
        _ERROR_COOLDOWN.pop(key, None)
    return profile


def _counts():
    return dict.fromkeys(TIERS, 0)


def _best(files):
    evidence = {'quark_meta': 5, 'dimensions': 4, 'filename': 4, 'folder_path': 3,
                'quark_meta_hint': 2, 'share_title': 1, 'none': 0}
    return max((item['quality'] for item in files), default=quality_hint(''),
               key=lambda q: (len(TIERS) - TIERS.index(q['tier']), evidence.get(q['evidence'], 0)))


def inspection_state(profile, summary):
    if profile['status'] in ('dead', 'zip_only', 'empty_media', 'error'):
        return profile['status']
    if profile.get("truncated"):
        return "incomplete"
    return summary.get('resolution_state') or ('matched' if summary.get('match_count') else 'missing')


def summary_quality(summary):
    for key in ('matched_best_quality', 'scope_best_quality', 'best_quality'):
        hint = summary.get(key)
        if hint and hint.get('tier') != 'unknown':
            return hint
    return quality_hint('')


def public_summary(summary):
    """Allowlist the HTTP inventory DTO; file identities stay server-side."""
    keys = ('status', 'quality_counts', 'scope_quality_counts', 'best_quality',
            'scope_best_quality', 'matched_best_quality', 'seasons', 'match_count',
            'total_videos', 'banned_videos', 'archive_count', 'subtitle_count',
            'dir_count', 'max_depth_seen', 'truncated', 'truncation_reason', 'checked_at',
            'pending_count', 'coverage', 'can_auto_select', 'reasons',
            'runtime_minutes', 'duration_warnings')
    result = {key: copy.deepcopy(summary[key]) for key in keys if key in summary}
    from .source_identity_ai import public_identity
    ai_identity = public_identity(summary.get('ai_identity'))
    if ai_identity is not None:
        result['ai_identity'] = ai_identity
    return result


def summarize_profile(profile, *, transfer=None, title='', season=0, episode=0,
                      aliases=(), variant='', share_title='', include_tree=False,
                      aired='', episode_title='', work_context=None, share_url=''):
    transfer = transfer or TransferService(None)
    raw_files = [_clean_file(item) for item in profile.get('files', [])]
    videos = []
    for item in raw_files:
        if is_candidate_video(item['file_name'], item['size']):
            item['quality'] = video_quality_hint(item, relative_path=item['relative_path'], share_title=share_title)
            videos.append(item)
    valid = [item for item in videos if item.get('ban') is not True and item.get('bad_content') is not True]
    scope = [item for item in valid if season <= 0 or item['season_hint'] == season]
    previous = getattr(_request_context, 'profile_read_only', False)
    _request_context.profile_read_only = True
    _request_context.last_match_resolution = None
    try:
        matched = transfer.match_share_videos(raw_files, title, season, episode, aliases=aliases,
                                              variant=variant, share_title=share_title,
                                              aired=aired, episode_title=episode_title,
                                              work_context=work_context, share_url=share_url,
                                              complete=not profile.get("truncated")) if title else []
    finally:
        _request_context.profile_read_only = previous
    resolution = getattr(_request_context, 'last_match_resolution', None)
    matched_ids = {(str((v.get('share') or {}).get('fid') or ''), v['path']) for v in matched}
    # A single-season pack often has only E01/01 leaves without any S01 label.
    # Never apply this fallback to a pack with evidence of later seasons.
    if season == 1 and not scope and not any(item['season_hint'] > 1 for item in valid):
        scope = [item for item in valid if item['season_hint'] == 0
                 or (str(item.get('fid') or ''), item['relative_path']) in matched_ids]
    matched_quality = []
    groups = {}
    for item in valid:
        group = groups.setdefault(item['season_hint'], {'season': item['season_hint'], 'videos': 0,
                                                       'episodes': set(), 'quality_counts': _counts()})
        group['videos'] += 1
        if item['episode_hint'] is not None:
            group['episodes'].add(item['episode_hint'])
        group['quality_counts'][item['quality']['tier']] += 1
    for group in groups.values():
        group['episodes'] = len(group['episodes'])
    from .quality import matches_variant, parse_media_tags
    from .episode_rules import air_date_markers, variety_episode_label
    target_issue = variety_episode_label(episode_title)
    target_dates = air_date_markers(aired)
    target_date = target_dates[0][1] if len(target_dates) == 1 else ''
    for item in videos:
        item['matched'] = (str(item.get('fid') or ''), item['relative_path']) in matched_ids
        from .source_identity import file_key
        decision = resolution.decisions.get(file_key(item)) if resolution else None
        if item['matched']:
            reason = ''
            matched_quality.append(item)
        elif decision is not None:
            reason = decision.message
            item['reason_code'] = decision.code
            item['resolution_state'] = decision.state
        elif item.get('ban') is True or item.get('bad_content') is True:
            reason = '文件已封禁'
        elif season != 0 and _EXTRAS_RE.search(item['relative_path']):
            reason = '番外/花絮'
        elif season > 0 and item['season_hint'] != season and item['season_hint'] != 0:
            reason = '季号不符'
        elif episode and variety_episode_label(item['file_name']) and not target_issue:
            reason = '缺少正式期数映射'
        elif episode and variety_episode_label(item['file_name']) not in (None, target_issue):
            reason = '期数或分段不符'
        elif episode and target_date and any(value != target_date for _, value in air_date_markers(item['file_name'])):
            reason = '播出日期不符'
        elif episode and item['episode_hint'] is not None and item['episode_hint'] != episode:
            reason = '集数不符'
        elif variant and not matches_variant(parse_media_tags(item['file_name'], item['size'],
                                        meta=item, relative_path=item['relative_path']), variant):
            reason = '版本不符'
        elif season > 0 and (item['size'] < 80*1024**2 or 0 < item['duration'] < 300 and item['size'] < 200*1024**2):
            reason = '时长或体积不足'
        else:
            reason = '作品名不匹配' if title else '尚未指定作品'
        item['filter_reason'] = reason
    total, scoped = _counts(), _counts()
    for item in valid:
        total[item['quality']['tier']] += 1
    for item in scope:
        scoped[item['quality']['tier']] += 1
    summary = {'status': profile['status'], 'quality_counts': total, 'scope_quality_counts': scoped,
               'best_quality': _best(valid), 'scope_best_quality': _best(scope),
               'seasons': [groups[s] for s in sorted(groups)], 'matched_files': matched,
               'match_count': len(matched), 'matched_best_quality': _best(matched_quality),
               'other_counts': profile.get('other_counts', {}), 'dir_count': profile.get('dir_count', 0),
               'max_depth_seen': profile.get('max_depth_seen', 0), 'truncated': bool(profile.get('truncated')),
               'truncation_reason': profile.get('truncation_reason', ''),
               'total_videos': len(videos), 'banned_videos': len(videos) - len(valid),
               'archive_count': profile.get('other_counts', {}).get('archives', 0),
               'subtitle_count': len(raw_files) - len(videos), 'checked_at': profile.get('checked_at', 0)}
    from collections import Counter
    summary["coverage"] = "incomplete" if profile.get("truncated") else profile["status"]
    if summary["coverage"] == "ok":
        summary["coverage"] = "complete"
    summary["can_auto_select"] = bool(matched and summary["coverage"] == "complete")
    if work_context and not episode and work_context.runtime_minutes:
        reference = 60 * work_context.runtime_minutes
        summary["runtime_minutes"] = work_context.runtime_minutes
        summary["duration_warnings"] = sum(
            1 for item in matched_quality if item["duration"] > 0
            and abs(item["duration"] - reference) > max(300, reference * 0.05)
        )
    if resolution is not None:
        counts = Counter(d.code for d in resolution.decisions.values() if d.state == "needs_resolution")
        summary["pending_count"] = sum(counts.values())
        summary["reasons"] = [{"code": key, "count": n} for key, n in sorted(counts.items())]
        summary['resolution_state'] = ('matched' if matched else 'incomplete' if profile.get('truncated')
                                       else resolution.state)
        summary['_resolution'] = resolution
        from .source_identity_ai import public_identity
        ai_identity = public_identity(resolution.ai_identity)
        if ai_identity is not None:
            summary['ai_identity'] = ai_identity
    if include_tree:
        directories = OrderedDict((directory, []) for directory in profile.get('dirs', [])[:120])
        from .source_identity import file_key
        by_key = {file_key(item): item for item in videos}
        for item in raw_files[:500]:
            internal = by_key.get(file_key(item), dict(item, matched=False, filter_reason='字幕文件'))
            public = {key: copy.deepcopy(internal[key]) for key in
                      ('name', 'relative_path', 'size', 'duration', 'quality', 'ban', 'matched',
                       'filter_reason', 'season_hint', 'episode_hint') if key in internal}
            directories.setdefault(item['relative_path'].rsplit('/', 1)[0] if '/' in item['relative_path'] else '', []).append(public)
        summary['tree'] = [{'dir': directory, 'files': files} for directory, files in directories.items()][:500]
    return summary
