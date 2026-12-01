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
def allocation_source_names() -> list:
    """Source tabs of the setup page: the ACTIVE channels of Master Setup -> Channels, by name."""
    from lead_channels.models import Channel
    return list(Channel.objects.filter(status=Channel.Status.ACTIVE).order_by('name').values_list('name', flat=True))


def parse_rule_source(raw) -> str:
    """
    Form / URL value -> stored source. '', '__all__', 'All sources', 'general' -> '' (general rule).
    A channel name (any case) -> that channel's name; anything else is normalised as a lead source.
    """
    from lead_channels.models import Channel
    from .models import normalize_lead_source
    value = str(raw or '').strip()
    if value.lower() in ('', GENERAL_KEY, GENERAL_LABEL.lower(), 'all', 'general', 'branch general', 'default'):
        return GENERAL_SOURCE
    channel = Channel.objects.filter(name__iexact=value).first()
    if channel:
        return channel.name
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


# ---------------------------------------------------------------- channel master changes
def deactivate_channel_rules(channel_name, channel=None, reason='deactivated') -> int:
    """
    A channel was deactivated or deleted in Master Setup -> Channels: switch off its allocation rows
    (source = the channel name, or the channel FK) with one audit row per (branch, source) group.
    Rows are never deleted. Returns the number of rows switched off.
    """
    from .models import TelecallerLeadSetup
    name = str(channel_name or '').strip()
    q = Q(source__iexact=name) if name else Q(pk__in=[])
    if channel is not None and channel.pk:
        q |= Q(channel_id=channel.pk)
    rows = list(TelecallerLeadSetup.objects.filter(q).select_related('branch'))
    groups = {}
    for row in rows:
        groups.setdefault((row.branch_id, row.source), row.branch)
    switched = 0
    for (_branch_id, source), branch in groups.items():
        previous = snapshot(branch, source)
        group_q = Q(branch=branch) & (Q(source=source) & q)
        switched += TelecallerLeadSetup.objects.filter(group_q, is_active=True).update(
            is_active=False, is_locked=False, updated_at=timezone.now())
        write_audit(branch, source, None, previous,
                    f"Channel '{name}' {reason} in Master Setup -> Channels: its allocation rows were switched off.")
    return switched


def rename_channel_rules(old_name, new_name) -> int:
    """A channel was renamed: its rules follow the new name (a row whose new name already exists is left)."""
    from .models import TelecallerLeadSetup
    old_name, new_name = str(old_name or '').strip(), str(new_name or '').strip()
    if not old_name or not new_name or old_name == new_name:
        return 0
    moved = 0
    rows = list(TelecallerLeadSetup.objects.filter(source__iexact=old_name).select_related('branch'))
    for branch in {r.branch_id: r.branch for r in rows}.values():
        previous = snapshot(branch, old_name)
        for row in [r for r in rows if r.branch_id == branch.id]:
            if TelecallerLeadSetup.objects.filter(telecaller_id=row.telecaller_id, branch=branch,
                                                  source=new_name).exists():
                continue
            row.source = new_name
            row.save(update_fields=['source', 'updated_at'])
            moved += 1
        write_audit(branch, new_name, None, previous,
                    f"Channel renamed '{old_name}' -> '{new_name}' in Master Setup -> Channels: rules follow it.")
    return moved


# ---------------------------------------------------------------- open leads of a telecaller
def open_leads_qs(telecaller, branch):
    """Open, non-deleted leads of a telecaller in this branch (Centralized: in ALL branches and none)."""
    from .models import Lead
    qs = Lead.objects.filter(assigned_telecaller=telecaller, is_deleted=False).exclude(status__in=CLOSED_STATUSES)
    if branch is not None and branch.name == CENTRAL_BRANCH_NAME:
        return qs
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
    if branch is not None and branch.name != CENTRAL_BRANCH_NAME:   # Centralized = every branch
        qs = qs.filter(Q(branch=branch) | Q(branch__isnull=True))
    return qs
