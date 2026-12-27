"""Bounded private receipts, independent of the in-memory executor."""

import hashlib
import json
import time

_RECEIPT_MESSAGES = {
    "ready": "文件已保存，播放入口已激活",
    "preserved": "已保留原播放入口，本次未重新验源",
    "failed": "上次点播未完成，请到转存记录核对结果",
    "submitted": "正在核对已提交的预热任务",
    "queued": "任务尚未完成，请到转存记录核对结果",
}


def _job_receipt(ident, job=None):
    """Persist only non-sensitive task identity and status, never candidates or raw errors."""
    from quark_vod.infrastructure.config import automation_settings as settings
    from quark_vod.engine.matching.selection_snapshot import MESSAGES

    if not ident:
        return None
    receipt_key = hashlib.sha256(ident.encode()).hexdigest()
    now = int(time.time())
    with settings.locked() as directory:
        document = settings.read_json(directory, "cinema-jobs.json")
        if document is None:
            document = {}
        if not isinstance(document, dict):
            raise settings.AutomationError()
        jobs = {
            k: v
            for k, v in document.items()
            if isinstance(v, dict)
            and type(v.get("updated_at")) is int
            and v["updated_at"] > now - 86400
        }
        if job is None:
            saved = jobs.get(receipt_key)
            if not saved:
                return None
            key = tuple(saved["key"])
            state = saved["stage"]
            if state == "queued":
                state = "failed"
            return {
                **saved,
                "key": key,
                "id": ident,
                "stage": state,
                "recovered": True,
                "message": MESSAGES.get(saved.get("reason_code"), _RECEIPT_MESSAGES[state]),
                "work": {"folder": key[1], "item": {"cat": key[0], "id": saved.get("tmdb_id")}},
            }
        item = (job.get("work") or {}).get("item") or {}
        state = job["stage"]
        if state not in _RECEIPT_MESSAGES:
            state = "queued"
        jobs.pop(receipt_key, None)
        jobs[receipt_key] = {
            "key": list(job["key"]),
            "variant": job.get("variant", ""),
            "stage": state,
            **({"reason_code": job["reason_code"]} if job.get("reason_code") in MESSAGES else {}),
            "tmdb_id": item.get("id") if type(item.get("id")) is int else None,
            "refresh_ok": bool(job.get("refresh_ok")),
            "refresh_attempted": bool(job.get("refresh_attempted")),
            "refresh_retry_after": int(job.get("refresh_retry_after", 0)),
            "cleanup_pending": bool(job.get("cleanup_pending")),
            "updated_at": now,
        }
        while len(jobs) > 128 or len(json.dumps(jobs, ensure_ascii=False).encode()) > 60000:
            if len(jobs) == 1:
                raise settings.AutomationError("automation_file_too_large")
            del jobs[next(iter(jobs))]
        settings.write_json(directory, "cinema-jobs.json", jobs)
    return True
