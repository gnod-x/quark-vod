"""Versioned state schema. The caller owns the single startup transaction."""

import json
import sqlite3

SCHEMA_VERSION = 5
AIRING_ISSUES = frozenset(
    {
        "source_search_partial",
        "source_not_configured",
        "source_candidate_limit",
        "source_budget",
        "source_unavailable",
        "source_drive_unavailable",
        "source_inventory_partial",
        "source_identity_pending",
        "source_inspection_failed",
        "source_missing",
        "source_partial_coverage",
        "source_incomplete",
        "season_incomplete",
        "entry_conflict",
        "upstream_unavailable",
        "resource_busy",
        "metadata_invalid",
        "operation_failed",
    }
)
CLEANUP_INDEX = """CREATE UNIQUE INDEX idx_cleanup_one_active_per_transfer
                   ON cleanup_queue(transfer_id) WHERE cleaned=0"""
_LIBRARY_INDEXES_V5 = {
    "idx_replacement_commits_old_transfer_id": "replacement_commits(old_transfer_id)",
    "idx_transfers_saved_library": "transfers(id DESC) WHERE status='done' AND trim(remote_path)<>''",
}


class DatabaseUpgradeError(RuntimeError):
    """The database cannot be safely opened or upgraded."""


# Freeze the SQL for each released migration. Add changes as a new migration.
_SCHEMA_V1 = """
-- 转存任务：一次点播对应一条
CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cat TEXT NOT NULL,                 -- 专区（国产剧集/欧美大片/...）
    title TEXT NOT NULL,               -- 影片标题（与 cinema2 目录名一致）
    season INTEGER NOT NULL DEFAULT 0, -- 季（电影为 0）
    episode INTEGER NOT NULL DEFAULT 0,-- 集（电影为 0）
    share_url TEXT,                    -- 来源分享链接
    share_pwd TEXT,                    -- 分享密码
    pan_type TEXT,                     -- 网盘类型（由 drives 注册表校验）
    status TEXT NOT NULL DEFAULT 'pending',
        -- pending   待转存
        -- searching 搜索中
        -- found     已找到分享
        -- saving    转存中
        -- done      转存完成
        -- failed    失败
        -- cleaned   已清理
    error TEXT,
    remote_path TEXT,                  -- 网盘内的最终路径
    file_size INTEGER DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfers_lookup
    ON transfers(cat, title, season, episode, status);

-- strm 映射：影片 -> 本地 strm 文件路径（回写直链用）
CREATE TABLE IF NOT EXISTS strm_map (
    cat TEXT NOT NULL,
    title TEXT NOT NULL,
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    strm_path TEXT NOT NULL,
    PRIMARY KEY (cat, title, season, episode)
);

-- 播放记录：Wholphin 点开即记
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cat TEXT NOT NULL,
    title TEXT NOT NULL,
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    transfer_id INTEGER,
    played_at INTEGER NOT NULL,
    finished INTEGER NOT NULL DEFAULT 0  -- 是否看到尾（1=看完）
);
CREATE INDEX IF NOT EXISTS idx_plays_lookup
    ON plays(cat, title, season, episode);

-- Media resolution access (not a watched/finished event).
CREATE TABLE IF NOT EXISTS playback_access (
    transfer_id INTEGER PRIMARY KEY,
    accessed_at INTEGER NOT NULL
);

-- 清理队列：到期待删
CREATE TABLE IF NOT EXISTS cleanup_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id INTEGER NOT NULL,
    remote_path TEXT NOT NULL,
    due_at INTEGER NOT NULL,           -- 到期时间戳
    cleaned INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cleanup_due ON cleanup_queue(cleaned, due_at);

-- 死链/失效分享黑名单表（秒级熔断与自动拉黑）
CREATE TABLE IF NOT EXISTS dead_sources (
    source_url TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,         -- panshare / cms
    reason TEXT,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL        -- 默认拉黑 7 天，到期自动解封
);
CREATE INDEX IF NOT EXISTS idx_dead_sources_expires ON dead_sources(expires_at);

-- 片源可用性与 4K 质量预检审计表 (Pre-Flight VOD Audit)
CREATE TABLE IF NOT EXISTS source_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cat TEXT NOT NULL,
    title TEXT NOT NULL,
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER NOT NULL DEFAULT 0,
    has_quark_source INTEGER NOT NULL DEFAULT 0, -- 1=有有效夸克网盘源, 0=无
    is_4k INTEGER NOT NULL DEFAULT 0,             -- 1=确认含4K/2160p/UHD, 0=普通高清
    best_share_url TEXT,                         -- 锁定的最高品质存活分享链接
    best_share_title TEXT,                       -- 该分享包的真实资源标题 (如 "xxx 4K HDR10")
    checked_at INTEGER NOT NULL,                 -- 最近检查时间戳
    check_status TEXT NOT NULL DEFAULT 'unknown' -- valid_4k / valid_hd / dead / not_found
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_source_audits_item
    ON source_audits(cat, title, season, episode);
CREATE INDEX IF NOT EXISTS idx_source_audits_status
    ON source_audits(check_status, is_4k);

-- 用户手动预热/点播/收藏置顶保护表（免受年份淘汰与 LRU 清理）
CREATE TABLE IF NOT EXISTS user_pinned (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cat TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'preheated', -- preheated, manual_add, played, favorited
    pinned_at INTEGER NOT NULL,
    UNIQUE(cat, title)
);
CREATE INDEX IF NOT EXISTS idx_user_pinned ON user_pinned(cat, title);

-- AI 文件名语义解析结果缓存（2026-11-13 试点）
-- key = sha1(filename + "|" + season)；episode 为 NULL 表示「确认为非集数」（电影正片等）
CREATE TABLE IF NOT EXISTS name_parse_cache (
    cache_key TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    season INTEGER NOT NULL DEFAULT 0,
    episode INTEGER,                   -- NULL = 非集数；整数 = 集数
    confidence REAL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'ai', -- ai / shadow（影子模式观测，不参与生效）
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_name_parse_cache_origin ON name_parse_cache(origin);
"""


