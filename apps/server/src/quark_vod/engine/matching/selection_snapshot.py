"""Short-lived, private hand-off for a server-inspected source selection.

An explicit selection must agree with any pending write. Ordinary playback
can still reconcile the persisted target after the original preview expires.
"""
from dataclasses import replace
import json
from pathlib import Path
import secrets
import time

from quark_vod.infrastructure.config import config, runtime_settings as private
from quark_vod.engine.matching import source_bindings
from quark_vod.engine.matching.identity import Work, normalize, split_title
from quark_vod.engine.matching.source_identity import PARSER_VERSION, REASONS, fingerprint
from quark_vod.engine.transfer.transfer_runtime import TransferFailed

_LIMIT = 1024 * 1024
_TTL = 300
_NAME = "selection-snapshots.json"

MESSAGES = {
    **{code: row[1] for code, row in REASONS.items()},
    "context_incomplete": "缺少核验所需的作品资料，请刷新片目后重试",
    "target_missing": "分享内没有匹配的正片或目标集",
    "inventory_incomplete": "未能完整核对分享，请重新查包",
    "selection_busy": "暂时无法保存选片记录，请稍后重试",
    "save_intent_unconfirmed": "原转存尚未确认，本次选择未保存。请先核对原任务，再使用换源。",
}


class SelectionError(TransferFailed):
    def __init__(self, code):
        self.code = code
        super().__init__(MESSAGES[code])


def _request(work, url, label, fid, operation):
    scope = source_bindings.share_scope(url)  # Includes account and active drive generation.
    return fingerprint([PARSER_VERSION, operation, work.key, scope, label[:256], str(fid)])


def capture(work, context, candidate, item):
    """Bind the original file and scope at preview time, before a later click."""
    if not item.get("fid"):
        raise SelectionError("selection_stale")
    identity = Work(work["item"]["cat"], work["folder"], work["season"], work["episode"],
                    work.get("variant", ""))
    return {
        "request": _request(identity, candidate.share_url, candidate.name, item["fid"], "preview"),
        "file": source_bindings.signature(item),
        "target": fingerprint([item["file_name"], item["size"]]),
        "tmdb_id": context.tmdb_id,
        "year": split_title(context.title)[1] or str(work["item"].get("year") or ""),
        "aliases": list(context.aliases[:80]),
        "episode_title": context.episode_title,
        "aired": context.aired,
    }


def _store(ref, *, new=None, claim=False):
    try:
        return _store_locked(ref, new=new, claim=claim)
    except (private.RuntimeSettingsError, OSError, UnicodeError, RecursionError):
        raise SelectionError("selection_busy") from None


def _store_locked(ref, *, new, claim):
    now = int(time.time())
    with private._locked(str(Path(config.DATA_DIR) / "source-selection")) as directory:
        raw = private._read_regular_bytes(directory, _NAME, _LIMIT)
        rows = {} if raw is private._MISSING else private.parse_json_bytes(raw, max_bytes=_LIMIT)
        if not isinstance(rows, dict) or any(
            not isinstance(row, dict) or type(row.get("expires")) is not int
            or type(row.get("tmdb_id")) is not int or not isinstance(row.get("aliases"), list)
            or any(not isinstance(value, str) for value in row["aliases"])
            or any(not isinstance(row.get(k), str)
                   for k in ("year", "episode_title", "aired", "request", "file"))
            for row in rows.values()
        ):
            raise SelectionError("selection_stale")
        rows = {key: row for key, row in rows.items() if now < row["expires"] <= now + _TTL}
        key = fingerprint(ref)
        if new is not None:
            if len(rows) >= 64 or len(json.dumps(new, ensure_ascii=False).encode()) > 16384:
                raise SelectionError("selection_busy")
            rows[key] = dict(new, expires=now + _TTL)
        elif key not in rows:
            raise SelectionError("selection_stale")
        elif not claim:
            return rows[key]
        else:
            claimed = rows.pop(key)
        data = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if len(data) > _LIMIT:
            raise SelectionError("selection_busy")
        private._write_atomic(directory, _NAME, data)
        return claimed if new is None else ref


def issue(preview, payload, *, replacing=False):
    work = Work(payload["cat"], payload["title"], payload["season"], payload["episode"],
                payload.get("variant", ""))
    args = work, payload["share_url"], payload["share_title"], payload["selected_fid"]
    if preview["request"] != _request(*args, "preview"):
        raise SelectionError("selection_stale")
    operation = "replace" if replacing else "resolve"
    return _store(secrets.token_urlsafe(24), new=dict(preview, request=_request(*args, operation)))


def check_pending_target(preview, pending):
    """Compare the selected leaf to durable evidence without reopening the share."""
    leaf = (pending["save_target"] or "").rsplit("/", 1)[-1]
    if not leaf or preview.get("target") != fingerprint([leaf, pending["file_size"]]):
        raise SelectionError("save_intent_unconfirmed")


def verify(ref, work, context, url, label, fid, *, replacing=False, claim=True, pending=None):
    """Verify scope and exact current metadata. Never accept aliases from a client."""
    row = _store(ref, claim=claim)
    operation = "replace" if replacing else "resolve"
    if row.get("request") != _request(work, url, label, fid, operation):
        raise SelectionError("selection_stale")
    if pending is not None:
        check_pending_target(row, pending)
    if context.metadata_issue:
        raise SelectionError("metadata_conflict")
    if row["tmdb_id"] and not context.tmdb_id:
        raise SelectionError("context_incomplete")
    if row["tmdb_id"] != context.tmdb_id:
        raise SelectionError("metadata_conflict")
    year = split_title(context.title)[1]
    if row["year"] and row["year"] != year:
        raise SelectionError("metadata_conflict")
    for expected, current in (
        (normalize(row["episode_title"]), normalize(context.episode_title)),
        (source_bindings._date(row["aired"]), source_bindings._date(context.aired)),
    ):
        if expected and current and expected != current:
            raise SelectionError("metadata_conflict")
    if context.tmdb_id and year:
        # Reuse only the trusted server view bound to this work. Additional
        # aliases in a local NFO cannot silently widen the original selection.
        context = replace(context, aliases=tuple(row["aliases"]),
                          aired=row["aired"] or context.aired,
                          episode_title=row["episode_title"] or context.episode_title)
    return context, row["file"]


def check_target(files, fid, expected):
    matches = [item for item in files if str(item.get("fid", "")) == str(fid)]
    if len(matches) != 1 or source_bindings.signature(matches[0]) != expected:
        raise SelectionError("selection_stale")


def failed_selection(result):
    if result is None:
        return SelectionError("target_missing")
    if result.selection_code and result.selection_code in MESSAGES:
        return SelectionError(result.selection_code)
    if result.state == "incomplete":
        return SelectionError("inventory_incomplete")
    codes = {decision.code for decision in result.decisions.values()}
    if len(codes) == 1 and next(iter(codes)) in MESSAGES:
        return SelectionError(next(iter(codes)))
    if result.state == "needs_resolution":
        return SelectionError("identity")
    return SelectionError("target_missing")
