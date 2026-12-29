"""Compatibility path for the shared work and episode NFO reader."""

import sys

import quark_vod.infrastructure.library.work_metadata as work_metadata

sys.modules[__name__] = work_metadata
