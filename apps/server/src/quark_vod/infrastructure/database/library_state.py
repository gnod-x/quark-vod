"""Local media identity, STRM mapping, access history and user protection."""

import os
import re
from contextlib import closing, nullcontext
from itertools import groupby

from quark_vod.domain.identity import (
    matches_protection, media_kind, normalize, protection_key, same_title, split_title,
)
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database.connection import (
    ACCESS_SESSION_SECONDS, _mapped_folder, _same_subscription, _title_core, clock, connect, hook, write,
)


def validate_variant(variant):
    if variant not in ("", "hdr", "sdr", "dubbed", "remux"):
        raise ValueError("unsupported media variant")
    return variant


def _saved_library_query(*, limit, offset=0, before_id=None):
    # ANALYZE can otherwise favor scanning the entire ledger over the partial index.
    sql = (
        "SELECT t.id,t.cat,t.title,t.season,t.episode,t.variant,t.file_size,t.remote_path "
        "FROM transfers t INDEXED BY idx_transfers_saved_library "
        "WHERE t.status='done' AND trim(t.remote_path)<>'' "
        "AND NOT EXISTS (SELECT 1 FROM replacement_commits rc WHERE rc.old_transfer_id=t.id) "
    )
    if before_id is not None:
        if offset:
            raise ValueError("cannot combine offset and before_id")
        return sql + "AND t.id < ? ORDER BY t.id DESC LIMIT ?", (before_id, limit)
    return sql + "ORDER BY t.id DESC LIMIT ? OFFSET ?", (limit, offset)


def library_entries(cat, title, season, episode, *, variant=""):
    cursor = connect().execute(
        "SELECT title,strm_path FROM strm_map WHERE cat=? AND season=? AND episode=? AND variant=? "
        "AND qv_title_core(title)=?",
        (cat, season, episode, validate_variant(variant), _title_core(title)))
    with closing(cursor) as rows:
        return [(folder, path) for mapped, path in rows
                if (folder := _mapped_folder(cat, title, mapped, path)) is not None]


def library_title(cat, title, season, episode, *, variant=""):
    entries = hook("library_entries", library_entries)(cat, title, season, episode, variant=variant)
    names = {folder for folder, _ in entries}
    return next(iter(names)) if len(names) == 1 else title


def find_done_transfer(cat, title, season, episode, *, variant=""):
    category = normalize(cat)
    core = _title_core(title)
    requested_year = split_title(title)[1]
    cursor = connect().execute(
        "SELECT t.*, m.strm_path AS identity_strm_path FROM transfers t "
        "LEFT JOIN strm_map m ON m.cat=t.cat AND qv_title_core(m.title)=? "
        "AND m.season=t.season AND m.episode=t.episode AND m.variant=t.variant "
        "AND qv_mapped_folder(t.cat,COALESCE(?,t.title),m.title,m.strm_path) IS NOT NULL "
        "WHERE t.season=? AND t.episode=? AND t.variant=? AND t.status='done' "
        "AND t.remote_path IS NOT NULL AND t.remote_path<>'' "
        "AND qv_title_core(t.title)=? "
        "AND NOT EXISTS (SELECT 1 FROM replacement_commits rc WHERE rc.old_transfer_id=t.id) "
        "ORDER BY t.cat<>?,t.updated_at DESC,t.id DESC",
        (core, None if requested_year else title, season, episode, validate_variant(variant), core, cat))
    with closing(cursor) as rows:
        for _, group in groupby(rows, key=lambda row: row["id"]):
            matches = list(group)
            row = matches[0]
            row_category = normalize(row["cat"])
            if cat and row_category != category:
                continue
            if not cat and media_kind(row_category, season) != media_kind(category, season):
                continue
            actual_title = row['title']
            requested = title
            actual_year = split_title(actual_title)[1]
            if not actual_year or not requested_year:
                if row_category != category:
                    continue
                # An undated side needs the entire set, including other remake years.
                folders = {os.path.relpath(r["identity_strm_path"], config.CINEMA2_DIR).split(os.sep)[1]
                           for r in matches if r["identity_strm_path"]}
                if len(folders) > 1:
                    continue
                if folders:
                    folder = folders.pop()
                    if not actual_year:
                        actual_title = folder
                    if not requested_year:
                        requested = folder
            if same_title(requested, actual_title):
                return row
        return None


def get_name_parse_cache(keys, origin="ai"):
    if not keys:
        return {}
    con = connect()
    out = {}
    keys = list(keys)
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        q = ("SELECT cache_key, episode FROM name_parse_cache WHERE origin=? AND cache_key IN (%s)"
             % ",".join("?" * len(chunk)))
        for row in con.execute(q, [origin] + chunk):
            out[row["cache_key"]] = row["episode"]
    return out


