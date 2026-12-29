"""SQLite calendar scheduling, conditional source deferral and queue summaries."""

import datetime as dt
import json
import math
import time

from quark_vod.domain.identity import same_title
from quark_vod.infrastructure.database.connection import clock, connect, hook, staging_release_date, write
from quark_vod.infrastructure.database.library_state import _ACTIVE_SEASONS, _PROTECTION_CTES, _protected_sql
from quark_vod.infrastructure.database.state_schema import AIRING_ISSUES

# A calendar can predate publication. A row is delegated only if staging can
# actually take it. A pending delivery or subscription always owns its slot.
CALENDAR = """
WITH calendar AS (
    SELECT a.rowid AS key_id, a.*,
           CASE WHEN json_valid(a.metadata_json) THEN json_type(a.metadata_json)='object'
                ELSE 0 END AS valid,
           EXISTS (
               SELECT 1 FROM strm_map m
               WHERE m.cat=a.cat AND m.title=a.title AND m.season=a.season
                 AND m.variant='' AND m.episode>0
           ) AS mapped,
           EXISTS (
               SELECT 1 FROM staging_media s
               WHERE s.tmdb_id=a.tmdb_id AND s.media_type='tv' AND s.status='pending'
                 AND s.title=a.title AND s.cat=a.cat AND CASE WHEN json_valid(s.metadata_json)
                    THEN json_extract(s.metadata_json,'$.item.id')=a.tmdb_id ELSE 0 END
           ) AS staged
    FROM airing_calendar a
), lanes AS (
    SELECT *, COALESCE(last_attempt_at,0) AS attempted, retry_after AS retry_at,
        CASE WHEN next_air_date='9999-12-31' THEN 'retired'
             WHEN refresh_pending=1 OR preheat_episode IS NOT NULL
                  THEN 'delivery'
             WHEN is_user_watching THEN 'watching'
             WHEN staged AND NOT mapped AND valid THEN 'discovery'
             ELSE 'series' END AS lane
    FROM calendar
)
"""

RANKED = """
, ranked AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY is_user_watching
       ORDER BY valid DESC,attempted,next_air_date,updated_at,key_id) AS pos
    FROM lanes
    WHERE lane NOT IN ('discovery','retired')
      AND (lane='delivery' OR :today IS NULL OR (next_air_date<>'' AND next_air_date<=:today))
      AND (lane='delivery' OR retry_at<=:now)
)
SELECT a.* FROM ranked r JOIN airing_calendar a ON a.rowid=r.key_id
ORDER BY r.valid DESC,(r.is_user_watching=1 AND r.pos<=:reserved) DESC,
         r.attempted,r.next_air_date,r.updated_at,r.key_id LIMIT :limit
"""


