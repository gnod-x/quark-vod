"""Private, fixed-operation launch entry; inherits the durable PID launch gate."""
from contextlib import redirect_stdout, redirect_stderr
import json
import os
import sys
from quark_vod.workers.scheduler import automation_runner as runner
from quark_vod.infrastructure.storage import job_store
from quark_vod.application.automation import automation_events as events
from quark_vod.workers.scheduler.automation_child import launch_gate
from quark_vod.infrastructure.database.coordination import Busy
from quark_vod.application.library.workbench_library import WorkbenchError


def _load_night():
    """Load only after the child has validated the stage under the maintenance lease."""
    from quark_vod.workers.automation import ai_night_worker
    return ai_night_worker


def main():
    if len(sys.argv) != 2 or sys.argv[1] != runner.OPERATION_TASK:
        return 64
    code = launch_gate()
    if code: return code
    run_id = os.environ['VOD_AUTOMATION_RUN_ID']
    with job_store.locked() as directory:
        payload = job_store.read_json(directory,runner._payload_name(run_id))
    if type(payload) is not dict: return 74
    runner._operation_spec(payload['operation_id'])
    def emit(event):
        raw = events.PREFIX + json.dumps(events.compact(event),ensure_ascii=False,allow_nan=False).encode() + b'\n'
        if len(raw) <= events.MAX_LINE:
            os.write(1,raw)
    def cancelled():
        with job_store.locked() as directory:
            row = runner._find(runner._state(directory),run_id)
            return bool(row.get('cancel_requested'))
    try:
        from quark_vod.application.library.workbench_operations import execute_operation
        # Third-party libraries may print URLs or exceptions; only emit uses fd 1.
        with open(os.devnull,'w') as sink, redirect_stdout(sink), redirect_stderr(sink):
            emit({'stage':'starting','message':'operation_started'})
            result = execute_operation(payload['operation_id'],payload['scope'],payload['parameters'],
                                       emit=emit, cancelled=cancelled, load_night=_load_night)
            if type(result) is not dict or result.get('status') not in {'complete','partial','busy','failed','unknown','cancelled'}:
                emit({'stage':'failed','error':'operation_result_unconfirmed'})
                return 2
            emit({'stage':'finished','result':result})
            if result.get('status') == 'cancelled' or result.get('cancelled') is True:
                return 76
            return {'partial':1,'busy':75,'failed':2,'unknown':77}.get(result.get('status'),0)
    except Busy:
        emit({'stage':'busy','error':'operation_protected_or_busy'})
        return 75
    except WorkbenchError as exc:
        emit({'stage':'failed','error':exc.code})
        return 1
    except Exception:
        emit({'stage':'failed','error':'operation_execution_failed'})
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
