"""Outcomes shared by playback, the HTTP adapter and authorized preheating."""

from dataclasses import dataclass

SUBSCRIPTION_CHANGED = "subscription_changed"


class PlaybackUnavailable(RuntimeError):
    def __init__(self, message, code="temporarily_unavailable"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PlaybackResult:
    url: str
    transfer_id: int
    remote_path: str
    drive_id: str = "quark"
    drive_fingerprint: str = ""
    media_version: str = ""
