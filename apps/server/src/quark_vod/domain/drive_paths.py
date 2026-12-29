"""Lexical drive path mappings. The caller supplies the configured roots."""

from dataclasses import dataclass


def valid_target_path(path):
    return (isinstance(path, str) and path.startswith("/") and "\\" not in path
            and not any(ord(c) < 32 or ord(c) == 127 for c in path)
            and all(part not in {"", ".", ".."} for part in path[1:].split("/")))


def safe_name(value):
    return (isinstance(value, str) and value.strip() not in ("", ".", "..")
            and len(value) <= 1024 and not any(c in value for c in ("/", "\\", "\x00"))
            and not any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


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

    def aliases(self, target):
        """All spellings mapped to one write leaf, including the mount fallback."""
        fallback = self._map(target, ((self.write_mount, self.play_mount),))
        paths = {target, self.play(target), fallback}
        return tuple(sorted(path for path in paths if self.write(path) == target))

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
        return path.startswith(self.root.rstrip("/") + "/") and valid_target_path(path)

    def leaf_parts(self, path):
        normalized = self.write(path)
        if not normalized.startswith(self.root.rstrip("/") + "/") or not valid_target_path(normalized):
            return ()
        parts = normalized[len(self.root.rstrip("/")) + 1:].split("/")
        return tuple(parts) if len(parts) == 2 and parts[0].startswith("vod_") else ()
