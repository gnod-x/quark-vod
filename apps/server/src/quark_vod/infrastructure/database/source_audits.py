"""Source evidence, manual selections and temporary bans."""

from quark_vod.domain.identity import same_title, split_title
from quark_vod.infrastructure.database import library_state
from quark_vod.infrastructure.database.connection import clock, connect, hook, write
from quark_vod.infrastructure.database.library_state import validate_variant
from quark_vod.infrastructure.drives import catalogue


def save_source_audit(cat, title, season, episode, has_quark_source, is_4k,
                      best_share_url="", best_share_title="", check_status="unknown", *,
                      variant="", preserve_manual=False):
    now_ts = clock()
    with write(operation="save_source_audit") as con:
        con.execute("""
            INSERT INTO source_audits
            (cat, title, season, episode, has_quark_source, is_4k, best_share_url, best_share_title, checked_at, check_status, variant)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cat,title,season,episode,variant) DO UPDATE SET
                has_quark_source=excluded.has_quark_source, is_4k=excluded.is_4k,
                best_share_url=excluded.best_share_url, best_share_title=excluded.best_share_title,
                checked_at=excluded.checked_at, check_status=excluded.check_status
            WHERE NOT (? AND source_audits.check_status='selected_file')
        """, (cat, title, season, episode, int(has_quark_source), int(is_4k),
              best_share_url, best_share_title, now_ts, check_status, validate_variant(variant), preserve_manual))


def get_source_audit(cat, title, season=0, episode=0, *, variant=""):
    try:
        return connect().execute("""
            SELECT * FROM source_audits
            WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?
            LIMIT 1
        """, (cat, title, season, episode, validate_variant(variant))).fetchone()
    except Exception:
        return None


def _dead(url):
    return hook("is_dead_source", is_dead_source)(url)


def get_locked_4k_share(cat, title, season=0, episode=0, *, variant=""):
    row = hook("get_source_audit", get_source_audit)(cat, title, season, episode, variant=variant)
    if row and row["has_quark_source"] and row["best_share_url"]:
        if str(row["check_status"] or "").lower() in ("dead", "not_found", "invalid", "expired"):
            return None, False, ""
        # 再次确保不在黑名单中
        if not _dead(row["best_share_url"]):
            return row["best_share_url"], bool(row["is_4k"]), row["best_share_title"]
    return None, False, ""


def _season_title_matches(con, cat, stored_title, season, variant, title):
    if same_title(title, stored_title):
        return True
    query_core, query_year = split_title(title)
    stored_core, stored_year = split_title(stored_title)
    if query_core.casefold() != stored_core.casefold():
        return False
    try:
        library_title = hook("library_title", library_state.library_title)
        mapped = library_title(cat, stored_title, season, 1, variant=variant)
        mapped_core, _ = split_title(mapped)
        if mapped_core.casefold() != query_core.casefold():
            return False
        rows = con.execute(
            "SELECT title FROM strm_map WHERE cat=? AND season=? AND variant=?",
            (cat, season, variant)).fetchall()
        years = set()
        for row in rows:
            row_core, _ = split_title(row['title'])
            if row_core.casefold() == query_core.casefold():
                resolved = library_title(cat, row['title'], season, 1, variant=variant)
                resolved_year = split_title(resolved)[1]
                if resolved_year:
                    years.add(resolved_year)
        known = {year for year in (query_year, stored_year) if year}
        if query_year and stored_year:
            return query_year == stored_year
        if len(years) != 1:
            return False
        proven_year = next(iter(years))
        return all(year == proven_year for year in known)
    except Exception:
        return False


