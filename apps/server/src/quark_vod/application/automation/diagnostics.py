"""Shared reporting for incomplete automation attempts."""

import urllib.error

from quark_vod.infrastructure.database.coordination import Busy


def _record_issue(stats, result):
    stats['errors'] += 1
    reasons = sorted(set(result.get('reasons') or ['source_incomplete']))
    for reason in reasons:
        counts = stats['error_counts']
        counts[reason] = counts.get(reason, 0) + 1
    return reasons[0]


def _failure_kind(exc):
    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
        return 'upstream_unavailable'
    if isinstance(exc, Busy):
        return 'resource_busy'
    if isinstance(exc, (KeyError, TypeError, ValueError)):
        return 'metadata_invalid'
    return 'operation_failed'
