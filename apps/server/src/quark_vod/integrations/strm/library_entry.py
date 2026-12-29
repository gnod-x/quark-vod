"""Exact default-variant STRM and episode NFO checks for library publication."""

import urllib.parse
import xml.etree.ElementTree as ET

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.integrations.strm import strm_manager


def episode_nfo_present(path, season, episode):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
            return False
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError, ValueError):
        return False
    return (root.tag == 'episodedetails'
            and (root.findtext('season') or '').strip() == str(season)
            and (root.findtext('episode') or '').strip() == str(episode))


def present_strm(path, cat, title, season, episode):
    """Accept only a local STRM for this exact work, episode and default variant."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        return False
    current = strm_manager.read_strm(str(path))
    if strm_manager.is_pending(current):
        parsed = urllib.parse.urlsplit(current)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        base = urllib.parse.urlsplit(str(config.PENDING_BASE_URL).rstrip('/'))
        pending_path = (base.path.rstrip('/') or '') + '/pending'
        return (db.get_strm_path(cat, title, season, episode) == str(path)
                and (parsed.scheme, parsed.netloc, parsed.path) ==
                    (base.scheme, base.netloc, pending_path)
                and not set(query) - {'cat', 't', 's', 'e', 'variant'}
                and {'cat', 't', 's', 'e'} <= query.keys()
                and all(len(values) == 1 for values in query.values())
                and strm_manager.parse_pending_params(current) == {
                    'cat': cat, 'title': title, 'season': season, 'episode': episode, 'variant': ''})
    if not strm_manager.is_live(current) or db.get_strm_path(cat, title, season, episode) != str(path):
        return False
    saved = db.find_done_transfer(cat, title, season, episode)
    remote = strm_manager.parse_live_remote_path(current)
    return bool(saved and remote and remote == saved['remote_path'])


def present_entry(path, cat, title, season, episode):
    """Accept only a local entry for this exact work, episode and default variant."""
    return (present_strm(path, cat, title, season, episode)
            and episode_nfo_present(path.with_suffix('.nfo'), season, episode))
