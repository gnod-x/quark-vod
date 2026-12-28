"""Private, schema-independent sticky source hints for TV seasons."""
import json
import time

from quark_vod.infrastructure.storage import private
from quark_vod.domain.identity import split_title
from quark_vod.infrastructure.config import config
from quark_vod.engine.quality.quality import TIERS

MAX_PREFERENCES = 2000
FILE = "season_preferences.json"
LOCK = ".season_preferences.lock"
MAX_BYTES = 16 * 1024 * 1024


def _read(directory):
    value = private.read_json(directory, FILE, MAX_BYTES)
    if value is None:
        return {}
    if (type(value.get("version")) is not int or value["version"] != 1
            or not isinstance(value.get("items"), list) or len(value["items"]) > MAX_PREFERENCES):
        raise ValueError("invalid season preference document")
    items = {}
    for row in value["items"]:
        try:
            key = json.dumps(_key(row["cat"], row["title"], row["season"], row.get("variant", "")),
                             ensure_ascii=False, separators=(",", ":"))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("invalid season preference") from None
        if key in items:
            raise ValueError("duplicate season preference")
        items[key] = row
    return items


def _key(cat, title, season, variant):
    from quark_vod.infrastructure.database.db import validate_variant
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
    from quark_vod.infrastructure.database.db import validate_variant
    if not isinstance(pref, dict):
        raise ValueError('invalid season preference')
    cat = str(pref.get('cat') or '').strip()[:100]
    title = str(pref.get('title') or '').strip()[:200]
    season = int(pref.get('season') or 0)
    if not cat or not title or season <= 0:
        raise ValueError('season preference requires a TV season')
    variant = validate_variant(pref.get('variant', ''))
    from quark_vod.infrastructure.drives.catalogue import canonical_share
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
    with private.directory(config.DATA_DIR, owned=True) as directory:
        if directory is None:
            return None
        items = _read(directory)
    wanted = _key(cat, title, season, variant)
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
    with private.locked(config.DATA_DIR, LOCK, owned=True) as directory:
        items = _read(directory)
        key_tuple = _key(cat, title, season, variant)
        key = json.dumps(key_tuple, ensure_ascii=False, separators=(',', ':'))
        old = items.get(key)
        if source == 'auto' and old:
            from quark_vod.infrastructure.database import db
            from quark_vod.infrastructure.drives.catalogue import canonical_share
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
        private.write_json(directory, FILE, {"version": 1, "items": list(items.values())}, MAX_BYTES)
        return public_season_preference(pref)


def public_season_preference(pref):
    if not pref:
        return None
    return {key: pref.get(key) for key in (
        'cat', 'title', 'season', 'variant', 'share_url', 'share_title', 'dir_prefix', 'preferred_tier',
        'quality_label', 'source', 'locked_episodes', 'updated_at')}
