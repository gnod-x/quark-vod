"""Filename inference uses the task snapshot. Library-wide calibration stays retired."""

from quark_vod.integrations.hometheater.ai import request_chat


def request_ai_completions(messages, timeout=30):
    return request_chat(messages, task="filename", timeout=timeout, max_tokens=4096) or ""


def apply_calibration_to_cinema(raw_name, clean_title, year=None, media_type='movie', is_ad=0, old_raw_name=None, cinema_base=None):
    """The legacy whole-library rewrite is retired; recognition stays future-only."""
    raise RuntimeError("traditional library calibration is disabled permanently (retired)")