def put_name_parse_cache(rows, origin="ai"):
    if not rows:
        return
    timestamp = clock()
    values = [(k, n, s, ep, c, origin, timestamp) for k, n, s, ep, c in rows]
    with write() as con:
        con.executemany(
            "INSERT OR REPLACE INTO name_parse_cache "
            "(cache_key,file_name,season,episode,confidence,origin,created_at) VALUES (?,?,?,?,?,?,?)",
            values,
        )


def save_strm_map(cat, title, season, episode, strm_path, *, variant=""):
    with write() as con:
        con.execute(
            "INSERT OR REPLACE INTO strm_map (cat,title,season,episode,strm_path,variant) VALUES (?,?,?,?,?,?)",
            (cat, title, season, episode, strm_path, validate_variant(variant)))


def remove_strm_maps_below(directory, connection=None):
    prefix = os.path.abspath(directory).rstrip(os.sep) + os.sep
    with (write() if connection is None else nullcontext(connection)) as con:
        con.execute("DELETE FROM strm_map WHERE substr(strm_path,1,?)=?", (len(prefix), prefix))


def get_strm_path(cat, title, season, episode, *, variant=""):
    row = connect().execute(
        "SELECT strm_path FROM strm_map WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?",
        (cat, title, season, episode, validate_variant(variant))).fetchone()
    return row["strm_path"] if row else None


def record_access(transfer_id):
    session_seconds = hook("ACCESS_SESSION_SECONDS", ACCESS_SESSION_SECONDS)
    with write(immediate=True) as con:
        timestamp = clock()
        previous = con.execute('SELECT accessed_at FROM playback_access WHERE transfer_id=?',
                               (transfer_id,)).fetchone()
        if previous is None or timestamp - previous['accessed_at'] >= session_seconds:
            con.execute(
                'INSERT INTO plays(cat,title,season,episode,transfer_id,played_at,finished) '
                'SELECT cat,title,season,episode,id,?,0 FROM transfers WHERE id=?',
                (timestamp, transfer_id))
        con.execute('INSERT INTO playback_access(transfer_id,accessed_at) VALUES (?,?) '
                    'ON CONFLICT(transfer_id) DO UPDATE SET accessed_at=MAX(playback_access.accessed_at,excluded.accessed_at)',
                    (transfer_id,timestamp))


ACCESS_GRACE_SECONDS = 6 * 3600


def recently_accessed(transfer_id, grace_seconds=ACCESS_GRACE_SECONDS):
    return bool(connect().execute('SELECT 1 FROM playback_access WHERE transfer_id=? AND accessed_at>?',
                               (transfer_id,clock()-grace_seconds)).fetchone())


def stats():
    con = connect()
    out = {}
    for s in ("pending", "searching", "found", "saving", "done", "failed", "cleaned"):
        out[s] = con.execute("SELECT COUNT(*) c FROM transfers WHERE status=?", (s,)).fetchone()["c"]
    out["plays"] = con.execute("SELECT COUNT(*) c FROM plays").fetchone()["c"]
    out["playback_access_sessions"] = out["plays"]
    out["cleanup_pending"] = con.execute(
        "SELECT COUNT(*) c FROM cleanup_queue WHERE cleaned=0").fetchone()["c"]
    return out


# ── User protection ───────────────────────────────────────────────────
# An automatic marker is history, never a pin. A watching season protects
# its own work independently, even if a previous marker won the unique key,
# the user removes a manual pin, or a legacy calendar has no marker at all.
# Only explicit rows have a lifecycle ID that the user can remove.
_AUTOMATIC_REASONS = "('preheated','manual_add','played')"
_EXPLICIT_PIN = f"reason NOT IN {_AUTOMATIC_REASONS}"
_ACTIVE_SEASONS = """
    SELECT * FROM airing_calendar
    WHERE is_user_watching=1 AND next_air_date<>'9999-12-31'
"""
_PROTECTION_CTES = f"""
    watching AS ({_ACTIVE_SEASONS}),
    protected AS (
        SELECT cat, title, NULL AS watching_id FROM user_pinned WHERE {_EXPLICIT_PIN}
        UNION ALL
        SELECT cat, title, tmdb_id FROM watching
    )
"""


def _protected_sql(*, staging=False):
    """Only fixed SQL expressions can select the protection scope."""
    if staging:
        cat, title, watching_id = "s.cat", "s.title", "CASE WHEN s.media_type='tv' THEN s.tmdb_id END"
    else:
        cat, title, watching_id = ":cat", ":title", ":watching_id"
    return f"""EXISTS (
        SELECT 1 FROM protected p
        WHERE p.watching_id={watching_id}
           OR (({cat}='' OR p.cat IN ({cat},'')) AND qv_pin_matches(p.title,{title}))
    )"""


def _pin_title(title):
    # Preserve the spelling displayed to users, including non-year suffixes.
    return re.sub(r"\s*[(（](?:19|20)\d{2}[)）]\s*$", "", title).strip()


