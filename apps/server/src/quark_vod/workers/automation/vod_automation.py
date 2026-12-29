#!/usr/bin/env python3
"""Command-line execution of bounded VOD automation tasks."""
import argparse
import json

from quark_vod.application.automation import automation_events, vod_automation
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.database.coordination import AUTOMATION_TASKS, file_lock


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('task', choices=AUTOMATION_TASKS)
    args = parser.parse_args()
    try:
        with file_lock('automation:' + args.task):
            if args.task == 'digest':
                result = vod_automation.daily_digest()
            else:
                actions = {
                    'staging': vod_automation.run_staging,
                    'ghosts': vod_automation.retire_ghosts,
                    'airing': vod_automation.airing_chase,
                    'upgrade': vod_automation.quality_upgrade,
                }
                result = actions[args.task]()
            if args.task == 'upgrade':
                automation_events.emit({'stage': 'result', 'result': {
                    'status': 'partial' if result.get('partial') else 'complete',
                    'count': result['checked'], 'changed': result['upgraded'],
                    'skipped': result['deferred'], 'failed': result.get('errors', 0)}})
            if result.get('errors') or result.get('partial'):
                vod_automation.notify('automation_partial', '影院调度未完成', args.task + ' 有条目未确认，将在下一轮重试。')
            print(json.dumps(result, ensure_ascii=False))
            return int(bool(result.get('errors') or result.get('partial')))
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
