from __future__ import annotations

"""
Short-lived cache (PAGE_COUNTERS_CACHE_SECONDS, default 60 s) for page-wide counters: the All Leads view tabs,
the Retry Assignments counts and the sidebar follow-up badges. Nothing invalidates them; they catch up within
the TTL. Keys always carry the viewer's scope so admins and other roles (or two telecallers) never share a
number: 'admin' for admins / superusers, otherwise the role, plus the user id for per-user counts.
"""

from django.conf import settings
from django.core.cache import cache

KEY_PREFIX = 'pagecount'


def ttl() -> int:
    return int(getattr(settings, 'PAGE_COUNTERS_CACHE_SECONDS', 60) or 0)


def role_scope(user) -> str:
    if getattr(user, 'is_superuser', False) or getattr(user, 'is_admin_user', False):
        return 'admin'
    return f"role-{getattr(user, 'role', '') or 'none'}"


def cached(parts, compute):
    """compute() once per TTL for this key (parts: strings / ids); TTL 0 = no caching."""
    seconds = ttl()
    if seconds <= 0:
        return compute()
    key = ':'.join([KEY_PREFIX, *(str(p) for p in parts)])
    value = cache.get(key)
    if value is None:
        value = compute()
        cache.set(key, value, seconds)
    return value
