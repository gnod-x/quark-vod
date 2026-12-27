"""Explicit manual recognition memory. Reads never initialize or scrape libraries."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import quote
from quark_vod.infrastructure.config import config
from quark_vod.application.library.workbench_library import WorkbenchError

MAX_ROWS = 20000
COLUMNS = ("raw_name", "clean_title", "year", "media_type", "season", "episode", "tags",
           "manual_override", "is_ad")
SCHEMA = """CREATE TABLE IF NOT EXISTS media_ai_cache (
raw_name TEXT PRIMARY KEY, clean_title TEXT NOT NULL, year INTEGER,
media_type TEXT DEFAULT 'movie', season INTEGER, episode INTEGER,
tags TEXT DEFAULT '[]', confidence REAL DEFAULT 1.0,
manual_override INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, is_ad INTEGER DEFAULT 0)"""


def _path():
    path = Path(config._value("AI_CACHE_DB_PATH", str(Path(config.DATA_DIR) / "ai_cache.db")))
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise WorkbenchError("workbench_memory_unavailable", 503)
    return path


def _connect(write=False):
    path = _path()
    if not write and not path.exists():
        return None
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
    if path.exists():
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise WorkbenchError("workbench_memory_unavailable", 503)
    con = sqlite3.connect("file:" + quote(str(path), safe="/") + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    if not write:
        con.execute("PRAGMA query_only=ON")
    return con


def _rows(con):
    if con is None:
        return []
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_ai_cache'").fetchone()
    if not exists:
        return []
    columns = {r[1] for r in con.execute("PRAGMA table_info(media_ai_cache)")}
    if not set(COLUMNS) - {"is_ad"} <= columns:
        raise WorkbenchError("workbench_memory_schema_unavailable", 409)
    fields = [name if name in columns else "0 AS " + name for name in COLUMNS]
    rows = [dict(row) for row in con.execute("SELECT " + ",".join(fields) + " FROM media_ai_cache ORDER BY raw_name LIMIT ?", (MAX_ROWS + 1,))]
    if len(rows) > MAX_ROWS:
        raise WorkbenchError("workbench_memory_limit", 409)
    return rows


def _revision(rows):
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def list_items(query="", limit=100):
    if type(query) is not str or len(query) > 200 or type(limit) is not int or not 1 <= limit <= 200:
        raise WorkbenchError("workbench_memory_invalid", 400)
    con = _connect()
    try:
        rows = _rows(con)
    finally:
        if con is not None:
            con.close()
    selected = [r for r in rows if query.casefold() in (r["raw_name"] + " " + r["clean_title"]).casefold()]
    items = []
    for row in selected[:limit]:
        item = dict(row)
        try:
            tags = json.loads(item["tags"])
        except (ValueError, TypeError):
            tags = []
        item["tags"] = tags if isinstance(tags, list) else []
        if item["media_type"] == "series":
            item["media_type"] = "tv"
        item["manual_override"] = bool(item["manual_override"])
        item["is_ad"] = bool(item["is_ad"])
        items.append(item)
    return {"revision": _revision(rows), "items": items, "total": len(selected)}


def _text(value, limit, empty=False):
    if type(value) is not str or len(value) > limit or (not empty and not value.strip()) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise WorkbenchError("workbench_memory_invalid", 400)
    return value.strip()


def validate_item(item):
    fields = {"raw_name", "clean_title", "year", "media_type", "season", "episode", "tags", "is_ad"}
    if type(item) is not dict or set(item) != fields or type(item["is_ad"]) is not bool:
        raise WorkbenchError("workbench_memory_invalid", 400)
    value = dict(item)
    value["raw_name"] = _text(item["raw_name"], 512)
    value["clean_title"] = _text(item["clean_title"], 200)
    if item["media_type"] not in ("movie", "tv", "collection"):
        raise WorkbenchError("workbench_memory_invalid", 400)
    for name, lo, hi in (("year", 1800, 2200), ("season", 0, 999), ("episode", 0, 99999)):
        if item[name] is not None and (type(item[name]) is not int or not lo <= item[name] <= hi):
            raise WorkbenchError("workbench_memory_invalid", 400)
    if type(item["tags"]) is not list or len(item["tags"]) > 20:
        raise WorkbenchError("workbench_memory_invalid", 400)
    value["tags"] = [_text(tag, 80) for tag in item["tags"]]
    return value


def mutate(value, delete=False):
    keys = {"revision", "raw_name"} if delete else {"revision", "item"}
    if type(value) is not dict or set(value) != keys or not isinstance(value["revision"], str) or not re.fullmatch("[0-9a-f]{64}", value["revision"]):
        raise WorkbenchError("workbench_memory_invalid", 400)
    item = None if delete else validate_item(value["item"])
    name = _text(value["raw_name"], 512) if delete else item["raw_name"]
    con = _connect(write=True)
    try:
        con.execute("BEGIN IMMEDIATE")
        rows = _rows(con)
        if _revision(rows) != value["revision"]:
            raise WorkbenchError("workbench_memory_conflict", 409)
        con.execute(SCHEMA)
        columns = {r[1] for r in con.execute("PRAGMA table_info(media_ai_cache)")}
        if "is_ad" not in columns:
            con.execute("ALTER TABLE media_ai_cache ADD COLUMN is_ad INTEGER DEFAULT 0")
        if delete:
            removed = con.execute("DELETE FROM media_ai_cache WHERE raw_name=?", (name,)).rowcount
            if not removed:
                raise WorkbenchError("workbench_memory_not_found", 404)
        else:
            con.execute("""INSERT INTO media_ai_cache
                (raw_name,clean_title,year,media_type,season,episode,tags,manual_override,is_ad,updated_at)
                VALUES (?,?,?,?,?,?,?,1,?,CURRENT_TIMESTAMP)
                ON CONFLICT(raw_name) DO UPDATE SET clean_title=excluded.clean_title,
                year=excluded.year, media_type=excluded.media_type, season=excluded.season,
                episode=excluded.episode, tags=excluded.tags,manual_override=1,is_ad=excluded.is_ad,
                updated_at=CURRENT_TIMESTAMP""",
                (name,item["clean_title"],item["year"],"series" if item["media_type"] == "tv" else item["media_type"],item["season"],item["episode"],
                 json.dumps(item["tags"],ensure_ascii=False),int(item["is_ad"])))
        revision = _revision(_rows(con))
        con.commit()
        return {"revision": revision, "saved": not delete, "deleted": delete, "applies_to": "future_recognition", "scrape_triggered": False}
    finally:
        con.close()
