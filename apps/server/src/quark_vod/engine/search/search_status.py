"""Sanitized PanSou sidecar liveness and daily freshness status readers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import httpx

from quark_vod.infrastructure.config import config

FRESHNESS_STATUS_FILE = "search-freshness-status.json"
MAX_STATUS_BYTES = 64 * 1024
MAX_SIDECARS = 4

_IDENT_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_REASON_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")
_TIME_RE = re.compile(r"[0-9TZ:+. -]{10,40}")


def _nonneg_int(value, *, maximum: int = 100000) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, min(value, maximum))


def _safe_text(value, *, max_len: int = 64) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if (
        not text
        or len(text) > max_len
        or "://" in text
        or "/" in text
        or "\\" in text
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)
    ):
        return ""
    return text


def _safe_names(values, *, limit: int) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for item in values:
        if isinstance(item, str) and _IDENT_RE.fullmatch(item) and item not in out:
            out.append(item)
            if len(out) >= limit:
                break
    return out


def _parse_pansou_health(node, body: dict, *, reachable: bool) -> dict:
    plugins = _safe_names(body.get("plugins"), limit=64)
    channels = _safe_names(body.get("channels"), limit=64)
    liveness = body.get("liveness") if isinstance(body.get("liveness"), dict) else {}
    failing_rows = liveness.get("failing_plugins") if isinstance(liveness.get("failing_plugins"), list) else []
    failing_names = _safe_names(
        [row.get("name") for row in failing_rows if isinstance(row, dict)],
        limit=32,
    )

    plugin_total = _nonneg_int(liveness.get("plugin_total"), maximum=512) or _nonneg_int(body.get("plugin_count"), maximum=512) or len(plugins)
    failing_plugins = _nonneg_int(liveness.get("failing_plugin_count"), maximum=512) or len(failing_names)
    zero_yield_plugins = _nonneg_int(liveness.get("zero_yield_plugin_count"), maximum=512)
    degraded_plugins = _nonneg_int(liveness.get("degraded_plugin_count"), maximum=512)
    active_plugins = max(0, plugin_total - failing_plugins)

    channel_total = _nonneg_int(liveness.get("channel_total"), maximum=512) or _nonneg_int(body.get("channels_count"), maximum=512) or len(channels)
    failing_channels = _nonneg_int(liveness.get("failing_channel_count"), maximum=512)
    zero_yield_channels = _nonneg_int(liveness.get("zero_yield_channel_count"), maximum=512)
    ok_channels = max(0, channel_total - failing_channels - zero_yield_channels)

    tg = body.get("tg") if isinstance(body.get("tg"), dict) else {}
    status_word = "unreachable"
    if reachable:
        status_word = "ok" if failing_plugins == 0 and (plugin_total == 0 or active_plugins > 0) else "degraded"

    return {
        "node": node.id,
        "name": node.name,
        "provider": "pansou",
        "reachable": reachable,
        "status": status_word,
        "plugin_total": plugin_total,
        "active_plugins": active_plugins,
        "failing_plugins": failing_plugins,
        "zero_yield_plugins": zero_yield_plugins,
        "degraded_plugins": degraded_plugins,
        "plugins": plugins,
        "failing_names": failing_names,
        "channel_total": channel_total,
        "ok_channels": ok_channels,
        "zero_yield_channels": zero_yield_channels,
        "tg_reachable": bool(tg.get("reachable", False)),
    }


def sidecar_health(snapshot, *, timeout: float = 1.5) -> list[dict]:
    """Query enabled PanSou sidecar /api/health endpoints without leaking internal URLs."""
    pansou_nodes = [n for n in snapshot.enabled_nodes if n.provider == "pansou"][:MAX_SIDECARS]
    if not pansou_nodes:
        return []

    results: list[dict] = []
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=timeout) as client:
        for node in pansou_nodes:
            url = node.base.rstrip("/") + "/api/health"
            try:
                with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
                    if response.status_code != 200:
                        results.append(_parse_pansou_health(node, {}, reachable=False))
                        continue
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_STATUS_BYTES:
                            raise ValueError("sidecar health response too large")
                    body = json.loads(bytes(data).decode("utf-8", "replace"))
                    if not isinstance(body, dict):
                        raise ValueError("invalid sidecar health payload")
                    reachable = str(body.get("status", "")).lower() == "ok"
                    results.append(_parse_pansou_health(node, body, reachable=reachable))
            except Exception:
                results.append(_parse_pansou_health(node, {}, reachable=False))
    return results


def freshness_status() -> dict | None:
    """Read and sanitize the host search-freshness status JSON if present in DATA_DIR."""
    path = Path(config.DATA_DIR) / FRESHNESS_STATUS_FILE
    try:
        if os.path.islink(path) or not path.is_file():
            return None
        if path.stat().st_size > MAX_STATUS_BYTES:
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None

    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc.get("version") != 1:
        return None

    raw_status = str(doc.get("status", "")).strip().lower()
    sync_status = raw_status if raw_status in ("ok", "unchanged", "degraded", "probed") else "unknown"

    updated_at = str(doc.get("updated_at", "")).strip()
    if not _TIME_RE.fullmatch(updated_at):
        updated_at = ""

    raw_source = _safe_text(doc.get("source_file"), max_len=64)
    if ".." in raw_source:
        raw_source = ""

    raw_summary = doc.get("summary") if isinstance(doc.get("summary"), dict) else {}
    summary = {
        "probed_sites": _nonneg_int(raw_summary.get("probed_sites"), maximum=128),
        "alive_html_nodes": _nonneg_int(raw_summary.get("alive_html_nodes"), maximum=128),
        "failed_sites": _nonneg_int(raw_summary.get("failed_sites"), maximum=128),
        "preserved_on_failure": bool(raw_summary.get("preserved_on_failure", False)),
    }
    raw_config_error = str(doc.get("config_error", "")).strip().lower()
    config_error = raw_config_error if raw_config_error in {
        "invalid_path",
        "unreadable",
        "invalid_json",
        "unsupported_version",
        "invalid_schema",
        "lock_unavailable",
        "source_unreadable",
    } else ""

    sites: list[dict] = []
    raw_sites = doc.get("sites")
    if isinstance(raw_sites, list):
        for item in raw_sites[:32]:
            if not isinstance(item, dict):
                continue
            sid = _safe_text(item.get("id"), max_len=64)
            name = _safe_text(item.get("name"), max_len=100) or sid
            if not sid or not _IDENT_RE.fullmatch(sid):
                continue
            st = str(item.get("status", "")).strip().lower()
            if st not in ("alive", "dead"):
                st = "dead"
            reason = str(item.get("reason", "unknown")).strip().lower()
            if not _REASON_RE.fullmatch(reason):
                reason = "unknown"
            sites.append(
                {
                    "id": sid,
                    "name": name,
                    "status": st,
                    "latency_ms": _nonneg_int(item.get("latency_ms"), maximum=60000),
                    "redirected": bool(item.get("redirected", False)),
                    "detail_count": _nonneg_int(item.get("detail_count"), maximum=500),
                    "quark_links": _nonneg_int(item.get("quark_links"), maximum=500),
                    "reason": reason,
                }
            )

    raw_pansou = doc.get("pansou")
    pansou = None
    if isinstance(raw_pansou, dict):
        pansou = {
            "reachable": bool(raw_pansou.get("reachable", False)),
            "plugin_total": _nonneg_int(raw_pansou.get("plugin_total"), maximum=512),
            "active_plugins": _nonneg_int(raw_pansou.get("active_plugins"), maximum=512),
            "failing_plugins": _nonneg_int(raw_pansou.get("failing_plugins"), maximum=512),
            "zero_yield_plugins": _nonneg_int(raw_pansou.get("zero_yield_plugins"), maximum=512),
            "failing_names": _safe_names(raw_pansou.get("failing_names"), limit=32),
            "channel_total": _nonneg_int(raw_pansou.get("channel_total"), maximum=512),
            "ok_channels": _nonneg_int(raw_pansou.get("ok_channels"), maximum=512),
            "zero_yield_channels": _nonneg_int(raw_pansou.get("zero_yield_channels"), maximum=512),
            "tg_reachable": bool(raw_pansou.get("tg_reachable", False)),
        }

    return {
        "version": 1,
        "updated_at": updated_at,
        "updated_ts": _nonneg_int(doc.get("updated_ts"), maximum=10**12),
        "source_file": raw_source,
        "status": sync_status,
        "config_updated": bool(doc.get("config_updated", False)),
        "config_error": config_error,
        "summary": summary,
        "sites": sites,
        "pansou": pansou,
    }
