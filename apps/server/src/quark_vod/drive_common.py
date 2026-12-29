"""v4.0.0 adapter imports. New adapters should import quark_vod.plugin_api."""

from quark_vod.engine.drives.drive_protocol import LeasedOperations
from quark_vod.plugin_api import (
    DriveHttp, DrivePaths, MountedDrive, TransferFailed, TransferNotReady, complete_page, safe_name,
)

__all__ = (
    "DriveHttp", "DrivePaths", "LeasedOperations", "MountedDrive",
    "TransferFailed", "TransferNotReady", "complete_page", "safe_name",
)