def chase_rows(connection=None, today=None, limit=100, now=None):
    if limit < 1:
        return []
    connection = connect() if connection is None else connection
    return connection.execute(
        CALENDAR + RANKED,
        {
            "today": today,
            "now": clock() if now is None else now,
            "limit": limit,
            "reserved": max(1, limit // 4) if limit > 1 else 0,
        },
    )


def defer_source(connection=None, row=None, reason=None, attempted_at=None, now=None, *, scan=None):
    """Retry source misses independently of broadcast dates and delivery.

    A resubscription or a newer attempt supersedes this snapshot. No raw
    diagnostics, paths or share IDs enter the calendar.
    """
    if row is None or reason is None or attempted_at is None:
        raise ValueError("missing source deferral attempt")
    if now is None:
        now = clock()
    previous = row.get("source_failures")
    count = min(previous + 1, 8) if type(previous) is int and previous > 0 else 1
    delay = min(3600 if row.get("is_user_watching") else 21600, 900 * 2 ** (count - 1))
    if reason not in AIRING_ISSUES:
        reason = "source_incomplete"
    if scan is not None and not all(
        type(n) is int and 0 <= n < 2**31 for n in (scan.offset, scan.round)
    ):
        raise ValueError("invalid source scan position")
    with (write() if connection is None else connection) as con:
        result = con.execute(
            """
            UPDATE airing_calendar SET source_failures=?,retry_after=?,last_issue=?,updated_at=?,
                metadata_json=CASE WHEN ? THEN json_set(metadata_json,'$.source_scan',json_array(?,?))
                                   ELSE metadata_json END
            WHERE tmdb_id=? AND season=? AND is_user_watching=? AND next_air_date=?
              AND last_attempt_at=? AND revision=? AND metadata_json=?
              AND source_failures=? AND retry_after=?
        """,
            (
                count,
                now + delay,
                reason,
                now,
                scan is not None,
                scan.offset if scan is not None else 0,
                scan.round if scan is not None else 0,
                row["tmdb_id"],
                row["season"],
                int(bool(row.get("is_user_watching"))),
                row.get("next_air_date"),
                attempted_at,
                row["revision"],
                row["metadata_json"],
                row["source_failures"],
                row["retry_after"],
            ),
        )
        return result.rowcount == 1


def staging_snapshot(connection=None, now=None, limit=500, *, include_retired=False):
    """Aggregate all queues, even when the returned page has a row cap."""
    connection = connect() if connection is None else connection
    if now is None:
        now = clock()
    today = dt.date.today().isoformat()
    totals = dict.fromkeys(
        ("watching", "delivery", "series", "discovery", "retired"), 0
    )
    totals.update(eligible=0, waiting=0)
    for lane, count, eligible, waiting in connection.execute(
        CALENDAR
        + """
        SELECT lane,count(*),
               sum(lane='delivery' OR (next_air_date<>'' AND next_air_date<=? AND retry_at<=?)),
               sum(retry_at>? AND lane<>'delivery')
        FROM lanes GROUP BY lane
    """,
        (today, now, now),
    ):
        totals[lane] = count
        if lane not in ("discovery", "retired"):
            totals["eligible"] += eligible or 0
            totals["waiting"] += waiting or 0
    totals["pending"] = connection.execute(
        "SELECT count(*) FROM staging_media WHERE status='pending'"
    ).fetchone()[0]
    calendar = [
        dict(row)
        for row in connection.execute(
            CALENDAR
            + """
        SELECT tmdb_id,cat,title,season,next_air_date,typical_air_hour,is_user_watching,lane,
               retry_at,attempted,last_issue
        FROM lanes WHERE (? OR lane<>'retired')
        ORDER BY (lane='retired'), is_user_watching DESC, (lane='delivery') DESC, (lane='discovery'),
                 next_air_date,tmdb_id,season LIMIT ?
    """,
            (include_retired, max(limit, 2000) if include_retired else limit),
        )
    ]
    return totals, calendar


def _metadata_row(row):
    data = dict(row)
    try:
        metadata = json.loads(data.get("metadata_json") or "{}")
    except (ValueError, TypeError, RecursionError):
        metadata = {}
    data["metadata"] = metadata if isinstance(metadata, dict) else {}
    return data


def upsert_staging_media(tmdb_id, cat, title, year, media_type, popularity=0, release_date="",
                         status="pending", metadata=None, next_check_at=None, *, preserve_progress=False):
    if media_type not in ("tv","movie") or int(tmdb_id)<=0:
        raise ValueError("invalid staged identity")
    with write() as con:
        con.execute("""
            INSERT INTO staging_media(tmdb_id,cat,title,year,media_type,popularity,release_date,
                status,metadata_json,next_check_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(tmdb_id,media_type) DO UPDATE SET
                cat=excluded.cat,title=excluded.title,
                year=CASE WHEN ? AND excluded.year='' THEN staging_media.year ELSE excluded.year END,
                popularity=CASE WHEN ? AND excluded.popularity<=0
                    THEN staging_media.popularity ELSE excluded.popularity END,
                release_date=CASE WHEN ? AND excluded.release_date=''
                    THEN staging_media.release_date ELSE excluded.release_date END,
                status=CASE WHEN ? THEN staging_media.status ELSE excluded.status END,
                metadata_json=CASE WHEN ? AND json_valid(staging_media.metadata_json)
                    THEN json_patch(staging_media.metadata_json,excluded.metadata_json)
                    ELSE excluded.metadata_json END,
                next_check_at=CASE WHEN ? THEN staging_media.next_check_at ELSE excluded.next_check_at END,
                updated_at=excluded.updated_at
            """, (int(tmdb_id), cat, title, str(year), media_type, popularity, release_date, status,
                  json.dumps(metadata or {}, ensure_ascii=False),
                  clock() if next_check_at is None else int(next_check_at), clock(), clock(),
                  preserve_progress, preserve_progress, preserve_progress,
                  preserve_progress, preserve_progress, preserve_progress))
        saved = con.execute(
            "SELECT * FROM staging_media WHERE tmdb_id=? AND media_type=?", (tmdb_id, media_type)
        ).fetchone()
    return _metadata_row(saved)


def list_staging_media(due_before=None, limit=100, status="pending"):
    conditions = []
    args = []
    if status is not None:
        conditions.append("status=?")
        args.append(status)
    if due_before is not None:
        conditions.append("next_check_at<=?")
        args.append(int(due_before))
    args.append(min(1000, max(1, int(limit))))
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    query = "SELECT * FROM staging_media" + where + " ORDER BY next_check_at,popularity DESC LIMIT ?"
    return [_metadata_row(row) for row in connect().execute(query, args)]


def count_due_staging_media(due_before):
    return connect().execute("""
        SELECT COUNT(*) FROM staging_media WHERE status='pending' AND next_check_at<=?
    """, (int(due_before),)).fetchone()[0]


RELEASE_LEAD_DAYS = 7


def list_due_staging_media(due_before, limit):
    if limit <= 0:
        return []
    today = dt.date.fromtimestamp(due_before)
    rows = connect().execute(f"""
        WITH {_PROTECTION_CTES},
        candidates AS (
            SELECT s.rowid AS id, s.next_check_at, s.retry_count, s.popularity,
                   s.release_date, qv_release_date(s.release_date, s.year) AS earliest_release,
                   {_protected_sql(staging=True)}
                       AS user_protected
            FROM staging_media s WHERE s.status='pending' AND s.next_check_at<=:now
        ), due AS (
            SELECT *, COALESCE(earliest_release > :future_cutoff, 0) AS future
            FROM candidates
        ), preferred AS (
            SELECT id, ROW_NUMBER() OVER (
                ORDER BY user_protected DESC, retry_count, popularity DESC, next_check_at, id
            ) AS pos
            FROM due
            WHERE user_protected OR (NOT future AND retry_count<=2 AND
                ((release_date<>'' AND earliest_release BETWEEN :recent AND :today) OR popularity>=50))
            ORDER BY pos LIMIT :reserved
        ), oldest AS (
            SELECT id, ROW_NUMBER() OVER (
                ORDER BY (future AND NOT user_protected), next_check_at, id
            ) AS pos
            FROM due WHERE id NOT IN (SELECT id FROM preferred)
            ORDER BY pos LIMIT :limit
        ), queue AS (
            SELECT id, 2*pos-1 AS slot FROM preferred
            UNION ALL
            SELECT id, 2*pos FROM oldest
            ORDER BY slot LIMIT :limit
        )
        SELECT s.* FROM queue q JOIN staging_media s ON s.rowid=q.id ORDER BY q.slot
    """, {
        "now": int(due_before), "today": today.isoformat(),
        "future_cutoff": (today + dt.timedelta(days=hook("RELEASE_LEAD_DAYS", RELEASE_LEAD_DAYS))).isoformat(),
        "recent": (today - dt.timedelta(days=90)).isoformat(),
        "limit": limit, "reserved": (limit + 1) // 2,
    })
    return [_metadata_row(row) for row in rows]


def update_staging_media(tmdb_id, media_type, **fields):
    allowed = {
        "cat", "title", "year", "popularity", "release_date",
        "retry_count", "next_check_at", "status", "metadata",
    }
    if not fields or not fields.keys() <= allowed:
        raise ValueError("invalid staging fields")
    values = dict(fields, updated_at=clock())
    if "metadata" in values:
        values["metadata_json"] = json.dumps(values.pop("metadata"), ensure_ascii=False)
    assignments = ", ".join(f"{name}=?" for name in values)
    with write() as con:
        con.execute(
            f"UPDATE staging_media SET {assignments} WHERE tmdb_id=? AND media_type=?",
            [*values.values(), tmdb_id, media_type],
        )
        row = con.execute(
            "SELECT * FROM staging_media WHERE tmdb_id=? AND media_type=?", (tmdb_id, media_type)
        ).fetchone()
    return _metadata_row(row) if row else None


def defer_failed_staging(row, next_check_at):
    with write() as con:
        con.execute("""
            UPDATE staging_media SET retry_count=min(retry_count, 2147483646)+1, next_check_at=?, updated_at=?
            WHERE tmdb_id=? AND media_type=? AND status=? AND retry_count=? AND next_check_at=?
        """, (next_check_at, clock(), row["tmdb_id"], row["media_type"], row["status"],
              row["retry_count"], row["next_check_at"]))


def _calendar_payload(metadata):
    if not isinstance(metadata, dict) or metadata.keys() & {
            'last_attempt_at', 'source_failures', 'retry_after', 'last_issue',
            'refresh_pending', 'preheat_episode'}:
        raise ValueError("invalid calendar metadata")
    # Only a failed inspection can advance this hint. A replacement subscription
    # or a successful check must begin the next search at the top of the list.
    return json.dumps({k: v for k, v in metadata.items() if k != 'source_scan'},
                      ensure_ascii=False, allow_nan=False)


def upsert_airing_calendar(tmdb_id, cat, title, season, next_air_date, typical_air_hour=18,
                           is_user_watching=False, metadata=None, *, insert_only=False,
                           pin_subscription=False):
    with write() as con:
        con.execute("""
            INSERT INTO airing_calendar(tmdb_id,cat,title,season,next_air_date,typical_air_hour,
                                        is_user_watching,metadata_json,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(tmdb_id,season) DO UPDATE SET
                cat=excluded.cat,title=excluded.title,next_air_date=excluded.next_air_date,
                typical_air_hour=excluded.typical_air_hour,is_user_watching=excluded.is_user_watching,
                metadata_json=excluded.metadata_json,
                retry_after=0,
                last_attempt_at=CASE WHEN excluded.is_user_watching OR cat<>excluded.cat OR title<>excluded.title
                    OR next_air_date<>excluded.next_air_date THEN NULL ELSE last_attempt_at END,
                revision=revision+1, source_failures=0, last_issue=NULL,
                updated_at=excluded.updated_at
            WHERE NOT ?
        """, (tmdb_id,cat,title,season,next_air_date,typical_air_hour,int(is_user_watching),
              _calendar_payload(metadata if metadata is not None else {}),clock(),insert_only))
        if pin_subscription and is_user_watching and not insert_only:
            # Keep existing reasons, including automatic history. A new subscription
            # retains the year so it cannot shield an unrelated remake.
            con.execute("""
                INSERT INTO user_pinned(cat,title,reason,pinned_at)
                SELECT :cat, :title, 'subscribed', :now
                WHERE NOT EXISTS (
                    SELECT 1 FROM user_pinned
                    WHERE qv_same_subscription(cat, title, :cat, :title)
                )
            """, {"cat": cat, "title": title, "now": clock()})
        return _metadata_row(con.execute(
            "SELECT * FROM airing_calendar WHERE tmdb_id=? AND season=?", (tmdb_id,season)
        ).fetchone())


def watching_seasons():
    rows = connect().execute(f"""
        SELECT tmdb_id,cat,title,season,next_air_date,metadata_json FROM ({_ACTIVE_SEASONS})
        ORDER BY next_air_date,tmdb_id,season
    """)
    return [_metadata_row(row) for row in rows]


def season_subscription(tmdb_id, cat, title, season):
    row = connect().execute(f"""
        SELECT title,metadata_json FROM ({_ACTIVE_SEASONS})
        WHERE tmdb_id=? AND season=? AND cat=?
    """, (tmdb_id, season, cat)).fetchone()
    return _metadata_row(row) if row and same_title(row["title"], title) else None


def unsubscribe_season(tmdb_id, cat, title, season):
    with write(immediate=True) as con:
        row = con.execute("""
            SELECT title FROM airing_calendar WHERE tmdb_id=? AND season=? AND cat=?
        """, (tmdb_id, season, cat)).fetchone()
        if not row or not same_title(row["title"], title):
            raise ValueError("追更作品或季号不匹配")
        changed = con.execute("""
            UPDATE airing_calendar SET is_user_watching=0,revision=revision+1,updated_at=?
            WHERE tmdb_id=? AND season=? AND is_user_watching=1
        """, (clock(), tmdb_id, season))
        if changed.rowcount:
            con.execute(f"""
                DELETE FROM user_pinned
                WHERE reason='subscribed' AND qv_same_subscription(cat, title, ?, ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM ({_ACTIVE_SEASONS}) a
                      WHERE qv_same_subscription(user_pinned.cat, user_pinned.title, a.cat, a.title)
                  )
            """, (cat, row["title"]))


def list_airing_calendar(due_before=None, limit=100, *, fair=False):
    if fair:
        select_chase = hook("chase_rows", chase_rows)
        rows = select_chase(connect(), due_before, min(1000, int(limit)), clock())
        return [_metadata_row(row) for row in rows]

    limit = min(1000, max(1, int(limit)))
    query = "SELECT * FROM airing_calendar"
    args = []
    if due_before is not None:
        query += " WHERE next_air_date<>'' AND next_air_date<=?"
        args.append(str(due_before))
    query += " ORDER BY is_user_watching DESC,next_air_date LIMIT ?"
    args.append(limit)
    return [_metadata_row(row) for row in connect().execute(query, args)]


def partial_finished_series(due_before, limit):
    if limit <= 0:
        return []
    rows = connect().execute("""
        WITH seasons AS (
            SELECT s.tmdb_id, s.cat, s.title, s.metadata_json,
                   json_extract(j.value,'$.season_number') AS season,
                   json_extract(j.value,'$.episode_count') AS total
            FROM staging_media s, json_each(
                CASE WHEN json_valid(s.metadata_json) THEN s.metadata_json ELSE '{}' END,
                '$.detail.seasons') j
            WHERE s.media_type='tv' AND s.status='live' AND s.next_check_at<=?
              AND CASE WHEN json_valid(s.metadata_json)
                  THEN json_extract(s.metadata_json,'$.detail.status') IN ('Ended','Canceled') END
              AND CASE WHEN j.type='object' THEN
                  json_type(j.value,'$.season_number')='integer' AND
                  json_type(j.value,'$.episode_count')='integer' END
        ), gaps AS (
            SELECT x.tmdb_id, x.season,
                   COALESCE(CAST(json_extract(
                       x.metadata_json, '$.source_scans."' || x.season || '"[1]'
                   ) AS INTEGER), 0) AS scan_round
            FROM seasons x
            WHERE x.season BETWEEN 1 AND 1000 AND x.total BETWEEN 2 AND 500
              AND NOT EXISTS (SELECT 1 FROM airing_calendar a
                  WHERE a.tmdb_id=x.tmdb_id AND a.season=x.season
                    AND a.next_air_date NOT IN ('','9999-12-31'))
              AND (SELECT COUNT(*) FROM strm_map m
                  WHERE m.cat=x.cat AND m.title=x.title AND m.season=x.season
                    AND m.variant='' AND m.episode BETWEEN 1 AND x.total) BETWEEN 1 AND x.total-1
        ), ranked AS (
            SELECT tmdb_id, season AS partial_season,
                   ROW_NUMBER() OVER (
                       PARTITION BY tmdb_id ORDER BY scan_round, season
                   ) AS position
            FROM gaps
        )
        SELECT s.*, g.partial_season FROM ranked g JOIN staging_media s
          ON s.tmdb_id=g.tmdb_id AND s.media_type='tv'
        WHERE g.position=1
        ORDER BY s.next_check_at,s.tmdb_id LIMIT ?
        """, (int(due_before), min(200, int(limit))))
    return [_metadata_row(row) for row in rows]


def update_airing_calendar(tmdb_id, season, *, attempted_at, revision, next_air_date, metadata):
    with write() as con:
        result = con.execute("""
            UPDATE airing_calendar SET next_air_date=?, metadata_json=?, retry_after=0,
                 source_failures=0, last_issue=NULL, updated_at=?
            WHERE tmdb_id=? AND season=? AND last_attempt_at=?
              AND revision=? AND refresh_pending=0 AND preheat_episode IS NULL
        """, (next_air_date, _calendar_payload(metadata), clock(), tmdb_id, season, attempted_at, revision))
        return result.rowcount == 1


class AiringAttemptChanged(ValueError):
    """A newer attempt or subscription owns this season's pending delivery."""


def mark_airing_refresh_pending(tmdb_id, season):
    with write() as con:
        con.execute("""
            UPDATE airing_calendar SET refresh_pending=1, updated_at=?
            WHERE tmdb_id=? AND season=?
        """, (clock(), tmdb_id, season))


def update_airing_delivery(tmdb_id, season, *, attempted_at, revision, **fields):
    if not fields or not fields.keys() <= {"refresh_pending", "preheat_episode"}:
        raise ValueError("invalid airing delivery state")
    updates = {}
    if "refresh_pending" in fields:
        if fields["refresh_pending"] is not None and type(fields["refresh_pending"]) is not bool:
            raise ValueError("invalid refresh delivery state")
        updates["refresh_pending"] = int(fields["refresh_pending"] is True)
    if "preheat_episode" in fields:
        episode = fields["preheat_episode"]
        if episode is not None and (type(episode) is not int or not 0 < episode <= 10000):
            raise ValueError("invalid preheat episode")
        updates["preheat_episode"] = episode
    with write() as con:
        result = con.execute(
            "UPDATE airing_calendar SET " + ",".join(f"{key}=?" for key in updates) +
            " WHERE tmdb_id=? AND season=? AND last_attempt_at IS ? AND revision=?",
            [*updates.values(), tmdb_id, season, attempted_at, revision])
        if result.rowcount != 1:
            raise AiringAttemptChanged("airing calendar metadata unavailable")


def require_airing_attempt(tmdb_id, season, revision, attempted_at):
    found = connect().execute("""
        SELECT 1 FROM airing_calendar
        WHERE tmdb_id=? AND season=? AND revision=? AND last_attempt_at=?
    """, (tmdb_id, season, revision, attempted_at)).fetchone()
    if not found:
        raise AiringAttemptChanged("airing calendar changed")


def record_airing_attempt(row):
    previous = row["last_attempt_at"]
    attempted_at = max(time.time(), math.nextafter(previous or 0, math.inf))
    valid_metadata = "CASE WHEN json_valid(metadata_json) THEN json_type(metadata_json)='object' ELSE 0 END"
    with write() as con:
        result = con.execute(f"""
            UPDATE airing_calendar SET last_attempt_at=?,updated_at=?
            WHERE tmdb_id=? AND season=? AND last_attempt_at IS ?
              AND revision=? AND next_air_date=? AND metadata_json=? AND cat=? AND title=?
              AND is_user_watching=? AND retry_after=? AND source_failures=?
              AND refresh_pending=? AND preheat_episode IS ?
              AND {valid_metadata}
            """, (attempted_at, clock(), row['tmdb_id'], row['season'], previous, row['revision'],
                  row['next_air_date'], row['metadata_json'], row['cat'], row['title'],
                  row['is_user_watching'], row['retry_after'], row['source_failures'],
                  row['refresh_pending'], row['preheat_episode']))
        if result.rowcount != 1:
            live = con.execute(f"""
                SELECT {valid_metadata} AS valid FROM airing_calendar
                WHERE tmdb_id=? AND season=?
            """, (row["tmdb_id"], row["season"])).fetchone()
            if live is None or live["valid"]:
                raise AiringAttemptChanged("airing calendar changed")
            raise ValueError("airing calendar metadata unavailable")
    return attempted_at
