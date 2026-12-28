"""One immutable view of share hosts, granted capabilities and runtime generations."""

from dataclasses import dataclass, field
import html

from quark_vod.domain.shares import (
    BUILTINS, DriveDescriptor, DriveError, ShareRef, UnsupportedDriveError,
    canonical_quark_share, parse_reference,
)
from quark_vod.infrastructure.drives import runtime


@dataclass(frozen=True, slots=True)
class Registration:
    descriptor: DriveDescriptor
    handle: runtime.Handle = field(repr=False)
    state: str


@dataclass(frozen=True, slots=True)
class Catalogue:
    entries: tuple[Registration, ...]

    def __post_init__(self):
        ids = set()
        for item in self.entries:
            descriptor = item.descriptor
            if descriptor.drive_id in ids or item.handle.ident != descriptor.drive_id:
                raise DriveError("网盘标识重复或不一致")
            ids.add(descriptor.drive_id)

    def lookup(self, ident: str) -> Registration:
        for item in self.entries:
            if item.descriptor.drive_id == ident:
                return item
        raise UnsupportedDriveError("网盘驱动未注册")

    def parse(self, value: str) -> ShareRef:
        return parse_reference(value, (item.descriptor for item in self.entries))


def current() -> Catalogue:
    """Read one validated document. Never publish a registry or execute a plugin."""
    try:
        path = runtime.path()
        doc = runtime.read()
        entries = []
        for ident, descriptor in BUILTINS.items():
            item = runtime.entry(doc, ident)
            entries.append(Registration(descriptor, runtime.handle_for(path, ident, item), item["state"]))
        for ident, item in doc["plugins"].items():
            if ident in BUILTINS:
                continue
            manifest = item["manifest"]
            descriptor = DriveDescriptor(
                ident, manifest["name"], tuple(manifest["share_hosts"]),
                frozenset(manifest["capabilities"]), manifest["share_prefix"],
                manifest.get("pansou_type", ""),
            )
            entries.append(Registration(
                descriptor, runtime.handle_for(path, ident, item), item["state"],
            ))
        return Catalogue(tuple(entries))
    except (runtime.DrivePluginError, DriveError):
        raise UnsupportedDriveError("网盘驱动状态无法安全读取") from None


def parse_share(value: str) -> ShareRef:
    return current().parse(value)


def same_share(left, right):
    """Compare drive, share and access code using the same set of host declarations."""
    try:
        snapshot = current()
        return snapshot.parse(left) == snapshot.parse(right)
    except DriveError:
        return False


def canonical_share(url):
    """Stable source audit key. Quark's strict extraction fast path requires no runtime I/O."""
    quark = canonical_quark_share(url)
    if quark:
        return quark
    try:
        ref = parse_share(html.unescape(url or "").strip())
    except DriveError:
        return ""
    return ref.canonical_url if ref.drive_id != "quark" else ""
