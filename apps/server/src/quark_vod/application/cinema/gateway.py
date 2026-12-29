"""Authenticated calls to the configured playback API from host jobs."""

import json
import urllib.parse
import urllib.request

from quark_vod.infrastructure.http import api_http
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db

from .catalog import _options


def _api_base():
    host = config.HOST
    if host in {"0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    value = config._value("VOD_API_BASE", f"http://{host}:{config.PORT}").rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid VOD_API_BASE")
    try:
        parsed.port
    except ValueError:
        raise ValueError("invalid VOD_API_BASE") from None
    return value


VOD_API = _api_base()


def _queue_preheat(cat, folder, season, episode, *, variant=""):
    params = urllib.parse.urlencode(
        {
            "cat": cat,
            "t": folder,
            "s": season,
            "e": episode,
            **({"variant": variant} if variant else {}),
        }
    )
    token = config.get_admin_token()
    if not token:
        raise ValueError("点播服务管理凭证尚未配置")
    request = urllib.request.Request(
        VOD_API + "/preheat?" + params, headers={"Authorization": "Bearer " + token}
    )
    with api_http.urlopen(request, timeout=12) as response:
        if response.status not in (200, 202):
            raise ValueError("点播服务暂时无法接收转存")


def _core_resolve(selected, replace=False, reason="corrupted", apply_season=False):
    work = selected["work"]
    candidate = selected["candidate"]
    if not candidate:
        raise ValueError("请选择新片源")
    payload = {
        "cat": work["item"]["cat"],
        "title": work["folder"],
        "season": work["season"],
        "episode": work["episode"],
        "share_url": candidate.share_url,
        "share_title": candidate.name[:256],
        "reason": reason,
        "selected_fid": selected.get("selected_fid", ""),
        **_options(work),
    }
    if replace:
        payload["apply_season"] = bool(apply_season)
        if selected.get("expected_saved_id") is not None:
            payload["expected_saved_id"] = selected["expected_saved_id"]
    selection = selected.get("selection")
    if selection:
        from quark_vod.engine.matching.selection_snapshot import issue

        # A generic share can already have a verified file from /inspect.
        # Keep it when replacing instead of falling back to a fresh best pick.
        if not payload["selected_fid"]:
            payload["selected_fid"] = (selected.get("inspection") or {}).get("fid", "")
        payload["selection_ref"] = issue(selection, payload, replacing=replace)
    token = config.get_admin_token()
    if not token:
        raise ValueError("点播管理凭证未配置")
    req = urllib.request.Request(
        VOD_API + "/api/admin/" + ("replace" if replace else "resolve"),
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    try:
        with api_http.urlopen(req, timeout=config.TRANSFER_TIMEOUT + 20) as response:
            data = json.loads(response.read(65536))
        if not data.get("ok"):
            raise ValueError("新片源保存或读取尚未就绪")
        return data
    except urllib.error.HTTPError as exc:
        try:
            response = json.loads(exc.read(65536))
            error = response.get("error", "点播请求失败")
        except Exception:
            error = "点播请求失败，请稍后重试"
        else:
            from quark_vod.engine.matching.selection_snapshot import MESSAGES, SelectionError

            reason_code = response.get("reason_code")
            if isinstance(reason_code, str) and reason_code in MESSAGES:
                raise SelectionError(reason_code) from None
        raise ValueError(error) from None


def replace_source(
    cat, title, season, episode, candidate, reason="quality_upgrade", *, variant="", selected_fid="", selection=None,
    expected_saved_id=None,
):
    selected = {
        "work": {
            "item": {"cat": cat},
            "folder": title,
            "season": season,
            "episode": episode,
            "variant": db.validate_variant(variant),
        },
        "candidate": candidate,
        "selected_fid": selected_fid,
        "selection": selection,
        "expected_saved_id": expected_saved_id,
    }
    return _core_resolve(selected, replace=True, reason=reason)
