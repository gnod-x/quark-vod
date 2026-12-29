"""Fail-closed cleanup for unreferenced Jellyfin image metadata."""

import os
import sqlite3
import stat
from contextlib import closing

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database.coordination import maintenance

JF_DB = config.JELLYFIN2_DB


class MetadataCleanupError(RuntimeError):
    """A bounded diagnostic containing counts and categories, never file paths."""

    def __init__(self, code, **counts):
        self.code = code
        self.counts = counts
        super().__init__(
            "Jellyfin metadata: "
            + code
            + "".join(f" {name}={count}" for name, count in sorted(counts.items()))
        )


def _file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _plan_orphan_metadata(lib_dir, *, library_prefix=None, external_roots=None, database=None,
                          identities=None):
    """Read the complete reference set and tree before allowing any deletion."""
    database = JF_DB if database is None else database
    mapping = {
        key: value
        for key, value in {"library_prefix": library_prefix, "external_roots": external_roots}.items()
        if value is not None
    }
    if not os.path.exists(database) or not os.path.isdir(lib_dir):
        raise MetadataCleanupError("source_missing")
    if os.path.realpath(lib_dir) != lib_dir:
        raise MetadataCleanupError("unsafe_symlink")

    try:
        from urllib.parse import quote

        with closing(
            sqlite3.connect("file:" + quote(str(database), safe="/") + "?mode=ro", uri=True, timeout=2)
        ) as con:
            referenced = _metadata_references(con, lib_dir, **mapping)
    except sqlite3.Error as exc:
        raise MetadataCleanupError("references_unavailable") from exc

    if len(referenced) < 100:
        raise MetadataCleanupError("reference_sample_too_small", references=len(referenced))

    candidates = []
    candidate_dirs = set()
    seen_references = set()
    failures = {}

    def fail(code):
        failures[code] = failures.get(code, 0) + 1

    def walk_error(_exc):
        fail("walk_failed")

    for root, dirs, files in os.walk(lib_dir, onerror=walk_error, followlinks=False):
        for name in dirs:
            if os.path.islink(os.path.join(root, name)):
                fail("unsafe_symlink")
        for name in files:
            path = os.path.join(root, name)
            try:
                info = os.lstat(path)
            except OSError:
                fail("stat_failed")
                continue
            if not stat.S_ISREG(info.st_mode):
                fail("unsafe_file_type")
            elif path in referenced:
                seen_references.add(path)
            else:
                if identities is not None:
                    identities[path] = _file_identity(info)
                candidates.append((path, info.st_size))
                candidate_dirs.add(root)
    denied_dirs = sum(not os.access(path, os.W_OK | os.X_OK) for path in candidate_dirs)
    if denied_dirs:
        failures["parent_permission_denied"] = denied_dirs
    if failures:
        raise MetadataCleanupError("preflight_failed", **failures)
    if seen_references != referenced:
        raise MetadataCleanupError(
            "referenced_files_missing", missing=len(referenced - seen_references)
        )
    return candidates


def _metadata_external_roots(lib_dir, library_prefix, *, external_roots=None):
    """Validate explicit mappings before excluding any non-library reference."""
    import json
    from pathlib import Path

    def canonical(value):
        if (
            not isinstance(value, str)
            or not value.startswith("/")
            or chr(0) in value
            or ".." in value.split("/")
            or os.path.normpath(value) != value
            or value == "/"
        ):
            raise ValueError("invalid root")
        return value

    def overlaps(a, b):
        return a == b or a.startswith(b + "/") or b.startswith(a + "/")

    try:
        raw = config.JELLYFIN_METADATA_EXTERNAL_ROOTS if external_roots is None else external_roots
        if len(raw) > 32768:
            raise ValueError("oversized roots")

        def unique_fields(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate mapping field")
                result[key] = value
            return result

        entries = json.loads(raw, object_pairs_hook=unique_fields)
        if not isinstance(entries, list) or len(entries) > 32:
            raise ValueError("invalid roots")
        mappings = []
        prefixes = [canonical(library_prefix.rstrip("/"))]
        roots = [str(Path(lib_dir).resolve(strict=True))]
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"prefix", "root"}:
                raise ValueError("invalid mapping")
            prefix = canonical(entry["prefix"])
            root = canonical(entry["root"])
            resolved = str(Path(root).resolve(strict=True))
            if not Path(resolved).is_dir():
                raise ValueError("not a directory")
            if any(overlaps(prefix, old) for old in prefixes):
                raise ValueError("overlapping prefixes")
            if any(overlaps(resolved, old) for old in roots):
                raise ValueError("overlapping roots")
            prefixes.append(prefix)
            roots.append(resolved)
            mappings.append((prefix + "/", root, resolved))
        return mappings
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        raise MetadataCleanupError("invalid_external_reference_mapping") from exc


