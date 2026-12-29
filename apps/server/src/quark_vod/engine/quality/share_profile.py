"""Read-only cloud inventories in a private, disposable cache independent of the main SQLite schema.

Only allowlisted file metadata is persisted. Share tokens, extraction passwords,
account cookies and raw upstream responses never enter the cache or public DTOs.
"""
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from collections import Counter, OrderedDict
from contextlib import ExitStack, closing, contextmanager, suppress

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.drives.runtime import protect_service
from quark_vod.domain.shares import DriveError
from quark_vod.infrastructure.drives.catalogue import parse_share as parse_drive_share
from quark_vod.domain.season_coverage import air_date_markers, variety_episode_label
from quark_vod.domain.media_quality import TIERS, _positive, matches_variant, parse_media_tags, quality_hint, video_quality_hint
from quark_vod.domain.season_coverage import season_coverage as _extract_season_coverage, season_number as _extract_season_from_name
from quark_vod.engine.matching.source_identity import file_key
from quark_vod.engine.transfer.share_inspection import ShareInspection
from quark_vod.engine.transfer.transfer_runtime import _EXTRAS_RE, is_candidate_video
from quark_vod.infrastructure.http.request_context import request_context as _request_context

_CACHE_LOCK = threading.RLock()
_ERROR_COOLDOWN = OrderedDict()
_CACHE_LIMIT = 2000
_DEAD_SHARE_CODES = frozenset({"41010", "41011", "41012", "41031"})
_SHARE_ERROR_CODE = re.compile(r"(?:解析分享失败|\b(?:bcode|business_code|code))\s*[:：=]\s*(\d+)\b")
_TTLS = {'ok': 21600, 'dead': 21600, 'zip_only': 21600, 'empty_media': 21600, 'truncated': 3600}
_FILE_KEYS = ('fid', 'parent_fid', 'file_name', 'relative_path', 'size', 'video_width',
              'video_height', 'video_max_resolution', 'ban', 'bad_content')


def _key(share_url):
    try:
        ref = parse_drive_share(share_url)
    except DriveError as exc:
        raise ValueError('invalid supported drive share URL') from exc
    from quark_vod.engine.drives.drive_settings import account_key
    from quark_vod.infrastructure.drives.runtime import fingerprint
    scope = ref.scope_key + account_key(ref.drive_id) + fingerprint(ref.drive_id)
    return ref.share_id, hashlib.sha256(scope.encode()).hexdigest()


def _cache_path():
    path = Path(config.DATA_DIR).absolute() / 'share_profile_cache.db'
    if any(parent.is_symlink() for parent in path.parents):
        raise ValueError('unsafe share profile cache directory')
    return path


def _check_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('unsafe share profile cache file')
    return info


def _check_database(path, opened):
    main = _check_file(path)
    if (main.st_dev, main.st_ino) != (opened.st_dev, opened.st_ino):
        raise ValueError("share profile cache identity changed")
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            _check_file(Path(str(path) + suffix))
        except FileNotFoundError:
            continue
    return main


