"""Safe TMDB alias discovery and additive NFO updates."""

import hashlib
import argparse
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from quark_vod.infrastructure.config import config
from quark_vod.engine.matching.identity import confirmation_aliases, split_title
from quark_vod.engine.matching.source_identity import _compact

MAX_NFO_BYTES = 128 * 1024
MAX_ALIAS_COUNT = 20
TMDB_API = "https://api.themoviedb.org/3"


def _safe_root(value):
    root = Path(value).expanduser().absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("片库根目录无效或为符号链接")
    if root.resolve(strict=True) != root:
        raise ValueError("片库根目录路径不安全")
    for parent in (root, *root.parents):
        if parent.is_symlink():
            raise ValueError("片库路径包含符号链接")
    return root


def _safe_component(value):
    return bool(value and value not in {".", ".."} and "/" not in value
                and "\\" not in value and "\x00" not in value)


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_uid, info.st_gid, info.st_mode)


def _read_stable(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_size > MAX_NFO_BYTES:
        raise ValueError("NFO 文件类型或大小不安全")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened = os.fstat(descriptor)
        if _file_identity(opened) != _file_identity(info):
            raise RuntimeError("NFO 在读取前发生变化")
        chunks = []
        total = 0
        while True:
            block = os.read(descriptor, 32768)
            if not block:
                break
            total += len(block)
            if total > MAX_NFO_BYTES:
                raise ValueError("NFO 文件超过大小限制")
            chunks.append(block)
        after = os.fstat(descriptor)
        if _file_identity(after) != _file_identity(opened):
            raise RuntimeError("NFO 在读取时发生变化")
    finally:
        os.close(descriptor)
    return info, b"".join(chunks)


def _tmdb_id(root):
    found = []
    for value in (root.findtext("tmdbid"),):
        if value and value.strip().isdigit():
            found.append(int(value.strip()))
    for node in root.findall("uniqueid"):
        value = (node.text or "").strip()
        if (node.get("type") or "").casefold() == "tmdb" and value.isdigit():
            found.append(int(value))
    ids = set(found)
    return next(iter(ids)) if len(ids) == 1 and next(iter(ids)) > 0 else 0


class _FetchFailure(Exception):
    """Internal CLI-only TMDB fetch failure wrapper (not a public HTTP error code)."""

    def __init__(self, reason):
        super().__init__(f"TMDB fetch failed: {reason}")
        self.reason = reason


def _fetch_detail(kind, tmdb_id, *, api_key, timeout):
    params = urlencode({
        "api_key": api_key,
        "language": "zh-CN",
        "append_to_response": "alternative_titles,translations",
    })
    request = Request(f"{TMDB_API}/{kind}/{tmdb_id}?{params}",
                      headers={"Accept": "application/json", "User-Agent": "Quark-VOD/4"})
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(2 * 1024 * 1024 + 1)
        if len(body) > 2 * 1024 * 1024:
            raise ValueError("TMDB response too large")
        payload = json.loads(body)
        if not isinstance(payload, dict) or payload.get("id") != tmdb_id or payload.get("success") is False:
            raise ValueError("TMDB identity mismatch")
        return payload
    except HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        if status == 429:
            raise _FetchFailure("rate-limited") from None
        raise _FetchFailure("http-error") from None
    except (TimeoutError, URLError, OSError):
        raise _FetchFailure("network-or-timeout") from None
    except (ValueError, json.JSONDecodeError):
        raise _FetchFailure("invalid-response") from None
    except Exception:
        raise _FetchFailure("request-failed") from None


def _aliases_for(root, detail, kind):
    title = root.findtext("title") or ""
    original = root.findtext("originaltitle") or ""
    core, _ = split_title(title)
    existing = [core, original, *(node.text or "" for node in root.findall("aka"))]
    seen = {_compact(value) for value in existing if value}
    tmdb_original = str(detail.get("original_title") or detail.get("original_name") or "").strip()
    candidates = confirmation_aliases(detail, core, tmdb_original or original, season=0)
    result = []
    existing_aka_count = len(root.findall("aka"))
    remaining = max(0, MAX_ALIAS_COUNT - existing_aka_count)
    if not remaining:
        return result
    for value in candidates:
        value = " ".join(str(value or "").split())
        key = _compact(value)
        if (not value or len(value) > 120 or not key or key in seen
                or any(ord(char) < 32 for char in value)):
            continue
        seen.add(key)
        result.append(value)
        if len(result) >= remaining:
            break
    return result


def _append_aka(raw, root_tag, values):
    if root_tag not in {"movie", "tvshow"}:
        raise ValueError("unsupported NFO root")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("NFO must be UTF-8") from None
    closing = re.compile(r"</\s*" + re.escape(root_tag) + r"\s*>", re.IGNORECASE)
    matches = list(closing.finditer(text))
    if len(matches) != 1:
        raise ValueError("NFO closing root tag is ambiguous")
    match = matches[0]
    newline = "\r\n" if "\r\n" in text else "\n"
    has_multiline = "\n" in text
    if not has_multiline:
        insertion = "".join(f"<aka>{escape(value)}</aka>" for value in values)
        text = text[:match.start()] + insertion + text[match.start():]
    else:
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_prefix = text[line_start:match.start()]
        close_indent = line_prefix if not line_prefix.strip() else ""
        child_match = re.search(r"(?m)^([ \t]+)<[A-Za-z]", text[:match.start()])
        child_indent = child_match.group(1) if child_match else (close_indent + "  ")
        prefix_nl = "" if (match.start() == line_start or not line_prefix.strip()) else newline
        lines = "".join(f"{child_indent}<aka>{escape(value)}</aka>{newline}" for value in values)
        insert_pos = line_start if not line_prefix.strip() else match.start()
        text = text[:insert_pos] + prefix_nl + lines + text[insert_pos:]
    prefix = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    return prefix + text.encode("utf-8")


def backfill_aliases(*, root=None, apply=False, limit=None, category=None,
                     output_json=None, delay=0.2, timeout=12.0):
    if type(apply) is not bool:
        raise ValueError("apply must be a boolean")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 100000):
        raise ValueError("limit must be between 1 and 100000")
    if not isinstance(delay, (int, float)) or not 0 <= delay <= 60:
        raise ValueError("delay must be between 0 and 60 seconds")
    if not isinstance(timeout, (int, float)) or not 0.2 <= timeout <= 120:
        raise ValueError("timeout must be between 0.2 and 120 seconds")
    root = _safe_root(root or config.CINEMA2_DIR)
    if category and not _safe_component(category):
        raise ValueError("category must be one safe path component")
    categories = [root / category] if category else sorted(root.iterdir(), key=lambda path: path.name)
    results = []
    stats = {key: 0 for key in ("scanned", "would_update", "updated", "unchanged", "failed", "skipped")}
    tmdb_key = None
    processed = 0

    for cat_path in categories:
        if cat_path.parent != root:
            raise ValueError("category escapes the configured library root")
        if not _safe_component(cat_path.name):
            continue
        if cat_path.is_symlink() or not cat_path.is_dir() or cat_path.resolve() != cat_path:
            continue
        for work_path in sorted(cat_path.iterdir(), key=lambda path: path.name):
            if not _safe_component(work_path.name):
                continue
            if work_path.is_symlink() or not work_path.is_dir() or work_path.resolve() != work_path:
                continue
            for filename in ("tvshow.nfo", "movie.nfo"):
                path = work_path / filename
                if not os.path.lexists(path):
                    continue
                if limit is not None and processed >= limit:
                    break
                processed += 1
                stats["scanned"] += 1
                item = {"path": str(path), "cat": cat_path.name, "title": work_path.name}
                try:
                    info, raw = _read_stable(path)
                    tree = ET.fromstring(raw)
                    kind = "tv" if tree.tag == "tvshow" else "movie" if tree.tag == "movie" else ""
                    expected_kind = "tv" if filename == "tvshow.nfo" else "movie"
                    ident = _tmdb_id(tree)
                    if not kind or kind != expected_kind or not ident:
                        item.update(status="skipped", reason="invalid_identity")
                        stats["skipped"] += 1
                        results.append(item)
                        continue
                except (OSError, ValueError, RuntimeError, ET.ParseError):
                    item.update(status="skipped", reason="unsafe_or_invalid_nfo")
                    stats["skipped"] += 1
                    results.append(item)
                    continue
                if tmdb_key is None:
                    try:
                        from quark_vod.integrations.hometheater.tmdb_populate import read_tmdb_key
                        tmdb_key = read_tmdb_key()
                    except Exception:
                        item.update(status="failed", reason="tmdb_not_configured")
                        stats["failed"] += 1
                        results.append(item)
                        break
                try:
                    detail = _fetch_detail(kind, ident, api_key=tmdb_key, timeout=float(timeout))
                    aliases = _aliases_for(tree, detail, kind)
                except Exception as exc:
                    reason = (exc.reason if isinstance(exc, _FetchFailure)
                              else str(exc) if isinstance(exc, RuntimeError)
                              else "invalid-response")
                    if reason not in {"rate-limited", "http-error", "network-or-timeout",
                                      "invalid-response", "request-failed",
                                      "rate_limited", "http_error", "network_or_timeout",
                                      "invalid_response", "request_failed"}:
                        reason = "invalid-response"
                    item.update(status="failed", reason=reason)
                    stats["failed"] += 1
                    results.append(item)
                    if delay:
                        time.sleep(float(delay))
                    continue
                item.update(tmdb_id=ident, aliases_to_add=aliases)
                if not aliases:
                    item["status"] = "unchanged"
                    stats["unchanged"] += 1
                elif not apply:
                    item["status"] = "would_update"
                    stats["would_update"] += 1
                else:
                    updated = _append_aka(raw, tree.tag, aliases)
                    from quark_vod.integrations.hometheater.host_atomic import atomic_write_text
                    try:
                        atomic_write_text(
                            str(path), updated.decode("utf-8"),
                            expected_identity=_file_identity(info),
                            expected_sha256=hashlib.sha256(raw).hexdigest(),
                        )
                    except Exception:
                        raise RuntimeError("NFO 并发变化或权限元数据无法保留，已停止") from None
                    item["status"] = "updated"
                    stats["updated"] += 1
                results.append(item)
                if delay:
                    time.sleep(float(delay))
            if limit is not None and processed >= limit:
                break

    report = {"mode": "apply" if apply else "dry_run", "root": str(root),
              "stats": stats, "items": results}
    if output_json:
        destination = Path(output_json).expanduser().absolute()
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix="." + destination.name + ".", dir=destination.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
                stream.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            directory = os.open(destination.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return report


def cli_main(argv=None):
    parser = argparse.ArgumentParser(prog="quark-vod nfo", allow_abbrev=False,
                                     description="安全补充片库 NFO 的 TMDB 别名")
    subparsers = parser.add_subparsers(dest="action", required=True)
    backfill = subparsers.add_parser("backfill-aliases", allow_abbrev=False,
                                     help="回填缺失别名，默认只输出 dry-run 计划")
    backfill.add_argument("--root", default=config.CINEMA2_DIR)
    backfill.add_argument("--apply", action="store_true", help="原子追加缺失的 aka 元素")
    backfill.add_argument("--limit", type=int)
    backfill.add_argument("--category")
    backfill.add_argument("--output-json")
    backfill.add_argument("--delay", type=float, default=0.2,
                          help="TMDB 请求间隔秒数，默认 0.2")
    backfill.add_argument("--timeout", type=float, default=12.0)
    args = parser.parse_args(argv)
    if args.action == "backfill-aliases":
        report = backfill_aliases(
            root=args.root, apply=args.apply, limit=args.limit, category=args.category,
            output_json=args.output_json, delay=args.delay, timeout=args.timeout,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    parser.error("unsupported nfo action")
