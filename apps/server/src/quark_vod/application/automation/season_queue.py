"""Compatibility import for the SQLite season queue."""

import sys

from quark_vod.infrastructure.database import season_queue_queries

sys.modules[__name__] = season_queue_queries
