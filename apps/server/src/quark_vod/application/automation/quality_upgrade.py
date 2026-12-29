"""Inspect exact higher quality files and hand them to protected source replacement."""

from functools import partial
from pathlib import Path

from quark_vod.application.automation.dependencies import AutomationDeps
from quark_vod.domain.transfer_state import pending_save
from quark_vod.engine.matching import source_selection
from quark_vod.engine.search import search
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.library import protection
from quark_vod.infrastructure.storage import job_store
from quark_vod.integrations.strm import strm_manager


def _upgrade_file_quality(name, size, media_type, *, meta=None):
    """Score exact file labels and size; never promote a share-title hint."""
    import re
    from quark_vod.engine.quality.quality import parse_media_tags, quality_hint
    if not name or not size or int(size) <= 0:
        return None
    tags = parse_media_tags(name, size, media_type, meta=meta)
    if meta:
        from quark_vod.engine.quality.quality import video_quality_hint
        tags["level"] = video_quality_hint(meta)["level"]
    else:
        tags["level"] = quality_hint(name)["level"]
    # Core V2 already rewards dual audio/effects; distinguish explicit HDR10+.
    tags['score'] += 8 if re.search(r'(?i)HDR[ ._-]*10\+', name) else 0
    return tags


def _old_upgrade_quality(row, *, deps=None):
    """Only the completed exact file, tied to this audit source, proves old HD."""
    from quark_vod.infrastructure.drives.catalogue import canonical_share
    if row['check_status'] not in ('valid_hd', 'selected_file'):
        return None
    variant = dict(row).get('variant', '')
    current = db.find_done_transfer(row['cat'], row['title'], row['season'], row['episode'], variant=variant)
    if not current or current['id'] != row['saved_id'] or pending_save(current):
        return None
    source = canonical_share(current['share_url'] or '')
    if not source or source != canonical_share(row['best_share_url'] or ''):
        return None
    name = Path(current['remote_path'] or '').name
    score = (deps or AutomationDeps()).file_quality or _upgrade_file_quality
    tags = score(name, current['file_size'], 'tv' if row['episode'] else 'movie')
    return tags if tags and tags['level'] == 'hd' and 0 < tags['resolution'] < 2160 else None


def _find_upgrade(row, variant, old_quality, deps):
    """Compare exact files across quick and deep searches, inspecting each URL once."""
    from quark_vod.engine.quality.quality import matches_variant

    score = deps.file_quality or _upgrade_file_quality
    search_title, aliases = strm_manager.library_search_identity(
        row['cat'], row['title'], row['season'])
    report = search.search_report(
        search_title, aliases=aliases, season=row['season'],
        episode=row['episode'], use_cache=False)
    if not search.report_has_high_score(
            report, search_title, aliases=aliases, season=row['season'],
            episode=row['episode']):
        report = search.search_report_with_deep(
            search_title, aliases=aliases, season=row['season'],
            episode=row['episode'], use_cache=False, first_report=report)
    if report['partial']:
        return None
    candidates = search.rank_candidates(
        report['results'], search_title, row['season'], row['episode'], row['cat'],
        aliases=aliases)
    best = None
    attempted = set()

    def inspect_upgrade_candidates(proposals):
        nonlocal best
        for proposed in proposals[:8]:
            if proposed.share_url == row['best_share_url'] or proposed.share_url in attempted:
                continue
            attempted.add(proposed.share_url)
            try:
                with source_selection.inspect_library_candidate(
                    row, proposed, search_title, aliases, factory=deps.client_factory,
                ) as (context, selected):
                    if not selected:
                        continue
                    exact = selected.get('share') or {}
                    name = exact.get('file_name') or selected.get('name', '')
                    size = exact.get('size') or selected.get('size') or 0
                    fid = str(exact.get('fid') or '')
                    quality = score(
                        name, size, 'tv' if row['episode'] else 'movie', meta=exact)
                    if (not fid or not quality or quality['level'] != '4k'
                            or not matches_variant(quality, variant)
                            or quality['dv_requires_support'] and variant in ('', 'sdr')
                            or quality['score'] <= old_quality['score']):
                        continue
                    if best is None or quality['score'] > best[0]:
                        from quark_vod.engine.matching.selection_snapshot import capture
                        work = {"item": {"cat": row["cat"]}, "folder": row["title"],
                                "season": row["season"], "episode": row["episode"],
                                "variant": variant}
                        preview = capture(work, context, proposed, exact)
                        best = (quality['score'], proposed, fid, preview)
            except Exception:
                continue

    inspect_upgrade_candidates(candidates)
    if best is None and not report.get('deep_triggered') and search.deep_search_allowed(report):
        deep_report = search.search_report_with_deep(
            search_title, aliases=aliases, season=row['season'],
            episode=row['episode'], use_cache=False, first_report=report, force=True)
        if deep_report.get('partial'):
            return None
        deep_candidates = search.rank_candidates(
            deep_report['results'], search_title, row['season'], row['episode'],
            row['cat'], aliases=aliases)
        inspect_upgrade_candidates(deep_candidates)
    return best


