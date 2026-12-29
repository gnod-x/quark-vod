"""Collect and merge bounded quick and deep source evidence."""

from dataclasses import dataclass

from quark_vod.application.automation.dependencies import AutomationDeps
from quark_vod.engine.matching import source_selection
from quark_vod.engine.search import search
from quark_vod.infrastructure.database import db


@dataclass(frozen=True)
class _Inspection:
    report: dict
    evidence: dict

    @property
    def exhausted(self):
        return self.evidence['inspected'] == self.evidence['candidates']

    @property
    def ordinary(self):
        return self.evidence['candidates'] - self.evidence.get('pinned', 0)


def _merge_files(found, extra):
    for episode, row in extra.items():
        if episode not in found or (row['is_4k'] and not found[episode]['is_4k']):
            found[episode] = row


def _deep_search(work, quick, pool, scan, options, deps):
    cat, title, season, episodes, aliases = work
    report, evidence = quick.report, quick.evidence
    remaining = source_selection.INSPECTION_LIMIT - evidence['inspected']
    deep_report = search.search_report_with_deep(
        title, aliases=aliases, season=season,
        episode=episodes[0] if episodes else 0, use_cache=False,
        first_report=report, force=True,
        deadline_seconds=deps.remaining_budget(search.SEARCH_DEEP_DEADLINE_SECONDS),
    )
    first_urls = {candidate.share_url for candidate in pool.candidates}
    if quick.exhausted:
        deep_offset = max(0, scan.offset - quick.ordinary)
        if (scan.round > 0
                and scan == source_selection.ScanPosition.for_staging(scan.round)):
            # A retry-derived cursor has no record of the smaller deep-only window.
            deep_offset = remaining * scan.round
    else:
        deep_offset = remaining * max(0, scan.round - 1)
    deep_scan = source_selection.ScanPosition(deep_offset, scan.round)
    deep_evidence = source_selection.inspect_candidates(
        cat, title, season, episodes, aliases, deep_report, **options, scan=deep_scan,
        include_hints=False, skip_urls=first_urls, limit=remaining,
    )
    found = dict(evidence['found'])
    _merge_files(found, deep_evidence['found'])
    covered = bool(episodes) and set(episodes).issubset(found)
    leftover = remaining - deep_evidence['inspected']
    unvisited = evidence['candidates'] - evidence['inspected']
    backfill = None
    if not covered and leftover > 0 and unvisited > 0:
        backfill = source_selection.inspect_candidates(
            *work, report, **options,
            scan=source_selection.ScanPosition(evidence['next_scan'].offset, scan.round),
            include_hints=False, skip_urls={h.share_url for h in pool.hints},
            limit=min(leftover, unvisited),
        )
    deep = _Inspection(deep_report, deep_evidence)
    return _merge_results(episodes, quick, deep, backfill, found, options)


