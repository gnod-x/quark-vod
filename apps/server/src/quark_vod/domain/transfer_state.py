"""What a persisted transfer proves, independent of transport and storage."""

from dataclasses import dataclass, field
from posixpath import splitext

from quark_vod.domain.identity import Work, normalize, protection_key

VIDEO_EXTS = frozenset({".mp4", ".mkv", ".ts", ".m2ts", ".avi", ".mov", ".flv", ".wmv"})


class TransferConflict(Exception):
    """The observed registration or its prerequisites no longer hold."""


def persisted_drive_id(row):
    """Only the historic empty database field denotes the original Quark drive."""
    try:
        value = row["pan_type"]
    except (KeyError, IndexError, TypeError):
        value = None
    return "quark" if value is None or value == "" else str(value)


def has_save_intent(status, started, target, task_id, fid):
    """Same decision for SQLite projections and in-memory records."""
    return bool(
        status == "saving"
        or started is not None
        or target
        or task_id
        or (status not in {"done", "cleaned"} and fid)
    )


def pending_save(record):
    """A completed object's standalone fid is evidence, not an outstanding write."""
    if not record:
        return False
    row = dict(record)
    return has_save_intent(
        row.get("status"), row.get("save_started_at"), row.get("save_target"),
        row.get("save_task_id"), row.get("save_file_fid"),
    )


def incomplete_save(record):
    """A save trace without a start time cannot be safely replayed."""
    if not pending_save(record):
        return False
    started = dict(record).get("save_started_at")
    return type(started) is not int or started <= 0


def require_work(work: Work, row):
    """A fixed transfer ID is never authority to mutate another slot."""
    if (row["cat"], row["title"], row["season"], row["episode"], row["variant"]) != (
            *work.args, work.variant):
        raise ValueError("transfer id does not match the requested work")


def require_predecessor(work: Work, row):
    """A verified legacy mapping may supply a missing year, never change a known one."""
    core, year = protection_key(row["title"])
    requested, requested_year = protection_key(work.title)
    if (normalize(row["cat"]) != work.cat or core != requested
            or (year and requested_year and year != requested_year)
            or (row["season"], row["episode"], row["variant"]) != (
                work.season, work.episode, work.variant)):
        raise TransferConflict("旧记录与候选作品、季集或版本不符")


def require_searchable(row):
    if (row["status"] not in {"pending", "searching", "failed", "cleaned"}
            or row["remote_path"] or pending_save(row)):
        raise TransferConflict("已有保存对象或未决提交，停止重新选片")


def require_intent(row):
    if (not pending_save(row) or incomplete_save(row) or not row["save_target"]
            or row["remote_path"] or row["status"] == "cleaned"):
        raise TransferConflict("保存意图不完整，停止写回")


def require_saved(row):
    if not row["remote_path"] or pending_save(row):
        raise TransferConflict("未确认的目标不能发布或退役")


def unresolved(row):
    return row["status"] not in {"done", "cleaned"} or pending_save(row)


def valid_remote_id(value):
    return (type(value) in (str, int) and bool(str(value).strip()) and str(value) != "0"
            and str(value) == str(value).strip() and not any(ord(c) < 32 for c in str(value))
            and len(str(value)) <= 512 and (type(value) is str or value > 0))


def matches_target_name(original, actual):
    """A persisted destination ID may survive exactly one kind of format repair."""
    if original == actual:
        return True
    stem, ext = splitext(original)
    repaired, suffix = splitext(actual)
    return ext.lower() not in VIDEO_EXTS and stem == repaired and suffix.lower() in VIDEO_EXTS


@dataclass(frozen=True)
class TargetReadback:
    """Identity from the final directory enumeration, never from a submit reply."""

    path: str = field(repr=False)
    size: int
    fid: str = field(repr=False)

    def __post_init__(self):
        if (not self.path or not self.path.startswith("/") or any(
                part in {"", ".", ".."} for part in self.path[1:].split("/"))
                or not valid_remote_id(self.fid) or type(self.size) is not int or self.size <= 0):
            raise TransferConflict("缺少精确目标证据")

    def verify(self, row):
        if not pending_save(row):
            if row["status"] != "searching" or row["remote_path"]:
                raise TransferConflict("只能复用新选片时已核实的现有目标")
            return
        require_intent(row)
        parent, _, original = row["save_target"].rpartition("/")
        actual_parent, _, filename = self.path.rpartition("/")
        if (row["save_file_fid"] != self.fid or row["file_size"] != self.size
                or parent != actual_parent or not matches_target_name(original, filename)):
            raise TransferConflict("目标证据与原保存意图不符")


def can_verify_reset(row):
    """An empty listing cannot establish the terminal state of an unknown submission."""
    if not pending_save(row):
        return True
    return (not incomplete_save(row) and valid_remote_id(row["save_task_id"])
            and bool(row["save_target"]) and not row["remote_path"])