def quality_upgrade(limit=10, *, deps=None):
    """Replace protected, proven HD only with a higher-scored compatible 4K file."""
    from quark_vod.application.cinema.gateway import replace_source
    deps = deps or AutomationDeps()
    old_score = deps.old_quality or partial(_old_upgrade_quality, deps=deps)
    stats = {'checked': 0, 'upgraded': 0, 'deferred': 0}
    with deps.maintenance_window():
        protected = protection.pruning_titles()
    if limit <= 0:
        return stats
    try:
        with job_store.locked() as directory:
            state = job_store.read_json(directory, 'quality-upgrade-cursor.json') or {}
            cursor = state.get('after_id', 0)
            if type(cursor) is not int or not 0 <= cursor < 2**63:
                raise ValueError('invalid upgrade cursor')
    except (job_store.AutomationError, AttributeError, ValueError):
        return {**stats, 'errors': 1, 'partial': True}
    rows = db.upgrade_candidates(cursor, max(500, limit))
    for row in rows:
        if stats['checked'] >= limit:
            break
        cursor = row['saved_id']
        if not protection.title_protected(row['title'], protected, row['cat']):
            continue
        stats['checked'] += 1
        try:
            variant = dict(row).get('variant', '')
            if not source_selection.allows_4k_upgrade(row['cat'], row['title'], row['season'], variant):
                stats['deferred'] += 1
                continue
            old_quality = old_score(row)
            if not old_quality:
                stats['deferred'] += 1
                continue
            best = _find_upgrade(row, variant, old_quality, deps)
            if best:
                with deps.maintenance_window():
                    still_protected = protection.title_protected(
                        row['title'], protection.pruning_titles(), row['cat'],
                    )
                    if (not still_protected
                            or not source_selection.allows_4k_upgrade(row['cat'], row['title'], row['season'], variant)
                            or old_score(row) != old_quality):
                        stats['deferred'] += 1
                        continue
                _, candidate, selected_fid, preview = best
                result = replace_source(row['cat'], row['title'], row['season'], row['episode'],
                                        candidate, reason='quality_upgrade', variant=variant,
                                        selected_fid=selected_fid, selection=preview, expected_saved_id=row['saved_id'])
                if result.get('ok') and result.get('state') == 'ready':
                    stats['upgraded'] += 1
                    try:
                        deps.notify('quality_upgraded', '画质已升级', row['title'] + ' 已换用更高综合分的 4K 片源。', 'P2')
                    except Exception:
                        stats.update(errors=1, partial=True)
                else:
                    stats['deferred'] += 1
            else:
                stats['deferred'] += 1
        except Exception:
            stats['deferred'] += 1
    if rows:
        try:
            with job_store.locked() as directory:
                job_store.write_json(directory, 'quality-upgrade-cursor.json',
                                    {'after_id': cursor})
        except job_store.AutomationError:
            stats.update(errors=1, partial=True)
    return stats
