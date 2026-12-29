"""Resolve per-episode evidence and rank eligible inventory rows."""

from collections import Counter
import os
import re

from quark_vod.domain.candidate_rules import dir_affinity, tier_preference_key
from quark_vod.domain.identity import split_title
from quark_vod.domain.media_quality import video_quality_hint, video_rank
from quark_vod.domain.season_coverage import air_date_markers, variety_episode_label
from quark_vod.domain.source_identity_rules import (
    file_key, release_name, release_path, release_size, strip_specs, unresolved_reason,
)
from quark_vod.engine.matching.source_identity_index import (
    EpisodeTarget, FileEvidence, IdentityOps, InventoryGate, inventory_evidence, season_profile,
)
from quark_vod.engine.matching.source_identity_labels import (
    _compact, _known_name_spans, _part_conflict, _release_suffix_known,
    _share_title_trusted, _without_release_years,
)
from quark_vod.engine.matching.text_normalization import trusted_initial_alias
from quark_vod.engine.transfer.transfer_runtime import _is_structural_subdir
from quark_vod.infrastructure.config import config


def _movie_parent_tech_match(video, context, share_title, ops=IdentityOps()):
    """Allow pure-tech movie leaves under an unambiguously trusted work parent."""
    parent_labels = (video.get('path') or '').split('/')[:-1]
    trusted_indexes = [
        i for i, parent in enumerate(parent_labels)
        if ops.label_identity(parent, context, parent=True).matched
    ]
    share_trusted = _share_title_trusted(share_title, context)
    share_path_safe = share_trusted and all(
        not parent.strip() or ops.label_identity(parent, context, parent=True).matched
        or _is_structural_subdir(parent, 0)
        for parent in parent_labels
    )
    if not trusted_indexes and not share_path_safe:
        return False
    identity_parents = parent_labels[trusted_indexes[-1] + 1:] if trusted_indexes else parent_labels
    if any(
        not _is_structural_subdir(parent, 0)
        and not ops.label_identity(parent, context, parent=True).matched
        for parent in identity_parents
    ):
        return False
    stem = os.path.splitext(video['name'])[0]
    if not trusted_indexes and _part_conflict(stem, context):
        return False
    cleaned = _without_release_years(stem, context.names)
    cleaned = re.sub(r'\[[0-9A-Fa-f]{8}\]\s*$', '', cleaned.strip())
    cleaned = re.sub(r'\(\d+\)\s*$', '', cleaned.strip())
    cleaned = strip_specs(cleaned, _known_name_spans(cleaned, context.names))
    if not _compact(cleaned):
        return False
    return _release_suffix_known(cleaned, context)


def candidate_video(item, episode, confirmed_episode):
    video = {
        'path': release_path(item), 'name': release_name(item), 'size': release_size(item),
        'share': item, 'media_type': 'tv' if episode else 'movie',
    }
    if confirmed_episode is not None:
        video['_confirmed_episode'] = confirmed_episode
    return video


def _suffix_conflict(suffix, context, issue, binding):
    if re.match(r'\s*[-~～+]\s*\d{1,4}\b', suffix):
        return 'edition'
    if re.search(
        r"(?i)(?<![A-Za-z0-9])(?:Director(?:[ ._-]*['’]?s)?[ ._-]*Cut"
        r"|Theatrical(?:[ ._-]*(?:Cut|Edition|Version))?"
        r"|Extended(?:[ ._-]*(?:Cut|Edition|Version))?"
        r"|Uncut|Unrated|Version[ ._-]*\d+)(?![A-Za-z0-9])", suffix,
    ):
        return 'edition'
    if re.search(r'花絮|预告|特辑|采访|幕后|番外|彩蛋|纯享|看点|解说|速看|试看|(?i:\b(?:MV|OP|ED|NCOP|NCED|PV|CM)\b)', suffix):
        return 'extras'
    if issue and re.search(r'加更|加码|日记|岛民可见|会员', suffix):
        return 'extras'
    if context.season and re.search(
            r'(?i)(?<![A-Za-z])(?:Anime|Movie|OVA|OAD|SP|Special|Live[ ._-]*Action)(?![A-Za-z])', suffix):
        return 'edition'
    if suffix and not binding and not _release_suffix_known(suffix, context):
        return 'identity'


