import logging
from django.db import transaction
from django.db.models import F, Count, Q
from django.utils import timezone
from accounts.models import User, UserRole
from branches.models import Branch
from activities.utils import log_activity

logger = logging.getLogger('crm')


def select_allocation_group(lead, target_branch, lead_source, exclude_telecaller=None, lock=True):
    """
    Read-only rule lookup used by the engine and the Retry preview.
    Returns (eligible setups, rule label, pending reason). Setups is empty when nothing can take the lead;
    the reason is then None only for a lead with no branch and no Centralized rule at all.

    Only VALID groups are used, on every path (new lead, untick redistribution, SLA escalation): the
    configured active rows (pct > 0) must total exactly 100%. Validity is judged on the whole configured
    group, including the excluded telecaller's row while it is still active; the lead then goes to one of
    the remaining eligible telecallers. An invalid group is skipped (branch -> Centralized).
    """
    from .models import TelecallerLeadSetup
    from .allocation_rules import CENTRAL_BRANCH_NAME

    def configured(branch_obj):
        qs = TelecallerLeadSetup.objects.filter(
            branch=branch_obj, is_active=True, assignment_percentage__gt=0,
            telecaller__is_active=True, telecaller__role=UserRole.TELECALLER,
        )
        return qs.select_for_update() if lock else qs

    # Source tabs are named after the Channels master; a source rule matches the lead's normalised source
    # (any case). The lead's channel is only a fallback key for a lead without a source.
    channel_name = getattr(getattr(lead, 'channel', None), 'name', '') or ''
    source_keys = [lead_source] if lead_source else ([channel_name] if channel_name else [])

    levels = []   # (scope name, label, queryset of configured rows)
    if target_branch is not None:
        base = configured(target_branch)
        scope = target_branch.name
        for key in source_keys:
            levels.append((scope, key, base.filter(source__iexact=key)))
        lead_channel = getattr(lead, 'channel', None)
        if not lead_channel and lead_source:
            from lead_channels.models import Channel
            lead_channel = Channel.objects.filter(name__iexact=lead_source, status='Active').first()
        if lead_channel:
            levels.append((scope, lead_channel.name, base.filter(channel=lead_channel)))
        levels.append((scope, 'Branch General', base.filter(source='', channel__isnull=True)))
    central_branch = Branch.objects.filter(name=CENTRAL_BRANCH_NAME).first()
    if central_branch and (target_branch is None or central_branch.id != target_branch.id):
        cbase = configured(central_branch)
        for key in source_keys:
            levels.append((CENTRAL_BRANCH_NAME, key, cbase.filter(source__iexact=key)))
        levels.append((CENTRAL_BRANCH_NAME, 'Centralized General', cbase.filter(source='', channel__isnull=True)))

    branch_problem = central_problem = None
    for scope, label, qs in levels:
        rows = list(qs.select_related('telecaller', 'telecaller__branch'))
        if not rows:
            continue
        total = sum(r.assignment_percentage for r in rows)
        if total != 100:
            problem = f"telecaller allocation total is {total}% (must equal exactly 100%)"
        else:
            candidates = [r for r in rows if r.telecaller.is_on_duty
                          and (exclude_telecaller is None or r.telecaller_id != exclude_telecaller.pk)]
            if candidates:
                return candidates, label, ''
            problem = "no telecaller on duty"
        src = f" ({label})" if label not in ('Branch General', 'Centralized General') else ''
        if scope == CENTRAL_BRANCH_NAME:
            central_problem = central_problem or f"{CENTRAL_BRANCH_NAME}{src}: {problem}."
        else:
            branch_problem = branch_problem or f"Branch '{scope}'{src}: {problem}."

    if central_problem:
        # The lead fell through to the Centralized pool: name Centralized first, then the skipped branch rule.
        return [], '', (central_problem + (f" {branch_problem}" if branch_problem else ''))[:255]
    if target_branch is None:
        return [], '', None
    if branch_problem:
        return [], '', branch_problem[:255]
    return [], '', f"No active telecallers or allocation configured for branch '{target_branch.name}'."


