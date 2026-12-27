"""Streaming, range admission, playback and explicit preheating."""

import threading
import time
import urllib.parse
from http.client import HTTPException as HTTPClientError
from pathlib import PurePosixPath
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from quark_vod.workers.cleanup import cleaner
from quark_vod.infrastructure.config import config, runtime_settings
from quark_vod.infrastructure.database import coordination, db
from quark_vod.infrastructure.http import download_http
from quark_vod.infrastructure.cache import media_cache
from quark_vod.application.playback import server as playback
from quark_vod.engine.drives.drive_plugins import DrivePluginError
from quark_vod.engine.matching.identity import Work

router = APIRouter()
_MEDIA_TYPES = {
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
}


class MediaResponse(StreamingResponse):
    """Release capacity even when send(), the client or the iterator fails."""

    def __init__(self, chunks, close_stream=None, **kwargs):
        super().__init__(chunks, **kwargs)
        self.chunks = chunks
        self.close_stream = close_stream

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                try:
                    self.chunks.close()
                finally:
                    if self.close_stream:
                        self.close_stream()
            finally:
                media_cache.stream_slots.release()


def _web_location(request, url, transfer_id, version):
    """Expose only local VOD routes to the browser, including plain OpenList media."""
    prefix = request.scope.get("root_path", "").rstrip("/")
    base = config.PENDING_BASE_URL.rstrip("/")
    route = urllib.parse.urlsplit(url[len(base):] if url.startswith(base + "/") else url)
    if not route.scheme and not route.netloc and route.path in (f"/media/{transfer_id}", "/clean"):
        return prefix + route.path + "?" + route.query
    if (not url.startswith(config.OPENLIST_PUBLIC.rstrip("/") + "/d/")
            or not media_url_allowed(url) or not version):
        raise playback.PlaybackUnavailable("播放地址或媒体版本无效", "transfer_result_changed")
    return prefix + "/clean?" + urllib.parse.urlencode({
        "url": url, "skip": 0, "transfer_id": transfer_id, "v": version,
    })


@router.api_route("/play", methods=["GET", "HEAD"], tags=["Core VOD"])
@router.api_route("/pending", methods=["GET", "HEAD"], tags=["Core VOD"])
def pending(
    request: Request,
    cat: str = Query("", description="媒体库分类，如 国产电影 / 国产剧集"),
    t: str = Query("", description="影片标题"),
    s: int = Query(0, description="季数 (电影为 0)"),
    e: int = Query(0, description="集数 (电影为 0)"),
    variant: str = "",
    web: int = Query(0, ge=0, le=1),
):
    print(f"[{config.SERVICE_NAME}] {request.method} {request.url.path} S{s}E{e}", flush=True)

    if request.method == "HEAD":
        try:
            work = Work(cat, t, s, e, variant)
            if not work.cat:
                raise ValueError("missing cat")
            with coordination.playback_lease():
                if web == 1:
                    folder = db.library_title(*work.args, **work.options)
                    work = Work(work.cat, folder, work.season, work.episode, work.variant)
                row = db.find_done_transfer(
                    work.cat, work.title, work.season, work.episode,
                    **({"variant": work.variant} if work.variant else {}),
                )
                if row and row["remote_path"]:
                    playback.validate_saved_identity(work, row, row["remote_path"])
                    with playback.admitted_playback(row) as service:
                        direct = service.playback_url(row["remote_path"])
                        url = media_cache.bind_clean_url(row, cleaner.clean_url_if_obfuscated(direct))
                        url = media_cache.player_url(row, url)
                        if web == 1:
                            url = _web_location(request, url, row["id"], media_cache.version(row))
                        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        except playback.PlaybackUnavailable as exc:
            return JSONResponse(status_code=503, content={"error": str(exc), "code": exc.code})
        except (coordination.Busy, cleaner.CleanStreamError):
            return JSONResponse(status_code=503, content={"error": "片库繁忙", "code": "busy"})
        return Response(
            content=b"", status_code=200, media_type="video/mp4", headers={"Accept-Ranges": "bytes"}
        )

    try:
        work = Work(cat, t, s, e, variant)
        if not work.cat:
            raise ValueError("missing cat")
        result = playback.resolve_playback(work)
        url = result.url
        if web == 1:
            url = _web_location(request, url, result.transfer_id, result.media_version)
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except playback.PlaybackUnavailable as exc:
        return JSONResponse(
            status_code=503,
            content={"error": str(exc), "code": exc.code},
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )


