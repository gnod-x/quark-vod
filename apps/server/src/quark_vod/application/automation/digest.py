"""Read the daily checkpoint and hand a bounded summary to the notifier."""

import json

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import job_store, private


def send(notify):
    with private.directory(config.DATA_DIR) as directory:
        report = job_store.read_daily_report(directory) if directory is not None else {}
    text = json.dumps(report or {"status": "no_report"}, ensure_ascii=False)
    return notify("daily_digest", "影院调度日报", text[:1500])