def pick_weighted_setup(setups):
    """Strict weighted distribution (largest positive allocation gap) over the eligible setups."""
    next_total = sum(s.current_leads_assigned for s in setups) + 1

    def allocation_score(s):
        gap = next_total * (s.assignment_percentage / 100.0) - s.current_leads_assigned
        # Tie breakers: larger gap, higher percentage, lower current count, lower id
        return (gap, s.assignment_percentage, -s.current_leads_assigned, -s.id)

    return max(setups, key=allocation_score)


def assign_new_lead(lead, branch=None, source="Google Sheet", triggered_by=None, exclude_telecaller=None) -> bool:
    """
    Single Centralized Lead Assignment Engine across all sources.

    Rule lookup, first usable group wins:
      branch source rule -> branch channel rule -> branch GENERAL rule (source='')
      -> Centralized source rule -> Centralized general rule -> Pending Assignment.
    A group is usable only when its configured active rows add up to exactly 100% (also when
    exclude_telecaller is given, e.g. SLA escalation / redistribution). Leads only go to telecallers
    who are active and on duty (is_on_duty=False = on leave: skipped, the others share).
    A ticked telecaller is eligible with or without a branch / counselor (one Centralized pool of
    branchless telecallers is the normal setup). Leads without a branch use the Centralized rules.
    The lead always keeps its own branch; only the telecaller comes from the rule.
    """
    from .models import TelecallerLeadSetup, LeadOwnerType, LeadAssignmentHistory, normalize_lead_source

    target_branch = branch or getattr(lead, 'branch', None)
    lead_source = normalize_lead_source(getattr(lead, 'source', None) or source)
    by_user = triggered_by if getattr(triggered_by, 'is_authenticated', False) else None

    def _pending(reason, history_reason=None):
        if target_branch is not None:
            lead.branch = target_branch
        lead.assignment_status = 'Pending Assignment'
        lead.pending_assignment_reason = reason
        lead.assigned_telecaller = None
        if lead.pk:
            lead.save(update_fields=['branch', 'assignment_status', 'pending_assignment_reason',
                                     'assigned_telecaller', 'updated_at'])
        else:
            lead.save()
        LeadAssignmentHistory.objects.create(
            lead=lead, from_user=None, to_user=None, from_role='', to_role='', branch=target_branch,
            reason=history_reason or f"Pending Assignment: {reason}", assigned_by=by_user,
        )
        log_activity(user=triggered_by, action="Lead Assignment Pending",
                     description=f"Lead '{lead.name}' marked Pending Assignment: {reason}",
                     object_type="Lead", object_id=getattr(lead, 'pk', None))
        return False

    with transaction.atomic():
        valid_setups, rule_source_name, reason = select_allocation_group(
            lead, target_branch, lead_source, exclude_telecaller=exclude_telecaller, lock=True)
        if not valid_setups:
            if reason is None:
                return _pending("Lead does not have an assigned branch.", "Pending Assignment: Missing branch.")
            return _pending(reason)
        best_setup = pick_weighted_setup(valid_setups)
        selected_telecaller = best_setup.telecaller

        if not selected_telecaller:
            lead.branch = target_branch
            lead.assignment_status = 'Pending Assignment'
            lead.pending_assignment_reason = "Could not determine an eligible telecaller."
            lead.assigned_telecaller = None
            if lead.pk:
                lead.save(update_fields=['branch', 'assignment_status', 'pending_assignment_reason', 'assigned_telecaller', 'updated_at'])
            else:
                lead.save()
            return False

        # Identify assigned manager (Sales Head with access to this branch)
        # Sales Head from the LEAD's branch (the telecaller may have no branch); none -> any active one.
        selected_manager = User.objects.filter(
            role=UserRole.SALES_HEAD,
            branch_access__branch=target_branch,
            is_active=True
        ).annotate(cnt=Count('manager_leads', filter=Q(manager_leads__is_deleted=False))).order_by('cnt', 'id').first() if target_branch is not None else None
        if not selected_manager:
            selected_manager = User.objects.filter(role=UserRole.SALES_HEAD, is_active=True).first()

        # Update Lead atomically
        previous_telecaller = lead.assigned_telecaller if lead.pk else None
        lead.branch = target_branch
        lead.assigned_telecaller = selected_telecaller
        lead.assigned_sales_head = selected_manager
        lead.current_owner_type = LeadOwnerType.TELECALLER
        lead.assignment_status = 'Assigned'
        lead.pending_assignment_reason = ''
        lead.assigned_at = timezone.now()
        if lead.pk:
            lead.save(update_fields=[
                'branch',
                'assigned_telecaller',
                'assigned_sales_head',
                'current_owner_type',
                'assignment_status',
                'pending_assignment_reason',
                'assigned_at',
                'updated_at'
            ])
        else:
            lead.save()

        LeadAssignmentHistory.objects.create(
            lead=lead,
            from_user=previous_telecaller,
            to_user=selected_telecaller,
            from_role=UserRole.TELECALLER if previous_telecaller else '',
            to_role=UserRole.TELECALLER,
            branch=target_branch,
            reason=source,
            assigned_by=triggered_by if getattr(triggered_by, 'is_authenticated', False) else None,
        )

        # Atomically increment telecaller's assignment counter
        TelecallerLeadSetup.objects.filter(pk=best_setup.pk).update(
            current_leads_assigned=F('current_leads_assigned') + 1,
            updated_at=timezone.now()
        )

        tc_name = selected_telecaller.get_full_name() or selected_telecaller.username
        mgr_name = selected_manager.get_full_name() or selected_manager.username if selected_manager else "Unassigned"

        log_activity(
            user=triggered_by or selected_manager,
            action="Lead Auto-Assigned",
            description=(f"Lead '{lead.name}' auto-assigned to Branch "
                         f"'{target_branch.name if target_branch else 'No branch'}' Telecaller '{tc_name}' "
                         f"(Sales Head: {mgr_name}) via {source} [{rule_source_name}]."),
            object_type="Lead",
            object_id=lead.pk
        )
        return True


