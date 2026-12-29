"""Durable bounded task queue and independent, fixed-command task execution."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import re
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from quark_vod.infrastructure.config import automation_settings as settings, config
from quark_vod.infrastructure.storage import job_store, private
from quark_vod.application.automation import automation_events as events

STATE_FILE = 'automation-runs.json'
MAX_RUNS = 32
MAX_QUEUE = 16
MAX_ACTIVE = 2
OPERATION_TASK = 'workbench_operation'
DAILY_TASK = 'daily_update_and_prune'
RETIRED = {'auto_sync'}
FINAL = {'complete','partial','failed','busy','timeout','interrupted','dry_run','cancelled','unknown'}
_TERMINATE_GRACE = 3


def now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _state(directory):
    value = job_store.read_json(directory, STATE_FILE)
    if value is None:
        return {'version':1, 'runs':[], 'slots':{}, 'worker':{}}
    if (type(value) is not dict or set(value) != {'version','runs','slots','worker'}
            or type(value["version"]) is not int or value['version'] != 1 or type(value['runs']) is not list
            or len(value['runs']) > MAX_RUNS or type(value['slots']) is not dict
            or set(value['slots']) - set(settings.TASKS) or type(value['worker']) is not dict):
        raise job_store.AutomationError('automation_state_invalid')
    identifiers = set()
    for row in value['runs']:
        if (type(row) is not dict or type(row.get("task")) is not str or type(row.get("status")) is not str
                or row.get('task') not in {*settings.TASKS, OPERATION_TASK}
                or row.get('status') not in FINAL | {'queued','running'}
                or type(row.get('id')) is not str or len(row['id']) != 32
                or row['id'] in identifiers or any(c not in '0123456789abcdef' for c in row['id'])):
            raise job_store.AutomationError('automation_state_invalid')
        identifiers.add(row['id'])
    return value


def _save(directory, state):
    # Only discard completed history; pending/running jobs are never evicted.
    evicted = []
    while len(state['runs']) > MAX_RUNS:
        index = next((i for i,r in enumerate(state['runs']) if r['status'] in FINAL), None)
        if index is None:
            raise job_store.AutomationError('automation_queue_full', 409)
        old = state['runs'].pop(index)
        evicted.append(old['id'])
    job_store.write_json(directory, STATE_FILE, state)
    # Clean sidecars only after the state commit succeeded. Cleanup failure must
    # not make callers delete a new payload whose queued row is now durable.
    for identifier in evicted:
        for name in (events.filename(identifier), _payload_name(identifier)):
            try: private.remove(directory, name, missing_ok=True)
            except OSError: pass


def _scope_label(scope):
    if scope == {'kind': 'global'}:
        return '全库'
    if not isinstance(scope, dict):
        return '全局任务'
    key = scope.get('work_key', '')
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_:-]{1,160}', key):
        return '范围待核验'
    parts = ['已登记作品']
    for field, label in (('season', '季'), ('episode', '集')):
        value = scope.get(field)
        if type(value) is int and 0 <= value <= 99999:
            parts.append('第 ' + str(value) + ' ' + label)
    return ' · '.join(parts)


def _work_titles():
    """Resolve display names once per response, using only the read-only mapping."""
    from quark_vod.application.library import workbench_library as library
    titles = {}
    try:
        for item in library.work_groups():
            key = library.work_key(item)
            title, _ = library.split_title(item['title'])
            # A malformed title must never turn a display summary into a path,
            # URL or credential channel. No browser-supplied scope is resolved.
            clean = events.clean(title)
            if (isinstance(clean, str) and clean.strip() and '[redacted' not in clean
                    and '/' not in clean and '\\' not in clean):
                titles[key] = clean.strip()[:120]
    except (library.WorkbenchError, OSError, ValueError, TypeError):
        return {}
    return titles


def _public_run(row, work_titles=None):
    """Attach presentation-only fields without changing persisted run records."""
    result = dict(row)
    result.pop('resume_of', None)
    if row.get('task') == OPERATION_TASK:
        from quark_vod.application.library.workbench_operations import all_specs
        operation = row.get('operation_id', '')
        spec = all_specs().get(operation, {})
        result['operation_title'] = spec.get('title') or (
            operation if isinstance(operation, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', operation)
            else '作品维护操作'
        )
        key = row.get('work_key')
        scope = {'kind': 'global'} if key == '__global__' else {'work_key': key}
        # Old schema-3 rows retain selected season/episode in this bounded label.
        # Extract only numeric scope fields, never reuse its free-form prefix.
        old_label = row.get('scope_label', '')
        if key != '__global__' and isinstance(old_label, str):
            for field, unit in (('season', '季'), ('episode', '集')):
                match = re.search(r'(?:^| · )第 (\d{1,5}) ' + unit + r'(?: · |$)', old_label)
                if match:
                    scope[field] = int(match[1])
        summary = _scope_label(scope)
        if isinstance(key, str) and re.fullmatch(r'[0-9a-f]{32}', key):
            titles = _work_titles() if work_titles is None else work_titles
            if key in titles:
                summary = summary.replace('已登记作品', titles[key], 1)
        result['scope_summary'] = summary
        result['scope_label'] = summary
    else:
        task = row.get('task')
        result['operation_title'] = settings.TASKS.get(task, ('计划任务',))[0]
        result['scope_summary'] = '全局任务'
        result['scope_label'] = '全局任务'
    return result


def runs():
    with job_store.locked() as directory:
        value = _state(directory)
    titles = _work_titles()
    return {'runs': [_public_run(row, titles) for row in reversed(value['runs'])],
            'worker': value['worker'], 'max_active': MAX_ACTIVE}


def _enqueue(state, task, config, source, dry_run, slot='', manual_run=False):
    if task not in settings.TASKS:
        raise job_store.AutomationError('automation_unknown_task', 404)
    if task in RETIRED:
        raise job_store.AutomationError('automation_task_retired', 409)
    if not config['tasks'][task]['enabled'] and not manual_run:
        raise job_store.AutomationError('automation_task_disabled', 409)
    if any(r['task'] == task and r['status'] in {'queued','running'} for r in state['runs']):
        raise job_store.AutomationError('automation_task_busy', 409)
    if sum(r['status'] == 'queued' for r in state['runs']) >= MAX_QUEUE:
        raise job_store.AutomationError('automation_queue_full', 409)
    row = {'id':uuid.uuid4().hex, 'task':task, 'status':'queued', 'source':source, 'manual_run':manual_run,
           'dry_run':dry_run, 'queued_at':now(), 'started_at':None, 'finished_at':None,
           'exit_code':None, 'error':None,
           'settings_revision':config['revision'], 'timeout_seconds':config['tasks'][task]['timeout_seconds']}
    state['runs'].append(row)
    if slot:
        state['slots'][task] = slot
    return row


def enqueue(task, revision, dry_run=True, manual_run=False):
    if not private.revision_valid(revision) or type(dry_run) is not bool or type(manual_run) is not bool:
        settings.invalid()
    with job_store.locked() as directory:
        config = settings.load_locked(directory)
        if revision != config['revision']:
            raise job_store.AutomationError('automation_revision_conflict', 409)
        state = _state(directory)
        row = _enqueue(state, task, config, 'manual', dry_run, manual_run=manual_run)
        _save(directory, state)
        return {'run_id':row['id'], 'status':'queued', 'dry_run':dry_run}


def _payload_name(run_id):
    events.filename(run_id)
    return 'automation-payload-'+run_id+'.json'


def _operation_spec(operation_id):
    if type(operation_id) is not str or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}',operation_id):
        raise job_store.AutomationError('automation_unknown_operation',404)
    from quark_vod.application.library.workbench_operations import operation_spec
    from quark_vod.application.library.workbench_library import WorkbenchError
    try: spec = operation_spec(operation_id)
    except WorkbenchError as exc:
        raise job_store.AutomationError(exc.code,exc.status) from None
    if type(spec) is not dict or type(spec.get('cancellable')) is not bool:
        raise job_store.AutomationError('automation_operation_invalid')
    timeout = spec.get('timeout_seconds',300)
    if type(timeout) is not int or not 10 <= timeout <= 21600:
        raise job_store.AutomationError('automation_operation_invalid')
    return {**spec,'timeout_seconds':timeout}


def enqueue_operation(operation_id, scope, parameters, revision, *, preview_id='', idempotency_key='', dry_run=False):
    spec = _operation_spec(operation_id)
    global_scope = type(scope) is dict and scope == {'kind':'global'} and 'global' in spec.get('scopes',[])
    work_scope = (type(scope) is dict and not set(scope)-{'work_key','season','episode'}
                  and type(scope.get('work_key')) is str and re.fullmatch(r'[A-Za-z0-9_:-]{1,160}',scope['work_key'])
                  and all(type(scope[k]) is int and 0 <= scope[k] <= 99999 for k in ('season','episode') if k in scope)
                  and 'global' not in spec.get('scopes',[]))
    if (not private.revision_valid(revision) or type(dry_run) is not bool
            or not (global_scope or work_scope)
            or type(parameters) is not dict or type(preview_id) is not str
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',preview_id)
            or type(idempotency_key) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}',idempotency_key)):
        settings.invalid()
    try:
        raw = json.dumps([operation_id,scope,parameters,revision,preview_id,dry_run],sort_keys=True,allow_nan=False)
        if len(raw.encode()) > settings.MAX_BYTES: settings.invalid()
    except (TypeError,ValueError,RecursionError):
        settings.invalid()
    digest = hashlib.sha256(raw.encode()).hexdigest()
    key = hashlib.sha256(idempotency_key.encode()).hexdigest()
    with job_store.locked() as directory:
        config = settings.load_locked(directory)
        state = _state(directory)
        previous = next((r for r in state['runs'] if r.get('idempotency_hash') == key),None)
        if previous:
            if previous.get('request_hash') != digest:
                raise job_store.AutomationError('automation_idempotency_conflict',409)
            return {'run_id':previous['id'],'status':previous['status'],'dry_run':previous['dry_run']}
        if config['revision'] != revision:
            raise job_store.AutomationError('automation_revision_conflict',409)
        if any(r['status'] in {'queued','running'} and r.get('task') == OPERATION_TASK
               and (global_scope or r.get('work_key') == '__global__' or r.get('work_key') == scope['work_key']) for r in state['runs']):
            raise job_store.AutomationError('automation_task_busy',409)
        if sum(r['status']=='queued' for r in state['runs']) >= MAX_QUEUE:
            raise job_store.AutomationError('automation_queue_full',409)
        row = {'id':uuid.uuid4().hex,'task':OPERATION_TASK,'operation_id':operation_id,
               'work_key':('__global__' if global_scope else scope['work_key']),
               'scope_label':_scope_label(scope),'status':'queued','source':'manual','manual_run':True,
               'dry_run':dry_run,'queued_at':now(),'started_at':None,'finished_at':None,
               'exit_code':None,'error':None,'settings_revision':revision,
               'timeout_seconds':spec['timeout_seconds'],'cancellable':spec['cancellable'],
               'preview_id':preview_id,'idempotency_hash':key,'request_hash':digest}
        payload = {'operation_id':operation_id,'scope':scope,'parameters':parameters,'config':config}
        if any(item["id"] == row["id"] for item in state["runs"]):
            raise job_store.AutomationError("automation_state_invalid")
        job_store.write_json(directory, _payload_name(row["id"]), payload, create_only=True)
        state['runs'].append(row)
        try:
            _save(directory, state)
        except Exception:
            # A failed directory fsync can follow a successful rename. Only
            # discard the new payload if a trusted reread disproves publication.
            try:
                current = _state(directory)
                if all(item['id'] != row['id'] for item in current['runs']):
                    private.remove(directory, _payload_name(row['id']))
            except (job_store.AutomationError, OSError):
                pass
            raise
        return {'run_id':row['id'],'status':'queued','dry_run':dry_run}


def _find(state, run_id):
    events.filename(run_id)
    row = next((r for r in state['runs'] if r['id'] == run_id),None)
    if row is None: raise job_store.AutomationError('automation_unknown_run',404)
    return row


def run_detail(run_id):
    with job_store.locked() as directory:
        original = _find(_state(directory), run_id)
        telemetry = events.read(directory, run_id)
    row = _public_run(original)
    result = next((event.get('result') for event in reversed(telemetry['events']) if 'result' in event), None)
    return {'run': row, 'result': result,
            'progress': next((event.get('progress') for event in reversed(telemetry['events']) if 'progress' in event), None),
            'cancellable': row['status'] == 'queued' or (row['status'] == 'running' and bool(row.get('cancellable'))),
            'cancel_requested': row.get('cancel_requested', False), 'events': telemetry['events'],
            'next_cursor': telemetry['next_cursor'], 'truncated': telemetry['truncated']}


def run_events(run_id, after=0):
    with job_store.locked() as directory:
        _find(_state(directory),run_id)
        return events.read(directory,run_id,after)


def cancel(run_id):
    with job_store.locked() as directory:
        state = _state(directory)
        row = _find(state,run_id)
        if row['status'] == 'queued':
            row.update(status='cancelled',finished_at=now(),cancel_requested=True)
        elif row['status'] == 'running':
            if row['task'] != OPERATION_TASK or not row.get('cancellable'):
                raise job_store.AutomationError('automation_cancel_unsafe',409)
            row['cancel_requested'] = True
        _save(directory,state)
        return {'run_id':run_id,'status':row['status'],'cancel_requested':row.get('cancel_requested',False)}


def _accept_event(run_id, event):
    with job_store.locked() as directory:
        row = _find(_state(directory),run_id)
        if row['status'] == 'running': events.append(directory,run_id,event)


def due(expression, stamp):
    minute, hour, dom, month, dow = settings.cron_fields(expression)
    cron_dow = (stamp.weekday() + 1) % 7
    fields = expression.split()
    dom_match, dow_match = stamp.day in dom, cron_dow in dow or (cron_dow == 0 and 7 in dow)
    # Standard cron OR semantics when both date fields are restricted.
    date_match = ((dom_match or dow_match) if not fields[2].startswith('*') and not fields[4].startswith('*')
                  else dom_match and dow_match)
    return stamp.minute in minute and stamp.hour in hour and stamp.month in month and date_match


def tick(stamp=None, dry_run=True):
    if type(dry_run) is not bool:
        settings.invalid()
    with job_store.locked() as directory:
        config = settings.load_locked(directory)
        if not config['enabled']:
            return {'queued':[], 'scheduler_enabled':False}
        stamp = stamp or datetime.now(ZoneInfo(config['timezone']))
        if stamp.tzinfo is None:
            raise job_store.AutomationError('automation_timezone_required', 400)
        stamp = stamp.astimezone(ZoneInfo(config['timezone']))
        slot = stamp.strftime('%Y-%m-%dT%H:%M')
        state = _state(directory)
        queued = []
        for task, spec in config['tasks'].items():
            if (task in RETIRED or not spec['enabled'] or state['slots'].get(task) == slot
                    or not any(due(expression, stamp) for expression in spec['schedules'])):
                continue
            try:
                row = _enqueue(state, task, config, 'schedule', dry_run, slot)
                queued.append(row['id'])
            except job_store.AutomationError as exc:
                if exc.code not in {'automation_task_busy','automation_queue_full'}:
                    raise
        _save(directory, state)
        return {'queued':queued, 'scheduler_enabled':True}


def _finish(run_id, status, exit_code=None, error=None, output_bytes=0):
    with job_store.locked() as directory:
        if error is None and status not in ('complete','dry_run','cancelled'):
            telemetry = events.read(directory,run_id)['events']
            reported = next((event['error_code'] for event in reversed(telemetry)
                          if isinstance(event.get('error_code'),str)
                          and re.fullmatch(r'[a-z][a-z0-9_]{0,79}',event['error_code'])),None)
            error = reported
        state = _state(directory)
        for row in state['runs']:
            if row['id'] == run_id:
                row.update(status=status, finished_at=now(), exit_code=exit_code, error=error,
                           output_bytes=output_bytes)
                events.append(directory,run_id,{'stage':'finished','status':status,'error':error})
                break
        _save(directory, state)


def execution_context():
    with open('/proc/sys/kernel/random/boot_id') as stream:
        boot = stream.read().strip()
    return {'execution_boot_id':boot,'execution_namespace':os.readlink('/proc/self/ns/pid')}


def _group_writers(pgid):
    writers = []
    with os.scandir('/proc') as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                with open(entry.path+'/stat') as stream:
                    text = stream.read()
                fields = text[text.rfind(')')+2:].split()
                if fields[0] != 'Z' and int(fields[2]) == pgid:
                    writers.append(int(entry.name))
            except (FileNotFoundError,ProcessLookupError):
                continue
            except PermissionError:
                raise job_store.AutomationError('automation_recovery_uncertain') from None
    return writers


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def _stop_group(pgid):
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + _TERMINATE_GRACE
    while _group_alive(pgid) and time.monotonic() < deadline:
        time.sleep(.05)
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 2
    while _group_writers(pgid):
        if time.monotonic() >= deadline:
            raise job_store.AutomationError('automation_processes_survived')
        time.sleep(.02)


def _stop(process):
    # The original parent may already have exited while grandchildren still write.
    _stop_group(process.pid)
    process.wait(timeout=5)


def _identity(pid):
    try:
        with open(f'/proc/{pid}/stat') as stream:
            text = stream.read()
        fields = text[text.rfind(')')+2:].split()
        return None if fields[0] == 'Z' else fields[19]
    except (OSError, ValueError, IndexError):
        return None


def _owned_processes(row):
    pgid = row.get('child_pid')
    if not pgid:
        # Launch gate prevents all business work until this field has been committed.
        return []
    current = _identity(pgid)
    if current is not None and current != row.get('child_identity'):
        raise job_store.AutomationError('automation_recovery_uncertain')
    result = []
    with os.scandir('/proc') as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                with open(entry.path+'/stat') as stream:
                    text = stream.read()
                fields = text[text.rfind(')')+2:].split()
                if fields[0] != 'Z' and int(fields[2]) == pgid:
                    if int(fields[3]) != pgid:
                        raise job_store.AutomationError('automation_recovery_uncertain')
                    result.append(int(entry.name))
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                raise job_store.AutomationError('automation_recovery_uncertain') from None
    return result


def recover(terminate=False):
    if type(terminate) is not bool:
        settings.invalid()
    recovered, pending = [], []
    # Serialize with claims and completions so no new owner can replace this record.
    with job_store.locked() as directory:
        state = _state(directory)
        for row in state['runs']:
            if row['status'] != 'running':
                continue
            context = execution_context()
            if not row.get('execution_boot_id') or not row.get('execution_namespace'):
                raise job_store.AutomationError('automation_recovery_uncertain')
            if row['execution_boot_id'] != context['execution_boot_id']:
                row.update(status='interrupted',finished_at=now(),error='previous_boot')
                recovered.append(row['id'])
                continue
            if row['execution_namespace'] != context['execution_namespace']:
                raise job_store.AutomationError('automation_recovery_namespace_mismatch',409)
            owner = row.get('owner_pid')
            if owner and _identity(owner) == row.get('owner_identity'):
                continue
            processes = _owned_processes(row)
            if processes and terminate:
                groups = {os.getpgid(pid) for pid in processes if _identity(pid) is not None}
                for group in groups:
                    # start_new_session creates a dedicated group whose ID is saved at launch.
                    if group != row.get('child_pid'):
                        raise job_store.AutomationError('automation_recovery_uncertain')
                    _stop_group(group)
                processes = _owned_processes(row)
            if processes:
                row['error'] = 'recovery_required'
                pending.append(row['id'])
            else:
                row.update(status='interrupted',finished_at=now(),error='execution_owner_lost')
                recovered.append(row['id'])
        _save(directory,state)
    return {'recovered':recovered, 'pending':pending}


def _daily_resume_window(config, slot, stamp):
    """Keep the original scheduled minute, even after a long outage or a config change."""
    spec = config['tasks'][DAILY_TASK]
    if not config['enabled'] or not spec['enabled'] or not 5 <= stamp.hour < 23:
        return False
    try:
        planned = datetime.strptime(slot, '%Y-%m-%dT%H:%M').replace(tzinfo=stamp.tzinfo)
    except (TypeError, ValueError):
        return False
    return (planned.date() == stamp.date()
            and 0 <= stamp.timestamp() - planned.timestamp() < spec['timeout_seconds']
            and any(due(expr, planned) for expr in spec['schedules']))


def _resume_interrupted_daily(stamp=None):
    """Claim at most one restart for the latest real scheduled daily run."""
    with job_store.locked() as directory:
        config = settings.load_locked(directory)
        if not config['enabled'] or not config['tasks'][DAILY_TASK]['enabled']:
            return
        zone = ZoneInfo(config['timezone'])
        stamp = stamp.astimezone(zone) if stamp else datetime.now(zone)
        state = _state(directory)
        for row in reversed(state['runs']):
            if row['task'] != DAILY_TASK:
                continue
            if row['status'] in ('complete', 'queued', 'running'):
                return
            if row.get('source') != 'schedule':
                continue
            if (row['status'] != 'interrupted' or row.get('dry_run') is not False
                    or row.get('error') not in ('worker_stopped', 'execution_owner_lost')
                    or row.get('resume_of')):
                return
            try:
                queued = datetime.fromisoformat(row['queued_at'])
                if queued.tzinfo is None:
                    return
                queued = queued.astimezone(zone)
            except (KeyError, ValueError, TypeError, OverflowError):
                return
            # tick persists the scheduled minute. Older rows without a slot
            # must themselves have been queued at a configured cron minute.
            slot = state['slots'].get(DAILY_TASK, queued.strftime('%Y-%m-%dT%H:%M'))
            if queued.date() != stamp.date() or not _daily_resume_window(config, slot, stamp):
                return
            report = job_store.read_daily_report(directory)
            if (report.get('run_id') == row['id'] and report.get('status') == 'complete'
                    and not report.get('prune_only')):
                # The child committed its final report before the worker lost ownership.
                return
            try:
                resumed = _enqueue(state, DAILY_TASK, config, 'schedule', False, slot)
            except job_store.AutomationError as exc:
                if exc.code in ('automation_task_busy', 'automation_queue_full'):
                    return
                raise
            # The new row and the original slot are persisted in a single save.
            resumed['resume_of'] = row['id']
            _save(directory, state)
            return resumed['id']


def run_next(stop_event=None, run_id=None):
    with job_store.locked() as directory:
        state = _state(directory)
        if sum(r['status'] == 'running' for r in state['runs']) >= MAX_ACTIVE:
            return None
        row = next((r for r in state['runs'] if r['status'] == 'queued' and (run_id is None or r['id'] == run_id)), None)
        if row is None:
            return None
        config = settings.load_locked(directory)
        if row['task'] == OPERATION_TASK:
            payload = job_store.read_json(directory,_payload_name(row['id']))
            if type(payload) is not dict:
                raise job_store.AutomationError('automation_payload_missing')
            config = payload['config']
        # Changes to task enablement apply before execution; never run disabled queued work.
        if row['task'] in RETIRED or (row['task'] != OPERATION_TASK and not row.get('manual_run') and not config['tasks'][row['task']]['enabled']):
            row.update(status='interrupted', finished_at=now(), error='task_disabled')
            _save(directory, state)
            return dict(row)
        if (row['task'] == DAILY_TASK and row.get('resume_of')
                and not _daily_resume_window(config, state['slots'].get(DAILY_TASK),
                                             datetime.now(ZoneInfo(config['timezone'])))):
            row.update(status='interrupted', finished_at=now(), error='resume_window_closed')
            _save(directory, state)
            return dict(row)
        row.update(**execution_context())
        row.update(status='running', started_at=now(), owner_pid=os.getpid(),
                   owner_identity=_identity(os.getpid()), settings_revision=config['revision'],
                   timeout_seconds=(row['timeout_seconds'] if row['task'] == OPERATION_TASK else config['tasks'][row['task']]['timeout_seconds']))
        _save(directory, state)
        events.append(directory,row['id'],{'stage':'starting','status':'running'})
        row = dict(row)
    if row['dry_run']:
        _finish(row['id'], 'dry_run')
        return {**row, 'status':'dry_run'}
    process = None
    try:
        from quark_vod.infrastructure.config.workbench_settings import execution_snapshot
        web_snapshot = execution_snapshot()
        # Fixed module and allowlisted task only: no caller-provided commands, paths or arguments.
        process = subprocess.Popen(
            [sys.executable, '-m', ('quark_vod.workers.scheduler.workbench_child' if row['task'] == OPERATION_TASK else 'quark_vod.workers.scheduler.automation_child'), row['task']],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, 'VOD_AUTOMATION_RUN_ID':row['id'],
                 'VOD_WORKBENCH_SETTINGS_SNAPSHOT':json.dumps(web_snapshot),
                 'VOD_AUTOMATION_AI_SNAPSHOT':__import__('json').dumps(config['ai']),
                 'VOD_AUTOMATION_SETTINGS_REVISION':str(config['revision']),
                 'TZ':config['timezone'],
                 'VOD_AUTOMATION_TIMEOUT_SECONDS':str(row['timeout_seconds'])})
        with job_store.locked() as directory:
            state = _state(directory)
            for current in state['runs']:
                if current['id'] == row['id']:
                    current.update(child_pid=process.pid,child_identity=_identity(process.pid))
                    break
            _save(directory,state)
        size = [0]
        def drain():
            # Bounded lines: discard all unframed stdout, including oversized lines.
            pending = b''
            oversized = False
            while True:
                chunk = process.stdout.read1(8192)
                if not chunk: break
                size[0] = min(size[0]+len(chunk),2**53-1)
                for part in chunk.splitlines(keepends=True):
                    if not oversized:
                        pending += part
                        if len(pending) > events.MAX_LINE:
                            pending = b''
                            oversized = True
                    if part.endswith(b'\n'):
                        if not oversized and pending.startswith(events.PREFIX):
                            try:
                                event = settings.parse_request(pending[len(events.PREFIX):])
                                _accept_event(row['id'],event)
                            except (job_store.AutomationError,ValueError): pass
                        pending = b''
                        oversized = False
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        deadline = time.monotonic() + row['timeout_seconds']
        status = error = None
        while process.poll() is None:
            if stop_event is not None and stop_event.is_set():
                status, error = 'interrupted', 'worker_stopped'
                _stop(process)
                break
            if time.monotonic() >= deadline:
                status, error = 'timeout', 'task_timeout'
                _stop(process)
                break
            time.sleep(.1)
        if status is None and _group_alive(process.pid):
            status, error = 'failed', 'task_descendants_left_running'
        if row['task'] != OPERATION_TASK or _group_alive(process.pid):
            _stop_group(process.pid)
        reader.join(timeout=2)
        process.stdout.close()
        code = process.returncode
        status = status or ('unknown' if code == 77 and row['task'] == OPERATION_TASK else 'cancelled' if code == 76 and row['task'] == OPERATION_TASK else 'complete' if code == 0 else 'busy' if code == 75 else 'partial' if code == 1 else 'failed')
        _finish(row['id'], status, code, error, size[0])
        return {**row, 'status':status, 'exit_code':code}
    except Exception:
        if process is not None:
            try:
                _stop(process)
            except Exception:
                # A surviving writer is never released for a duplicate run.
                with job_store.locked() as directory:
                    state = _state(directory)
                    for current in state['runs']:
                        if current['id'] == row['id']:
                            current['error'] = 'recovery_required'
                    _save(directory,state)
                return {**row,'status':'running','error':'recovery_required'}
        _finish(row['id'], 'failed', error='task_execution_failed')
        return {**row, 'status':'failed'}


@contextmanager
def worker_lock():
    try:
        with private.locked(config.DATA_DIR, "automation-worker.lock", timeout=0):
            yield
    except private.LockBusy:
        raise job_store.AutomationError('automation_worker_busy', 409) from None
    except OSError:
        raise job_store.AutomationError() from None


def _heartbeat(status):
    with job_store.locked() as directory:
        state = _state(directory)
        state['worker'] = {'status':status, 'pid':os.getpid(), 'updated_at':now()}
        _save(directory, state)


def worker(*, stop_event=None, dry_run=True, poll_seconds=1):
    """Single scheduler owner; executor runs separately so long jobs do not block scheduling."""
    if type(dry_run) is not bool or not .1 <= poll_seconds <= 60:
        settings.invalid()
    stop_event = stop_event or threading.Event()
    with worker_lock():
        # A prior worker owning this queue has exited. In-flight writes must be recovered
        # by each job's existing intent/checkpoint logic, never automatically duplicated.
        recover()
        if not dry_run:
            _resume_interrupted_daily()

        def execute_queue():
            while not stop_event.is_set():
                try:
                    if run_next(stop_event) is None:
                        stop_event.wait(poll_seconds)
                except job_store.AutomationError:
                    stop_event.wait(poll_seconds)
        executors = [threading.Thread(target=execute_queue, name=f'automation-executor-{index}', daemon=True)
                     for index in range(MAX_ACTIVE)]
        for executor in executors:
            executor.start()
        try:
            while not stop_event.is_set():
                tick(dry_run=dry_run)
                _heartbeat('running')
                stop_event.wait(poll_seconds)
        finally:
            stop_event.set()
            for executor in executors:
                executor.join(timeout=_TERMINATE_GRACE + 8)
            _heartbeat('stopped')


def cli_main(argv=None):
    """Task CLI used by quark-vod jobs; execution is dry-run unless --execute."""
    import argparse
    import json
    parser = argparse.ArgumentParser(prog='quark-vod jobs')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('list')
    sub.add_parser('status')
    recovery = sub.add_parser('recover')
    recovery.add_argument('--terminate',action='store_true')
    run = sub.add_parser('run')
    run.add_argument('task', choices=list(settings.TASKS))
    run.add_argument('--execute', action='store_true')
    tick_parser = sub.add_parser('tick')
    tick_parser.add_argument('--execute', action='store_true')
    worker_parser = sub.add_parser('worker')
    worker_parser.add_argument('--execute', action='store_true')
    worker_parser.add_argument('--once', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'list':
            result = {'jobs':settings.catalog(), 'settings':settings.get_settings()}
        elif args.command == 'status':
            result = runs()
        elif args.command == 'recover':
            result = recover(args.terminate)
        elif args.command == 'run':
            result = enqueue(args.task,settings.get_settings()['revision'],not args.execute)
            result = run_next(run_id=result['run_id']) or result
        elif args.command == 'tick':
            result = tick(dry_run=not args.execute)
        elif args.once:
            with worker_lock():
                tick(dry_run=not args.execute)
                result = run_next()
            result = result or {'status':'idle'}
        else:
            event = threading.Event()
            previous = {}
            for signum in (signal.SIGTERM,signal.SIGINT):
                previous[signum] = signal.signal(signum,lambda *_:event.set())
            try:
                worker(stop_event=event,dry_run=not args.execute)
            finally:
                for signum,handler in previous.items():
                    signal.signal(signum,handler)
            result = {'status':'stopped'}
        print(json.dumps(result,ensure_ascii=False))
        if isinstance(result,dict) and result.get('status') in {'failed','partial','timeout','interrupted'}:
            return 1
        if isinstance(result,dict) and result.get('status') == 'busy':
            return 75
        return 0
    except job_store.AutomationError as exc:
        print(json.dumps({'error':exc.code},ensure_ascii=False))
        return 75 if exc.code.endswith('_busy') else 1