def _metadata_references(connection, lib_dir, *, library_prefix=None, external_roots=None):
    from urllib.parse import urlsplit

    referenced = set()
    prefix = (
        config.JELLYFIN_METADATA_LIBRARY_PREFIX if library_prefix is None else library_prefix
    ).rstrip("/") + "/"
    if prefix == "/" or not prefix.startswith("/") or ".." in prefix.split("/"):
        raise MetadataCleanupError("reference_mapping_unconfigured")
    external = _metadata_external_roots(
        lib_dir, prefix, **({"external_roots": external_roots} if external_roots is not None else {})
    )
    for (path,) in connection.execute("SELECT Path FROM BaseItemImageInfos"):
        if not isinstance(path, str) or not path or chr(0) in path:
            raise MetadataCleanupError("invalid_reference_path")
        # Remote image URLs cannot reference files in this local directory.
        # Other local path categories have no implicit mapping: stop rather
        # than silently omit a possibly relevant reference.
        if urlsplit(path).scheme in ("http", "https"):
            continue
        if path.startswith(prefix):
            path = os.path.join(lib_dir, path[len(prefix) :])
        elif not path.startswith(lib_dir + os.sep):
            from pathlib import Path

            matched = False
            for external_prefix, root, resolved_root in external:
                if not path.startswith(external_prefix):
                    continue
                relative = path[len(external_prefix) :]
                if ".." in relative.split("/") or not relative or chr(0) in relative:
                    raise MetadataCleanupError("invalid_reference_path")
                try:
                    resolved = str((Path(root) / relative).resolve(strict=False))
                except (OSError, RuntimeError, ValueError) as exc:
                    raise MetadataCleanupError("external_reference_unresolved") from exc
                if not resolved.startswith(resolved_root + os.sep):
                    raise MetadataCleanupError("external_reference_escape")
                if resolved == os.path.realpath(lib_dir) or resolved.startswith(
                    os.path.realpath(lib_dir) + os.sep
                ):
                    raise MetadataCleanupError("external_reference_escape")
                try:
                    info = os.stat(resolved)
                except FileNotFoundError:
                    # A proven external namespace may contain stale image rows.
                    # Missing external files cannot reference this library.
                    info = None
                except OSError as exc:
                    raise MetadataCleanupError("external_reference_unresolved") from exc
                if info is not None and not stat.S_ISREG(info.st_mode):
                    raise MetadataCleanupError("external_reference_unresolved")
                matched = True
                break
            if matched:
                continue
            raise MetadataCleanupError("unmapped_reference_path")
        path = os.path.normpath(path)
        if not path.startswith(lib_dir + os.sep):
            raise MetadataCleanupError("invalid_reference_path")
        referenced.add(path)
    return referenced


@maintenance
def prune_jellyfin2_orphan_metadata(dry_run=False, verbose=True, strict=False):
    """Delete only unreferenced metadata after a complete, fail-closed preflight."""
    if not config.JELLYFIN_METADATA_LIBRARY_DIR or not config.JELLYFIN_METADATA_LIBRARY_PREFIX:
        if strict:
            raise MetadataCleanupError("metadata_cleanup_unconfigured")
        return 0, 0
    database = JF_DB
    lib_dir = os.path.abspath(config.JELLYFIN_METADATA_LIBRARY_DIR)
    try:
        identities = {}
        original = os.stat(database)
        candidates = _plan_orphan_metadata(lib_dir, identities=identities)
    except OSError as exc:
        if strict:
            raise MetadataCleanupError("source_missing") from exc
        return 0, 0
    except MetadataCleanupError as exc:
        if strict:
            raise
        print(f"[cleanup] 孤儿图片清理未执行: {exc}", flush=True)
        return 0, 0

    removed_files = 0
    removed_bytes = 0
    try:
        from urllib.parse import quote

        with closing(
            sqlite3.connect("file:" + quote(str(database), safe="/") + "?mode=ro", uri=True, timeout=2)
        ) as con:
            version = con.execute("PRAGMA data_version").fetchone()[0]
            referenced = _metadata_references(con, lib_dir)
            if len(referenced) < 100:
                raise MetadataCleanupError("reference_sample_too_small", references=len(referenced))
            for path, size in candidates:
                # The library lease excludes our own mutations; this second check
                # also protects against an item added after the first inventory.
                if path in referenced:
                    continue
                current = os.lstat(path)
                if (os.path.realpath(path) != path or not stat.S_ISREG(current.st_mode)
                        or _file_identity(current) != identities[path]):
                    raise MetadataCleanupError("file_changed_during_cleanup", removed=removed_files)
                if (not os.path.samestat(original, os.stat(database))
                        or con.execute("PRAGMA data_version").fetchone()[0] != version):
                    raise MetadataCleanupError("references_unavailable", removed=removed_files, changed=1)
                if not dry_run:
                    os.remove(path)
                removed_files += 1
                if not dry_run:
                    removed_bytes += size
    except MetadataCleanupError as exc:
        if strict:
            raise
        print(f"[cleanup] 孤儿图片清理未完成: {exc}", flush=True)
        return removed_files, removed_bytes
    except (OSError, sqlite3.Error) as exc:
        error = MetadataCleanupError(
            "file_removal_failed", removed=removed_files, errno=getattr(exc, "errno", None) or 0
        )
        if strict:
            raise error from exc
        print(f"[cleanup] 孤儿图片清理未完成: {error}", flush=True)
        return removed_files, removed_bytes
    if verbose and (removed_files > 0 or dry_run):
        mb = round(removed_bytes / (1024 * 1024), 2)
        print(
            f"[cleanup] Jellyfin2 孤儿元数据清理: {'(预演) ' if dry_run else ''}"
            f"移除文件 {removed_files} 个 ({mb} MB)",
            flush=True,
        )
    return removed_files, removed_bytes
