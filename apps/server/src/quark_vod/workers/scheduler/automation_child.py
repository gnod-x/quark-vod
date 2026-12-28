"""Private launch gate: no job may write before its durable process identity is registered."""
import os
import sys
import time
from quark_vod.workers.scheduler import automation_runner as runner
from quark_vod.infrastructure.config import automation_settings as settings
from quark_vod.infrastructure.storage import job_store


def registered_run(task=None):
    """Read durable authorization, bound to this exact child and live owner."""
    run_id = os.environ.get('VOD_AUTOMATION_RUN_ID','')
    if len(run_id) != 32 or any(c not in '0123456789abcdef' for c in run_id):
        return None
    with job_store.locked() as directory:
        row = next((r for r in runner._state(directory)['runs'] if r['id'] == run_id),None)
    if not row or row['status'] != 'running' or (task is not None and row['task'] != task):
        return None
    if any(row.get(key) != value for key,value in runner.execution_context().items()):
        return None
    identity = runner._identity(os.getpid())
    owner = row.get('owner_pid')
    if (not identity or row.get('child_pid') != os.getpid() or row.get('child_identity') != identity
            or not owner or not row.get('owner_identity')
            or runner._identity(owner) != row['owner_identity']):
        return None
    return row


def launch_gate(task=None):
    run_id = os.environ.get('VOD_AUTOMATION_RUN_ID','')
    if len(run_id) != 32 or any(c not in '0123456789abcdef' for c in run_id):
        return 64
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if registered_run(task):
            return 0
        time.sleep(.02)
    return 74


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in settings.TASKS or sys.argv[1] in runner.RETIRED:
        return 64
    code = launch_gate(sys.argv[1])
    if code: return code
    os.execv(sys.executable,[sys.executable,'-m',
                            'quark_vod.integrations.hometheater.execute',sys.argv[1]])


if __name__ == '__main__':
    raise SystemExit(main())