def _schema_statements(script):
    # executescript() commits any pending transaction before running the SQL.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""
    if statement.strip():
        raise DatabaseUpgradeError("state schema has an unterminated SQL statement")


_REQUIRED_COLUMNS = {
    "transfers": {
        "id",
        "cat",
        "title",
        "season",
        "episode",
        "share_url",
        "share_pwd",
        "pan_type",
        "status",
        "error",
        "remote_path",
        "file_size",
        "created_at",
        "updated_at",
        "save_task_id",
        "save_target",
        "save_started_at",
        "save_file_fid",
        "variant",
    },
    "strm_map": {"cat", "title", "season", "episode", "strm_path", "variant"},
    "plays": {"id", "cat", "title", "season", "episode", "transfer_id", "played_at", "finished"},
    "playback_access": {"transfer_id", "accessed_at"},
    "cleanup_queue": {"id", "transfer_id", "remote_path", "due_at", "cleaned"},
    "dead_sources": {"source_url", "source_type", "reason", "created_at", "expires_at"},
    "source_audits": {
        "id",
        "cat",
        "title",
        "season",
        "episode",
        "has_quark_source",
        "is_4k",
        "best_share_url",
        "best_share_title",
        "checked_at",
        "check_status",
        "variant",
    },
    "user_pinned": {"id", "cat", "title", "reason", "pinned_at"},
    "name_parse_cache": {
        "cache_key",
        "file_name",
        "season",
        "episode",
        "confidence",
        "origin",
        "created_at",
    },
    "staging_media": {
        "tmdb_id",
        "cat",
        "title",
        "year",
        "media_type",
        "retry_count",
        "next_check_at",
        "status",
        "metadata_json",
        "created_at",
        "updated_at",
    },
    "airing_calendar": {
        "tmdb_id",
        "cat",
        "title",
        "season",
        "next_air_date",
        "typical_air_hour",
        "is_user_watching",
        "metadata_json",
        "updated_at",
        "revision",
        "last_attempt_at",
        "retry_after",
        "source_failures",
        "last_issue",
        "refresh_pending",
        "preheat_episode",
    },
    "notification_events": {"fingerprint", "event", "level", "created_at", "delivered_at"},
    "wishlist_ingest": {"source", "entry_key", "status", "metadata_json", "updated_at"},
    "replacement_commits": {"candidate_id", "old_transfer_id", "committed_at"},
}
_PRIMARY_KEYS = {
    "transfers": ("id",),
    "strm_map": ("cat", "title", "season", "episode", "variant"),
    "plays": ("id",),
    "playback_access": ("transfer_id",),
    "cleanup_queue": ("id",),
    "dead_sources": ("source_url",),
    "source_audits": ("id",),
    "user_pinned": ("id",),
    "name_parse_cache": ("cache_key",),
    "staging_media": ("tmdb_id", "media_type"),
    "airing_calendar": ("tmdb_id", "season"),
    "notification_events": ("fingerprint",),
    "wishlist_ingest": ("source", "entry_key"),
    "replacement_commits": ("candidate_id",),
}
_UNIQUE_KEYS = {
    "source_audits": ("cat", "title", "season", "episode", "variant"),
    "user_pinned": ("cat", "title"),
}


