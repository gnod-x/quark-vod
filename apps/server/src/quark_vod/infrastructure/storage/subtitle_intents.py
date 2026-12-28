"""One subtitle submission per transfer and exact share FID.

The caller holds the transfer's subtitle lock from load through reconciliation.
Only a queued intent authorizes a submit, never a missing file or an unknown
reply. All evidence survives until exact readback and local delivery succeed.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import re

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private

_LIMIT = 32768
_NAME = re.compile(r"([1-9][0-9]{0,18})-([A-Za-z0-9_-]+)\.json")
_FIELDS = ("file_name", "relative_path", "size", "fid", "parent_fid")
_TRANSITIONS = {
    "queued": {"submitting", "saved"},
    "submitting": {"queued", "accepted", "saved"},
    "accepted": {"saved"},
    "saved": {"saved"},
}


def root():
    return Path(config.DATA_DIR) / "subtitle_intents"


def pending():
    """Discover identifiers only. Never retain an unlocked copy of the state."""
    with private.directory(root()) as directory:
        if directory is None:
            return
        with os.scandir(directory) as entries:
            for entry in entries:
                match = _NAME.fullmatch(entry.name)
                if match:
                    yield int(match[1]), match[2]


def _filename(transfer_id, fid):
    name = f"{transfer_id}-{fid}.json"
    if type(transfer_id) is not int or not _NAME.fullmatch(name):
        raise private.StateError()
    return name


def enqueue(work, transfer_id, source, selected, share_url, slot):
    name = _filename(transfer_id, source["fid"])
    context = {
        "work": list(work.args),
        "variant": work.variant,
        "transfer_id": transfer_id,
        "source": {key: source[key] for key in _FIELDS if key in source},
        "selected": {key: selected[key] for key in _FIELDS if key in selected},
        "share_url": share_url,
        "slot": slot,
    }
    with private.directory(root(), create=True) as directory:
        if private.exists(directory, name):
            return False
        value = {"phase": "queued", "context": context, "retry_after": 0}
        private.write_json(directory, name, value, _LIMIT, create_only=True)
    return True


@dataclass(frozen=True)
class Intent:
    directory: int
    name: str
    state: dict

    @classmethod
    def load(cls, directory, transfer_id, fid):
        name = _filename(transfer_id, fid)
        state = private.read_json(directory, name, _LIMIT)
        if state is None:
            return None
        context = state.get("context")
        if not isinstance(context, dict):
            raise private.StateError()
        source = context.get("source")
        phase = state.get("phase")
        if (
            type(context.get("transfer_id")) is not int
            or context["transfer_id"] != transfer_id
            or not isinstance(source, dict)
            or str(source.get("fid", "")) != fid
            or not isinstance(context.get("selected"), dict)
            or not isinstance(phase, str)
            or phase not in _TRANSITIONS
            or type(state.get("retry_after", 0)) not in (int, float)
            or state.get("name", source.get("file_name")) != source.get("file_name")
            or (phase == "queued" and (state.get("task_id") or state.get("file_fid")))
            or (phase == "saved" and not state.get("file_fid"))
        ):
            raise private.StateError()
        return cls(directory, name, state)

    def _check(self):
        if private.read_json(self.directory, self.name, _LIMIT) != self.state:
            raise private.StateError()

    def _update(self, **changes):
        if "phase" in changes and changes["phase"] not in _TRANSITIONS[self.state["phase"]]:
            raise private.StateError()
        self._check()
        updated = {**self.state, **changes}
        private.write_json(self.directory, self.name, updated, _LIMIT)
        return Intent(self.directory, self.name, updated)

    def defer(self, until):
        return self._update(retry_after=until)

    def submitting(self):
        return self._update(phase="submitting", name=self.state["context"]["source"]["file_name"])

    def rejected(self):
        return self._update(phase="queued")

    def accepted(self, task):
        return self._update(phase="accepted", task_id=str(task) if task else "")

    def saved(self, fid):
        if not fid or self.state.get("file_fid", fid) != fid:
            raise private.StateError()
        return self._update(phase="saved", file_fid=fid, name=self.state["context"]["source"]["file_name"])

    def complete(self):
        if self.state["phase"] != "saved":
            raise private.StateError()
        self._check()
        private.remove(self.directory, self.name)