@router.api_route("/media/{transfer_id}", methods=["GET", "HEAD"], tags=["Core VOD"])
def cached_media(request: Request, transfer_id: int, v: str = "", skip: int = 0):
    return _open_registered(request, transfer_id, v, skip)


def _open_registered(request, transfer_id, version, skip, *, clean_url=None):
    """Hold the library and drive through validation and first upstream open."""
    try:
        with coordination.playback_lease():
            row = db.get_transfer_by_id(transfer_id)
            if not row or row["status"] != "done" or not row["remote_path"]:
                return Response(status_code=404)
            with playback.admitted_playback(row, local_only=True) as service:
                if clean_url is None:
                    valid = skip in (0, 8)
                else:
                    # Both drive types quote the playback path with '/' safe.
                    # Do not reauthenticate mounted accounts during local admission.
                    path = urllib.parse.quote(service.paths.play(row["remote_path"]))
                    valid = clean_url == config.OPENLIST_PUBLIC + "/d" + path
                if not valid or version != media_cache.version(row):
                    return Response(status_code=409, headers={"Cache-Control": "no-store"})
                # Older versioned Matroska links still use /clean. Custom
                # prefixes and unregistered streams retain the direct cleaner.
                cached_mkv = (config.VOD_MKV_RANGE_CACHE and skip in (0, 8)
                              and row["remote_path"].lower().endswith(".mkv"))
                if clean_url is not None and not cached_mkv:
                    return _clean_stream_open(request, clean_url, skip, transfer_id=transfer_id)
                return _cached_media_owned(request, version, skip, row, service)
    except (playback.PlaybackUnavailable, coordination.Busy, DrivePluginError, cleaner.CleanStreamError):
        return JSONResponse(
            status_code=503, content={"error": "网盘驱动尚未就绪", "code": "drive_not_ready"}
        )


def _cached_media_owned(request, v, skip, row, service):
    path = row["remote_path"]
    size = row["file_size"]
    known_total = size - skip if type(size) is int and size > skip >= 0 else None
    content_type = _MEDIA_TYPES.get(PurePosixPath(path).suffix.lower(), "video/mp4")
    if not media_cache.stream_slots.acquire(timeout=10):
        return Response(status_code=503, headers={"Retry-After": "2"})
    handed_off = False
    try:
        status, headers, chunks = media_cache.cache.open(
            v, service.playback_url(path), skip, request.headers.get("range", ""),
            known_total=known_total, content_type=content_type,
        )
        if request.method == "HEAD":
            chunks.close()
            return Response(status_code=status, headers=headers)
        _record_access_throttled(row["id"])
        response = MediaResponse(chunks, status_code=status, headers=headers)
        handed_off = True
        return response
    except playback.PlaybackUnavailable as exc:
        return JSONResponse(status_code=503, content={"error": str(exc), "code": exc.code})
    except cleaner.CleanStreamError as exc:
        return JSONResponse(status_code=exc.status, content={"error": str(exc)}, headers=exc.headers)
    except (OSError, HTTPClientError):
        return JSONResponse(status_code=502, content={"error": "media upstream read failed"})
    finally:
        if not handed_off:
            media_cache.stream_slots.release()