def get_season_sticky_shares(cat, title, season, *, variant="", limit=4):
    if int(season or 0) <= 0:
        return []
    variant = validate_variant(variant)
    limit = max(0, min(int(limit), 20))
    if not limit:
        return []
    con = connect()
    dead_status = {'dead', 'not_found', 'invalid', 'expired', 'no_source'}
    # source_audits title is selected explicitly below to keep the compatibility
    # title check independent of the caller's exact year spelling.
    audit_rows = con.execute(
        "SELECT title,episode,has_quark_source,is_4k,best_share_url AS share_url,"
        "best_share_title AS share_title,check_status AS status,checked_at AS updated_at,"
        "'audit' AS origin FROM source_audits WHERE cat=? AND season=? AND variant=? "
        "AND has_quark_source=1 AND best_share_url<>''", (cat, season, variant)).fetchall()
    evidence = []
    for row in audit_rows:
        if not _season_title_matches(con, cat, row['title'], season, variant, title):
            continue
        status = str(row['status'] or '').lower()
        if status in dead_status or _dead(row['share_url']):
            continue
        evidence.append(dict(row))
    # Transfer rows include a title for same-work compatibility.
    transfer_rows = con.execute(
        "SELECT title,episode,share_url,updated_at,'transfer' AS origin FROM transfers "
        "WHERE cat=? AND season=? AND variant=? AND status='done' AND share_url<>'' "
        "ORDER BY updated_at DESC,id DESC", (cat, season, variant)).fetchall()
    done = [dict(row) for row in transfer_rows
            if _season_title_matches(con, cat, row['title'], season, variant, title)
            and not _dead(row['share_url'])]
    selected = [row for row in evidence if str(row['status'] or '').lower() == 'selected_file']
    others = [row for row in evidence if str(row['status'] or '').lower() != 'selected_file']
    by_share = {}
    for row in evidence + done:
        key = catalogue.canonical_share(row['share_url'])
        row['canonical'] = key
        if row['origin'] == 'audit':
            by_share.setdefault(key, set()).add(int(row['episode']))

    selected.sort(key=lambda row: (int(row['updated_at'] or 0),
                                   len(by_share[row['canonical']]),
                                   int(row['episode'] or 0)), reverse=True)
    done.sort(key=lambda row: (int(row['updated_at'] or 0), int(row['episode'] or 0)), reverse=True)
    others.sort(key=lambda row: (len(by_share[row['canonical']]),
                                 int(row.get('is_4k') or 0), int(row.get('updated_at') or 0)),
                reverse=True)
    result = []
    seen = set()
    for row in selected + done + others:
        url = row['canonical']
        if not url or url in seen:
            continue
        seen.add(url)
        episodes = sorted(by_share.get(url, ()))
        result.append({'share_url': url, 'share_title': str(row.get('share_title') or row.get('share_url') or '')[:200],
                       'is_4k': bool(row.get('is_4k')), 'origin': row['origin'],
                       'episodes': episodes, 'updated_at': int(row.get('updated_at') or 0)})
        if len(result) >= limit:
            break
    return result


def list_season_strm_episodes(cat, title, season, *, variant=""):
    if int(season or 0) <= 0:
        return {}
    variant = validate_variant(variant)
    con = connect()
    rows = con.execute(
        "SELECT cat,title,season,episode,strm_path FROM strm_map "
        "WHERE cat=? AND season=? AND variant=? ORDER BY episode", (cat, season, variant)).fetchall()
    return {int(row['episode']): row['strm_path'] for row in rows
            if _season_title_matches(con, cat, row['title'], season, variant, title)}


