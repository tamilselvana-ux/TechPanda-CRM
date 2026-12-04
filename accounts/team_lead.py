from __future__ import annotations

"""
Telecaller Lead (UserRole.TELECALLER_LEAD): manages a team of telecallers.

Team = the user's team_telecallers; an empty list means ALL telecallers.
Scope = leads assigned to a team telecaller (any branch) + unassigned leads (no telecaller and no counselor,
any branch). Every permission check for this role goes through this module, and the middleware
(accounts.middleware_team_lead) refuses every page / API that is not on its allow-list.
"""

from django.db.models import Q

from .models import User, UserRole


def is_team_lead(user) -> bool:
    return bool(getattr(user, 'is_authenticated', False) and getattr(user, 'role', None) == UserRole.TELECALLER_LEAD
                and not getattr(user, 'is_superuser', False))


def team_telecallers(user, active_only=False):
    """The team's telecallers (explicit list, or every telecaller when the list is empty)."""
    qs = user.team_telecallers.filter(role=UserRole.TELECALLER)
    if not qs.exists():
        qs = User.objects.filter(role=UserRole.TELECALLER)
    if active_only:
        qs = qs.filter(is_active=True)
    return qs.order_by('first_name', 'username')


def team_telecaller_ids(user) -> list:
    cached = getattr(user, '_team_telecaller_ids', None)
    if cached is None:
        cached = list(team_telecallers(user).values_list('id', flat=True))
        user._team_telecaller_ids = cached
    return cached


def unassigned_q(prefix: str = '') -> Q:
    return Q(**{f'{prefix}assigned_telecaller__isnull': True, f'{prefix}assigned_counselor__isnull': True})


def lead_scope_q(user, prefix: str = '') -> Q:
    """Q over Lead (or over a model with a lead FK when prefix='lead__') for this team lead's leads."""
    return Q(**{f'{prefix}assigned_telecaller_id__in': team_telecaller_ids(user)}) | unassigned_q(prefix)


def in_scope(user, lead) -> bool:
    if lead is None:
        return False
    if lead.assigned_telecaller_id:
        return lead.assigned_telecaller_id in team_telecaller_ids(user)
    return not lead.assigned_counselor_id


def is_team_telecaller(user, telecaller) -> bool:
    return (telecaller is not None and getattr(telecaller, 'role', None) == UserRole.TELECALLER
            and telecaller.pk in team_telecaller_ids(user))
