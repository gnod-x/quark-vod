"""Compatibility import. Both paths must share the same module state."""

import sys

from quark_vod.engine.matching import season_preferences

sys.modules[__name__] = season_preferences