async def _preheat_body(request: Request):
    if request.method != "POST":
        return {}
    length = request.headers.get("content-length")
    if length is not None and (not length.isdecimal() or len(length) > 8 or int(length) > 8192):
        raise HTTPException(413, "预热请求体过大")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 8192:
            raise HTTPException(413, "预热请求体过大")
        raw.extend(chunk)
    if not raw:
        return {}
    try:
        body = runtime_settings.parse_json_bytes(bytes(raw), max_bytes=8192)
    except runtime_settings.RuntimeSettingsError:
        raise HTTPException(400, "预热请求需要 JSON 对象") from None
    for key, value in body.items():
        if key in ("cat", "t", "title", "variant"):
            if (isinstance(value, str) and len(value) <= 512
                    and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
                body[key] = value.strip()
                continue
        elif key in ("s", "season", "e", "episode"):
            if type(value) is int and 0 <= value <= 2**31 - 1:
                continue
        raise HTTPException(400, "预热参数无效")
    return body


@router.api_route("/preheat", methods=["GET", "POST"], tags=["Core VOD"])
def preheat(
    cat: str = Query("", description="媒体库分类"),
    t: str = Query("", description="影片标题"),
    s: Optional[int] = Query(None, description="季数"),
    e: Optional[int] = Query(None, description="集数"),
    variant: str = "",
    body: dict = Depends(_preheat_body),
):
    try:
        cat = cat.strip() or body.get("cat", "")
        t = t.strip() or body.get("t") or body.get("title", "")
        season_explicit = s is not None or "s" in body or "season" in body
        episode_explicit = e is not None or "e" in body or "episode" in body
        s = s if s is not None else body.get("s", body.get("season", 0))
        e = e if e is not None else body.get("e", body.get("episode", 0))
        variant = db.validate_variant(variant.strip() or body.get("variant", ""))
        if not t or min(s, e) < 0 or max(s, e) > 2**31 - 1:
            raise ValueError("标题或季集参数无效")
        ok, status = playback.trigger_preheat_task(
            cat, t, s, e, variant=variant,
            season_explicit=season_explicit,
            episode_explicit=episode_explicit,
        )
        return JSONResponse(status_code=202, content={"ok": ok, "status": status})
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except playback.PlaybackUnavailable as exc:
        return JSONResponse(status_code=503, content={"error": str(exc), "code": exc.code})


def media_url_allowed(url: str) -> bool:
    """Only configured OpenList download origins may enter the public proxy."""
    return download_http.allowed_openlist_url(url)


@router.api_route("/clean", methods=["GET", "HEAD"], tags=["Core VOD"])
def clean_stream(
    request: Request,
    url: str = Query(..., description="原始 OpenList 直链 URL"),
    skip: int = Query(8, ge=0, le=4096, description="需剥离的前导混淆字节数（默认 8 字节 PNG 头）"),
    transfer_id: Optional[int] = Query(None, ge=1),
    v: str = "",
):
    """流式剥离前导字节，统一处理完整请求、单区间和后缀 Range。"""
    if not url:
        return JSONResponse(status_code=400, content={"error": "missing url"})
    if not media_url_allowed(url):
        return JSONResponse(status_code=403, content={"error": "media_origin_not_allowed"})
    if type(transfer_id) is int:
        return _open_registered(request, transfer_id, v, skip, clean_url=url)
    return _clean_stream_open(request, url, skip)


def _clean_stream_open(request, url, skip, *, transfer_id=None):
    if not media_cache.stream_slots.acquire(timeout=10):
        return Response(status_code=503, headers={"Retry-After": "2"})
    stream = None
    handed_off = False
    try:
        stream = cleaner.open_clean_stream(
            url, skip, request.headers.get("range", ""), request.headers, opener=download_http.urlopen
        )
        if request.method == "HEAD":
            return Response(status_code=stream.status, headers=stream.headers)
        if transfer_id is not None:
            _record_access_throttled(transfer_id)
        response = MediaResponse(
            stream.chunks(),
            close_stream=stream.close,
            status_code=stream.status,
            headers=stream.headers,
        )
        handed_off = True
        return response
    except cleaner.CleanStreamError as exc:
        return JSONResponse(status_code=exc.status, content={"error": str(exc)}, headers=exc.headers)
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": "clean proxy stream error", "type": type(exc).__name__}
        )
    finally:
        if not handed_off:
            try:
                if stream is not None:
                    stream.close()
            finally:
                media_cache.stream_slots.release()


_access_touch_ts = {}
_access_touch_lock = threading.Lock()


def _record_access_throttled(transfer_id):
    key = (config.STATE_DB, transfer_id)
    timestamp = time.monotonic()
    with _access_touch_lock:
        if timestamp - _access_touch_ts.get(key, -1e9) < 120:
            return
        db.record_access(transfer_id)
        _access_touch_ts[key] = timestamp
        if len(_access_touch_ts) > 4096:
            for old, ts in list(_access_touch_ts.items()):
                if ts < timestamp - 120:
                    _access_touch_ts.pop(old, None)