@contextmanager
def _locked_database(path, readonly):
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        lock = fcntl.LOCK_SH if readonly else fcntl.LOCK_EX
        deadline = min(time.monotonic() + 2, getattr(_request_context, "deadline", None) or float("inf"))
        while True:
            try:
                fcntl.flock(fd, lock | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise sqlite3.OperationalError("share profile cache busy") from None
                time.sleep(0.01)
        yield _check_database(path, os.fstat(fd)), deadline
    finally:
        # The descriptor owns the flock until the SQLite connection has closed.
        os.close(fd)


def _open_database(stack, path, readonly):
    before, deadline = stack.enter_context(_locked_database(path, readonly))
    if readonly and not before.st_size:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise sqlite3.OperationalError("share profile cache budget exhausted")
    mode = "ro" if readonly else "rw"
    con = stack.enter_context(closing(sqlite3.connect(
        path.as_uri() + "?mode=" + mode, uri=True, timeout=remaining,
    )))
    _check_database(path, before)
    con.row_factory = sqlite3.Row
    if readonly:
        # Standard SQLite locking includes committed pages in a live WAL.
        con.execute("PRAGMA query_only=ON")
    else:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("""CREATE TABLE IF NOT EXISTS profiles (
            pwd_id TEXT NOT NULL, url_hash TEXT NOT NULL, profile TEXT NOT NULL,
            expires_at REAL NOT NULL, accessed_at REAL NOT NULL,
            PRIMARY KEY (pwd_id, url_hash))""")
    return con


@contextmanager
def _connect(*, readonly=False):
    with ExitStack() as stack:
        try:
            con = _open_database(stack, _cache_path(), readonly)
        except sqlite3.DatabaseError:
            if not readonly:
                raise
            con = None
        yield con
        if not readonly:
            # A live reader may still need older pages. Never spend the
            # inspection budget waiting to truncate an already committed WAL.
            con.execute("PRAGMA wal_checkpoint(PASSIVE)")


def get_cached_profile(share_url):
    """Read the latest committed snapshot without creating a DB or touching LRU."""
    key = _key(share_url)
    try:
        with _CACHE_LOCK, _connect(readonly=True) as con:
            if con is None:
                return None
            row = con.execute(
                "SELECT profile, expires_at FROM profiles WHERE pwd_id=? AND url_hash=?", key,
            ).fetchone()
    except (FileNotFoundError, sqlite3.DatabaseError):
        # SQLite can first detect corruption or an unavailable WAL on SELECT.
        return None
    if not row or row["expires_at"] <= time.time():
        return None
    try:
        profile = json.loads(row["profile"])
    except (ValueError, RecursionError):
        return None
    return profile if isinstance(profile, dict) and profile.get("status") in _TTLS else None


def _store_profile(share_url, profile):
    key = _key(share_url)
    profile = _clean_profile(profile)
    payload = json.dumps(profile, ensure_ascii=False, allow_nan=False)
    now = time.time()
    expires = now + _TTLS[profile["status"]]
    with _CACHE_LOCK:
        with _connect() as con, con:
            con.execute(
                "INSERT OR REPLACE INTO profiles VALUES (?, ?, ?, ?, ?)",
                (*key, payload, expires, now),
            )
            con.execute("DELETE FROM profiles WHERE expires_at<=?", (now,))
            con.execute(
                """DELETE FROM profiles WHERE (pwd_id, url_hash) IN
                   (SELECT pwd_id, url_hash FROM profiles ORDER BY accessed_at DESC LIMIT -1 OFFSET ?)""",
                (_CACHE_LIMIT,),
            )
        _ERROR_COOLDOWN.pop((str(_cache_path()), *key), None)
    return profile


def _touch(share_url):
    with _CACHE_LOCK, _connect() as con, con:
        con.execute(
            "UPDATE profiles SET accessed_at=? WHERE pwd_id=? AND url_hash=?",
            (time.time(), *_key(share_url)),
        )


def _hints(item):
    path = item.get('relative_path') or item.get('file_name', '')
    if _EXTRAS_RE.search(path):
        return 0, ShareInspection.extract_episode_num(item.get('file_name', ''), 0)
    season = _extract_season_from_name(item.get('file_name', ''))
    if season is None:
        for parent in path.split('/')[:-1][::-1]:
            covered = _extract_season_coverage(parent)
            if covered is not None and len(covered) == 1:
                season = next(iter(covered))
                break
    return season or 0, ShareInspection.extract_episode_num(item.get('file_name', ''), season or 1)


def _clean_file(item, *, share_title=""):
    clean = {
        key: item[key] for key in _FILE_KEYS
        if isinstance(item.get(key), (str, int, float))
    }
    seasons = item.get("season_structure")
    if isinstance(seasons, (list, tuple)):
        clean["season_structure"] = [n for n in seasons if type(n) is int]
    name = clean.get("file_name") or item.get("name") or ""
    clean["file_name"] = clean["name"] = name[:1024] if isinstance(name, str) else ""
    clean["relative_path"] = str(clean.get("relative_path") or clean["file_name"])[:8192]
    clean["size"] = int(_positive(clean.get("size")))
    for key in ("duration", "fps"):
        clean[key] = _positive(item.get(key) or item.get("video_" + key))
    clean["quality"] = video_quality_hint(
        clean, relative_path=clean["relative_path"], share_title=share_title,
    )
    clean["season_hint"], clean["episode_hint"] = _hints(clean)
    return clean


def _empty(status):
    return {
        "status": status,
        "files": [],
        "other_counts": {"archives": 0, "images": 0, "other": 0},
        "dirs": [],
        "dir_count": 0,
        "max_depth_seen": 0,
        "truncated": False,
        "truncation_reason": "",
        "scan_season": None,
        "checked_at": time.time(),
    }


def _clean_profile(tree):
    """Single allowlist and classification for UI and strict background walks."""
    profile = _empty(tree.get("status"))
    files = [_clean_file(item) for item in tree["files"]]
    profile["files"] = files
    counts = tree.get("other_counts") or {}
    for category in profile["other_counts"]:
        profile["other_counts"][category] = int(_positive(counts.get(category)))
    profile["dirs"] = [name for name in tree.get("dirs", ()) if isinstance(name, str)]
    for key in ("dir_count", "max_depth_seen"):
        profile[key] = int(_positive(tree.get(key)))
    if type(tree.get("scan_season")) is int:
        profile["scan_season"] = tree["scan_season"]
    if type(tree.get("checked_at")) in (int, float):
        profile["checked_at"] = tree["checked_at"]
    if tree.get("truncated"):
        profile["status"] = "truncated"
        profile["truncated"] = True
        profile["truncation_reason"] = tree.get("truncation_reason", "")
    elif profile["status"] is None:
        if any(is_candidate_video(f["file_name"], f["size"]) for f in files):
            profile["status"] = "ok"
        elif profile["other_counts"]["archives"]:
            profile["status"] = "zip_only"
        else:
            profile["status"] = "empty_media"
    return profile


def inventory_complete(tree, *, season=None):
    """Scoped readers can use a whole inventory. The reverse is never safe."""
    return (
        isinstance(tree, dict)
        and isinstance(tree.get("files"), (list, tuple))
        and tree.get("status") in (None, "ok", "empty_media", "zip_only")
        and not tree.get("truncated")
        and not tree.get("truncation_reason")
        and tree.get("scan_season") in (None, season)
        and (season is not None or not tree.get("extras_skipped"))
    )


def record_full_tree(share_url, tree):
    """Persist only unpruned inventories. Never turn a partial walk into absence."""
    if inventory_complete(tree):
        _store_profile(share_url, tree)


def record_dead_share(share_url):
    _store_profile(share_url, _empty("dead"))


def _confirmed_dead(exc):
    text = str(exc).strip().casefold()
    credentials = ("cookie", "token", "登录", "鉴权", "身份", "权限", "提取码", "密码")
    if any(word in text for word in credentials):
        return False
    if any(str(getattr(exc, key, "")) in _DEAD_SHARE_CODES for key in ("business_code", "code")):
        return True
    diagnostic = getattr(exc, "diagnostic", None)
    if isinstance(diagnostic, dict) and diagnostic.get("rejection") == "share_unavailable":
        return True
    # A timeout duration or a port number can look like a provider error code.
    if text in _DEAD_SHARE_CODES or _DEAD_SHARE_CODES.intersection(_SHARE_ERROR_CODE.findall(text)):
        return True
    expired = ("已取消", "已失效", "已过期")
    return "分享链接内没有文件" in text or text in expired or (
        ("分享" in text or "链接" in text) and any(marker in text for marker in expired)
    )


@contextmanager
def _inspection_context(timeout):
    previous = getattr(_request_context, "deadline", None)
    cookie = getattr(_request_context, "read_cookie", None)
    deadline = time.monotonic() + max(0.01, timeout)
    _request_context.deadline = min(previous, deadline) if previous is not None else deadline
    try:
        yield
    finally:
        _request_context.deadline = previous
        _request_context.read_cookie = cookie


def _reusable_profile(share_url, key, allow_truncated):
    cached = get_cached_profile(share_url)
    if cached and cached.get("scan_season") is None and (allow_truncated or not cached.get("truncated")):
        with suppress(OSError, sqlite3.Error, ValueError):
            _touch(share_url)
        return cached
    with _CACHE_LOCK:
        cooldown = _ERROR_COOLDOWN.get(key)
        if cooldown and cooldown[0] > time.monotonic():
            return copy.deepcopy(cooldown[1])
        _ERROR_COOLDOWN.pop(key, None)
    return None


def _cool_down(key):
    profile = _empty("error")
    profile["error"] = "分享暂时不可读，请稍后重试"
    with _CACHE_LOCK:
        _ERROR_COOLDOWN[key] = (time.monotonic() + 30, profile)
        _ERROR_COOLDOWN.move_to_end(key)
        while len(_ERROR_COOLDOWN) > 128:
            _ERROR_COOLDOWN.popitem(last=False)
    return copy.deepcopy(profile)


def _forget_tree(transfer, pwd_id):
    from quark_vod.engine.transfer.transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK

    scope = transfer.drive.inventory_scope(pwd_id)
    with _SHARE_TREE_CACHE_LOCK:
        for key in list(_SHARE_TREE_CACHE):
            if key[:2] == scope:
                del _SHARE_TREE_CACHE[key]


@protect_service
def inspect_share_profile(
    transfer, share_url, *, title="", aliases=(), season=None,
    share_title="", force=False, timeout=12, allow_truncated=True,
):
    """Read a work-agnostic inventory. Title and season affect traversal priority only."""
    with _inspection_context(timeout):
        key = (str(_cache_path()), *_key(share_url))
        if not force:
            profile = _reusable_profile(share_url, key, allow_truncated)
            if profile is not None:
                return profile
        if _request_context.deadline <= time.monotonic():
            return _cool_down(key)
        priority = (title, *aliases)
        if season is not None:
            priority += (f"S{season:02d}",)
        try:
            stoken, pwd_id, roots = transfer.resolve_share(share_url)
            if force:
                _forget_tree(transfer, pwd_id)
            tree = transfer.walk_share_tree(
                stoken, pwd_id, roots, season=None, priority_terms=priority,
                allow_truncated=allow_truncated, include_extras=True,
            )
        except Exception as exc:
            if not _confirmed_dead(exc):
                return _cool_down(key)
            tree = _empty("dead")
        profile = _clean_profile(tree)
        with suppress(OSError, sqlite3.Error, ValueError):
            _store_profile(share_url, profile)
        with _CACHE_LOCK:
            _ERROR_COOLDOWN.pop(key, None)
        return profile


def _counts(files):
    counts = dict.fromkeys(TIERS, 0)
    for item in files:
        counts[item["quality"]["tier"]] += 1
    return counts


def _best(files):
    evidence = {'quark_meta': 5, 'dimensions': 4, 'filename': 4, 'folder_path': 3,
                'quark_meta_hint': 2, 'share_title': 1, 'none': 0}
    return max((item['quality'] for item in files), default=quality_hint(''),
               key=lambda q: (len(TIERS) - TIERS.index(q['tier']), evidence.get(q['evidence'], 0)))


def inspection_state(profile, summary):
    if profile['status'] in ('dead', 'zip_only', 'empty_media', 'error'):
        return profile['status']
    if profile.get("truncated"):
        return "incomplete"
    return summary.get('resolution_state') or ('matched' if summary.get('match_count') else 'missing')


def summary_quality(summary):
    for key in ('matched_best_quality', 'scope_best_quality', 'best_quality'):
        hint = summary.get(key)
        if hint and hint.get('tier') != 'unknown':
            return hint
    return quality_hint('')


def public_summary(summary):
    """Allowlist the HTTP inventory DTO; file identities stay server-side."""
    keys = ('status', 'quality_counts', 'scope_quality_counts', 'best_quality',
            'scope_best_quality', 'matched_best_quality', 'seasons', 'match_count',
            'total_videos', 'banned_videos', 'archive_count', 'subtitle_count',
            'dir_count', 'max_depth_seen', 'truncated', 'truncation_reason', 'checked_at',
            'pending_count', 'coverage', 'can_auto_select', 'reasons',
            'runtime_minutes', 'duration_warnings')
    result = {key: copy.deepcopy(summary[key]) for key in keys if key in summary}
    from quark_vod.engine.matching.source_identity_ai import public_identity
    ai_identity = public_identity(summary.get('ai_identity'))
    if ai_identity is not None:
        result['ai_identity'] = ai_identity
    return result


def _season_groups(files):
    groups = {}
    for item in files:
        groups.setdefault(item["season_hint"], []).append(item)
    return [
        {
            "season": season,
            "videos": len(items),
            "episodes": len({item["episode_hint"] for item in items if item["episode_hint"] is not None}),
            "quality_counts": _counts(items),
        }
        for season, items in sorted(groups.items())
    ]


def _season_files(valid, season):
    if season <= 0:
        return valid
    scoped = [item for item in valid if item["season_hint"] == season]
    # Unlabelled episodes are evidence for season 1 only in a single-season pack.
    if season == 1 and not scoped and not any(item["season_hint"] > 1 for item in valid):
        return [
            item for item in valid
            if (item["season_hint"] == 0 and not _EXTRAS_RE.search(item["relative_path"]))
            or item["matched"]
        ]
    return scoped


def _banned(item):
    return item.get("ban") is True or item.get("bad_content") is True


def _filter_reason(item, title, season, episode, variant, target_issue, target_date):
    """Explain a rejected file only when the identity resolver gave no verdict."""
    if _banned(item):
        return "文件已封禁"
    if season != 0 and _EXTRAS_RE.search(item["relative_path"]):
        return "番外/花絮"
    if season > 0 and item["season_hint"] not in (0, season):
        return "季号不符"
    if episode:
        issue = variety_episode_label(item["file_name"])
        if issue and not target_issue:
            return "缺少正式期数映射"
        if issue not in (None, target_issue):
            return "期数或分段不符"
        if target_date and any(value != target_date for _, value in air_date_markers(item["file_name"])):
            return "播出日期不符"
        if item["episode_hint"] not in (None, episode):
            return "集数不符"
    if variant:
        tags = parse_media_tags(
            item["file_name"], item["size"], meta=item, relative_path=item["relative_path"],
        )
        if not matches_variant(tags, variant):
            return "版本不符"
    if season > 0:
        small = item["size"] < 80 * 1024**2
        short = 0 < item["duration"] < 300 and item["size"] < 200 * 1024**2
        if small or short:
            return "时长或体积不足"
    return "作品名不匹配" if title else "尚未指定作品"


def _public_tree(dirs, files):
    """Only display fields leave the server, including for subtitle rows."""
    keys = (
        "name", "relative_path", "size", "duration", "quality", "ban", "matched",
        "filter_reason", "season_hint", "episode_hint",
    )
    directories = OrderedDict((directory, []) for directory in dirs[:120])
    for item in files[:500]:
        public = {key: copy.deepcopy(item[key]) for key in keys if key in item}
        if "matched" not in public:
            public.update(matched=False, filter_reason="字幕文件")
        parent = item["relative_path"].rpartition("/")[0]
        directories.setdefault(parent, []).append(public)
    return [{"dir": name, "files": rows} for name, rows in directories.items()][:500]


def _match_inventory(transfer, files, title, season, episode, **options):
    """Use the transfer selector once, with cloud and AI actions disabled."""
    previous = getattr(_request_context, "profile_read_only", False)
    _request_context.profile_read_only = True
    _request_context.last_match_resolution = None
    try:
        matches = transfer.match_share_videos(files, title, season, episode, **options) if title else []
        return matches, _request_context.last_match_resolution
    finally:
        _request_context.profile_read_only = previous


def _resolution_summary(resolution, matched, truncated):
    from quark_vod.engine.matching.source_identity_ai import public_identity

    counts = Counter(d.code for d in resolution.decisions.values() if d.state == "needs_resolution")
    state = "incomplete" if truncated else resolution.state
    result = {
        "pending_count": sum(counts.values()),
        "reasons": [{"code": key, "count": n} for key, n in sorted(counts.items())],
        "resolution_state": "matched" if matched else state,
        "_resolution": resolution,
    }
    ai_identity = public_identity(resolution.ai_identity)
    if ai_identity is not None:
        result["ai_identity"] = ai_identity
    return result


def summarize_profile(
    profile, *, transfer=None, title="", season=0, episode=0, aliases=(), variant="",
    share_title="", include_tree=False, aired="", episode_title="", work_context=None, share_url="",
):
    files = [_clean_file(item, share_title=share_title) for item in profile.get("files", [])]
    videos = [item for item in files if is_candidate_video(item["file_name"], item["size"])]
    valid = [item for item in videos if not _banned(item)]
    truncated = bool(profile.get("truncated"))
    matched, resolution = _match_inventory(
        transfer or ShareInspection(None), files, title, season, episode,
        aliases=aliases, variant=variant, share_title=share_title, aired=aired,
        episode_title=episode_title, work_context=work_context, share_url=share_url, complete=not truncated,
    )
    matched_ids = {(str((v.get("share") or {}).get("fid") or ""), v["path"]) for v in matched}
    target_issue = variety_episode_label(episode_title)
    dates = air_date_markers(aired)
    target_date = dates[0][1] if len(dates) == 1 else ""
    matched_quality = []
    for item in videos:
        key = file_key(item)
        item["matched"] = key in matched_ids
        decision = resolution.decisions.get(key) if resolution else None
        if item["matched"]:
            item["filter_reason"] = ""
            matched_quality.append(item)
        elif decision is not None:
            item["filter_reason"] = decision.message
        else:
            item["filter_reason"] = _filter_reason(
                item, title, season, episode, variant, target_issue, target_date,
            )

    scope = _season_files(valid, season)
    counts = profile.get("other_counts", {})
    coverage = "complete" if profile["status"] == "ok" else profile["status"]
    if truncated:
        coverage = "incomplete"
    summary = {
        "status": profile["status"],
        "quality_counts": _counts(valid),
        "scope_quality_counts": _counts(scope),
        "best_quality": _best(valid),
        "scope_best_quality": _best(scope),
        "seasons": _season_groups(valid),
        "matched_files": matched,
        "match_count": len(matched),
        "matched_best_quality": _best(matched_quality),
        "other_counts": counts,
        "dir_count": profile.get("dir_count", 0),
        "max_depth_seen": profile.get("max_depth_seen", 0),
        "truncated": truncated,
        "truncation_reason": profile.get("truncation_reason", ""),
        "total_videos": len(videos),
        "banned_videos": len(videos) - len(valid),
        "archive_count": counts.get("archives", 0),
        "subtitle_count": len(files) - len(videos),
        "checked_at": profile.get("checked_at", 0),
        "coverage": coverage,
        "can_auto_select": bool(matched and coverage == "complete"),
    }
    if work_context and not episode and work_context.runtime_minutes:
        reference = 60 * work_context.runtime_minutes
        summary["runtime_minutes"] = work_context.runtime_minutes
        summary["duration_warnings"] = sum(
            1 for item in matched_quality if item["duration"] > 0
            and abs(item["duration"] - reference) > max(300, reference * 0.05)
        )
    if resolution is not None:
        summary.update(_resolution_summary(resolution, matched, truncated))
    if include_tree:
        summary["tree"] = _public_tree(profile.get("dirs", []), files)
    return summary
