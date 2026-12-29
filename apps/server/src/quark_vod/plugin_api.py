"""Public imports for external drive adapters declaring manifest api_version 1.

Only adapters import this facade. The loader and built-ins use their defining
modules, so type checks, leases and exception handling share the same objects.
"""

from quark_vod.domain.shares import DriveError, ShareRef, UnsupportedDriveError
from quark_vod.domain.transfer_errors import (
    SaveRejected, TransferFailed, TransferNeedsReview, TransferNotReady, TransferTaskFailed,
)
from quark_vod.engine.drives.drive_common import DriveHttp, MountedDrive, complete_page, safe_name
from quark_vod.engine.drives.drive_protocol import Drive, DrivePaths
from quark_vod.infrastructure.drives.catalogue import parse_share

__all__ = (
    "Drive", "DrivePaths", "DriveHttp", "MountedDrive", "complete_page", "safe_name",
    "ShareRef", "parse_share", "DriveError", "UnsupportedDriveError",
    "SaveRejected", "TransferFailed", "TransferNeedsReview", "TransferNotReady", "TransferTaskFailed",
)
