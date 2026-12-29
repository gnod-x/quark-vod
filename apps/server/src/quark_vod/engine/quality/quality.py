"""Structured release hints; no filename or upstream metadata certifies decoding."""
import re

from quark_vod.domain.media_quality import parse_media_tags as _parse_tags, video_rank as _rank
from quark_vod.domain.media_quality import (
    TIERS, TIER_LABELS, _DIMENSIONS, _positive, classify_dimensions,
    matches_variant, quality_hint, video_quality_hint,
)
from quark_vod.infrastructure.config import config


def parse_media_tags(name, size_bytes=0, media_type='movie', *, meta=None, relative_path=''):
    return _parse_tags(name, size_bytes, media_type, meta=meta, relative_path=relative_path,
                       max_size=config.MAX_FILE_SIZE)


def _display_resolution(name, tags):
    # Ranking accepts bare numbers; an episode such as E720 is not a resolution.
    if _DIMENSIONS.search(name):
        return f"{tags['resolution']}p" if tags["tier"] != "unknown" else None
    marker = re.search(r'(?i)(?<!\d)(2160|1440|1080|720|576|480)\s*([pi])(?![a-z])', name)
    if marker:
        return marker[1] + marker[2].lower()
    if tags["tier"] == "4k" and not re.search(r'(?i)4\s*k|uhd|(?<![a-z\d])2160(?!\d)', name):
        return None
    return {"4k": "2160p", "2k": "1440p", "1080p": "1080p", "720p": "720p"}.get(tags["tier"])


def filename_spec(name):
    """Public display hints, not ranking, matching or decoder guarantees."""
    tags = parse_media_tags(name)
    resolution = _display_resolution(name or '', tags)
    dynamic = tags["dynamic_range"]
    if dynamic == "unknown" or (dynamic != "sdr" and re.search(r"(?i)SDR", name)):
        dynamic = None
    elif dynamic == "dv_profile5":
        # A DV label alone is not evidence of a particular profile.
        dynamic = "dv"
    elif dynamic == "hdr":
        if re.search(r"(?i)HDR10\+", name):
            dynamic = "hdr10+"
        elif re.search(r"(?i)HDR10", name):
            dynamic = "hdr10"
        elif re.search(r"(?i)HLG", name):
            dynamic = "hlg"

    def hint(value):
        return {"value": value, "evidence": "filename"} if value else None

    return {"resolution": hint(resolution), "dynamic_range": hint(dynamic), "video_codec": None}


def video_rank(video):
    return _rank(video, max_size=config.MAX_FILE_SIZE)
