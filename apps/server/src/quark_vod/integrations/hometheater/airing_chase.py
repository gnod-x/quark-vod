#!/usr/bin/env python3
"""Run one bounded chase and emit a result attributable to its run window."""

import datetime as dt
import json

from quark_vod.application.automation import automation_events
from quark_vod.infrastructure.database import db
from quark_vod.integrations.hometheater.vod_automation import airing_chase, chase_incomplete


def _emit_artwork(art):
    fields = {
        "count": "checked", "changed": "added", "failed": "errors",
        "warnings": "pending", "skipped": "skipped", "remaining": "remaining",
    }
    automation_events.emit({
        "stage": "episode_artwork",
        "status": art.get("status", "partial"),
        **{key: art.get(source, 0) for key, source in fields.items()},
        "message": "分集补图按季检查，新增数仅包含媒体库已确认的图片。",
    })


def main():
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        try:
            result = airing_chase()
            failed = chase_incomplete(result)
            status = 'partial' if failed else 'complete'
        finally:
            db.close()
    except Exception as exc:
        automation_events.emit({
            'stage': 'failed', 'status': 'failed',
            'error_code': 'airing_execution_failed',
            'message': '追更任务未完成，请核对任务配置与日历状态后重新运行。',
        })
        print(json.dumps({
            'task': 'airing_chase',
            'started_at': started_at,
            'finished_at': dt.datetime.now(dt.timezone.utc).isoformat(),
            'status': 'failed',
            'error_type': type(exc).__name__,
        }, ensure_ascii=False), flush=True)
        return 1

    if result.get('artwork') is not None:
        _emit_artwork(result['artwork'])
    for code, count in sorted((result.get('error_counts') or {}).items()):
        automation_events.emit({
            'stage': 'airing_item_failure',
            'status': 'partial',
            'error_code': code,
            'count': count,
            'message': '部分追更条目未完成；保留待处理状态并安排公平重试。',
        })

    automation_events.emit({
        'stage': 'result',
        'result': {
            'status': status,
            'count': result.get('checked', 0),
            'changed': result.get('added', 0),
            'failed': result.get('errors', 0),
        },
    })

    print(json.dumps({
        **result,
        'task': 'airing_chase',
        'started_at': started_at,
        'finished_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'status': status,
    }, ensure_ascii=False), flush=True)
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
