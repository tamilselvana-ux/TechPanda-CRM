from __future__ import annotations

"""
Lead Allocation Setup rules, shared by the setup page, the engine, the retry job and the tests.

* A rule group is (branch, source). source '' is the branch GENERAL rule ("All sources"); a named
  source ('Facebook', 'Website', ...) is an optional per-source override.
* A group is usable when its active rows with percentage > 0 add up to exactly 100.
* Equal split: unlocked active rows share (100 - locked total) equally, the remainder going to the
  first rows (3 rows -> 34/33/33). A row whose % was typed by hand is locked.
"""

import datetime

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

GENERAL_SOURCE = ''
GENERAL_KEY = '__all__'          # URL / form value for the general rule
GENERAL_LABEL = 'All sources'
CENTRAL_BRANCH_NAME = 'Centralized (All Branches)'

# Leads in these statuses are closed: never redistributed.
CLOSED_STATUSES = ('Converted', 'Enrolled', 'Joined', 'Lost', 'Not Interested', 'Not Joined', 'Historical')


# ---------------------------------------------------------------- sources
def parse_rule_source(raw) -> str:
    """Form / URL value -> stored source. '', '__all__', 'All sources', 'general' -> '' (general rule)."""
    from .models import normalize_lead_source
    value = str(raw or '').strip()
    if value.lower() in ('', GENERAL_KEY, GENERAL_LABEL.lower(), 'all', 'general', 'branch general', 'default'):
        return GENERAL_SOURCE
    return normalize_lead_source(value) or value


def source_key(source: str) -> str:
    return source or GENERAL_KEY


def source_label(source: str) -> str:
    return source or GENERAL_LABEL


def rule_source_q(source: str, field: str = 'source') -> Q:
    """Lead filter for a rule source ('' matches every lead)."""
    if not source:
        return Q()
    return Q(**{f'{field}__iexact': source})


# ---------------------------------------------------------------- split
def equal_split(n: int, total: int = 100) -> list:
    """n shares of `total` as equal as possible, larger shares first: 3 -> [34, 33, 33]."""
    if n <= 0:
        return []
    total = max(0, int(total))
    base, extra = divmod(total, n)
    return [base + 1 if i < extra else base for i in range(n)]


def resplit(rows: list) -> list:
    """
    rows: [{'id': .., 'active': bool, 'locked': bool, 'pct': int}, ...] in display order.
    Returns the rows with 'pct' recomputed: inactive -> 0, locked keep theirs, unlocked active rows share
    the rest equally (never below 0). Same rule as the page's JavaScript.
    """
    out = [dict(r) for r in rows]
    locked_total = sum(int(r.get('pct') or 0) for r in out if r.get('active') and r.get('locked'))
    unlocked = [r for r in out if r.get('active') and not r.get('locked')]
    for r, share in zip(unlocked, equal_split(len(unlocked), max(0, 100 - locked_total))):
        r['pct'] = share
    for r in out:
        if not r.get('active'):
            r['pct'] = 0
    return out


# ---------------------------------------------------------------- groups
def group_rows(branch, source):
    from .models import TelecallerLeadSetup
    return TelecallerLeadSetup.objects.filter(branch=branch, source=source)


def group_total(branch, source) -> int:
    return sum(r.assignment_percentage for r in group_rows(branch, source).filter(is_active=True))


def group_error(branch, source):
    """None when the group is valid: active rows total exactly 100, or no active row at all (rule off)."""
    active = list(group_rows(branch, source).filter(is_active=True, assignment_percentage__gt=0))
    total = sum(r.assignment_percentage for r in active)
    if not active or total == 100:
        return None
    return (f"Total allocation for '{branch.name}' ({source_label(source)}) would be {total}%. "
            f"It must equal exactly 100%.")


def snapshot(branch, source) -> list:
    return list(group_rows(branch, source).order_by('telecaller_id').values(
        'telecaller_id', 'telecaller__username', 'assignment_percentage', 'is_active', 'is_locked'))


def write_audit(branch, source, user, previous, notes):
    from .models import LeadAllocationConfigAudit
    return LeadAllocationConfigAudit.objects.create(
        branch=branch, source=source,
        changed_by=user if getattr(user, 'is_authenticated', False) else None,
        previous_config=previous, new_config=snapshot(branch, source), notes=notes[:255],
    )


def reset_group_counters(branch, source):
    """New percentages take effect from the next lead (counters drive the weighted split)."""
    group_rows(branch, source).update(current_leads_assigned=0, updated_at=timezone.now())


# ---------------------------------------------------------------- open leads of a telecaller
def open_leads_qs(telecaller, branch):
    """Open, non-deleted leads of a telecaller in this branch (Centralized: leads without a branch)."""
    from .models import Lead
    qs = Lead.objects.filter(assigned_telecaller=telecaller, is_deleted=False).exclude(status__in=CLOSED_STATUSES)
    if branch is not None and branch.name == CENTRAL_BRANCH_NAME:
        return qs.filter(branch__isnull=True)
    return qs.filter(branch=branch)


def redistribute_open_leads(telecaller, branch, user=None) -> dict:
    """Give a telecaller's open leads in a branch to the remaining telecallers via the engine."""
    from django.db import transaction
    from followups.models import FollowUp, FollowUpStatus
    from .assignment import assign_new_lead

    name = telecaller.get_full_name() or telecaller.username
    moved = pending = 0
    with transaction.atomic():
        for lead in open_leads_qs(telecaller, branch).select_related('branch').order_by('id'):
            ok = assign_new_lead(lead, branch=lead.branch, source=f"Redistributed: {name} removed from allocation",
                                 triggered_by=user, exclude_telecaller=telecaller)
            new_tc = lead.assigned_telecaller if ok else None
            FollowUp.objects.filter(lead=lead, telecaller=telecaller,
                                    status__in=[FollowUpStatus.PENDING, FollowUpStatus.OVERDUE]).update(
                telecaller=new_tc, assigned_user=new_tc)
            if ok:
                moved += 1
            else:
                pending += 1
    return {'moved': moved, 'pending': pending}


# ---------------------------------------------------------------- retry window
def retry_days() -> int:
    try:
        return max(1, int(getattr(settings, 'ALLOCATION_RETRY_DAYS', 3)))
    except (TypeError, ValueError):
        return 3


def retry_candidates(branch=None, include_older=False, days=None):
    """Pending / Unassigned leads without an owner, not soft-deleted, created in the last N days."""
    from .models import Lead
    qs = Lead.objects.filter(is_deleted=False).filter(
        Q(assignment_status='Pending Assignment')
        | Q(assigned_telecaller__isnull=True, assignment_status__in=['Pending Assignment', 'Unassigned'])
    ).filter(assigned_telecaller__isnull=True, assigned_counselor__isnull=True)
    if not include_older:
        since = timezone.now() - datetime.timedelta(days=days or retry_days())
        qs = qs.filter(created_at__gte=since)
    if branch is not None:
        if branch.name == CENTRAL_BRANCH_NAME:
            qs = qs.filter(branch__isnull=True)
        else:
            qs = qs.filter(Q(branch=branch) | Q(branch__isnull=True))
    return qs