def assign_lead_to_branch_telecaller(lead, branch=None, source="Google Form", triggered_by=None):
    """
    Backwards-compatible wrapper delegating to the unified assign_new_lead engine.
    """
    target_branch = branch or getattr(lead, 'branch', None)
    if target_branch and getattr(lead, 'branch', None) != target_branch:
        lead.branch = target_branch
        lead.save(update_fields=['branch'])
    return assign_new_lead(lead, branch=target_branch, source=source, triggered_by=triggered_by)


def assign_lead_automatically(lead, branch=None, source="Import", triggered_by=None):
    """
    Backwards-compatible wrapper delegating to the unified assign_new_lead engine.
    """
    target_branch = branch or getattr(lead, 'branch', None)
    if target_branch and getattr(lead, 'branch', None) != target_branch:
        lead.branch = target_branch
        lead.save(update_fields=['branch'])
    return assign_new_lead(lead, branch=target_branch, source=source, triggered_by=triggered_by)


RETRY_BATCH_SIZE = 200   # "include older" Retry: at most this many leads per click, newest first


def retry_pending_assignments(branch=None, user=None, include_older=False, days=None, limit=None) -> tuple[int, int]:
    """
    Retries assignment for Pending / Unassigned leads that have no owner and are not soft-deleted.
    Only leads created in the last ALLOCATION_RETRY_DAYS (default 3) days unless include_older=True.
    limit: process at most this many leads, newest first (the "include older" button uses RETRY_BATCH_SIZE);
    without a limit every candidate is processed oldest id first.
    Returns: (newly_assigned_count, still_pending_count)
    """
    pending_qs = retry_batch_qs(branch=branch, include_older=include_older, days=days, limit=limit)

    assigned_count = 0
    still_pending_count = 0

    for lead in list(pending_qs):
        target_b = lead.branch or branch
        success = assign_new_lead(lead, branch=target_b, source="Retry Assignment", triggered_by=user)
        if success:
            assigned_count += 1
        else:
            still_pending_count += 1

    return assigned_count, still_pending_count


