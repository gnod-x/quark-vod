"""Low-level drive operations consumed by the shared transfer lifecycle."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DrivePaths:
    root: str
    write_mount: str
    play_mount: str
    play_root: str

    def write(self, path):
        return self._map(path, ((self.play_root, self.root),
                                (self.play_mount, self.write_mount)))

    def play(self, path):
        return self._map(path, ((self.root, self.play_root),
                                (self.write_mount, self.play_mount)))

    @staticmethod
    def _map(path, pairs):
        path = str(path or "")
        for source, target in pairs:
            source, target = source.rstrip("/"), target.rstrip("/")
            if path == source or path.startswith(source + "/"):
                return target + path[len(source):]
        return path

    def contains(self, path):
        path = self.write(path)
        return (path.startswith(self.root.rstrip("/") + "/")
                and all(part not in ("", ".", "..") for part in path.split("/")[1:])
                and "\\" not in path and "\x00" not in path)

    def leaf_parts(self, path):
        normalized = self.write(path)
        if not self.contains(normalized):
            return ()
        parts = normalized[len(self.root.rstrip("/")) + 1:].split("/")
        return tuple(parts) if len(parts) == 2 and parts[0].startswith("vod_") else ()


class Drive(Protocol):
    """Adapter methods contain no DB, work locks, selection or save intent logic.

    File inventories use normalized dictionaries; fid is an opaque object ID
    scoped to this adapter. Share/session tokens stay in memory. A successful
    listing proves complete enumeration; errors must raise.
    """

    drive_id: str
    paths: DrivePaths

    def is_ready(self) -> bool: ...
    def ensure_ready(self): ...
    def account_scope(self) -> str: ...
    def inventory_scope(self, share_id) -> tuple: ...
    def resolve_share(self, share_url, *, account="scout") -> tuple: ...
    def list_share_children(self, token, share_id, parent) -> list: ...
    def prepare_save(self, share_url, token, share_id, selected) -> tuple: ...
    def check_write_ready(self): ...
    def check_capacity(self, need_bytes=0) -> tuple: ...
    def ensure_root(self): ...
    def mkdir(self, path) -> bool: ...
    def folder_id(self, path): ...
    def list_folder(self, object_id) -> list: ...
    def list_path(self, path) -> list: ...
    def submit_save(self, token, share_id, selected, destination_id) -> str | None: ...
    def wait_task(self, task_id): ...
    def rename_file(self, object_id, name) -> bool: ...
    def exists(self, path) -> bool: ...
    def direct_url(self, playback_path) -> str: ...
    def media_url(self, path) -> str: ...
    def refresh_playback(self, playback_path): ...
    def remove(self, path) -> bool: ...
