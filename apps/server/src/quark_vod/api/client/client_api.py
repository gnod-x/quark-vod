"""Opt-in read-only device API. No admin session, drive lookup or playback side effects."""

import hmac
import re
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import quality

_PAGE_SIZE = 50
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_BROWSE = HTTPBearer(scheme_name="DeviceBrowse", auto_error=False)
_Label = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^/\\\x00-\x1f]+$")]


class DeviceCapabilities(BaseModel):
    contract_version: Literal[1] = 1
    scope: str
    browse_saved: Literal[True] = True
    exact_choice: Literal[False] = False


class SpecHint(BaseModel):
    value: _Label
    evidence: Literal["filename"]


class MediaSpec(BaseModel):
    resolution: SpecHint | None
    dynamic_range: SpecHint | None
    video_codec: SpecHint | None


class SavedEntry(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    entry_ref: str
    category: _Label | Literal[""]
    title: _Label
    season: int = Field(ge=0, le=2**31 - 1)
    episode: int = Field(ge=0, le=2**31 - 1)
    variant: Literal["", "hdr", "sdr", "dubbed", "remux"]
    size_bytes: int | None
    spec: MediaSpec


class SavedPage(BaseModel):
    contract_version: Literal[1] = 1
    scope: str
    offset: int
    next_offset: int | None
    items: list[SavedEntry] = Field(max_length=_PAGE_SIZE)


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


router = APIRouter(prefix="/api/client/v1", tags=["Device"], dependencies=[Depends(_device)])


@router.get("/capabilities")
def capabilities(scope: str = Depends(_device)) -> DeviceCapabilities:
    return DeviceCapabilities(scope=scope)


def _entry(row, scope) -> SavedEntry:
    # Never release a legacy transfer ID, path, drive identifier or share credential.
    identity = f"saved:{row['id']}:{row['remote_path']}".encode()
    ref = hmac.digest(scope.encode(), identity, "sha256").hex()
    size = row["file_size"]
    name = row["remote_path"].replace("\\", "/").rsplit("/", 1)[-1]
    return SavedEntry(
        entry_ref=ref, category=row["cat"], title=row["title"],
        season=row["season"], episode=row["episode"], variant=row["variant"],
        size_bytes=size if isinstance(size, int) and 0 < size <= 2**53 - 1 else None,
        spec=MediaSpec.model_validate(quality.filename_spec(name)),
    )


@router.get("/library")
def library(request: Request, offset: str = "0", scope: str = Depends(_device)) -> SavedPage:
    query = request.query_params
    if (set(query) - {"offset"} or len(query.getlist("offset")) > 1
            or not re.fullmatch(r"0|[1-9][0-9]{0,9}", offset) or int(offset) > 2**31 - 1):
        raise HTTPException(400, "invalid_offset", headers=_HEADERS)
    start = int(offset)
    try:
        rows = db.saved_library_rows(offset=start, limit=_PAGE_SIZE + 1)
        items = [_entry(row, scope) for row in rows[:_PAGE_SIZE]]
    except (OSError, sqlite3.Error, db.DatabaseUpgradeError, ValueError, TypeError):
        raise HTTPException(503, "library_unavailable", headers=_HEADERS) from None
    return SavedPage(
        scope=scope, offset=start, items=items,
        next_offset=start + _PAGE_SIZE if len(rows) > _PAGE_SIZE else None,
    )
