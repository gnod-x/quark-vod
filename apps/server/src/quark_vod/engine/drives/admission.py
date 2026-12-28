"""Drive policy for search and execution. Only a lease can authorize adapter construction."""

import hashlib

from quark_vod.domain.shares import ShareRef, UnsupportedDriveError
from quark_vod.engine.drives import drive_settings
from quark_vod.infrastructure.drives import catalogue, runtime


def require_capability(entry: catalogue.Registration, capability: str):
    descriptor = entry.descriptor
    if entry.state != "active" and not runtime.admitted(entry.handle):
        raise UnsupportedDriveError("该网盘驱动当前未接单，请检查驱动状态")
    if capability not in descriptor.capabilities:
        raise UnsupportedDriveError(f"{descriptor.name}暂不支持{capability}操作")
    ident = descriptor.drive_id
    try:
        providers = drive_settings.providers()
        if ident in providers and not drive_settings.effective(ident, catalogue=providers).get("enabled"):
            raise UnsupportedDriveError(f"{descriptor.name}尚未配置并启用")
    except drive_settings.DriveSettingsError:
        raise UnsupportedDriveError(f"{descriptor.name}配置不可用，请检查网盘设置") from None
    return entry


def require_drive(value: ShareRef | str, capability: str) -> catalogue.Registration:
    snapshot = catalogue.current()
    ref = snapshot.parse(value) if isinstance(value, str) else value
    return require_capability(snapshot.lookup(ref.drive_id), capability)


def require_drive_id(drive_id: str, capability: str) -> catalogue.Registration:
    return require_capability(catalogue.current().lookup(drive_id), capability)


def share_scope(value: ShareRef | str) -> str:
    ref = catalogue.parse_share(value) if isinstance(value, str) else value
    epoch = runtime.fingerprint(ref.drive_id)
    return hashlib.sha256((ref.scope_key + epoch).encode()).hexdigest() if epoch else ref.scope_key
