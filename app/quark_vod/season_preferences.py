"""Private, schema-independent sticky source hints for TV seasons."""
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from . import config
from .identity import split_title
from .quality import TIERS

MAX_PREFERENCES = 2000
_LOCK_TIMEOUT = 2.0


def _paths():
    root = Path(config.DATA_DIR)
    return root, root / 'season_preferences.json', root / '.season_preferences.lock'


def _check_dir(root):
    absolute = root.absolute()
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise OSError('unsafe season preference directory')
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError('unsafe season preference directory')


def _check_existing_parent_chain(root):
    absolute = root.absolute()
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError('unsafe season preference directory')


def _check_regular(path, *, missing_ok=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise OSError('unsafe season preference file')
    return info


def _read(path, *, missing_ok=False):
    _check_regular(path, missing_ok=missing_ok)
    if not path.exists():
        return {}
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError('unsafe season preference file')
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            fd = -1
            value = json.load(stream)
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('items'), list):
        raise ValueError('invalid season preference document')
    items = {}
    for row in value['items']:
        if not isinstance(row, dict):
            continue
        try:
            key = json.dumps(_key(row['cat'], row['title'], row['season'], row.get('variant', '')),
                             ensure_ascii=False, separators=(',', ':'))
        except (KeyError, TypeError, ValueError):
            continue
        items[key] = row
    return items


def _lock(root, path):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
    created = False
    try:
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600):
            raise OSError('unsafe season preference lock')
    except FileNotFoundError:
        created = True
    if created:
        fd = os.open(path, flags | os.O_EXCL, 0o600)
    else:
        fd = os.open(path, flags)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1):
        os.close(fd)
        raise OSError('unsafe season preference lock')
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError('season preference lock busy')
            time.sleep(0.025)


def _key(cat, title, season, variant):
    from .db import validate_variant
    core, year = split_title(title)
    return (str(cat).strip(), core.casefold(), year, int(season), validate_variant(variant))


def extract_dir_prefix(relative_path: str) -> str:
    parts = [part.strip() for part in str(relative_path or '').replace('\\', '/').split('/')[:-1]
             if part.strip() and part.strip() not in ('.', '..')]
    return '/'.join(parts).strip('/')


def tier_preference_key(actual_tier: str, preferred_tier: str) -> tuple:
    actual = actual_tier if actual_tier in TIERS else 'unknown'
    preferred = preferred_tier if preferred_tier in TIERS else 'unknown'
    if preferred == 'unknown':
        return (0, 0, 0)
    order = list(TIERS)
    ai, pi = order.index(actual), order.index(preferred)
    return (int(actual == preferred), -abs(ai - pi), int(ai < pi))


def dir_affinity(relative_path: str, preferred_dir: str) -> int:
    if not preferred_dir:
        return 0
    parent = extract_dir_prefix(relative_path)
    preferred = '/'.join(part for part in str(preferred_dir).replace('\\', '/').strip('/').split('/')
                         if part and part not in ('.', '..'))
    if parent.casefold() == preferred.casefold():
        return 2
    parent_parts = [part for part in parent.split('/') if part]
    preferred_parts = [part for part in preferred.split('/') if part]
    if parent_parts and preferred_parts and (
            parent_parts[0].casefold() == preferred_parts[0].casefold()
            or parent_parts[-1].casefold() == preferred_parts[-1].casefold()):
        return 1
    return 0