def retry_batch_qs(branch=None, include_older=False, days=None, limit=None):
    """The leads one Retry click processes: all candidates by id, or the newest `limit` when limited."""
    from .allocation_rules import retry_candidates
    qs = retry_candidates(branch=branch, include_older=include_older, days=days)
    if limit:
        return qs.select_related('branch').order_by('-created_at', '-id')[:limit]
    return qs.select_related('branch').order_by('id')


def preview_pending_assignments(branch=None, include_older=False, days=None, limit=None) -> dict:
    """
    Read-only simulation of retry_pending_assignments for the same batch: who would get how many leads.
    Uses the engine's own rule lookup and weighted choice on in-memory counters; nothing is written.
    """
    from .models import normalize_lead_source

    counters = {}       # setup id -> simulated current_leads_assigned
    per_tc = {}         # telecaller id -> {'name', 'username', 'count'}
    pending = 0
    leads = list(retry_batch_qs(branch=branch, include_older=include_older, days=days, limit=limit))
    for lead in leads:
        target_b = lead.branch or branch
        source = normalize_lead_source(lead.source or "Retry Assignment")
        setups, _label, _reason = select_allocation_group(lead, target_b, source, lock=False)
        if not setups:
            pending += 1
            continue
        for s in setups:
            s.current_leads_assigned = counters.get(s.pk, s.current_leads_assigned)
        best = pick_weighted_setup(setups)
        counters[best.pk] = best.current_leads_assigned + 1
        tc = best.telecaller
        row = per_tc.setdefault(tc.pk, {'name': tc.get_full_name() or tc.username,
                                        'username': tc.username, 'count': 0})
        row['count'] += 1
    rows = sorted(per_tc.values(), key=lambda r: (-r['count'], r['username']))
    return {'batch': len(leads), 'assignable': len(leads) - pending, 'pending': pending, 'per_telecaller': rows}