CALENDAR_COLUMNS = (
    ("revision", "INTEGER NOT NULL DEFAULT 0 CHECK(typeof(revision)='integer' AND revision>=0)"),
    (
        "last_attempt_at",
        "REAL CHECK(last_attempt_at IS NULL OR (typeof(last_attempt_at)='real' AND last_attempt_at >= 0))",
    ),
    (
        "retry_after",
        "INTEGER NOT NULL DEFAULT 0 CHECK(typeof(retry_after)='integer' AND retry_after >= 0)",
    ),
    (
        "source_failures",
        "INTEGER NOT NULL DEFAULT 0 CHECK(typeof(source_failures)='integer' AND source_failures BETWEEN 0 AND 8)",
    ),
    ("last_issue", f"TEXT CHECK(last_issue IS NULL OR last_issue IN {tuple(sorted(AIRING_ISSUES))})"),
    ("refresh_pending", "INTEGER NOT NULL DEFAULT 0 CHECK(refresh_pending IN (0,1))"),
    (
        "preheat_episode",
        "INTEGER CHECK(preheat_episode IS NULL OR (typeof(preheat_episode)='integer' AND preheat_episode BETWEEN 1 AND 10000))",
    ),
)
RETIRE_TRIGGER = """
        CREATE TRIGGER expire_retired_transfer AFTER UPDATE OF status ON transfers
        WHEN NEW.status='cleaned'
        BEGIN
            UPDATE cleanup_queue SET cleaned=1 WHERE transfer_id=NEW.id AND cleaned=0;
        END
    """


