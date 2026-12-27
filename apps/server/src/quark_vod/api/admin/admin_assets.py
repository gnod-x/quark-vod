"""Serve only the immutable assets named by the packaged admin manifest."""
import hashlib
import json
from pathlib import Path
import re
import stat

from fastapi.responses import FileResponse, JSONResponse

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
_ASSET_NAME = re.compile(r"admin-(?:[a-z0-9]+-)*[0-9a-f]{12}\.(?:js|css)\Z")
MAX_MANIFEST_BYTES = 16384
ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: https://image.tmdb.org; media-src 'self'; "
    "connect-src 'self'; object-src 'none'; frame-ancestors 'self'; base-uri 'self'; "
    "form-action 'self'"
)
ADMIN_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": ADMIN_CSP,
    "Referrer-Policy": "no-referrer",
}


class InvalidManifest(ValueError):
    pass


def manifest(directory=None):
    root = Path(directory) if directory is not None else STATIC_DIR
    try:
        source = root / "admin-manifest.json"
        if not stat.S_ISREG(source.lstat().st_mode) or source.stat().st_size > MAX_MANIFEST_BYTES:
            raise InvalidManifest()
        document = json.loads(source.read_bytes())
        names = document.get("assets") if isinstance(document, dict) else None
        if (document.get("version") != 1 or document.get("entry") != "admin.html"
                or not isinstance(names, list) or not 1 <= len(names) <= 32
                or any(not isinstance(name, str) or not _ASSET_NAME.fullmatch(name) for name in names)
                or len(set(names)) != len(names)):
            raise InvalidManifest()
        for name in ["admin.html", *names]:
            target = root / name
            if not stat.S_ISREG(target.lstat().st_mode) or target.resolve().parent != root.resolve():
                raise InvalidManifest()
        return {"version": 1, "entry": "admin.html", "assets": tuple(names)}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise InvalidManifest("Admin asset manifest is unavailable or invalid") from exc


def page_response():
    try:
        document = manifest()
    except InvalidManifest:
        return JSONResponse({"error": "admin_assets_unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    return FileResponse(STATIC_DIR / document["entry"], media_type="text/html; charset=utf-8",
                        headers=ADMIN_HEADERS)


def asset_response(name):
    if not isinstance(name, str) or not _ASSET_NAME.fullmatch(name):
        return JSONResponse({"error": "asset_not_found"}, status_code=404,
                            headers={"Cache-Control": "no-store"})
    try:
        document = manifest()
    except InvalidManifest:
        return JSONResponse({"error": "admin_assets_unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    if name not in document["assets"]:
        return JSONResponse({"error": "asset_not_found"}, status_code=404,
                            headers={"Cache-Control": "no-store"})
    target = STATIC_DIR / name
    # A replaced/mispackaged asset must never acquire the old immutable URL.
    digest = hashlib.sha256(target.read_bytes()).hexdigest()[:12]
    if not name.rsplit(".", 1)[0].endswith("-" + digest):
        return JSONResponse({"error": "admin_assets_unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    media_type = "application/javascript" if name.endswith(".js") else "text/css"
    return FileResponse(target, media_type=media_type,
                        headers={"Cache-Control": "public, max-age=31536000, immutable",
                                 "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer"})
