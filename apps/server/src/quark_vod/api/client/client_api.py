"""Opt-in read-only device API. No admin session, drive lookup or playback side effects."""

import hmac
import re
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from quark_vod.api.client import library_cursor
from quark_vod.api.client.contracts_v1 import (
    PAGE_SIZE, CursorSavedPage, DeviceCapabilities, DeviceErrorResponse, LibraryPage,
    MediaSpec, SavedEntry, SavedPage,
)
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import quality

_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_BROWSE = HTTPBearer(scheme_name="DeviceBrowse", auto_error=False)


def _device(request: Request, response: Response,
            auth: HTTPAuthorizationCredentials | None = Depends(_BROWSE)) -> str:
    """One provisioned, browse-only binding until per-device pairing is available."""
    try:
        grant = config.get_client_browse_token()
        if (re.fullmatch(r"[A-Za-z0-9_-]{32,128}", grant)
                and auth is not None and len(request.headers.getlist("authorization")) == 1
                and hmac.compare_digest(auth.credentials.encode(), grant.encode())
                and not hmac.compare_digest(grant.encode(), config.get_admin_token().encode())):
            # A new binding must not inherit the old device's local state.
            response.headers.update(_HEADERS)
            return "remote_" + hmac.digest(grant.encode(), b"client-v1:browse", "sha256").hex()
    except (OSError, ValueError, RuntimeError):
        pass
    raise HTTPException(401, "device_unauthorized", headers={**_HEADERS, "WWW-Authenticate": "Bearer"})


router = APIRouter(
    prefix="/api/client/v1", tags=["Device"], dependencies=[Depends(_device)],
    responses={401: {"model": DeviceErrorResponse}},
)


@router.get("/capabilities")
def capabilities(scope: str = Depends(_device)) -> DeviceCapabilities:
    return DeviceCapabilities(contract_version=1, scope=scope, browse_saved=True, exact_choice=False)


def _entry(row, scope) -> SavedEntry:
    # Never release a legacy transfer ID, path, drive identifier or share credential.
    identity = f"saved:{row['id']}:{row['remote_path']}".encode()
    ref = hmac.digest(scope.encode(), identity, "sha256").hex()
    size = row["file_size"]
    name = row["remote_path"].replace("\\", "/").rsplit("/", 1)[-1]
    return SavedEntry(
        entry_ref=ref, category=row["cat"], title=row["title"],
        season=row["season"], episode=row["episode"], variant=row["variant"],
        size_bytes=size if type(size) is int and 0 < size <= 2**53 - 1 else None,
        spec=MediaSpec.model_validate(quality.filename_spec(name)),
    )


@router.get("/library", responses={status: {"model": DeviceErrorResponse} for status in (400, 503)})
def library(request: Request, offset: str = "0", cursor: str | None = None,
            scope: str = Depends(_device)) -> LibraryPage:
    query = request.query_params
    if cursor is not None:
        if set(query) != {"cursor"} or len(query.getlist("cursor")) != 1:
            raise HTTPException(400, "invalid_cursor", headers=_HEADERS)
        try:
            before_id = library_cursor.decode(scope, cursor)
        except ValueError:
            raise HTTPException(400, "invalid_cursor", headers=_HEADERS) from None
        start = None
    elif (set(query) - {"offset"} or len(query.getlist("offset")) > 1
          or not re.fullmatch(r"0|[1-9][0-9]{0,9}", offset) or int(offset) > 2**31 - 1):
        raise HTTPException(400, "invalid_offset", headers=_HEADERS)
    else:
        start = int(offset)
        before_id = None
    try:
        rows = db.saved_library_rows(offset=start or 0, before_id=before_id, limit=PAGE_SIZE + 1)
        items = [_entry(row, scope) for row in rows[:PAGE_SIZE]]
        more = len(rows) > PAGE_SIZE
        next_cursor = library_cursor.encode(scope, rows[PAGE_SIZE - 1]["id"]) if more else None
        if start is None:
            return CursorSavedPage(
                contract_version=1, scope=scope, offset=None, next_offset=None,
                items=items, next_cursor=next_cursor,
            )
        return SavedPage(
            contract_version=1, scope=scope, offset=start, items=items,
            next_offset=start + PAGE_SIZE if more else None, next_cursor=next_cursor,
        )
    except (OSError, sqlite3.Error, db.DatabaseUpgradeError, ValueError, TypeError):
        raise HTTPException(503, "library_unavailable", headers=_HEADERS) from None
