"""Compatibility exports for the shared season and episode rules."""

from quark_vod.domain.season_coverage import (
    _AIR_DATE_RE as _AIR_DATE_RE,
    _NOISE_RE as _NOISE_RE,
    _RESIDUE_RE as _RESIDUE_RE,
    _S_YEARLIKE_RE as _S_YEARLIKE_RE,
    _VARIETY_RE as _VARIETY_RE,
    _WEAK_PATTERNS as _WEAK_PATTERNS,
    _clean_stem as _clean_stem,
    _parse_cn_number as _parse_cn_number,
    air_date_markers as air_date_markers,
    classify_by_rules as classify_by_rules,
    classify_stem as classify_stem,
    extract_episode_num as extract_episode_num,
    has_variety_label as has_variety_label,
    replace_variety_label as replace_variety_label,
    variety_episode_label as variety_episode_label,
)
