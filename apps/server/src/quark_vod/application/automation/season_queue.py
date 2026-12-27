"""Disjoint season scheduling on the existing SQLite state. No new worker."""

import datetime as dt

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


def chase_rows(connection, today, limit, now):
    if limit < 1:
        return []
    return connection.execute(
        CALENDAR + RANKED,
        {
            "today": today,
            "now": now,
            "limit": limit,
            "reserved": max(1, limit // 4) if limit > 1 else 0,
        },
    )


def defer_source(connection, row, reason, attempted_at, now, *, scan=None):
    """Retry source misses independently of broadcast dates and delivery.

    A resubscription or a newer attempt supersedes this snapshot. No raw
    diagnostics, paths or share IDs enter the calendar.
    """
    previous = row.get("source_failures")
    count = min(previous + 1, 8) if type(previous) is int and previous > 0 else 1
    delay = min(3600 if row.get("is_user_watching") else 21600, 900 * 2 ** (count - 1))
    if reason not in AIRING_ISSUES:
        reason = "source_incomplete"
    if scan is not None and not all(
        type(n) is int and 0 <= n < 2**31 for n in (scan.offset, scan.round)
    ):
        raise ValueError("invalid source scan position")
    with connection:
        result = connection.execute(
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


def staging_snapshot(connection, now, limit=500, *, include_retired=False):
    """Aggregate all queues, even when the returned page has a row cap."""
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
