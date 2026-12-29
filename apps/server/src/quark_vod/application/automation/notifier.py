"""Compatibility import. Both paths must share the same module state."""

import sys

from quark_vod.infrastructure.logging import notifier

sys.modules[__name__] = notifier
