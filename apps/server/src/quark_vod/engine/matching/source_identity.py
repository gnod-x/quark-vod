"""Deterministic source identity and its existing entry points.

Names are evidence. Callers own provider reads, saves, and locking protocols.
"""

from dataclasses import dataclass, replace

from quark_vod.domain.source_identity_rules import (
    PARSER_VERSION, SUBTITLE_EXTS, MatchDecision, ParsedRelease, WorkContext,
    file_key, fingerprint, is_candidate_video, parse_release, resolution_state,
)
from quark_vod.domain.transfer_errors import REASONS, TransferFailed
from quark_vod.engine.matching.source_identity_candidates import candidate_video, select_candidates
from quark_vod.engine.matching.source_identity_index import (
    DirectoryIndex, IdentityOps, _INDEX_LOCK, directory_index as _directory_index,
    inventory_fingerprint, season_profile,
)
from quark_vod.engine.matching.source_identity_labels import (
    TitleEvidence, _compact,
    _share_title_trusted, _year_conflict, label_identity, normalize_identity_text,
)
__all__ = [
    "PARSER_VERSION", "REASONS", "SUBTITLE_EXTS", "DirectoryIndex", "MatchDecision",
    "ParsedRelease", "Resolution", "TitleEvidence", "TransferFailed", "WorkContext", "directory_index",
    "file_key", "fingerprint", "inventory_fingerprint", "is_candidate_video",
    "label_identity", "normalize_identity_text", "parse_release", "resolve_inventory",
]

@dataclass
class Resolution:
    matches: list
    decisions: dict
    state: str
    inventory_revision: str
    ai_identity: dict | None = None
    selection_code: str = ""

def resolve_inventory(transfer, files, context, *, selected_fid='', share_title='',
                      preferred_dir='', preferred_tier='', complete=True, bindings=None,
                      inventory_revision=None):
    result = _classify_inventory(
        transfer, files, context, share_title=share_title, preferred_dir=preferred_dir,
        preferred_tier=preferred_tier, complete=complete, bindings=bindings,
        inventory_revision=inventory_revision,
    )
    if not selected_fid:
        return result
    # Filtering a package must never create evidence of uniqueness. Decisions
    # are about the full inventory even when no matching file can be returned.
    targets = [item for item in files if str(item.get("fid", "")) == str(selected_fid)]
    if len(targets) != 1:
        return replace(result, matches=[], state="conflict", selection_code="selection_stale")
    key = file_key(targets[0])
    decision = result.decisions[key]
    return replace(result, matches=[m for m in result.matches if file_key(m["share"]) == key],
                   state=decision.state, selection_code=decision.code)


def _classify_inventory(transfer, files, context, *, share_title, preferred_dir,
                        preferred_tier, complete, bindings, inventory_revision):
    index = directory_index(files, context, transfer=transfer, revision=inventory_revision)
    if context.metadata_issue:
        decision = MatchDecision("conflict", "metadata_conflict", REASONS["metadata_conflict"][1])
        return Resolution([], {file_key(item): decision for item in files}, "conflict", index.revision)
    decision_key = fingerprint([context.revision, context.episode, context.aired,
                       context.episode_title, context.episode_offset,
                       complete, share_title, preferred_dir, preferred_tier,
                       # Inventory revisions stay order-independent for persisted selections.
                       # Cached ranking and decision iteration also depend on input order.
                       [file_key(item) for item in files],
                       sorted((str(key), value) for key, value in (bindings or {}).items())])
    with _INDEX_LOCK:
        cached = index.decisions.get(decision_key)
    if cached is not None:
        chosen, decisions = cached
        actual = {file_key(item): item for item in files}
        matches = [candidate_video(actual[item_key], context.episode, episode)
                   for item_key, episode in chosen]
        return Resolution(matches, dict(decisions), resolution_state(bool(matches), decisions, complete), index.revision)
    rejected = {}
    matches = _select_candidates(transfer, files, context.title, context.season, context.episode,
        aliases=context.aliases, variant=context.variant, complete=complete,
        episode_offset=context.episode_offset, aired=context.aired, share_title=share_title,
        preferred_dir=preferred_dir, preferred_tier=preferred_tier,
        episode_title=context.episode_title, _rejected=rejected, _context=context,
        _index=index,
        _bindings=bindings or {})
    matched = {file_key(video['share']) for video in matches}
    decisions = {}
    for item in files:
        key = file_key(item)
        code = rejected.get(key, 'identity')
        state, message = REASONS[code]
        decisions[key] = (MatchDecision('matched', 'matched', '') if key in matched
                          else MatchDecision(state, code, message))
    # Cache exact row references and decisions, never upstream file tokens. Each
    # use attaches freshly enumerated file objects for save-time validation.
    if len(decisions) <= 2000:
        with _INDEX_LOCK:
            index.decisions[decision_key] = ([(file_key(video['share']), video.get('_confirmed_episode'))
                                     for video in matches], dict(decisions))
            while len(index.decisions) > 8 or sum(len(value[1]) for value in index.decisions.values()) > 2000:
                index.decisions.popitem(last=False)
    return Resolution(matches, decisions, resolution_state(bool(matches), decisions, complete), index.revision)

def directory_index(files, context, *, transfer=None, revision=None):
    return _directory_index(files, context, transfer=transfer, revision=revision, parse_release=parse_release)


def _ops():
    return IdentityOps(label_identity, is_candidate_video, parse_release)


def _season_profile(files, context, index, variant, structure, share_trusted=False):
    return season_profile(
        files, context, index, variant, structure, share_trusted,
        ops=_ops(),
    )


def _select_candidates(self, files, title, season, episode, *, aliases=(), variant="",
                       complete=True, episode_offset=0, aired="", share_title="",
                       preferred_dir="", preferred_tier="", episode_title="", _rejected=None,
                       _context=None, _index=None, _bindings=None):
    context = _context or WorkContext(
        title, season, episode, aliases=aliases, variant=variant, aired=aired,
        episode_title=episode_title, episode_offset=episode_offset,
    )
    return select_candidates(
        self, files, context, complete=complete, share_title=share_title,
        preferred_dir=preferred_dir, preferred_tier=preferred_tier,
        rejected=_rejected if _rejected is not None else {}, index=_index, bindings=_bindings or {},
        ops=_ops(), season_profile=_season_profile,
    )