def _validate_schema(con):
    problems = []
    for table, required in _REQUIRED_COLUMNS.items():
        columns = {
            row["name"]: row for row in con.execute("SELECT * FROM pragma_table_info(?)", (table,))
        }
        if not columns:
            problems.append(f"{table} (missing table)")
            continue
        absent = sorted(required - columns.keys())
        if absent:
            problems.append(f"{table} (missing columns: {', '.join(absent)})")
        primary = tuple(
            column["name"]
            for column in sorted(columns.values(), key=lambda column: column["pk"])
            if column["pk"]
        )
        expected_key = _PRIMARY_KEYS[table]
        if primary != expected_key:
            problems.append(f"{table} (expected primary key: {', '.join(expected_key)})")
        key = _UNIQUE_KEYS.get(table)
        if primary == ("id",) or key:
            indexes = list(con.execute("SELECT * FROM pragma_index_list(?)", (table,)))
            # Inserts into these tables omit id and need SQLite to allocate a rowid.
            if primary == ("id",) and (
                columns["id"]["type"].upper() != "INTEGER"
                or any(index["origin"] == "pk" for index in indexes)
            ):
                problems.append(f"{table} (id must be an auto-assigned integer primary key)")
            if key and not any(
                set(key)
                == {
                    row["name"]
                    for row in con.execute("SELECT * FROM pragma_index_info(?)", (index["name"],))
                }
                for index in indexes
                if index["unique"] and not index["partial"]
            ):
                problems.append(f"{table} (missing unique key: {', '.join(key)})")
    if problems:
        raise DatabaseUpgradeError("incompatible state database schema: " + "; ".join(problems))
    index = con.execute(
        "SELECT sql FROM sqlite_schema WHERE type='index' AND name='idx_cleanup_one_active_per_transfer'"
    ).fetchone()
    if not index or (index[0] or "").lower().split() != CLEANUP_INDEX.lower().split():
        raise DatabaseUpgradeError("cleanup_queue (missing unique active-transfer constraint)")

    for name, definition in _LIBRARY_INDEXES_V5.items():
        row = con.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND name=?", (name,)).fetchone()
        # SQLite omits IF NOT EXISTS in sqlite_schema. Keep literal case significant.
        if not row or (row[0] or "").split() != f"CREATE INDEX {name} ON {definition}".split():
            raise DatabaseUpgradeError(f"missing or invalid saved library index: {name}")

    definitions = dict(
        con.execute("""
        SELECT name,sql FROM sqlite_schema
        WHERE name IN ('expire_retired_transfer','airing_calendar')
    """)
    )
    if definitions.get("expire_retired_transfer", "").split() != RETIRE_TRIGGER.split():
        raise DatabaseUpgradeError("missing or invalid transfer retirement trigger")
    calendar = " ".join(definitions["airing_calendar"].split())
    for name, declaration in CALENDAR_COLUMNS:
        if f"{name} {declaration}" not in calendar:
            raise DatabaseUpgradeError(f"missing airing_calendar constraint for {name}")


def _migration_1(con):
    """Create the 3.0 state schema and add fields from pre-versioned databases."""
    tables = {
        row[0] for row in con.execute("SELECT name FROM sqlite_schema WHERE type IN ('table', 'view')")
    }
    if "transfers" not in tables and any(not name.startswith("sqlite_") for name in tables):
        raise DatabaseUpgradeError("unrecognized unversioned state database: missing transfers table")
    for statement in _schema_statements(_SCHEMA_V1):
        con.execute(statement)
    columns = {row[1] for row in con.execute("PRAGMA table_info(transfers)")}
    for name, kind in (
        ("save_task_id", "TEXT"),
        ("save_target", "TEXT"),
        ("save_started_at", "INTEGER"),
    ):
        if name not in columns:
            con.execute(f"ALTER TABLE transfers ADD COLUMN {name} {kind}")


