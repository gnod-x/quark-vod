#!/usr/bin/env python3
"""Jellyfin skip rules through the Intro Skipper API; never writes online SQLite."""

from quark_vod.integrations.hometheater import paths
from quark_vod.infrastructure.config import config as host_config
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from quark_vod.infrastructure.config import config

BASE_DIR = paths.BASE_DIR
PRESETS_FILE = paths.SKIP_PRESETS_FILE
JELLYFIN_API_BASE = config.JELLYFIN2_API
SERVER = "jellyfin2"
CONTAINER_CHAPS_DIR = "/config/metadata/chapters"
ENABLE_CHAPTER_THUMBNAILS = False


def writes_enabled():
    """Plugin writes require a separately verified, explicit host opt-in."""
    return host_config._value("INTRO_SKIPPER_WRITE_ENABLED", "0") == "1"


def disabled_result():
    return {"status": "disabled", "reason": "INTRO_SKIPPER_WRITE_ENABLED is not 1",
            "tagged": 0, "total": 0, "server": SERVER}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _api(method, path, payload=None):
    if method.upper() not in {"GET", "HEAD"} and not writes_enabled():
        raise PermissionError("Intro Skipper writes are disabled")
    if SERVER != "jellyfin2" or JELLYFIN_API_BASE.rstrip("/") != config.JELLYFIN2_API.rstrip("/"):
        raise RuntimeError("skip integration requires the configured Jellyfin2 endpoint")
    key = config.get_jellyfin2_key()
    if not key:
        raise RuntimeError("Jellyfin skip integration has no credential")
    request = urllib.request.Request(JELLYFIN_API_BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method, headers={"Authorization": 'MediaBrowser Token="' + key + '"',
                                "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
            body = response.read(4 * 1024**2 + 1)
            if len(body) > 4 * 1024**2:
                raise ValueError("oversized Jellyfin API response")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        exc.close()
        raise


def episode_items(series_name=None, season=None):
    query = {"Recursive": "true", "IncludeItemTypes": "Episode",
             "Fields": "Path,RunTimeTicks,SeriesName", "Limit": 500, "StartIndex": 0}
    results = []
    while True:
        body = _api("GET", "/Items?" + urllib.parse.urlencode(query))
        rows = body.get("Items") if isinstance(body, dict) else None
        total = body.get("TotalRecordCount")
        if not isinstance(rows, list) or type(total) is not int:
            raise ValueError("incomplete Jellyfin episode inventory")
        results.extend(rows)
        query["StartIndex"] += len(rows)
        if query["StartIndex"] >= total:
            break
        if not rows or query["StartIndex"] > 20000:
            raise ValueError("episode inventory incomplete or budget exceeded")
    return [x for x in results if (series_name is None or x.get("SeriesName") == series_name)
            and (season is None or x.get("ParentIndexNumber") == season)]


def read_strm_url(strm_path):
    if not strm_path:
        return None
    roots = ((config.JELLYFIN_LIBRARY_ROOT.rstrip("/") + "/", config.CINEMA2_DIR),)
    for prefix, host_root in roots:
        if strm_path.startswith(prefix):
            strm_path = os.path.join(host_root, strm_path[len(prefix):])
            break
    path = Path(strm_path)
    if not any(path.resolve().is_relative_to(Path(root).resolve()) for _, root in roots):
        return None
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        return None
    url = path.read_text().strip()
    parsed = urllib.parse.urlsplit(url)
    allowed = urllib.parse.urlsplit(config.PENDING_BASE_URL)
    # ffprobe must never follow an arbitrary URL from a tampered STRM.
    if parsed.scheme not in {"http", "https"} or (parsed.scheme, parsed.hostname, parsed.port) != (allowed.scheme, allowed.hostname, allowed.port):
        return None
    if parsed.path not in {"/play", "/pending"}:
        return None
    return url


def probe_duration_fast(url):
    # Header-limited probe on the already configured playback entry point.
    probe = host_config._value("VOD_HOST_FFPROBE_BINARY", "ffprobe")
    result = subprocess.run([probe,
        "-v", "quiet", "-print_format", "json", "-show_format",
        "-probesize", "1048576", "-analyzeduration", "1048576", url],
        capture_output=True, timeout=15, check=False)
    try:
        duration = float(json.loads(result.stdout)["format"]["duration"])
        return duration if math.isfinite(duration) and duration > 0 else None
    except (ValueError, KeyError, TypeError):
        return None


def _segments(item_id):
    body = _api("GET", "/MediaSegments/" + urllib.parse.quote(str(item_id), safe=""))
    rows = body.get("Items") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise ValueError("invalid media-segment response")
    return rows


def write_episode_timestamps(item_id, op=None, ed=None, *, provider="Hometheater"):
    if not writes_enabled():
        raise PermissionError("Intro Skipper writes are disabled")
    existing = _segments(item_id)
    added = 0
    for kind, interval in (("Intro", op), ("Outro", ed)):
        if not interval:
            continue
        start, end = map(float, interval)
        if not all(math.isfinite(x) for x in (start, end)) or start < 0 or end <= start:
            raise ValueError("invalid skip interval")
        ticks = (round(start * 10000000), round(end * 10000000))
        same_type = [s for s in existing if s.get("Type") == kind]
        if any((s.get("StartTicks"), s.get("EndTicks")) == ticks for s in same_type):
            continue
        if same_type:
            raise RuntimeError("existing segment differs; edit it in Intro Skipper before replacing")
        # This endpoint belongs to Intro Skipper. Native Jellyfin MediaSegments is read-only.
        path = "/MediaSegmentsApi/" + urllib.parse.quote(str(item_id), safe="")
        path += "?" + urllib.parse.urlencode({"providerId": provider})
        _api("POST", path, {"ItemId": item_id, "Type": kind,
            "StartTicks": ticks[0], "EndTicks": ticks[1]})
        current = _segments(item_id)
        if not any(s.get("Type") == kind and (s.get("StartTicks"), s.get("EndTicks")) == ticks for s in current):
            raise RuntimeError("segment accepted but not yet projected; retry on next schedule")
        added += 1
    return added


def apply_series_rule(series_name, season=None, op_start=0.0, op_end=90.0, ed_duration=90.0,
                      ed_start=None, probe_duration=True, with_thumbnails=None):
    if not writes_enabled():
        return disabled_result()
    episodes = episode_items(series_name, season)
    tagged = 0
    for item in episodes:
        op = (op_start, op_end) if op_end > op_start else None
        ticks = item.get("RunTimeTicks")
        duration = float(ticks) / 10000000 if ticks else None
        if duration is None and ed_duration and probe_duration:
            url = read_strm_url(item.get("Path"))
            if url:
                duration = probe_duration_fast(url)
        ed = None
        if ed_start is not None and ed_duration:
            ed = (ed_start, ed_start + ed_duration)
        elif ed_duration and duration and duration > ed_duration:
            ed = (duration - ed_duration, duration)
        # Unknown duration never authorizes an invented 24/60-minute outro.
        write_episode_timestamps(item["Id"], op, ed, provider="HometheaterRules")
        tagged += 1
    return {"tagged": tagged, "total": len(episodes), "server": SERVER}


def load_presets():
    try:
        value = json.loads(Path(PRESETS_FILE).read_text())
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}


def save_presets(presets):
    if not isinstance(presets, dict):
        raise ValueError("presets must be an object")
    path = Path(PRESETS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + ".tmp")
    temp.write_text(json.dumps(presets, ensure_ascii=False, indent=2) + "\n")
    temp.replace(path)


def apply_all_presets():
    if not writes_enabled():
        return disabled_result()
    results = []
    for name, rule in load_presets().items():
        allowed = {k: v for k, v in rule.items() if k in
                   {"season", "op_start", "op_end", "ed_duration", "ed_start"}}
        results.append(apply_series_rule(name, **allowed))
    return results


def get_skip_status_json():
    try:
        items = episode_items()
        counts = {}
        deadline = time.monotonic() + 4
        checked = 0
        for item in items:
            if checked >= 100 or time.monotonic() >= deadline:
                break
            checked += 1
            key = (item.get("SeriesName") or "", item.get("ParentIndexNumber") or 0)
            row = counts.setdefault(key, {"name": key[0], "season": key[1], "total": 0, "tagged": 0})
            row["total"] += 1
            row["tagged"] += int(bool(_segments(item["Id"])))
        rows = list(counts.values())
        total = sum(x["total"] for x in rows)
        tagged = sum(x["tagged"] for x in rows)
        return {"code": 0, "msg": "ok", "data": rows, "total": total, "tagged": tagged,
                "coverage_pct": round(100 * tagged / total, 1) if total else 0, "server": SERVER,
                "partial": checked < len(items), "inventory_total": len(items)}
    except Exception as exc:
        return {"code": 1, "msg": type(exc).__name__, "data": [], "coverage_pct": 0, "server": SERVER}


def sync_series(series_name):
    from quark_vod.integrations.hometheater.aniskip import (
        fetch_aniskip_single, map_seasons_to_mal, query_anilist_media, resolve_japanese_title,
    )

    episodes = episode_items(series_name)
    clean_name = re.sub(r'\s*\(\d{4}\)$', '', series_name).strip()
    japanese = resolve_japanese_title(clean_name)
    media = query_anilist_media(japanese)
    if not media and japanese != clean_name:
        media = query_anilist_media(clean_name)
    mapping = map_seasons_to_mal(media)
    tagged = 0
    for item in episodes:
        season = item.get("ParentIndexNumber")
        ep = item.get("IndexNumber")
        if not season or not ep or season not in mapping:
            continue
        if _segments(item["Id"]) and "--force" not in sys.argv:
            continue
        intervals = fetch_aniskip_single(mapping[season], ep)
        if intervals:
            write_episode_timestamps(item["Id"], intervals.get("op"), intervals.get("ed"), provider="AniSkip")
            tagged += 1
    return tagged


def scan_all_anime():
    series = sorted({x["SeriesName"] for x in episode_items()
                     if "/日本动漫/" in (x.get("Path") or "") and x.get("SeriesName")})
    return sum(sync_series(name) for name in series)


def auto_tag_all():
    if not writes_enabled():
        return disabled_result()
    anime = scan_all_anime()
    return {"anime": anime, "presets": apply_all_presets()}


def main(argv=None):
    global SERVER, JELLYFIN_API_BASE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", choices=["jellyfin2"], default="jellyfin2")
    commands = parser.add_subparsers(dest="command")
    for name in ["status", "auto-tag", "apply-presets"]:
        commands.add_parser(name)
    manual = commands.add_parser("set")
    manual.add_argument("name")
    manual.add_argument("--season", type=int)
    manual.add_argument("--op-start", type=float, default=0)
    manual.add_argument("--op-end", type=float, default=90)
    manual.add_argument("--ed-duration", type=float, default=90)
    manual.add_argument("--ed-start", type=float)
    manual.add_argument("--save-preset", action="store_true")
    args = parser.parse_args(argv)
    SERVER = args.server
    JELLYFIN_API_BASE = config.JELLYFIN2_API
    if args.command == "set":
        rule = {key: getattr(args, key) for key in ["season", "op_start", "op_end", "ed_duration", "ed_start"]}
        result = apply_series_rule(args.name, **rule)
        if args.save_preset:
            presets = load_presets()
            presets[args.name] = rule
            save_presets(presets)
    elif args.command == "auto-tag":
        result = auto_tag_all()
    elif args.command == "apply-presets":
        result = apply_all_presets()
    else:
        result = get_skip_status_json()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