def _episode_identity(row, issue):
    ctx, gate = row.context, row.gate
    if reason := _suffix_conflict(row.suffix, ctx, issue, row.binding):
        return reason
    title = re.sub(r'(?i)(?:第\s*\d+\s*季|Season\s*\d{1,2}|\bS0*\d{1,2}\b)', '', row.title, count=1)
    title = _without_release_years(title, ctx.names)
    title = re.sub(r'(?i)\b(?:4k|2160p?|1080p?|720p?|hdr\d*|web[- ]?dl|bluray|remux)\b', '', title)
    title = title.strip(' ._-()[]')
    if not title:
        return None if row.binding or row.inherited else 'identity'
    if gate.ops.label_identity(title, ctx, evidence_text=row.name).matched:
        return None
    inherit = row.inherited and not any(
        re.search(r'[一-龥]', p) and not gate.trusted(p) and not _is_structural_subdir(p, ctx.season)
        for p in row.inner
    )
    if inherit and not row.explicit and not issue:
        bare = re.match(r'^0*(\d{1,4})(?:~|(?:\s*[._\- ]*\s*))(.+)$', title)
        if bare:
            number, tail = int(bare[1]), bare[2].strip()
            if 1 <= number <= 2500 and (not _compact(tail) or _release_suffix_known(tail, ctx)):
                if number != ctx.episode:
                    return 'episode'
                title = str(number)
                if gate.ops.label_identity(title, ctx, evidence_text=row.name).matched:
                    return None
    # A binding cannot override a conflicting bare number with a known technical tail.
    if row.binding:
        return None
    numeric = re.fullmatch(r'0*\d{1,4}', title)
    if inherit and not numeric and _compact(title) and _release_suffix_known(title, ctx):
        return None
    # Unknown Latin translations can inherit an exact parent, but a conflicting
    # adaptation or another Asian title needs independent identity evidence.
    alias = trusted_initial_alias(ctx.title, row.path, year=split_title(ctx.title)[1],
                                  season=ctx.season, episode=ctx.episode)
    if numeric:
        if alias or (inherit and int(title) == ctx.episode):
            row.confirmed = ctx.episode
            return None
    elif alias or (inherit and not re.search(
            r'(?i)[一-龥\uac00-\ud7af\u3040-\u30ff]|\b(?:OVA|OAD|SP|Special|Movie|Anime|Live[ ._-]*Action)\b|\d',
            title)):
        return None
    return 'identity'


def _evaluate(item, gate, target, binding):
    row = FileEvidence(gate, item, binding)
    reason = row.evaluate(item, target)
    ctx = gate.context
    if not reason and ctx.episode:
        reason = _episode_identity(row, target.issue)
    if reason:
        return None, reason
    confirmed = binding['episode'] if binding else row.confirmed
    if ctx.episode and confirmed is None:
        confirmed = gate.ops.parse_release(row.episode_name, ctx.season).episode
        if confirmed is None:
            return None, 'episode_unknown'
    # Surviving rows can still miss the target in the transfer matcher.
    return candidate_video(item, ctx.episode, confirmed), 'episode'


def _movie_features(files, videos, gate, share_title, bindings, rejected):
    threshold = 350 * 1024**2
    features = []
    for video in videos:
        if video['size'] < threshold:
            rejected[file_key(video['share'])] = 'short'
        else:
            features.append(video)
    # Count before filtering by requested variant or ID.
    if share_title and sum(
        1 for item in files if not item.get("dir") and release_size(item) >= threshold
        and gate.ops.is_candidate_video(release_name(item), release_size(item))
    ) != 1:
        share_title = ''
    eligible = []
    for video in features:
        stem = os.path.splitext(video['name'])[0]
        key = file_key(video['share'])
        if (gate.ops.label_identity(stem, gate.context).matched or key in bindings
                or _movie_parent_tech_match(video, gate.context, share_title, gate.ops)):
            eligible.append(video)
        else:
            reason = unresolved_reason(stem)
            if reason == 'identity' and len(features) > 1:
                reason = 'multiple_unproven_features'
            rejected[key] = reason
    return eligible


def _rank(matches, preferred_dir, preferred_tier, share_title):
    if not matches or not (preferred_dir or preferred_tier):
        return matches
    return sorted(matches, key=lambda video: (
        dir_affinity(video.get('path') or video.get('relative_path') or video.get('file_name', ''), preferred_dir),
        tier_preference_key(video_quality_hint(
            video.get('share') or video, relative_path=video.get('path') or video.get('relative_path', ''),
            share_title=share_title).get('tier', 'unknown'), preferred_tier),
        video_rank(video, max_size=config.MAX_FILE_SIZE)), reverse=True)


def select_candidates(transfer, files, context, *, complete=True, share_title='', preferred_dir='',
                      preferred_tier='', rejected=None, index=None, bindings=None, ops=IdentityOps(),
                      season_profile=season_profile):
    """Filter full inventories, retaining the first rejection for every file key."""
    rejected = {} if rejected is None else rejected
    bindings = bindings or {}
    season, episode = context.season, context.episode
    if index is None:
        numbers, structure = inventory_evidence(files, season, transfer)
    else:
        numbers, structure = index.episode_numbers, index.structure
    dates = air_date_markers(context.aired or '')
    target = EpisodeTarget(transfer, numbers, episode in numbers.values(),
                           variety_episode_label(context.episode_title), dates[0][1] if len(dates) == 1 else '')
    trusted = _share_title_trusted(share_title, context)
    profile = None
    if season > 0 and episode and index is not None:
        profile = season_profile(files, context, index, context.variant, structure, trusted)
    gate = InventoryGate(context, structure, trusted, ops, dict(profile.parent_trusted) if profile else {})
    fast = (profile is not None and not target.issue and not (context.episode_title or '').startswith('幕后')
            and not (context.episode_offset > 0 and not target.has_local))
    videos = []
    counts = Counter(file_key(item) for item in files)
    for item in files:
        key = file_key(item)
        if counts[key] > 1:
            rejected[key] = 'selection_stale'
            continue
        if fast and key not in bindings:
            fact = profile.facts.get(key)
            if fact and (fact.static_reject or fact.exact_episode not in (None, episode)):
                rejected[key] = fact.static_reject or 'episode'
                continue
        video, rejected[key] = _evaluate(item, gate, target, bindings.get(key))
        if video is not None:
            videos.append(video)
    if not episode:
        videos = _movie_features(files, videos, gate, share_title if complete else '', bindings, rejected)
    matches = transfer.match_episode_videos(videos, season, episode)
    return _rank(matches, preferred_dir, preferred_tier, share_title)