def _sanitize(pref):
    from .db import validate_variant
    if not isinstance(pref, dict):
        raise ValueError('invalid season preference')
    cat = str(pref.get('cat') or '').strip()[:100]
    title = str(pref.get('title') or '').strip()[:200]
    season = int(pref.get('season') or 0)
    if not cat or not title or season <= 0:
        raise ValueError('season preference requires a TV season')
    variant = validate_variant(pref.get('variant', ''))
    from .panshare_matrix import canonical_share
    share_url = canonical_share(str(pref.get('share_url') or ''))
    if not share_url:
        raise ValueError('invalid season share')
    directory = str(pref.get('dir_prefix') or '').replace('\\', '/').strip('/')
    parts = [part.strip() for part in directory.split('/') if part.strip()]
    if any(part in ('.', '..') or '\x00' in part for part in parts):
        raise ValueError('invalid season directory')
    tier = str(pref.get('preferred_tier') or 'unknown').lower()
    if tier not in TIERS:
        tier = 'unknown'
    source = str(pref.get('source') or 'auto')
    if source not in ('manual', 'replace', 'auto'):
        raise ValueError('invalid season preference source')
    episodes = pref.get('locked_episodes') or []
    if not isinstance(episodes, (list, tuple, set)):
        raise ValueError('invalid locked episode list')
    locked = sorted({int(ep) for ep in episodes if 0 < int(ep) <= 10000})[:500]
    return {
        'cat': cat, 'title': title, 'season': season, 'variant': variant,
        'share_url': share_url, 'share_title': str(pref.get('share_title') or '')[:200],
        'dir_prefix': '/'.join(parts), 'preferred_tier': tier,
        'quality_label': str(pref.get('quality_label') or '')[:120],
        'source': source, 'locked_episodes': locked,
        'updated_at': max(0, int(pref.get('updated_at') or time.time())),
    }


def get_season_preference(cat, title, season, *, variant=''):
    if int(season or 0) <= 0:
        return None
    root, path, _ = _paths()
    try:
        _check_dir(root)
        items = _read(path, missing_ok=True)
        wanted = _key(cat, title, season, variant)
    except FileNotFoundError:
        return None
    core, year = split_title(title)
    if year:
        hit = items.get(json.dumps(wanted, ensure_ascii=False, separators=(',', ':')))
        return dict(hit) if hit else None
    # A yearless title may only resolve if exactly one year variant is stored.
    candidates = [row for row in items.values()
                  if row.get('cat') == str(cat).strip()
                  and split_title(row.get('title', ''))[0].casefold() == core.casefold()
                  and int(row.get('season') or 0) == int(season)
                  and row.get('variant', '') == wanted[4]]
    if len(candidates) != 1:
        return None
    return dict(candidates[0])


def save_season_preference(*, cat, title, season, variant='', share_url, share_title='',
                           dir_prefix='', preferred_tier='unknown', quality_label='',
                           source='auto', locked_episodes=()):
    if int(season or 0) <= 0:
        return None
    pref = _sanitize(locals())
    root, path, lock_path = _paths()
    _check_existing_parent_chain(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_dir(root)
    fd = _lock(root, lock_path)
    try:
        items = _read(path, missing_ok=True)
        key_tuple = _key(cat, title, season, variant)
        key = json.dumps(key_tuple, ensure_ascii=False, separators=(',', ':'))
        old = items.get(key)
        if source == 'auto' and old:
            from . import db
            from .panshare_matrix import canonical_share
            if not db.is_dead_source(old.get('share_url', '')):
                if old.get('source') in ('manual', 'replace'):
                    return public_season_preference(old)
                old_tier = old.get('preferred_tier', 'unknown')
                if (old.get('source') == 'auto'
                        and canonical_share(old.get('share_url', '')) != pref['share_url']
                        and old_tier in TIERS
                        and TIERS.index(old_tier) < TIERS.index(pref['preferred_tier'])):
                    return public_season_preference(old)
        items[key] = pref
        while len(items) > MAX_PREFERENCES:
            oldest = min(items, key=lambda k: int(items[k].get('updated_at') or 0))
            del items[oldest]
        _write(path, items)
        return public_season_preference(pref)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write(path, items):
    fd, temporary = tempfile.mkstemp(prefix='.season-preferences-', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'version': 1, 'items': list(items.values())}, stream, ensure_ascii=False,
                      separators=(',', ':'))
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        _check_regular(path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def clear_season_preference(cat, title, season, *, variant=''):
    if int(season or 0) <= 0:
        return False
    root, path, lock_path = _paths()
    if not root.exists():
        return False
    _check_dir(root)
    fd = _lock(root, lock_path)
    try:
        items = _read(path, missing_ok=True)
        key = json.dumps(_key(cat, title, season, variant), ensure_ascii=False, separators=(',', ':'))
        if key not in items:
            return False
        del items[key]
        _write(path, items)
        return True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def public_season_preference(pref):
    if not pref:
        return None
    return {key: pref.get(key) for key in (
        'cat', 'title', 'season', 'variant', 'share_url', 'share_title', 'dir_prefix', 'preferred_tier',
        'quality_label', 'source', 'locked_episodes', 'updated_at')}