def apply_branch_lead_distribution(branch, user=None, source=None) -> tuple[int, int, str]:
    """
    Applies strict percentage-based distribution to all available leads in the specified branch and source.
    - If source is provided, allocates leads specifically matching that source according to its 100% rule.
    - If source is None, allocates general unassigned leads according to the branch general rule (source='').
    """
    from .models import Lead, LeadStatus, TelecallerLeadSetup, AssignmentMethod, LeadSetupConfig, LeadOwnerType, LeadAssignmentHistory, normalize_lead_source

    if not branch:
        return 0, 0, "No branch provided."

    norm_source = normalize_lead_source(source) if source else ''
    src_display = f" (Source: '{norm_source}')" if norm_source else ""

    with transaction.atomic():
        is_central = (branch.name == 'Centralized (All Branches)')
        setups_qs = TelecallerLeadSetup.objects.select_for_update().filter(
            branch=branch,
            is_active=True,
            assignment_percentage__gt=0,
            telecaller__is_active=True,
            telecaller__role=UserRole.TELECALLER,
        )
        # Ticked telecallers are eligible with or without a branch / counselor.
        if norm_source:
            setups_qs = setups_qs.filter(source=norm_source)
        else:
            setups_qs = setups_qs.filter(source='', channel__isnull=True)

        valid_setups = list(setups_qs.select_related('telecaller', 'telecaller__branch').order_by('id'))

        if is_central:
            leads_scope = (
                Q(assigned_telecaller__isnull=True) |
                Q(assignment_status__in=['Pending Assignment', 'Unassigned']) |
                Q(status=LeadStatus.NEW)
            )
            if norm_source:
                leads_scope = leads_scope & (Q(source__iexact=norm_source) | Q(source__iexact=source))
        else:
            leads_scope = Q(branch=branch)
            if norm_source:
                leads_scope = leads_scope & (Q(source__iexact=norm_source) | Q(source__iexact=source))

        if not valid_setups:
            unassigned_qs = Lead.objects.filter(leads_scope).filter(
                Q(assigned_telecaller__isnull=True) | Q(assignment_status='Pending Assignment')
            )
            count = unassigned_qs.count()
            unassigned_qs.update(
                branch=branch,
                assignment_status='Pending Assignment',
                pending_assignment_reason=f"No active telecallers or allocation configured for branch '{branch.name}'{src_display}."
            )
            return 0, count, f"No active telecallers or allocation configured for branch '{branch.name}'{src_display}."

        total_pct = sum(s.assignment_percentage for s in valid_setups)
        if total_pct != 100:
            unassigned_qs = Lead.objects.filter(leads_scope).filter(
                Q(assigned_telecaller__isnull=True) | Q(assignment_status='Pending Assignment')
            )
            count = unassigned_qs.count()
            unassigned_qs.update(
                branch=branch,
                assignment_status='Pending Assignment',
                pending_assignment_reason=f"Branch '{branch.name}'{src_display} telecaller allocation total is {total_pct}% (must equal exactly 100%)."
            )
            return 0, count, f"Total percentage allocation for branch '{branch.name}'{src_display} is {total_pct}% (must equal 100%)."

        # Protected statuses that MUST NOT be reassigned
        protected_statuses = [
            LeadStatus.CONTACTED,
            LeadStatus.INTERESTED,
            LeadStatus.FOLLOW_UP,
            LeadStatus.DEMO_SCHEDULED,
            LeadStatus.INSTITUTE_VISIT,
            LeadStatus.CONVERTED,
            LeadStatus.LOST,
            LeadStatus.LATER,
            LeadStatus.DISCUSSION
        ]

        # Query eligible leads for this branch and source
        available_leads = list(
            Lead.objects.select_for_update()
            .filter(leads_scope)
            .exclude(status__in=protected_statuses)
            .exclude(calls__isnull=False)
            .exclude(followups__isnull=False)
            .filter(
                Q(assigned_telecaller__isnull=True) |
                Q(assignment_status__in=['Pending Assignment', 'Unassigned']) |
                Q(status=LeadStatus.NEW)
            )
            .distinct()
            .order_by('id')
        )

        if not available_leads:
            return 0, 0, f"No available leads to distribute for branch '{branch.name}'{src_display}."

        # Reset current_leads_assigned counters so this batch distribution precisely allocates by percentage
        for s in valid_setups:
            s.current_leads_assigned = 0
        TelecallerLeadSetup.objects.filter(id__in=[s.id for s in valid_setups]).update(current_leads_assigned=0)

        now = timezone.now()
        assigned_count = 0

        for lead in available_leads:
            next_total = sum(s.current_leads_assigned for s in valid_setups) + 1
            best_setup = max(valid_setups, key=lambda s: (
                next_total * (s.assignment_percentage / 100.0) - s.current_leads_assigned,
                s.assignment_percentage,
                -s.current_leads_assigned,
                -s.id
            ))
            selected_tc = best_setup.telecaller
            selected_mgr = User.objects.filter(
                role=UserRole.SALES_HEAD, branch_access__branch=branch, is_active=True
            ).first()

            previous_telecaller = lead.assigned_telecaller
            if not is_central:
                lead.branch = branch
            # Centralized: the lead keeps its own branch (or none); only the telecaller comes from the pool.

            target_lead_branch = lead.branch or branch
            selected_mgr = User.objects.filter(
                role=UserRole.SALES_HEAD, branch_access__branch=target_lead_branch, is_active=True
            ).first() or User.objects.filter(role=UserRole.SALES_HEAD, is_active=True).first()

            lead.assigned_telecaller = selected_tc
            lead.assigned_sales_head = selected_mgr
            lead.current_owner_type = LeadOwnerType.TELECALLER
            lead.assignment_status = 'Assigned'
            lead.pending_assignment_reason = ''
            lead.assigned_at = now
            lead.save(update_fields=[
                'branch',
                'assigned_telecaller',
                'assigned_sales_head',
                'current_owner_type',
                'assignment_status',
                'pending_assignment_reason',
                'assigned_at',
                'updated_at'
            ])

            LeadAssignmentHistory.objects.create(
                lead=lead,
                from_user=previous_telecaller,
                to_user=selected_tc,
                from_role=UserRole.TELECALLER if previous_telecaller else '',
                to_role=UserRole.TELECALLER,
                branch=lead.branch,
                reason='Centralized Lead Distribution' if is_central else 'Batch Lead Distribution',
                assigned_by=user if getattr(user, 'is_authenticated', False) else None,
            )

            best_setup.current_leads_assigned += 1
            assigned_count += 1

        for s in valid_setups:
            s.save(update_fields=['current_leads_assigned', 'updated_at'])

        log_activity(
            user=user,
            action="Batch Lead Distribution",
            description=f"Admin applied lead assignment for branch '{branch.name}': {assigned_count} leads distributed across {len(valid_setups)} telecallers.",
            object_type="Branch",
            object_id=branch.pk
        )

        return assigned_count, 0, f"Successfully distributed {assigned_count} leads for branch '{branch.name}'."


