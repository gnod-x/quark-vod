"""Compatibility entry for cleanup jobs. Keep the service and its settings shared."""

import sys

from quark_vod.infrastructure.library import metadata_cleanup

sys.modules[__name__] = metadata_cleanup
