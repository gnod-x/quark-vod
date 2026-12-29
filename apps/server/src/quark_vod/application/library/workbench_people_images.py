"""Conservative People image cleanup using the shared complete reference auditor."""
import hashlib
import json
import os
from pathlib import Path
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.library import metadata_cleanup
from quark_vod.infrastructure.database.coordination import maintenance_window, file_lock
from quark_vod.application.library.workbench_library import WorkbenchError
from quark_vod.application.library.workbench_metadata import _connection, _scan_state, _snapshot, _unlink_frozen

SPECS = {"people_orphan_images": {
    "title": "清理未引用头像与人物元数据文件", "feature_id": "people",
    "scopes": ["global"], "cancellable": True, "timeout_seconds": 900,
    "requires_maintenance": True,
    "reason": "完整读取人物与图片引用；仅删已知且未被引用的人物文件，未知姓名保留",
}}


def _enabled():
    return config._value("VOD_WEB_PEOPLE_CLEANUP_ENABLED", "0") == "1"


def capability(operation_id):
    configured = bool(config._value("VOD_WORKBENCH_PEOPLE_IMAGES_DIR") and config._value("VOD_WORKBENCH_PEOPLE_IMAGES_PREFIX"))
    return {"status": "disabled" if not _enabled() else "unconfigured" if not configured else
            "available" if config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED else "disabled"}


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _mapping():
    directory = config._value("VOD_WORKBENCH_PEOPLE_IMAGES_DIR")
    prefix = config._value("VOD_WORKBENCH_PEOPLE_IMAGES_PREFIX")
    if not directory or not prefix:
        raise WorkbenchError("workbench_people_images_unconfigured", 409)
    root = Path(directory)
    if not root.is_absolute() or not root.is_dir() or str(root.resolve()) != directory or directory == "/" or any(p.is_symlink() for p in (root, *root.parents)):
        raise WorkbenchError("workbench_people_images_root_rejected", 409)
    if not config.JELLYFIN_METADATA_LIBRARY_DIR or not config.JELLYFIN_METADATA_LIBRARY_PREFIX:
        raise WorkbenchError("workbench_metadata_unconfigured", 409)
    try:
        mappings = metadata_cleanup._metadata_external_roots(config.JELLYFIN_METADATA_LIBRARY_DIR, config.JELLYFIN_METADATA_LIBRARY_PREFIX)
    except metadata_cleanup.MetadataCleanupError as exc:
        raise WorkbenchError("workbench_people_images_mapping_invalid", 409) from exc
    matching = [m for m in mappings if m[0].rstrip("/") == prefix and m[1] == directory and m[2] == directory]
    if len(matching) != 1:
        raise WorkbenchError("workbench_people_images_mapping_required", 409)
    others = [{"prefix": config.JELLYFIN_METADATA_LIBRARY_PREFIX.rstrip("/"), "root": config.JELLYFIN_METADATA_LIBRARY_DIR}]
    others.extend({"prefix": p.rstrip("/"), "root": r} for p, r, _ in mappings if p.rstrip("/") != prefix)
    return root, prefix, json.dumps(others, ensure_ascii=False)


def _references(root, prefix, mappings):
    con = _connection()
    try:
        con.execute("BEGIN")
        count = con.execute("SELECT COUNT(*) FROM Peoples").fetchone()[0]
        mapping_count = con.execute("SELECT COUNT(*) FROM PeopleBaseItemMap").fetchone()[0]
        if count > 200000 or mapping_count > 2000000:
            raise WorkbenchError("workbench_people_reference_limit", 409)
        unknown = con.execute("""SELECT 1 FROM PeopleBaseItemMap m LEFT JOIN Peoples p ON p.Id=m.PeopleId
                                 WHERE p.Id IS NULL OR p.Name IS NULL OR trim(p.Name)='' LIMIT 1""").fetchone()
        if unknown:
            raise WorkbenchError("workbench_people_references_unknown", 409)
        known = {row[0].strip().casefold() for row in con.execute("SELECT Name FROM Peoples") if isinstance(row[0], str) and row[0].strip()}
        active = {row[0].strip().casefold() for row in con.execute("SELECT DISTINCT p.Name FROM Peoples p JOIN PeopleBaseItemMap m ON m.PeopleId=p.Id") if isinstance(row[0], str) and row[0].strip()}
        if len(active) < 100:
            raise WorkbenchError("workbench_people_reference_sample_too_small", 409)
        refs = metadata_cleanup._metadata_references(con, str(root), library_prefix=prefix, external_roots=mappings)
        return refs, active, known
    except metadata_cleanup.MetadataCleanupError as exc:
        raise WorkbenchError("workbench_people_image_references_unknown", 409) from exc
    finally:
        con.close()


