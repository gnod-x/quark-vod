"""Read-only retention snapshots. Local pruning also protects active transfers.

Do not use retention as consent to save a series. Calendar seeding considers
only scoped watch interest and the series-specific Jellyfin viewing rows.
"""

from contextlib import closing
import os
import sqlite3
from urllib.parse import quote

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db


def jellyfin_viewing_items(database, *, series_only=False):
    """Read favorite and unfinished items without adding pins or transfer history."""
    uri = "file:" + quote(str(database), safe="/") + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as con:
        return con.execute("""
            SELECT b.Type, b.Name, b.SeriesName
            FROM BaseItems b JOIN UserData u ON b.Id = u.ItemId
            WHERE (u.IsFavorite = 1 OR (u.PlaybackPositionTicks > 0 AND COALESCE(u.Played, 0) = 0))
              AND (NOT ? OR b.Type NOT LIKE '%Movie%')
        """, (series_only,)).fetchall()


def get_protected_titles(database=None):
    """Combine Jellyfin favorites and unfinished viewing with the DB protection snapshot."""
    database = config.JELLYFIN2_DB if database is None else database
    protected = set()
    if not os.path.isfile(database):
        raise RuntimeError('Jellyfin 保护数据库缺失或不可访问，停止清理')

    try:
        for item_type, name, series_name in jellyfin_viewing_items(database):
            if not str(name or "").strip() and not str(series_name or "").strip():
                raise RuntimeError("无法识别受保护作品")
            if str(item_type or '').endswith('.Episode'):
                if not series_name or not series_name.strip():
                    raise RuntimeError('无法确认受保护剧集的所属作品')
                protected.add(series_name.strip())
            else:
                if name:
                    protected.add(name.strip())
                if series_name:
                    protected.add(series_name.strip())
    except Exception as e:
        raise RuntimeError("无法读取 Jellyfin 保护状态，停止清理") from e

    try:
        pins = db.protection_snapshot(db.get_all_pinned_titles())
    except Exception as exc:
        raise RuntimeError("无法读取点播置顶状态，停止清理") from exc
    return pins.including(protected)


def title_protected(title, protected, cat=""):
    return db.protection_snapshot(protected).matches(title, cat)


def transfer_titles(con):
    rows = con.execute("""
        SELECT DISTINCT t.title FROM transfers t
        LEFT JOIN playback_access a ON a.transfer_id=t.id
        WHERE t.status IN ('done','saving','searching','pending','found')
           OR t.save_started_at IS NOT NULL OR t.save_target IS NOT NULL
           OR t.save_task_id IS NOT NULL OR t.save_file_fid IS NOT NULL
           OR a.accessed_at >= ?
    """, (db.now() - db.ACCESS_GRACE_SECONDS,))
    for (title,) in rows:
        if not title or not title.strip():
            raise RuntimeError("转存保护缺少作品名称")
        yield title.strip()


def require_state_db(state_db):
    if not os.path.isfile(state_db) or not os.path.samefile(state_db, config.STATE_DB):
        raise RuntimeError("转存保护数据库不可访问或与当前状态库不一致，停止清理")


def pruning_titles(database=None, *, state_db=None):
    """Local pruning adds active transfers to the shared viewing and pin snapshot."""
    state_db = config.STATE_DB if state_db is None else state_db
    require_state_db(state_db)
    protected = db.protection_snapshot(get_protected_titles(database))
    try:
        uri = "file:" + quote(str(state_db), safe="/") + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as con:
            return protected.including(transfer_titles(con))
    except sqlite3.Error as exc:
        raise RuntimeError("读取转存保护失败，停止清理") from exc