def reassign_ineligible_telecaller_work(telecaller, branch=None, triggered_by=None) -> dict:
    """
    Centralized Reassignment Engine:
    When a telecaller is deactivated, on leave, or unchecked in Lead Setup,
    their active leads and pending/overdue follow-ups are safely reassigned
    to eligible telecallers in the branch using the configured assignment engine.

    Eligibility Rules:
    - Active telecaller, active in TelecallerLeadSetup, assignment_percentage > 0.
    - Belongs to the same branch.
    - If no eligible telecallers exist, leads are marked 'Pending Assignment'.
    - Preserves follow-up schedule, notes, status, contact info, call history & recordings.
    - Emits audit log entries to LeadAssignmentHistory and Activity.
    """
    from .models import Lead, LeadStatus, LeadAssignmentHistory, TelecallerLeadSetup, LeadOwnerType
    from followups.models import FollowUp, FollowUpStatus

    target_branch = branch or getattr(telecaller, 'branch', None)
    tc_name = telecaller.get_full_name() or telecaller.username

    # Exclude terminal closed states: CONVERTED, JOINED, LOST, NOT_INTERESTED, NOT_JOINED
    terminal_statuses = [
        LeadStatus.CONVERTED, LeadStatus.JOINED,
        LeadStatus.LOST, LeadStatus.NOT_INTERESTED, LeadStatus.NOT_JOINED
    ]

    leads_to_reassign = Lead.objects.filter(
        assigned_telecaller=telecaller
    ).exclude(status__in=terminal_statuses)

    if target_branch:
        leads_to_reassign = leads_to_reassign.filter(Q(branch=target_branch) | Q(branch__isnull=True))

    leads_to_reassign = list(leads_to_reassign.select_related('branch'))

    # Pending and overdue follow-ups belonging to this telecaller
    followups_to_reassign = list(FollowUp.objects.filter(
        telecaller=telecaller,
        status__in=[FollowUpStatus.PENDING, FollowUpStatus.OVERDUE]
    ).select_related('lead'))

    reassigned_leads = 0
    pending_leads = 0
    reassigned_followups = 0

    with transaction.atomic():
        # Check if eligible telecallers exist in branch
        for lead in leads_to_reassign:
            lead_branch = lead.branch or target_branch
            old_telecaller = lead.assigned_telecaller
            success = assign_new_lead(
                lead,
                branch=lead_branch,
                source=f"Reassignment (Telecaller '{tc_name}' Ineligible)",
                triggered_by=triggered_by
            )
            if success:
                reassigned_leads += 1
                # Sync any related pending follow-ups for this lead to the newly assigned telecaller
                new_telecaller = lead.assigned_telecaller
                for fu in followups_to_reassign:
                    if fu.lead_id == lead.pk:
                        fu.telecaller = new_telecaller
                        fu.assigned_user = new_telecaller
                        if lead.assigned_sales_head:
                            fu.manager = lead.assigned_sales_head
                        fu.save(update_fields=['telecaller', 'assigned_user', 'manager', 'updated_at'])
                        reassigned_followups += 1
            else:
                pending_leads += 1
                # Unassign telecaller on follow-ups for pending lead
                for fu in followups_to_reassign:
                    if fu.lead_id == lead.pk:
                        fu.telecaller = None
                        fu.assigned_user = None
                        fu.save(update_fields=['telecaller', 'assigned_user', 'updated_at'])

        # Any orphan follow-ups for this telecaller not attached to the fetched active leads
        handled_fu_ids = {fu.pk for fu in followups_to_reassign if fu.lead in leads_to_reassign}
        for fu in followups_to_reassign:
            if fu.pk not in handled_fu_ids:
                if fu.lead and fu.lead.assigned_telecaller and fu.lead.assigned_telecaller != telecaller:
                    fu.telecaller = fu.lead.assigned_telecaller
                    fu.assigned_user = fu.lead.assigned_telecaller
                else:
                    fu.telecaller = None
                    fu.assigned_user = None
                fu.save(update_fields=['telecaller', 'assigned_user', 'updated_at'])
                reassigned_followups += 1

    summary = {
        'reassigned_leads': reassigned_leads,
        'pending_leads': pending_leads,
        'reassigned_followups': reassigned_followups,
    }
    logger.info(f"Reassigned work for ineligible telecaller {tc_name}: {summary}")
    return summary