def save_source_audit_batch(cat, title, season, entries, *, variant="", preserve_manual=False):
    if int(season or 0) < 0:
        return 0
    variant = validate_variant(variant)
    normalized = []
    for item in entries:
        episode = int(item.get('episode') or 0)
        if (season and not 0 < episode <= 10000) or (not season and episode != 0):
            continue
        if not season and 'episode' not in item:
            continue
        normalized.append((episode, int(bool(item.get('has_quark_source'))),
                           int(bool(item.get('is_4k'))), str(item.get('best_share_url') or '')[:500],
                           str(item.get('best_share_title') or '')[:200],
                           str(item.get('check_status') or 'unknown')[:32]))
        if len(normalized) == 500:
            break
    if not normalized:
        return 0
    changed = 0
    with write(immediate=True) as con:
        timestamp = clock()
        for episode, has_source, is_4k, url, label, status in normalized:
            if preserve_manual:
                old = con.execute(
                    "SELECT has_quark_source,best_share_url,check_status FROM source_audits "
                    "WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?",
                    (cat, title, season, episode, variant)).fetchone()
                if (old and old['has_quark_source'] and old['check_status'] == 'selected_file'
                        and old['best_share_url'] and not _dead(old['best_share_url'])):
                    if status != 'not_found':
                        # Unrecognized shares both canonicalize to an empty string.
                        if not has_source or _canonical_source(url) != _canonical_source(old['best_share_url']):
                            continue
                        status = 'selected_file'
            con.execute(
                "INSERT OR REPLACE INTO source_audits "
                "(cat,title,season,episode,has_quark_source,is_4k,best_share_url,best_share_title,checked_at,check_status,variant) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (cat, title, season, episode, has_source, is_4k, url, label, timestamp, status, variant))
            changed += 1
    return changed


def bump_audit_checked_at(cat, title, season, share_url, ts=None):
    if not share_url:
        return
    with write(operation="bump_audit_checked_at") as con:
        con.execute(
            "UPDATE source_audits SET checked_at = ? "
            "WHERE cat=? AND title=? AND season=? AND best_share_url=?",
            (ts if ts is not None else clock(), cat, title, season, share_url)
        )


def purge_audit_locked_share(cat, title, season, share_url, *, variant=None):
    if not share_url:
        return
    with write(operation="purge_audit_locked_share") as con:
        sql = (
            "UPDATE source_audits SET has_quark_source=0, is_4k=0, best_share_url='', best_share_title='', "
            "check_status='dead', checked_at=? WHERE cat=? AND title=? AND season=? AND best_share_url=?"
        )
        params = [clock(), cat, title, season, share_url]
        if variant is not None:
            sql += " AND variant=?"
            params.append(validate_variant(variant))
        con.execute(sql, params)


def mark_dead_source(source_url, source_type="panshare", reason="", ban_days=7):
    if not source_url:
        return
    source_url = _canonical_source(source_url)
    now_ts = clock()
    exp_ts = now_ts + ban_days * 86400
    with write(operation="mark_dead_source") as con:
        con.execute(
            "INSERT OR REPLACE INTO dead_sources (source_url, source_type, reason, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (source_url.strip(), source_type, reason[:200], now_ts, exp_ts)
        )


def is_dead_source(source_url):
    if not source_url:
        return False
    source_url = _canonical_source(source_url)
    now_ts = clock()
    try:
        r = connect().execute(
            "SELECT 1 FROM dead_sources WHERE source_url=? AND expires_at > ? LIMIT 1",
            (source_url.strip(), now_ts)
        ).fetchone()
        return bool(r)
    except Exception:
        return False


def get_dead_sources_set(source_type=None):
    now_ts = clock()
    try:
        if source_type:
            rows = connect().execute(
                "SELECT source_url FROM dead_sources WHERE source_type=? AND expires_at > ?",
                (source_type, now_ts)
            ).fetchall()
        else:
            rows = connect().execute(
                "SELECT source_url FROM dead_sources WHERE expires_at > ?",
                (now_ts,)
            ).fetchall()
        return {r["source_url"] for r in rows}
    except Exception:
        return set()


def _canonical_source(url):
    return catalogue.canonical_share(str(url)) or str(url).strip()


def clear_source_audit(cat, title, season, episode, *, variant=""):
    with write() as con:
        con.execute("DELETE FROM source_audits WHERE cat=? AND title=? AND season=? AND episode=? AND variant=?",
                    (cat,title,season,episode,validate_variant(variant)))


def upgrade_candidates(after=0, limit=500):
    return connect().execute("""
        SELECT a.*, t.id AS saved_id FROM transfers t JOIN source_audits a
            USING(cat,title,season,episode,variant)
        WHERE t.status='done' AND t.remote_path IS NOT NULL AND t.remote_path<>''
          AND a.has_quark_source=1 AND a.is_4k=0 AND a.check_status IN ('valid_hd','selected_file')
          AND t.id=(SELECT MAX(n.id) FROM transfers n
              WHERE n.status='done' AND n.cat=t.cat AND n.title=t.title
                AND n.season=t.season AND n.episode=t.episode AND n.variant=t.variant)
        ORDER BY (t.id<=?), t.id LIMIT ?
        """, (int(after), int(limit))).fetchall()