def _audit():
    root, prefix, mappings = _mapping()
    scan = _scan_state()
    refs, active, known = _references(root, prefix, mappings)
    try:
        plan = metadata_cleanup._plan_orphan_metadata(str(root), library_prefix=prefix, external_roots=mappings, database=config.JELLYFIN2_DB)
    except metadata_cleanup.MetadataCleanupError as exc:
        raise WorkbenchError("workbench_people_images_" + exc.code, 409) from exc
    candidates = {}
    retained = 0
    for name, _ in plan:
        relative = Path(name).relative_to(root)
        # Existing People layout is a letter/name directory. No substring match.
        if len(relative.parts) < 3 or relative.parts[1].casefold() in active or relative.parts[1].casefold() not in known or Path(name).suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp", ".nfo"):
            retained += 1
            continue
        candidates[name] = _snapshot(name, root)
    if len(candidates) > 500 or sum(info["identity"][2] for info in candidates.values()) > 1024**3:
        raise WorkbenchError("workbench_people_images_plan_limit", 409)
    return root, prefix, mappings, scan, refs, active, known, candidates, retained


def prepare(operation_id, scope, parameters, found):
    if parameters != {} or scope != {"kind": "global"}:
        raise WorkbenchError("workbench_invalid_parameters")
    if not _enabled():
        return {"snapshot": {}, "changes": [], "executable": False, "files_checked": 0,
                "warnings": ["VOD_WEB_PEOPLE_CLEANUP_ENABLED未开启；未扫描或修改头像目录"]}
    root, prefix, mappings, scan, refs, active, known, candidates, retained = _audit()
    snapshot = {"root": str(root), "prefix": prefix, "mappings": mappings, "scan": scan,
                "references": _hash(sorted(refs)), "names": _hash([sorted(active), sorted(known)]),
                "candidates": candidates}
    warnings = [f"保留{retained}个活跃、未知姓名或非白名单类型文件"] if retained else []
    if not (config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED):
        warnings.append("维护或Jellyfin保护开关关闭")
    return {"snapshot": snapshot, "files_checked": len(refs) + len(candidates),
            "changes": [{"file": str(Path(name).relative_to(root)), "kind": "orphan_people_image",
                         "action": "delete", "bytes": info["identity"][2]} for name, info in candidates.items()],
            "warnings": warnings, "executable": bool(candidates and config.VOD_MAINTENANCE_ENABLED and config.VOD_JELLYFIN_ENABLED)}


def _validate_state(snapshot):
    root, prefix, mappings = _mapping()
    if str(root) != snapshot["root"] or prefix != snapshot["prefix"] or mappings != snapshot["mappings"] or _scan_state() != snapshot["scan"]:
        raise WorkbenchError("workbench_people_images_changed", 409)
    refs, active, known = _references(root, prefix, mappings)
    if _hash(sorted(refs)) != snapshot["references"] or _hash([sorted(active), sorted(known)]) != snapshot["names"]:
        raise WorkbenchError("workbench_people_references_changed", 409)
    return root, refs


def validate(operation_id, scope, parameters, found, snapshot):
    if not _enabled() or not snapshot or scope != {"kind": "global"} or parameters != {}:
        raise WorkbenchError("workbench_people_images_disabled", 409)
    root, _ = _validate_state(snapshot)
    for name, expected in snapshot["candidates"].items():
        if _snapshot(name, root) != expected:
            raise WorkbenchError("workbench_people_images_changed", 409)


def execute(operation_id, scope, parameters, found, snapshot, *, emit, cancelled):
    removed = released = 0
    with maintenance_window(), file_lock("workbench:global"):
        validate(operation_id, scope, parameters, found, snapshot)
        for name, expected in snapshot["candidates"].items():
            if cancelled():
                return {"status": "cancelled", "changed": removed}
            try:
                root, refs = _validate_state(snapshot)
                if name in refs or _snapshot(name, root) != expected:
                    raise WorkbenchError("workbench_people_images_changed", 409)
                _unlink_frozen(name, root, expected)
            except (WorkbenchError, OSError):
                if removed:
                    return {"status": "partial", "changed": removed, "reason": "引用、扫描或文件状态变化，停止后续删除"}
                raise
            removed += 1
            released += expected["identity"][2]
            emit({"stage": "delete", "count": removed, "total": len(snapshot["candidates"]),
                  "message": "已删除一个冻结且再次核验无引用的人员文件"})
    return {"status": "complete", "changed": removed, "result": {"released_bytes": released}}
