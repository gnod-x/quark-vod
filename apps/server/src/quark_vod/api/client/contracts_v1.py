"""Strict device DTOs. No database, transport, engine or authorization dependencies."""

from typing import Annotated, Literal

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_serializer, model_validator,
)

from . import library_cursor

PAGE_SIZE = 50


def _json_integer(value: object) -> object:
    # Draft 2020-12 and JS treat 1.0 and 1 as the same JSON integer. Preserve
    # strict rejections for booleans, fractional numbers and numeric strings.
    return int(value) if type(value) is float and value.is_integer() else value


Version = Annotated[int, Field(ge=1, le=1), BeforeValidator(_json_integer)]
Index = Annotated[int, Field(ge=0, le=2**31 - 1), BeforeValidator(_json_integer)]
Reference = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Cursor = Annotated[str, Field(pattern=library_cursor.PATTERN)]
SizeBytes = Annotated[int, Field(gt=0, le=2**53 - 1), BeforeValidator(_json_integer)] | None
Evidence = Literal["probe", "metadata", "filename", "directory", "share_title"]


def _nonblank(value: str) -> str:
    # JS trim also treats the byte order mark as whitespace. Do not silently
    # normalize the wire value or strip a forbidden leading/trailing control.
    if not value.replace("\ufeff", "").strip():
        raise ValueError("blank label")
    return value


Label = Annotated[
    str,
    Field(min_length=1, max_length=256, pattern=r"^[^/\\\x00-\x1f\x7f-\x9f\u2028\u2029]+$"),
    AfterValidator(_nonblank),
]


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class EngineCapabilities(WireModel):
    contract_version: Version
    browse_saved: bool
    exact_choice: bool


class DeviceCapabilities(EngineCapabilities):
    scope: Reference


class SpecHint(WireModel):
    value: Label
    evidence: Evidence


class MediaSpec(WireModel):
    resolution: SpecHint | None
    dynamic_range: SpecHint | None
    video_codec: SpecHint | None


class WorkIdentity(WireModel):
    category: Label | Literal[""]
    title: Label
    season: Index
    episode: Index
    variant: Literal["", "hdr", "sdr", "dubbed", "remux"]


class SavedEntry(WorkIdentity):
    entry_ref: Reference
    size_bytes: SizeBytes
    spec: MediaSpec


class _LibraryPage(WireModel):
    contract_version: Version
    scope: Reference
    items: list[SavedEntry] = Field(max_length=PAGE_SIZE)
    next_cursor: Cursor | None

    @model_validator(mode="after")
    def validate_entries(self):
        if len({item.entry_ref for item in self.items}) != len(self.items):
            raise ValueError("duplicate library entry")
        if self.next_cursor is not None and len(self.items) != PAGE_SIZE:
            raise ValueError("incomplete page with continuation")
        return self


class SavedPage(_LibraryPage):
    offset: Index
    next_offset: Index | None
    next_cursor: Cursor | None = None  # Only offset-only v1 peers may omit this key.

    @model_validator(mode="after")
    def validate_continuation(self):
        if self.next_offset is not None and (
            not self.items or self.next_offset != self.offset + len(self.items)
        ):
            raise ValueError("inconsistent offset")
        if "next_cursor" in self.model_fields_set and (
            (self.next_offset is None) != (self.next_cursor is None)
        ):
            raise ValueError("inconsistent continuation")
        return self

    @model_serializer(mode="wrap")
    def serialize_offset_page(self, handler):
        data = handler(self)
        if "next_cursor" not in self.model_fields_set:
            data.pop("next_cursor", None)
        return data


class CursorSavedPage(_LibraryPage):
    offset: None
    next_offset: None


LibraryPage = SavedPage | CursorSavedPage


class Choice(WireModel):
    choice_ref: Reference
    display_name: Label
    size_bytes: SizeBytes
    spec: MediaSpec
    availability: Literal["selectable", "needs_confirmation", "unavailable"]


class ChoicePage(WireModel):
    contract_version: Version
    source_ref: Reference
    inventory_complete: bool
    has_more: bool
    next_cursor: Reference | None
    choices: list[Choice] = Field(max_length=100)

    @model_validator(mode="after")
    def validate_choices(self):
        if len({item.choice_ref for item in self.choices}) != len(self.choices):
            raise ValueError("duplicate choice")
        if self.has_more != (self.next_cursor is not None):
            raise ValueError("inconsistent choice cursor")
        return self


class PlaybackIntent(WireModel):
    """Wire shape shared with Rust. Dispatch requires additional identity checks."""

    operation_id: str
    choice_ref: str


class _Job(WireModel):
    operation_id: Reference
    choice_ref: Reference
    job_id: Reference


class PendingJob(_Job):
    state: Literal["accepted", "checking", "saving", "saved"]


class ReasonJob(_Job):
    state: Literal["preserved", "needs_review", "failed"]
    reason: Label


class ReadyJob(_Job):
    state: Literal["ready"]
    media_revision: Reference


PlaybackJob = Annotated[PendingJob | ReasonJob | ReadyJob, Field(discriminator="state")]


class PlaybackTarget(WireModel):
    job_id: Reference
    media_revision: Reference


class PlaybackSession(PlaybackTarget):
    session_ref: Reference


DeviceErrorCode = Literal["device_unauthorized", "invalid_cursor", "invalid_offset", "library_unavailable"]


class DeviceErrorResponse(WireModel):
    """Retain the v1 HTTP error envelope. Only allow known device codes."""

    detail: DeviceErrorCode


RecoveryAction = Literal[
    "reauthenticate", "refresh_selection", "inspect_operation", "retry_later", "stop_conflict", "fail_closed",
]
# The v1 engine classifies unknown results separately from device HTTP details.
_UNKNOWN_RESPONSE = "invalid_response"
RECOVERY: dict[str, RecoveryAction] = {
    "device_unauthorized": "reauthenticate",
    "scope_changed": "reauthenticate",
    "invalid_cursor": "refresh_selection",
    "library_stale": "refresh_selection",
    "selection_stale": "refresh_selection",
    "save_intent_unconfirmed": "inspect_operation",
    "server_unavailable": "retry_later",
    "inventory_incomplete": "retry_later",
    "operation_conflict": "stop_conflict",
    "target_changed": "stop_conflict",
    "client_api_unavailable": "fail_closed",
    "exact_choice_unavailable": "fail_closed",
    "library_unavailable": "fail_closed",
    "invalid_offset": "fail_closed",
    "invalid_operation": "fail_closed",
    _UNKNOWN_RESPONSE: "fail_closed",
    "journal_invalid": "fail_closed",
    "unknown_operation": "fail_closed",
}


class ContractError(WireModel):
    code: str
    recovery_action: RecoveryAction
    retryable: bool

    @model_validator(mode="after")
    def validate_action(self):
        if (RECOVERY.get(self.code) != self.recovery_action
                or self.retryable != (self.recovery_action == "retry_later")):
            raise ValueError("invalid error classification")
        return self

    @classmethod
    def from_code(cls, code: str):
        if code not in RECOVERY:
            code = _UNKNOWN_RESPONSE
        action = RECOVERY[code]
        return cls(code=code, recovery_action=action, retryable=action == "retry_later")
