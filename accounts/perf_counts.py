from __future__ import annotations

"""
Per-user counts for performance tables and staff lists without one query that joins several related tables.

A query like User.annotate(Count('telecaller_leads', distinct=True), Count('telecaller_calls', distinct=True), ...)
joins every related table at once, so each user gets leads x calls x follow-ups rows before COUNT(DISTINCT) folds
them back (minutes at ~95k leads). Here each related table is counted with its own GROUP BY over just the users on
the page, and the numbers are attached to the user objects.
"""

import hashlib

from django.core.cache import cache
from django.db.models import Count

CACHE_SECONDS = 300


def grouped(qs, field: str, **aggregates) -> dict:
    """{field value: {name: count}} from one GROUP BY; aggregates default to n=Count('id')."""
    aggregates = aggregates or {'n': Count('id')}
    rows = qs.order_by().values(field).annotate(**aggregates)
    return {r[field]: {k: r[k] for k in aggregates} for r in rows if r[field] is not None}


def attach(users, counts: dict, names) -> list:
    """Set each name on every user from counts[name][user.id] (0 when missing); returns the users as a list."""
    users = list(users)
    for u in users:
        for name in names:
            setattr(u, name, counts.get(name, {}).get(u.id, 0))
    return users


def cached(prefix: str, ids, build, seconds: int = CACHE_SECONDS):
    """build() cached for `seconds` per sorted id set (dashboards; staff lists stay live)."""
    ids = sorted(set(ids))
    key = f'{prefix}:' + hashlib.sha1(','.join(map(str, ids)).encode()).hexdigest()
    value = cache.get(key)
    if value is None:
        value = build(ids)
        cache.set(key, value, seconds)
    return value
