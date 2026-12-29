"""Kind and ordering rules over pre-scored candidates and exact file evidence."""

import re

from quark_vod.domain.identity import strip_invisible
from quark_vod.domain.media_quality import TIERS


def sanitize_title(text):
    """工业级文本正规化管道：
    1. 彻底清除 Unicode 格式控制符/零宽空格/方向符/非标准空格（彻底消灭 \\u200b 等）；
    2. 剥离末尾可能存在的年份标记，如 ' (2025)', '（2026）'；
    3. 规范化连续空白为单个空格并两端 strip。
    """
    if not text:
        return ""
    s = strip_invisible(text)
    s = re.sub(r"\s*[(（]\d{4}[)）]\s*$", "", s)
    return s.strip()


def matches_kind(result, cat):
    names = ' '.join(getattr(result, 'names', [result.name]))
    if ('动漫' in cat or '动画' in cat) and re.search(r'真人|剧版|电视剧', names):
        return False
    if ('剧' in cat or '电影' in cat or '综艺' in cat or cat == '欧美大片') and re.search(r'动漫版|动画版|沙雕版', names):
        return False
    return True


def rank_scored_candidates(scored, cat, quality_level):
    """Apply kind and score gates, then a stable sort to already scored candidates."""
    accepted = [(score, candidate) for score, candidate in scored
                if score >= 30 and candidate.share_url and matches_kind(candidate, cat)]
    accepted.sort(key=lambda pair: (
        -(pair[0] >= 85), -int(quality_level(pair[1].name) == "4k"),
        -pair[0], pair[1].share_url,
    ))
    return [candidate for _, candidate in accepted]


def extract_dir_prefix(relative_path: str) -> str:
    parts = [part.strip() for part in str(relative_path or '').replace('\\', '/').split('/')[:-1]
             if part.strip() and part.strip() not in ('.', '..')]
    return '/'.join(parts).strip('/')


def tier_preference_key(actual_tier: str, preferred_tier: str) -> tuple:
    actual = actual_tier if actual_tier in TIERS else 'unknown'
    preferred = preferred_tier if preferred_tier in TIERS else 'unknown'
    if preferred == 'unknown':
        return (0, 0, 0)
    order = list(TIERS)
    ai, pi = order.index(actual), order.index(preferred)
    return (int(actual == preferred), -abs(ai - pi), int(ai < pi))


def dir_affinity(relative_path: str, preferred_dir: str) -> int:
    if not preferred_dir:
        return 0
    parent = extract_dir_prefix(relative_path)
    preferred = '/'.join(part for part in str(preferred_dir).replace('\\', '/').strip('/').split('/')
                         if part and part not in ('.', '..'))
    if parent.casefold() == preferred.casefold():
        return 2
    parent_parts = [part for part in parent.split('/') if part]
    preferred_parts = [part for part in preferred.split('/') if part]
    if parent_parts and preferred_parts and (
            parent_parts[0].casefold() == preferred_parts[0].casefold()
            or parent_parts[-1].casefold() == preferred_parts[-1].casefold()):
        return 1
    return 0


def order_ranked_candidates(candidates, ranked, preference=None):
    """Promote inspected candidates while retaining deterministic fallbacks.

    ``ranked`` entries are ``(quality_tier, file_score, candidate)``. A season
    preference changes the tier comparison only. Exact identity and provider
    admission have already been checked by the caller.
    """
    if not ranked:
        return list(candidates)
    # Preview futures may finish out of order. Preserve search order for ties.
    positions = {id(item): index for index, item in enumerate(candidates)}
    ranked = sorted(ranked, key=lambda row: positions[id(row[2])])
    if preference and preference.get("preferred_tier") not in ("", "unknown", None):
        ordered = [
            candidate
            for _, _, candidate in sorted(
                ranked,
                key=lambda row: (
                    tier_preference_key(row[0], preference["preferred_tier"]),
                    row[1],
                ),
                reverse=True,
            )
        ]
    else:
        ordered = [
            candidate
            for _, _, candidate in sorted(
                ranked,
                key=lambda row: row[1],
                reverse=True,
            )
        ]
    promoted = {id(candidate) for candidate in ordered}
    return ordered + [
        candidate for candidate in candidates if id(candidate) not in promoted
    ]