def run_lead_sla_escalation(stale_hours=24, untouched_days=7, triggered_by=None) -> dict:
    """
    Automated SLA & Lead Escalation Engine:
    Detects leads violating response SLAs and automatically escalates them:
    
    Rule 1: Fresh leads in 'New' status that have remained un-contacted for > stale_hours (default 24h)
    Rule 2: Leads not touched (no call or note logged) for > untouched_days (default 7 days)
    
    Escalation Action:
    - Atomically reassigns each breached lead to the next eligible telecaller in the branch using round-robin/weighted allocation.
    - If the current telecaller is the only one in the branch, sends an urgent notification to their Branch Head / Sales Head.
    - Records an audit log entry in LeadAssignmentHistory and Activity.
    - Dispatches a Notification to the newly assigned telecaller.
    """
    from .models import Lead, LeadStatus, LeadAssignmentHistory, TelecallerLeadSetup
    from calls.models import CallHistory
    from activities.services import create_notification
    from django.urls import reverse

    now = timezone.now()
    stale_cutoff = now - timezone.timedelta(hours=stale_hours)
    untouched_cutoff = now - timezone.timedelta(days=untouched_days)

    terminal_statuses = [
        LeadStatus.CONVERTED, LeadStatus.JOINED,
        LeadStatus.LOST, LeadStatus.NOT_INTERESTED, LeadStatus.NOT_JOINED
    ]

    escalated_fresh = 0
    escalated_untouched = 0
    notified_managers = 0

    # Rule 1: Fresh 'New' leads assigned but untouched past stale_cutoff
    fresh_breached = Lead.objects.filter(
        status=LeadStatus.NEW,
        assigned_telecaller__isnull=False,
        created_at__lte=stale_cutoff
    ).exclude(status__in=terminal_statuses)

    for lead in list(fresh_breached.select_related('branch', 'assigned_telecaller')):
        old_tc = lead.assigned_telecaller
        branch = lead.branch
        if not branch:
            continue

        # Look for another eligible telecaller in the branch
        other_tcs = TelecallerLeadSetup.objects.filter(
            branch=branch,
            is_active=True,
            assignment_percentage__gt=0,
            telecaller__is_active=True
        ).exclude(telecaller=old_tc)

        if other_tcs.exists():
            success = assign_new_lead(
                lead,
                branch=branch,
                source=f"SLA Escalation ({stale_hours}h Uncontacted)",
                triggered_by=triggered_by,
                exclude_telecaller=old_tc
            )
            if success:
                escalated_fresh += 1
                new_tc = lead.assigned_telecaller
                if new_tc and new_tc != old_tc:
                    try:
                        create_notification(
                            recipient=new_tc,
                            title="Escalated Lead Assigned",
                            message=f"Lead {lead.name} escalated to you due to {stale_hours}h response SLA breach.",
                            notification_type='warning',
                            link=reverse('telecaller_lead_detail', args=[lead.id])
                        )
                    except Exception:
                        pass
        else:
            # Only 1 telecaller in branch: notify their manager/branch head
            mgr = lead.assigned_sales_head or User.objects.filter(role=UserRole.BRANCH_HEAD, branch=branch, is_active=True).first()
            if mgr:
                create_notification(
                    recipient=mgr,
                    title="SLA Breach Alert",
                    message=f"Lead {lead.name} has been uncontacted for >{stale_hours}h by {old_tc.username} (no alternate telecaller in {branch.name}).",
                    notification_type='danger',
                    link=reverse('manager_lead_detail', args=[lead.id]) if hasattr(mgr, 'role') and mgr.role == UserRole.SALES_HEAD else ''
                )
                notified_managers += 1

    # Rule 2: Inactive leads untouched past untouched_days
    recent_calls = CallHistory.objects.filter(
        call_started_at__gte=untouched_cutoff
    ).values_list('lead_id', flat=True)

    untouched_breached = Lead.objects.filter(
        assigned_telecaller__isnull=False,
        created_at__lte=untouched_cutoff
    ).exclude(status__in=terminal_statuses).exclude(id__in=recent_calls)

    for lead in list(untouched_breached.select_related('branch', 'assigned_telecaller')[:25]):
        old_tc = lead.assigned_telecaller
        branch = lead.branch
        if not branch:
            continue

        other_tcs = TelecallerLeadSetup.objects.filter(
            branch=branch,
            is_active=True,
            assignment_percentage__gt=0,
            telecaller__is_active=True
        ).exclude(telecaller=old_tc)

        if other_tcs.exists():
            success = assign_new_lead(
                lead,
                branch=branch,
                source=f"SLA Escalation ({untouched_days}d Untouched)",
                triggered_by=triggered_by,
                exclude_telecaller=old_tc
            )
            if success:
                escalated_untouched += 1
                new_tc = lead.assigned_telecaller
                if new_tc and new_tc != old_tc:
                    try:
                        create_notification(
                            recipient=new_tc,
                            title="Neglected Lead Reassigned",
                            message=f"Lead {lead.name} reassigned to you after remaining untouched for {untouched_days} days.",
                            notification_type='warning',
                            link=reverse('telecaller_lead_detail', args=[lead.id])
                        )
                    except Exception:
                        pass

    summary = {
        'escalated_fresh': escalated_fresh,
        'escalated_untouched': escalated_untouched,
        'notified_managers': notified_managers,
        'total_escalated': escalated_fresh + escalated_untouched
    }
    logger.info(f"SLA Escalation complete: {summary}")
    return summary