def _migration_2(con):
    """Persist the exact saved file identity before a remote format rename."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(transfers)")}
    if "save_file_fid" not in columns:
        con.execute("ALTER TABLE transfers ADD COLUMN save_file_fid TEXT")


def _migration_3(con):
    for table in ("transfers", "source_audits"):
        con.execute(f"ALTER TABLE {table} ADD COLUMN variant TEXT NOT NULL DEFAULT ''")
    con.execute("ALTER TABLE strm_map RENAME TO strm_map_v2")
    con.execute(
        "CREATE TABLE strm_map(cat TEXT NOT NULL,title TEXT NOT NULL,season INTEGER NOT NULL DEFAULT 0,episode INTEGER NOT NULL DEFAULT 0,variant TEXT NOT NULL DEFAULT '',strm_path TEXT NOT NULL,PRIMARY KEY(cat,title,season,episode,variant))"
    )
    con.execute(
        "INSERT INTO strm_map(cat,title,season,episode,strm_path) SELECT cat,title,season,episode,strm_path FROM strm_map_v2"
    )
    con.execute("DROP TABLE strm_map_v2")
    con.execute("DROP INDEX idx_source_audits_item")
    con.execute(
        "CREATE UNIQUE INDEX idx_source_audits_item ON source_audits(cat,title,season,episode,variant)"
    )
    con.execute("CREATE INDEX idx_strm_map_se_title ON strm_map(season,episode,title)")
    con.execute("CREATE INDEX idx_transfers_status_lookup ON transfers(cat,season,episode,status)")
    con.execute(
        "CREATE TABLE staging_media(tmdb_id INTEGER NOT NULL,cat TEXT NOT NULL,title TEXT NOT NULL,year TEXT NOT NULL DEFAULT '',media_type TEXT NOT NULL,popularity REAL NOT NULL DEFAULT 0,release_date TEXT NOT NULL DEFAULT '',retry_count INTEGER NOT NULL DEFAULT 0,next_check_at INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'pending',metadata_json TEXT NOT NULL DEFAULT '{}',created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,PRIMARY KEY(tmdb_id,media_type))"
    )
    con.execute("CREATE INDEX idx_staging_due ON staging_media(status,next_check_at)")
    con.execute(
        "CREATE TABLE airing_calendar(tmdb_id INTEGER NOT NULL,cat TEXT NOT NULL,title TEXT NOT NULL,season INTEGER NOT NULL,next_air_date TEXT NOT NULL DEFAULT '',typical_air_hour INTEGER NOT NULL DEFAULT 18,is_user_watching INTEGER NOT NULL DEFAULT 0,metadata_json TEXT NOT NULL DEFAULT '{}',updated_at INTEGER NOT NULL,PRIMARY KEY(tmdb_id,season))"
    )
    con.execute("CREATE INDEX idx_airing_due ON airing_calendar(next_air_date)")
    con.execute(
        "CREATE TABLE notification_events(fingerprint TEXT PRIMARY KEY,event TEXT NOT NULL,level TEXT NOT NULL,created_at INTEGER NOT NULL,delivered_at INTEGER)"
    )
    con.execute(
        "CREATE TABLE wishlist_ingest(source TEXT NOT NULL,entry_key TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',metadata_json TEXT NOT NULL DEFAULT '{}',updated_at INTEGER NOT NULL,PRIMARY KEY(source,entry_key))"
    )
    con.execute(
        "CREATE TABLE replacement_commits(candidate_id INTEGER PRIMARY KEY,old_transfer_id INTEGER,committed_at INTEGER NOT NULL)"
    )


def _migration_4(con):
    """Normalize retry and delivery state, and enforce one active expiry per save."""
    import math

    columns = {row[1] for row in con.execute("PRAGMA table_info(airing_calendar)")}
    if not columns:
        raise DatabaseUpgradeError("airing calendar missing during schema 4 migration")
    for name, declaration in CALENDAR_COLUMNS:
        if name in columns:
            raise DatabaseUpgradeError("unexpected calendar state in schema 3")
        con.execute(f"ALTER TABLE airing_calendar ADD COLUMN {name} {declaration}")

    rows = con.execute("SELECT rowid,metadata_json FROM airing_calendar")
    for row in rows:
        raw = row["metadata_json"]
        try:
            metadata = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            # Preserve an unreadable payload verbatim. A later owner can repair it
            # from backup, while the normalized scheduler fields fail closed.
            continue
        if not isinstance(metadata, dict):
            continue
        attempt = metadata.get("last_attempt_at")
        if isinstance(attempt, bool) or not isinstance(attempt, (int, float)):
            attempt = None
        else:
            attempt = float(attempt) if 0 <= attempt < 2**63 else -1
            if not math.isfinite(attempt) or attempt < 0:
                attempt = None
        retry = metadata.get("retry_after")
        retry = retry if type(retry) is int and 0 < retry < 2**63 else 0
        failures = metadata.get("source_failures")
        failures = min(8, failures) if type(failures) is int and failures > 0 else 0
        issue = metadata.get("last_issue")
        issue = issue if isinstance(issue, str) and issue in AIRING_ISSUES else None
        delivery = metadata.get("refresh_pending")
        delivery = int(delivery is True or type(delivery) is int and delivery == 1)
        episode = metadata.get("preheat_episode")
        episode = episode if type(episode) is int and 0 < episode <= 10000 else None
        try:
            json.dumps(metadata, allow_nan=False)
        except (ValueError, RecursionError):
            continue
        for key in (
            "last_attempt_at",
            "retry_after",
            "source_failures",
            "last_issue",
            "refresh_pending",
            "preheat_episode",
        ):
            metadata.pop(key, None)
        con.execute(
            """
            UPDATE airing_calendar SET metadata_json=?,last_attempt_at=?,retry_after=?,
                source_failures=?,last_issue=?,refresh_pending=?,preheat_episode=? WHERE rowid=?
        """,
            (
                json.dumps(metadata, ensure_ascii=False),
                attempt,
                retry,
                failures,
                issue,
                delivery,
                episode,
                row["rowid"],
            ),
        )

    # Multiple simultaneously active expiry jobs can race to delete the same
    # remote object. Collapse exact-path duplicates to their latest deadline,
    # retaining old rows as cleaned history. Conflicting paths are ambiguous.
    duplicate_groups = con.execute("""
        SELECT transfer_id,COUNT(*) AS count,COUNT(DISTINCT remote_path) AS paths,MAX(due_at) AS due
        FROM cleanup_queue WHERE cleaned=0 GROUP BY transfer_id HAVING COUNT(*)>1
    """).fetchall()
    conflicts = sum(group["paths"] != 1 for group in duplicate_groups)
    if conflicts:
        raise DatabaseUpgradeError(
            f"schema 4 found {conflicts} transfers with conflicting active cleanup paths"
        )
    for group in duplicate_groups:
        keep = con.execute(
            """
            SELECT id FROM cleanup_queue WHERE cleaned=0 AND transfer_id=? ORDER BY due_at DESC,id LIMIT 1
        """,
            (group["transfer_id"],),
        ).fetchone()["id"]
        con.execute("UPDATE cleanup_queue SET due_at=? WHERE id=?", (group["due"], keep))
        con.execute(
            """
            UPDATE cleanup_queue SET cleaned=1 WHERE cleaned=0 AND transfer_id=? AND id<>?
        """,
            (group["transfer_id"], keep),
        )

    con.execute(CLEANUP_INDEX)
    con.execute(RETIRE_TRIGGER)
    con.execute("""
        UPDATE cleanup_queue SET cleaned=1 WHERE cleaned=0 AND transfer_id IN
          (SELECT id FROM transfers WHERE status='cleaned')
    """)
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_airing_chase_due "
        "ON airing_calendar(next_air_date,retry_after,is_user_watching)"
    )


def _migration_5(con):
    """Index saved transfers in display order and the superseded-transfer lookup."""
    for name, definition in _LIBRARY_INDEXES_V5.items():
        con.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {definition}")


_MIGRATIONS = {
    1: _migration_1,
    2: _migration_2,
    3: _migration_3,
    4: _migration_4,
    5: _migration_5,
}


def _read_version(con):
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if not 0 <= version <= SCHEMA_VERSION:
        raise DatabaseUpgradeError(
            f"unsupported state database schema version {version}; this binary supports 0 through {SCHEMA_VERSION}"
        )
    return version


def _validate_database_integrity(con):
    results = [row[0] for row in con.execute("PRAGMA quick_check")]
    if results != ["ok"]:
        raise DatabaseUpgradeError(
            "state database failed SQLite quick_check; restore a verified backup before retrying"
        )


def upgrade(con):
    if not con.in_transaction:
        raise DatabaseUpgradeError("schema update requires a transaction")
    current = _read_version(con)
    if current < SCHEMA_VERSION:
        _validate_database_integrity(con)
    for target_version in range(current + 1, SCHEMA_VERSION + 1):
        migration = _MIGRATIONS.get(target_version)
        if migration is None:
            raise DatabaseUpgradeError(f"no migration registered for schema version {target_version}")
        migration(con)
    _validate_schema(con)
    if current < SCHEMA_VERSION:
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
