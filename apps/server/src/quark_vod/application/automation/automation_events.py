"""Bounded structured task telemetry; raw child output is never persisted."""
import json
import math
import os
import re
from quark_vod.infrastructure.config import automation_settings as settings
from quark_vod.infrastructure.storage import job_store
PREFIX = b'QV_EVENT_1 '
MAX_EVENTS = 96
MAX_LINE = 8192
SAFE_KEYS = {'status','stage','message','count','total','completed','skipped','failed','changed','progress','result','error','error_code','operation_id','cancelled','warnings','items','work_key','title','revision','available','enabled','reason','checks','name','ok','released_bytes','remaining','truncated'}
def clean(value, depth=0):
    # Result -> stages -> stage -> reasons -> reason -> scalar.
    if depth > 6: return None
    if value is None or type(value) is bool: return value
    if type(value) is int: return value if abs(value) < 2**53 else None
    if type(value) is float: return value if math.isfinite(value) and abs(value) < 2**53 else None
    if type(value) is str:
        value = re.sub(r'https?://[^\s<>"\x27]+', '[redacted-url]', value, flags=re.I)
        value = re.sub(r'(?i)(bearer\s+|(?:token|key|cookie|password|secret|authorization)\s*[:=]\s*)[^\s,;]+', '[redacted]', value)
        value = re.sub(r'(?<![\w])/(?:[^\s/]+/)*[^\s,;]*', '[redacted-path]', value)
        value = re.sub(r'[A-Za-z0-9_+/=-]{32,}', '[redacted-value]', value)
        return ''.join(c for c in value if ord(c) >= 32)[:240]
    if type(value) is list: return [clean(v,depth+1) for v in value[:12]]
    if type(value) is dict:
        result = {k:clean(v,depth+1) for k,v in value.items() if k in SAFE_KEYS}
        if any(type(v) is list and len(v)>12 for k,v in value.items() if k in SAFE_KEYS): result['truncated']=True
        return result
    return None

def compact(value):
    value=clean(value)
    if type(value) is not dict:return {}
    if len(json.dumps(value,ensure_ascii=False).encode())<=4000:return value
    result=value.get('result')
    if type(result) is dict:
        result={k:v for k,v in result.items() if type(v) in (bool,int,float) or k=='status'}
        result.update(message='structured_report_truncated',truncated=True)
    else:result={'message':'structured_report_truncated','truncated':True}
    return {'stage':value.get('stage','report'),'result':result,'truncated':True}


def emit(event):
    """Write one bounded, credential-free event from an allowlisted child task."""
    value = compact(event)
    raw = PREFIX + json.dumps(value, ensure_ascii=False, allow_nan=False,
                              separators=(',', ':')).encode('utf-8') + b'\n'
    if len(raw) <= MAX_LINE:
        os.write(1, raw)

def filename(run_id):
    if type(run_id) is not str or not re.fullmatch('[0-9a-f]{32}',run_id):
        raise job_store.AutomationError('automation_unknown_run',404)
    return 'automation-events-'+run_id+'.json'

def _load(directory, name):
    value = job_store.read_json(directory, name)
    if value is None:
        return {"next": 0, "events": [], "truncated": False}
    if (type(value) is not dict or set(value) != {"next", "events", "truncated"}
            or type(value["next"]) is not int or not 0 <= value["next"] < 2**53
            or type(value["events"]) is not list or len(value["events"]) > MAX_EVENTS
            or type(value["truncated"]) is not bool):
        raise job_store.AutomationError("automation_state_invalid")
    start = value["next"] - len(value["events"])
    if start < 0 or any(
        type(event) is not dict or type(event.get("cursor")) is not int or event["cursor"] != index
        for index, event in enumerate(value["events"], start)
    ):
        raise job_store.AutomationError("automation_state_invalid")
    return value


def append(directory, run_id, event):
    if type(event) is not dict: return
    event = compact(event)
    if not event or len(json.dumps(event,ensure_ascii=False).encode()) > 4096: return
    name = filename(run_id)
    value = _load(directory, name)
    if value["next"] >= 2**53 - 1:
        raise job_store.AutomationError("automation_state_invalid")
    event = {**event,'cursor':value['next']}
    value['next'] += 1
    value['events'].append(event)
    while len(value['events']) > MAX_EVENTS or len(json.dumps(value,ensure_ascii=False).encode()) > 48000:
        value['events'].pop(0)
        value['truncated'] = True
    job_store.write_json(directory,name,value)

def read(directory, run_id, after=0):
    if type(after) is not int or not 0 <= after < 2**53: settings.invalid()
    value = _load(directory, filename(run_id))
    return {'events':[e for e in value['events'] if e['cursor'] >= after], 'next_cursor':value['next'],
            'truncated':bool(value['truncated'] and value['events'] and after < value['events'][0]['cursor'])}
