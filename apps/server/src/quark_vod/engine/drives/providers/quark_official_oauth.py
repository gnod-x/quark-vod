"""Server-side browser OAuth flow for the official Quark Drive Skill."""

from __future__ import annotations

import secrets
import threading
import time
import uuid

from quark_vod.infrastructure.config import config, runtime_settings
from quark_vod.engine.drives.providers.quark_official import OfficialQuarkApi, OfficialQuarkError

SESSION_TTL = 10 * 60
_lock = threading.Lock()
_sessions: dict[str, dict] = {}
_start_generation = 0


def _purge(now=None):
    now = now or time.monotonic()
    for key, value in list(_sessions.items()):
        if value.get("expires", 0) <= now:
            _sessions.pop(key, None)


def status():
    with _lock:
        _purge()
        token = bool(getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", ""))
        return {
            "configured": token,
            "source": getattr(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "none"),
            "active": len(_sessions),
        }


def start():
    global _start_generation
    # The single configured account has one current browser authorization.
    # Reserve its generation before network I/O so a slow older start cannot
    # publish a session after a newer flow has already completed.
    with _lock:
        _start_generation += 1
        generation = _start_generation
        _sessions.clear()
    api = OfficialQuarkApi(getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "") or "bootstrap")
    client_device_id = getattr(config, "QUARK_OFFICIAL_DEVICE_ID", "") or str(uuid.uuid4())
    device_name = "Quark-VOD WebUI"
    agent_id = "quark-vod"
    work_dir = str(getattr(config, "DATA_DIR", ""))
    url, page_code, device_id = api.get_authorize_page_url(
        client_device_id=client_device_id, device_name=device_name,
        agent_id=agent_id, work_dir=work_dir,
    )
    session_id = secrets.token_urlsafe(24)
    with _lock:
        if generation != _start_generation:
            raise runtime_settings.RuntimeSettingsError("oauth_session_expired", 404)
        _purge()
        _sessions[session_id] = {
            "page_code": page_code,
            "url": url,
            "client_device_id": client_device_id,
            "device_name": device_name,
            "agent_id": agent_id,
            "work_dir": work_dir,
            "device_id": device_id,
            "expires": time.monotonic() + SESSION_TTL,
            "state": "waiting",
        }
    return {"session_id": session_id, "authorize_url": url, "expires_in": SESSION_TTL}


def poll(session_id):
    if not isinstance(session_id, str) or len(session_id) > 128:
        raise runtime_settings.RuntimeSettingsError("oauth_session_invalid", 400)
    with _lock:
        _purge()
        session = _sessions.get(session_id)
        if not session:
            raise runtime_settings.RuntimeSettingsError("oauth_session_expired", 404)
        if session.get("state") == "checking":
            raise runtime_settings.RuntimeSettingsError("oauth_poll_in_progress", 409)
        page_code = session["page_code"]
        session["state"] = "checking"
    try:
        api = OfficialQuarkApi(getattr(config, "QUARK_OFFICIAL_ACCESS_TOKEN", "") or "bootstrap")
        auth_code = api.get_authorization_code(page_code)
        if not auth_code:
            with _lock:
                _purge()
                if _sessions.get(session_id) is not session:
                    raise runtime_settings.RuntimeSettingsError("oauth_session_expired", 404)
                session["state"] = "waiting"
            return {"state": "waiting", "expires_in": max(0, int(session["expires"] - time.monotonic()))}
        credentials = api.exchange_authorization_code(
            auth_code, client_device_id=session["client_device_id"],
            device_name=session["device_name"], agent_id=session["agent_id"],
            work_dir=session["work_dir"],
        )
        if not credentials.get("device_id"):
            credentials["device_id"] = session.get("device_id", "")
        # Cancellation and credential persistence share this lock. Once the
        # network exchange finishes, a cancelled/expired session cannot commit
        # over credentials from a newer authorization flow.
        with _lock:
            _purge()
            if _sessions.get(session_id) is not session:
                raise runtime_settings.RuntimeSettingsError("oauth_session_expired", 404)
            runtime_settings.save_official_oauth(**credentials)
            _sessions.pop(session_id, None)
    except OfficialQuarkError as exc:
        with _lock:
            _purge()
            if _sessions.get(session_id) is not session:
                raise runtime_settings.RuntimeSettingsError("oauth_session_expired", 404) from None
            if str(exc) == "授权尚未完成":
                session["state"] = "waiting"
            else:
                _sessions.pop(session_id, None)
        # Pending authorization is a normal poll result; the client maps it to waiting.
        if str(exc) == "授权尚未完成":
            return {"state": "waiting", "expires_in": max(0, int(session["expires"] - time.monotonic()))}
        raise runtime_settings.RuntimeSettingsError("oauth_failed", 502) from None
    except Exception:
        # A code exchange or persistence may have partially completed. Discard
        # this session so retrying cannot repeat that exchange indefinitely.
        with _lock:
            if _sessions.get(session_id) is session:
                _sessions.pop(session_id, None)
        raise
    return {"state": "complete", "configured": True}


def cancel(session_id):
    if not isinstance(session_id, str) or len(session_id) > 128:
        raise runtime_settings.RuntimeSettingsError("oauth_session_invalid", 400)
    with _lock:
        _sessions.pop(session_id, None)
    return {"ok": True}