def pin_item(cat, title, reason="preheated"):
    raw = (title or "").strip()
    if not _pin_title(raw):
        return
    with write(operation="pin_item") as con:
        con.execute(f"""
            INSERT INTO user_pinned (cat,title,reason,pinned_at) VALUES (?,?,?,?)
            ON CONFLICT(cat,title) DO UPDATE SET
              reason=excluded.reason, pinned_at=excluded.pinned_at
            WHERE user_pinned.reason IN {_AUTOMATIC_REASONS}
               OR excluded.{_EXPLICIT_PIN}
        """, (cat or "", raw, reason, clock()))


def explicit_pins(con=None):
    con = connect() if con is None else con
    return [dict(row) for row in con.execute(f"""
        SELECT id, cat, title, reason, pinned_at FROM user_pinned
        WHERE {_EXPLICIT_PIN} ORDER BY pinned_at DESC LIMIT 500
    """)]


def _has_subscription(con, cat, title):
    return con.execute(f"""
        SELECT 1 FROM ({_ACTIVE_SEASONS})
        WHERE qv_same_subscription(cat, title, ?, ?) LIMIT 1
    """, (cat, title)).fetchone() is not None


class PinConflict(Exception):
    """A stale, ambiguous or subscription-owned lifecycle selection."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _select_pin(con, pin_id, cat, title):
    query = f"SELECT id, cat, title, reason FROM user_pinned WHERE {_EXPLICIT_PIN}"
    if pin_id:
        row = con.execute(query + " AND id=?", (pin_id,)).fetchone()
        if row and (not cat or row["cat"] == cat) and (
            not title.strip()
            or row["title"] == title
            or _same_subscription(row["cat"], row["title"], cat, title)
        ):
            return row
        raise PinConflict("lifecycle_changed")

    # UNIQUE(cat,title) makes each exact lookup unambiguous. For an old
    # client without an ID, only the same core and compatible year can match.
    # The wider, directional protection rule must never authorize removal.
    for spelling in dict.fromkeys((title, _pin_title(title))):
        row = con.execute(query + " AND cat=? AND title=?", (cat, spelling)).fetchone()
        if row:
            return row
    matches = con.execute(
        query + " AND cat=:cat AND qv_same_subscription(cat, title, :cat, :title) LIMIT 2",
        {"cat": cat, "title": title},
    ).fetchall()
    if not matches:
        raise PinConflict("lifecycle_changed")
    if len(matches) > 1:
        raise PinConflict("ambiguous_pin_match")
    return matches[0]


def unpin_item(cat, title, *, pin_id=0):
    with write(immediate=True) as con:
        row = _select_pin(con, pin_id, cat, title)
        if row["reason"] == "subscribed" and _has_subscription(con, row["cat"], row["title"]):
            raise PinConflict("pin_protected_by_subscription")
        con.execute("DELETE FROM user_pinned WHERE id=?", (row["id"],))


def is_pinned(title, cat="", *, watching_tmdb_id=None):
    if not title:
        return False
    return bool(connect().execute(f"""
        WITH {_PROTECTION_CTES}
        SELECT {_protected_sql()}
    """, {"cat": cat, "title": title, "watching_id": watching_tmdb_id}).fetchone()[0])


def has_scoped_watch_interest(cat, title, tmdb_id):
    if not cat:
        return False
    result = connect().execute(f"""
        SELECT EXISTS (
            SELECT 1 FROM ({_ACTIVE_SEASONS})
            WHERE cat=:cat AND tmdb_id=:tmdb_id
            UNION ALL
            SELECT 1 FROM user_pinned
            WHERE cat=:cat
              AND reason NOT IN ('preheated', 'manual_add', 'played', 'subscribed')
              AND qv_same_subscription(cat, title, :cat, :title)
            LIMIT 1
        )
    """, {"cat": cat, "title": title, "tmdb_id": tmdb_id}).fetchone()[0]
    return bool(result)


class ProtectedTitles(frozenset):
    """A set-compatible snapshot with indexed category and year matching.

    Unscoped titles (Jellyfin, transfer history, or pins without a category)
    apply to every category. Consumers with no category see all titles.
    """

    def __new__(cls, titles=(), *, works=()):
        pairs = frozenset(works) | frozenset(("", title) for title in titles)
        result = super().__new__(cls, (title for _, title in pairs))
        result._works = pairs
        result._years = {}
        for cat, title in pairs:
            core, year = protection_key(title)
            for scope in (cat, None):
                result._years.setdefault(scope, {}).setdefault(core, set()).add(year)
        return result

    def matches(self, title, cat=""):
        scopes = (cat, "") if cat else (None,)
        return any(matches_protection(title, self._years.get(scope, {})) for scope in scopes)

    def including(self, titles):
        return ProtectedTitles(titles, works=self._works)


def protection_snapshot(titles):
    return titles if isinstance(titles, ProtectedTitles) else ProtectedTitles(titles)


def get_all_pinned_titles():
    rows = connect().execute(f"WITH {_PROTECTION_CTES} SELECT cat, title FROM protected")
    return ProtectedTitles(works=((cat, title.strip()) for cat, title in rows if title))