def _merge_results(episodes, quick, deep, backfill, found, options):
    """Retain independent search completeness and advance only consumed positions."""
    report, evidence = quick.report, quick.evidence
    deep_report, deep_evidence = deep.report, deep.evidence
    pinned = evidence.get('pinned', 0)
    covered = bool(episodes) and set(episodes).issubset(found)
    matrix, require_matrix = options['matrix'], options['require_matrix']
    quick_inspected = evidence['inspected']
    quick_next = evidence['next_scan']
    extra_errors = 0
    extra_reasons = set()
    if backfill is not None:
        quick_inspected += backfill['inspected']
        quick_next = source_selection.ScanPosition(backfill['next_scan'].offset, quick_next.round)
        extra_errors = backfill.get('errors', 0)
        extra_reasons = set(backfill.get('reasons', ())) - {'source_candidate_limit'}
        _merge_files(found, backfill['found'])
        covered = bool(episodes) and set(episodes).issubset(found)
    quick_all_checked = quick_inspected == evidence['candidates']
    inspected = quick_inspected + deep_evidence['inspected']
    candidates = evidence['candidates'] + deep_evidence['candidates']
    next_scan = quick_next
    if deep_evidence['candidates'] and quick.exhausted:
        # Quick entries are revisited every round. Count them only once
        # when advancing through a longer tail of deep-only shares.
        offset = deep_evidence['next_scan'].offset
        if offset or not deep_evidence['inspected']:
            offset += quick.ordinary
        next_scan = source_selection.ScanPosition(offset, quick_next.round)
    quick_reasons = set(evidence.get('reasons', ())) | extra_reasons
    if quick_all_checked:
        quick_reasons.discard('source_candidate_limit')
    first_blocking_reasons = quick_reasons - {
        'source_missing', 'source_partial_coverage', 'source_search_partial',
    }
    first_inspection_clean = (
        not (evidence.get('errors', 0) + extra_errors)
        and not first_blocking_reasons
        and (
            evidence.get('complete', False)
            or quick_all_checked and source_selection.complete_search(report) and (matrix or not require_matrix)
            or 'source_search_partial' in quick_reasons
        )
    )
    complete = (
        first_inspection_clean
        and deep_evidence.get('complete', False)
        and source_selection.complete_search(deep_report)
        and not deep_evidence.get('errors')
    )
    merged_reasons = (quick_reasons | set(deep_evidence.get('reasons', ())))
    if covered:
        merged_reasons -= {'source_missing', 'source_partial_coverage'}
    return {
        **deep_evidence,
        'found': found,
        'covered': covered,
        'complete': complete,
        'no_source': complete and bool(episodes) and not found,
        'errors': evidence.get('errors', 0) + extra_errors + deep_evidence.get('errors', 0),
        'inspected': inspected,
        'candidates': candidates,
        'pinned': pinned,
        'next_scan': next_scan,
        'reasons': sorted(merged_reasons),
        'deep_triggered': deep_report.get('deep_triggered', False),
    }


def source_evidence(cat, title, season, episodes, aliases=(), *, require_matrix=False, transfer=None,
                    table=(), tmdb_id=0, scan=source_selection.ScanPosition(), deps=None):
    """Verify exact files. No-source is a scoped result, never a global assertion."""
    deps = deps or AutomationDeps()
    report = search.search_report(title, aliases=aliases, season=season,
                                  episode=episodes[0] if episodes else 0, use_cache=False,
                                  deadline_seconds=deps.remaining_budget(search.SEARCH_DEADLINE_SECONDS),
                                  retry_round=scan.round)
    matrix = False
    if require_matrix:
        from quark_vod.engine.search.panshare_matrix import source_snapshot
        snapshot, error = source_snapshot()
        providers = {getattr(n, 'provider', '') for n in snapshot.enabled_nodes}
        matrix = not error and {'html', 'tg_web', 'pansou'}.issubset(providers)
    pool = source_selection.inspection_pool(cat, title, season, episodes, aliases, report)
    reserve_deep = (
        4
        if (scan.round >= 1
            and len(pool.candidates) >= source_selection.INSPECTION_LIMIT
            and search.deep_search_allowed(report))
        else 0
    )
    quick_limit = (
        max(len(pool.hints), source_selection.INSPECTION_LIMIT - reserve_deep)
        if reserve_deep
        else source_selection.INSPECTION_LIMIT
    )
    work = (cat, title, season, episodes, aliases)
    options = dict(factory=deps.client_factory, preferred=transfer, table=table, tmdb_id=tmdb_id,
                   require_matrix=require_matrix, matrix=matrix)
    evidence = source_selection.inspect_candidates(
        *work, report, **options, scan=scan, pool=pool, limit=quick_limit)
    remaining = source_selection.INSPECTION_LIMIT - evidence['inspected']
    needs_deep = (
        not search.report_has_high_score(
            report, title, aliases=aliases, season=season,
            episode=episodes[0] if episodes else 0,
        ) or not evidence['covered']
    )
    if remaining > 0 and needs_deep and search.deep_search_allowed(report):
        quick = _Inspection(report, evidence)
        evidence = _deep_search(work, quick, pool, scan, options, deps)
    found = evidence['found']
    for ep, row in found.items():
        db.save_source_audit(cat, title, season, ep, has_quark_source=1, is_4k=int(row['is_4k']),
            best_share_url=row['share_url'], best_share_title=row['share_title'],
            check_status='valid_4k' if row['is_4k'] else 'valid_hd', preserve_manual=True)
    if evidence['complete']:
        for ep in set(episodes) - found.keys():
            db.save_source_audit(cat, title, season, ep, has_quark_source=0, is_4k=0,
                                 check_status='no_source', preserve_manual=True)
    return evidence
