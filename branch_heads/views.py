from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.forms import SetPasswordForm
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Exists, Q, OuterRef, Subquery, IntegerField
from django.db.models.functions import Coalesce
from django.utils import timezone
from datetime import datetime, timedelta, time

from accounts.models import User, UserRole
from accounts.permissions import (
    admin_required, sales_head_required, branch_head_required, get_accessible_branch_ids,
    can_create_user, can_manage_user,
)
from branches.models import Branch
from leads.models import Lead, LeadStatus, VisitorStatus
from calls.models import CallHistory
from followups.models import FollowUp, FollowUpStatus
from activities.models import Activity
from activities.utils import log_activity
from accounts.perf_counts import CACHE_SECONDS, attach, cached, grouped
from accounts.services import send_user_welcome_email
from .forms import (
    BranchHeadCreateForm, BranchHeadEditForm,
    BranchHeadCounselorCreateForm, BranchHeadCounselorEditForm,
)


def _branch_head_context(branch_head):
    counselors = User.objects.filter(role=UserRole.COUNSELOR, branch_id=branch_head.branch_id)
    telecallers = User.objects.filter(role=UserRole.TELECALLER, branch_id=branch_head.branch_id)
    total_leads = Lead.objects.filter(branch_id=branch_head.branch_id).count()
    total_calls = CallHistory.objects.filter(telecaller__branch_id=branch_head.branch_id).count()
    pending_followups = FollowUp.objects.filter(
        Q(lead__branch_id=branch_head.branch_id) | Q(telecaller__branch_id=branch_head.branch_id) | Q(assigned_user__branch_id=branch_head.branch_id),
        status=FollowUpStatus.PENDING
    ).distinct().count()
    recent_activities = Activity.objects.filter(user=branch_head)[:10]
    recent_calls = CallHistory.objects.filter(
        telecaller__branch_id=branch_head.branch_id
    ).select_related('lead', 'caller')[:10]
    return {
        'branch_head': branch_head,
        'counselors': counselors,
        'telecallers': telecallers,
        'total_leads': total_leads,
        'total_calls': total_calls,
        'pending_followups': pending_followups,
        'recent_activities': recent_activities,
        'recent_calls': recent_calls,
    }


def _list_queryset(branch_ids, search_query, status_filter, branch_filter):
    qs = User.objects.filter(role=UserRole.BRANCH_HEAD, branch_id__in=branch_ids).select_related('branch')

    if search_query:
        qs = qs.filter(
            Q(username__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query)
        )
    if status_filter == 'active':
        qs = qs.filter(is_active=True)
    elif status_filter == 'inactive':
        qs = qs.filter(is_active=False)
    if branch_filter:
        qs = qs.filter(branch_id=branch_filter)

    # counselor / telecaller / lead counts: attach_branch_head_counts() on the displayed page only
    # (was a join of branch users x branch head leads with COUNT(DISTINCT) on every count query).
    return qs.order_by('-date_joined')


def attach_branch_head_counts(page_obj):
    """Counselors and telecallers in each branch head's branch, and their live leads; one GROUP BY each."""
    heads = list(page_obj.object_list)
    branch_ids = {h.branch_id for h in heads if h.branch_id}
    by_branch = grouped(User.objects.filter(branch_id__in=branch_ids, role__in=[UserRole.COUNSELOR, UserRole.TELECALLER]),
                        'branch_id', counselor_count=Count('id', filter=Q(role=UserRole.COUNSELOR)),
                        telecaller_count=Count('id', filter=Q(role=UserRole.TELECALLER)))
    leads = grouped(Lead.objects.filter(assigned_branch_head_id__in=[h.id for h in heads]), 'assigned_branch_head_id')
    for h in heads:
        row = by_branch.get(h.branch_id, {})
        h.counselor_count = row.get('counselor_count', 0)
        h.telecaller_count = row.get('telecaller_count', 0)
        h.lead_count = leads.get(h.id, {}).get('n', 0)
    page_obj.object_list = heads
    return page_obj


# ==========================================
# ADMIN: BRANCH HEAD MANAGEMENT (ALL BRANCHES)
# ==========================================

@admin_required
def admin_branch_heads_list(request):
    search_query = request.GET.get('search', '').strip()
    status_filter = request.GET.get('status', '').strip()
    branch_filter = request.GET.get('branch', '').strip()

    all_branch_ids = Branch.objects.values_list('id', flat=True)
    branch_heads_qs = _list_queryset(all_branch_ids, search_query, status_filter, branch_filter)

    total_count = branch_heads_qs.count()
    active_count = branch_heads_qs.filter(is_active=True).count()
    inactive_count = branch_heads_qs.filter(is_active=False).count()

    paginator = Paginator(branch_heads_qs, 12)
    page_obj = attach_branch_head_counts(paginator.get_page(request.GET.get('page')))

    return render(request, 'admin/branch_heads_list.html', {
        'page_obj': page_obj,
        'branches': Branch.objects.filter(status='Active'),
        'search_query': search_query,
        'status_filter': status_filter,
        'branch_filter': branch_filter,
        'total_count': total_count,
        'active_count': active_count,
        'inactive_count': inactive_count,
    })


@admin_required
def admin_branch_head_create(request):
    allowed_branches = Branch.objects.filter(status='Active')
    if request.method == 'POST':
        form = BranchHeadCreateForm(request.POST, allowed_branches=allowed_branches)
        if form.is_valid():
            if not can_create_user(request.user, UserRole.BRANCH_HEAD, form.cleaned_data['branch']):
                raise PermissionDenied("You do not have permission to create a Branch Head for this branch.")
            branch_head = form.save()
            log_activity(
                user=request.user,
                action="Branch Head Created",
                description=f"Admin created Branch Head account '{branch_head.username}' for branch '{branch_head.branch.name}'.",
                object_type="User",
                object_id=branch_head.pk,
                request=request
            )
            email_sent, email_msg = send_user_welcome_email(branch_head, request=request)
            if email_sent:
                messages.success(request, f"Branch Head '{branch_head.username}' created successfully. A welcome email has been sent to {branch_head.email}.")
            else:
                messages.warning(request, f"Branch Head '{branch_head.username}' created successfully, but the welcome email could not be sent ({email_msg}). Please retry sending the invitation.")
            return redirect('admin_branch_heads_list')
    else:
        form = BranchHeadCreateForm(allowed_branches=allowed_branches)

    return render(request, 'admin/branch_head_create.html', {'form': form})


@admin_required
def admin_branch_head_detail(request, pk):
    branch_head = get_object_or_404(User.objects.select_related('branch'), pk=pk, role=UserRole.BRANCH_HEAD)
    return render(request, 'admin/branch_head_detail.html', _branch_head_context(branch_head))


@admin_required
def admin_branch_head_edit(request, pk):
    branch_head = get_object_or_404(User, pk=pk, role=UserRole.BRANCH_HEAD)
    allowed_branches = Branch.objects.filter(status='Active')
    if request.method == 'POST':
        form = BranchHeadEditForm(request.POST, instance=branch_head, allowed_branches=allowed_branches)
        if form.is_valid():
            form.save()
            log_activity(
                user=request.user,
                action="Branch Head Updated",
                description=f"Admin updated Branch Head profile for '{branch_head.username}'.",
                object_type="User",
                object_id=branch_head.pk,
                request=request
            )
            messages.success(request, f"Branch Head '{branch_head.username}' profile updated.")
            return redirect('admin_branch_head_detail', pk=branch_head.pk)
    else:
        form = BranchHeadEditForm(instance=branch_head, allowed_branches=allowed_branches)

    return render(request, 'admin/branch_head_edit.html', {'form': form, 'branch_head': branch_head})


@admin_required
def admin_branch_head_toggle_status(request, pk):
    branch_head = get_object_or_404(User, pk=pk, role=UserRole.BRANCH_HEAD)
    branch_head.is_active = not branch_head.is_active
    branch_head.save()
    status_str = "activated" if branch_head.is_active else "deactivated"
    log_activity(
        user=request.user,
        action="Branch Head Status Changed",
        description=f"Admin {status_str} Branch Head '{branch_head.username}'.",
        object_type="User",
        object_id=branch_head.pk,
        request=request
    )
    messages.success(request, f"Branch Head '{branch_head.username}' has been {status_str}.")
    return redirect('admin_branch_heads_list')


@admin_required
def admin_branch_head_change_password(request, pk):
    branch_head = get_object_or_404(User, pk=pk, role=UserRole.BRANCH_HEAD)
    if not can_manage_user(request.user, branch_head):
        raise PermissionDenied("You do not have permission to manage this Branch Head's password.")

    if request.method == 'POST':
        form = SetPasswordForm(branch_head, request.POST)
        if form.is_valid():
            form.save()
            branch_head.must_change_password = False
            branch_head.save(update_fields=['must_change_password'])
            log_activity(
                user=request.user,
                action="Administrator Set Password",
                description=f"Admin reset password for Branch Head '{branch_head.username}'.",
                object_type="User",
                object_id=branch_head.pk,
                request=request
            )
            messages.success(request, f"Password for Branch Head '{branch_head.username}' has been successfully changed.")
            from activities.services import create_notification
            create_notification(
                recipient=branch_head,
                title="Password Changed",
                message="Your account password was updated by the Administrator.",
                notification_type="password_changed"
            )
            return redirect('admin_branch_head_detail', pk=branch_head.pk)
    else:
        form = SetPasswordForm(branch_head)

    return render(request, 'admin/branch_head_change_password.html', {
        'form': form,
        'branch_head': branch_head,
    })


# ==========================================
# SALES HEAD: BRANCH HEAD MANAGEMENT (ACCESSIBLE BRANCHES ONLY)
# ==========================================

@sales_head_required
def sales_head_branch_heads_list(request):
    search_query = request.GET.get('search', '').strip()
    status_filter = request.GET.get('status', '').strip()
    branch_filter = request.GET.get('branch', '').strip()

    branch_ids = get_accessible_branch_ids(request.user)
    branch_heads_qs = _list_queryset(branch_ids, search_query, status_filter, branch_filter)

    paginator = Paginator(branch_heads_qs, 12)
    page_obj = attach_branch_head_counts(paginator.get_page(request.GET.get('page')))

    return render(request, 'manager/branch_heads_list.html', {
        'page_obj': page_obj,
        'branches': Branch.objects.filter(id__in=branch_ids),
        'search_query': search_query,
        'status_filter': status_filter,
        'branch_filter': branch_filter,
    })


@sales_head_required
def sales_head_branch_head_create(request):
    allowed_branches = Branch.objects.filter(id__in=get_accessible_branch_ids(request.user), status='Active')
    if request.method == 'POST':
        form = BranchHeadCreateForm(request.POST, allowed_branches=allowed_branches)
        if form.is_valid():
            if not can_create_user(request.user, UserRole.BRANCH_HEAD, form.cleaned_data['branch']):
                raise PermissionDenied("You do not have permission to create a Branch Head for this branch.")
            branch_head = form.save()
            log_activity(
                user=request.user,
                action="Branch Head Created",
                description=f"Sales Head created Branch Head account '{branch_head.username}' for branch '{branch_head.branch.name}'.",
                object_type="User",
                object_id=branch_head.pk,
                request=request
            )
            email_sent, email_msg = send_user_welcome_email(branch_head, request=request)
            if email_sent:
                messages.success(request, f"Branch Head '{branch_head.username}' created successfully. A welcome email has been sent to {branch_head.email}.")
            else:
                messages.warning(request, f"Branch Head '{branch_head.username}' created successfully, but the welcome email could not be sent ({email_msg}). Please retry sending the invitation.")
            return redirect('sales_head_branch_heads_list')
    else:
        form = BranchHeadCreateForm(allowed_branches=allowed_branches)

    return render(request, 'manager/branch_head_create.html', {'form': form})


@sales_head_required
def sales_head_branch_head_detail(request, pk):
    branch_head = get_object_or_404(
        User.objects.select_related('branch'),
        pk=pk, role=UserRole.BRANCH_HEAD, branch_id__in=get_accessible_branch_ids(request.user)
    )
    if not can_manage_user(request.user, branch_head):
        raise PermissionDenied("You do not have permission to view this Branch Head.")
    return render(request, 'manager/branch_head_detail.html', _branch_head_context(branch_head))


@sales_head_required
def sales_head_branch_head_edit(request, pk):
    branch_ids = get_accessible_branch_ids(request.user)
    branch_head = get_object_or_404(User, pk=pk, role=UserRole.BRANCH_HEAD, branch_id__in=branch_ids)
    if not can_manage_user(request.user, branch_head):
        raise PermissionDenied("You do not have permission to edit this Branch Head.")

    allowed_branches = Branch.objects.filter(id__in=branch_ids, status='Active')
    if request.method == 'POST':
        form = BranchHeadEditForm(request.POST, instance=branch_head, allowed_branches=allowed_branches)
        if form.is_valid():
            form.save()
            log_activity(
                user=request.user,
                action="Branch Head Updated",
                description=f"Sales Head updated Branch Head profile for '{branch_head.username}'.",
                object_type="User",
                object_id=branch_head.pk,
                request=request
            )
            messages.success(request, f"Branch Head '{branch_head.username}' profile updated.")
            return redirect('sales_head_branch_head_detail', pk=branch_head.pk)
    else:
        form = BranchHeadEditForm(instance=branch_head, allowed_branches=allowed_branches)

    return render(request, 'manager/branch_head_edit.html', {'form': form, 'branch_head': branch_head})


@sales_head_required
def sales_head_branch_head_toggle_status(request, pk):
    branch_ids = get_accessible_branch_ids(request.user)
    branch_head = get_object_or_404(User, pk=pk, role=UserRole.BRANCH_HEAD, branch_id__in=branch_ids)
    if not can_manage_user(request.user, branch_head):
        raise PermissionDenied("You do not have permission to manage this Branch Head.")

    branch_head.is_active = not branch_head.is_active
    branch_head.save()
    status_str = "activated" if branch_head.is_active else "deactivated"
    log_activity(
        user=request.user,
        action="Branch Head Status Changed",
        description=f"Sales Head {status_str} Branch Head '{branch_head.username}'.",
        object_type="User",
        object_id=branch_head.pk,
        request=request
    )
    messages.success(request, f"Branch Head '{branch_head.username}' has been {status_str}.")
    return redirect('sales_head_branch_heads_list')


@sales_head_required
def sales_head_branch_head_change_password(request, pk):
    branch_ids = get_accessible_branch_ids(request.user)
    branch_head = get_object_or_404(User, pk=pk, role=UserRole.BRANCH_HEAD, branch_id__in=branch_ids)
    if not can_manage_user(request.user, branch_head):
        raise PermissionDenied("You do not have permission to manage this Branch Head.")

    if request.method == 'POST':
        form = SetPasswordForm(branch_head, request.POST)
        if form.is_valid():
            form.save()
            log_activity(
                user=request.user,
                action="Password Reset by Sales Head",
                description=f"Sales Head reset password for Branch Head '{branch_head.username}'.",
                object_type="User",
                object_id=branch_head.pk,
                request=request
            )
            messages.success(request, f"Password for Branch Head '{branch_head.username}' has been successfully changed.")
            from activities.services import create_notification
            create_notification(
                recipient=branch_head,
                title="Password Changed",
                message="Your account password was updated by your Sales Head.",
                notification_type="password_changed"
            )
            return redirect('sales_head_branch_head_detail', pk=branch_head.pk)
    else:
        form = SetPasswordForm(branch_head)

    return render(request, 'manager/branch_head_change_password.html', {
        'form': form,
        'branch_head': branch_head,
    })


# ==========================================
# BRANCH HEAD: OWN PORTAL (SCOPED TO OWN BRANCH)
# ==========================================

RNR_CALL_Q = Q(call_outcome__in=['RNR', 'No Answer', 'Busy']) | Q(call_status__in=['No Answer', 'Busy', 'Missed', 'Failed'])
COUNSELOR_PERF_FIELDS = ('lead_count', 'attended_count', 'visits_count', 'joined_count', 'rnr_count')
TELECALLER_PERF_FIELDS = ('lead_count', 'call_count', 'followup_count', 'attended_count', 'rnr_count')


def _has_call(q=None):
    """EXISTS (a call on this lead [matching q]) - for lead querysets / aggregate filters."""
    calls = CallHistory._base_manager.filter(lead_id=OuterRef('pk'))
    return Exists(calls.filter(q) if q is not None else calls)


def _lead_perf(field, ids):
    """Live leads per user in `field`: total, attended (a call or past New), visits, joined, RNR."""
    return grouped(Lead.objects.filter(**{f'{field}__in': ids}), field,
                   lead_count=Count('id'),
                   attended_count=Count('id', filter=_has_call() | ~Q(status=LeadStatus.NEW)),
                   visits_count=Count('id', filter=Q(status__in=[LeadStatus.VISIT_SCHEDULED, LeadStatus.VISITED])),
                   joined_count=Count('id', filter=Q(status__in=[LeadStatus.JOINED, LeadStatus.ENROLLED])),
                   rnr_count=Count('id', filter=_has_call(RNR_CALL_Q)))


def _pivot(rows: dict) -> dict:
    """{user: {name: n}} -> {name: {user: n}}"""
    out = {}
    for uid, values in rows.items():
        for name, n in values.items():
            out.setdefault(name, {})[uid] = n
    return out


def _counselor_perf_counts(ids):
    return _pivot(_lead_perf('assigned_counselor_id', ids))


def _telecaller_perf_counts(ids):
    counts = _pivot(_lead_perf('assigned_telecaller_id', ids))
    calls = CallHistory._base_manager.filter(telecaller_id__in=ids)
    counts.update(_pivot(grouped(calls, 'telecaller_id', call_count=Count('id'),
                                 rnr_count=Count('id', filter=RNR_CALL_Q))))
    counts.update(_pivot(grouped(FollowUp._base_manager.filter(telecaller_id__in=ids), 'telecaller_id',
                                 followup_count=Count('id'))))
    return counts


def _by_lead_count(users):
    return sorted(users, key=lambda u: -u.lead_count)


def _branch_cards(branch_id, start_dt, end_dt):
    """Branch head dashboard KPI cards + status chart for one branch and period, cached 5 minutes."""
    from django.core.cache import cache
    key = f"bh_dash:cards:v1:{branch_id}:{start_dt.isoformat() if start_dt else ''}:{end_dt.isoformat() if end_dt else ''}"
    cards = cache.get(key)
    if cards is not None:
        return cards
    leads_qs = Lead.objects.filter(branch_id=branch_id)
    if start_dt and end_dt:
        leads_qs = leads_qs.filter(created_at__range=(start_dt, end_dt))
    status_dict = dict(leads_qs.order_by().values_list('status').annotate(n=Count('id')))
    total = sum(status_dict.values())
    new = status_dict.get(LeadStatus.NEW, 0)
    followups = FollowUp.objects.filter(
        Q(lead__branch_id=branch_id) | Q(telecaller__branch_id=branch_id) | Q(assigned_user__branch_id=branch_id),
        status=FollowUpStatus.PENDING)
    if start_dt and end_dt:
        followups = followups.filter(follow_up_date__range=(start_dt.date(), end_dt.date()))
    cards = {
        'status_dict': status_dict,
        'total': total,
        'attended': (total - new) + leads_qs.filter(status=LeadStatus.NEW).filter(_has_call()).count(),
        'visits': sum(status_dict.get(st, 0) for st in (LeadStatus.VISIT_SCHEDULED, LeadStatus.VISITED)),
        'joined': sum(status_dict.get(st, 0) for st in (LeadStatus.JOINED, LeadStatus.ENROLLED)),
        'rnr': leads_qs.filter(_has_call(RNR_CALL_Q)).count(),
        'pending_followups': followups.count(),           # to-one joins only: no duplicate rows
    }
    cache.set(key, cards, CACHE_SECONDS)
    return cards


@branch_head_required
def branch_head_dashboard(request):
    branch_head = request.user
    branch_id = branch_head.branch_id

    from leads.utils_date_filter import extract_normalized_date_range
    _date_info = extract_normalized_date_range(request, default_period='all')
    start_date_str = _date_info['start_date']
    end_date_str = _date_info['end_date']
    period = _date_info['period']
    today = timezone.localdate()
    start_dt = _date_info['start_dt']
    end_dt = _date_info['end_dt']

    # Base leads queryset
    leads_qs = Lead.objects.filter(branch_id=branch_id)
    if start_dt and end_dt:
        leads_qs = leads_qs.filter(created_at__range=(start_dt, end_dt))

    # KPI cards, cached 5 min per branch + period (like the performance tables). One status GROUP BY gives the
    # total, visits, joined and the pipeline chart. Attended = every lead past New + the New leads that have a
    # call (only New leads are checked for calls; was an EXISTS per branch lead). RNR = leads with an RNR call,
    # checked from the calls (lead, outcome, status) index alone.
    cards = _branch_cards(branch_id, start_dt, end_dt)
    status_dict = cards['status_dict']
    branch_leads_count, attended_leads_count, visits_count, joined_count, rnr_leads_count, pending_followups_count = (
        cards[k] for k in ('total', 'attended', 'visits', 'joined', 'rnr', 'pending_followups'))

    # Counselor / Telecaller Performance: one GROUP BY per table, cached 5 min (was one query per table joining
    # leads x calls x follow-ups with COUNT(DISTINCT)). Same numbers as before.
    counselors = User.objects.filter(role=UserRole.COUNSELOR, branch_id=branch_id)
    telecallers = User.objects.filter(role=UserRole.TELECALLER, branch_id=branch_id).select_related('counselor')
    counselor_perf = _by_lead_count(attach(counselors, cached('bh_dash:coun:v1', counselors.values_list('id', flat=True),
                                                             _counselor_perf_counts), COUNSELOR_PERF_FIELDS))
    telecaller_perf = _by_lead_count(attach(telecallers, cached('bh_dash:tc:v1', telecallers.values_list('id', flat=True),
                                                               _telecaller_perf_counts), TELECALLER_PERF_FIELDS))

    # Recent Leads
    recent_leads = leads_qs.select_related(
        'assigned_counselor', 'assigned_telecaller', 'channel'
    ).order_by('-created_at')[:10]

    recent_activities = Activity.objects.filter(
        Q(user=branch_head) | Q(user__branch_id=branch_id)
    ).select_related('user')[:8]

    # Walk-in Front Desk metrics for Branch Head / Admin
    today_start = timezone.make_aware(datetime.combine(today, time.min))
    today_end = timezone.make_aware(datetime.combine(today, time.max))

    walkin_leads_today = Lead.objects.filter(
        branch_id=branch_id,
        source__iexact='Walk-in',
        created_at__range=(today_start, today_end)
    ).count()

    walkin_awaiting_counselor = Lead.objects.filter(
        branch_id=branch_id,
        source__iexact='Walk-in',
        assigned_counselor__isnull=True,
        visitor_status=VisitorStatus.WAITING
    ).count()

    has_receptionist = User.objects.filter(branch_id=branch_id, role=UserRole.RECEPTIONIST, is_active=True).exists() if branch_id else False

    return render(request, 'branch_head_dashboard/dashboard.html', {
        'period': period,
        'start_date': start_date_str,
        'end_date': end_date_str,
        'branch_leads_count': branch_leads_count,
        'attended_leads_count': attended_leads_count,
        'visits_count': visits_count,
        'joined_count': joined_count,
        'rnr_leads_count': rnr_leads_count,
        'counselors_count': counselors.count(),
        'telecallers_count': telecallers.count(),
        'pending_followups_count': pending_followups_count,
        'counselor_perf': counselor_perf,
        'telecaller_perf': telecaller_perf,
        'status_dict': status_dict,
        'recent_leads': recent_leads,
        'recent_activities': recent_activities,
        'walkin_leads_today': walkin_leads_today,
        'walkin_awaiting_counselor': walkin_awaiting_counselor,
        'has_receptionist': has_receptionist,
    })


def _counselor_context(counselor):
    telecallers = User.objects.filter(role=UserRole.TELECALLER, counselor=counselor)
    leads = Lead.objects.filter(assigned_counselor=counselor)
    return {
        'counselor': counselor,
        'telecallers': telecallers,
        'total_leads': leads.count(),
        'joined_count': leads.filter(status__in=[LeadStatus.JOINED, LeadStatus.ENROLLED]).count(),
        'recent_activities': Activity.objects.filter(user=counselor)[:10],
    }


def _counselor_list_queryset(branch_id, search_query, status_filter):
    qs = User.objects.filter(role=UserRole.COUNSELOR, branch_id=branch_id)
    if search_query:
        qs = qs.filter(
            Q(username__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query)
        )
    if status_filter == 'active':
        qs = qs.filter(is_active=True)
    elif status_filter == 'inactive':
        qs = qs.filter(is_active=False)
    # telecaller / lead counts: attach_counselor_counts() on the displayed page only
    return qs.order_by('-date_joined')


def attach_counselor_counts(page_obj):
    """Telecallers assigned to each counselor and the counselor's live leads; one GROUP BY each (was a join of
    telecallers x leads with COUNT(DISTINCT))."""
    counselors = list(page_obj.object_list)
    ids = [c.id for c in counselors]
    tcs = grouped(User.objects.filter(counselor_id__in=ids), 'counselor_id')
    leads = grouped(Lead.objects.filter(assigned_counselor_id__in=ids), 'assigned_counselor_id')
    for c in counselors:
        c.telecaller_count = tcs.get(c.id, {}).get('n', 0)
        c.lead_count = leads.get(c.id, {}).get('n', 0)
    page_obj.object_list = counselors
    return page_obj


@branch_head_required
def branch_head_counselors_list(request):
    search_query = request.GET.get('search', '').strip()
    status_filter = request.GET.get('status', '').strip()

    counselors_qs = _counselor_list_queryset(request.user.branch_id, search_query, status_filter)
    paginator = Paginator(counselors_qs, 12)
    page_obj = attach_counselor_counts(paginator.get_page(request.GET.get('page')))

    return render(request, 'branch_head/counselors_list.html', {
        'page_obj': page_obj,
        'search_query': search_query,
        'status_filter': status_filter,
    })


@branch_head_required
def branch_head_counselor_create(request):
    branch_head = request.user
    if request.method == 'POST':
        form = BranchHeadCounselorCreateForm(request.POST)
        if form.is_valid():
            if not can_create_user(branch_head, UserRole.COUNSELOR, branch_head.branch):
                raise PermissionDenied("You do not have permission to create a Counselor for this branch.")
            counselor = form.save(branch=branch_head.branch)
            log_activity(
                user=branch_head,
                action="Counselor Created",
                description=f"Branch Head created Counselor account '{counselor.username}' for branch '{branch_head.branch.name}'.",
                object_type="User",
                object_id=counselor.pk,
                request=request
            )
            email_sent, email_msg = send_user_welcome_email(counselor, request=request)
            if email_sent:
                messages.success(request, f"Counselor '{counselor.username}' created successfully. A welcome email has been sent to {counselor.email}.")
            else:
                messages.warning(request, f"Counselor '{counselor.username}' created successfully, but the welcome email could not be sent ({email_msg}). Please retry sending the invitation.")
            return redirect('branch_head_counselors_list')
    else:
        form = BranchHeadCounselorCreateForm()

    return render(request, 'branch_head/counselor_create.html', {'form': form})


@branch_head_required
def branch_head_counselor_detail(request, pk):
    counselor = get_object_or_404(User, pk=pk, role=UserRole.COUNSELOR, branch_id=request.user.branch_id)
    if not can_manage_user(request.user, counselor):
        raise PermissionDenied("You do not have permission to view this Counselor.")
    return render(request, 'branch_head/counselor_detail.html', _counselor_context(counselor))


@branch_head_required
def branch_head_counselor_edit(request, pk):
    counselor = get_object_or_404(User, pk=pk, role=UserRole.COUNSELOR, branch_id=request.user.branch_id)
    if not can_manage_user(request.user, counselor):
        raise PermissionDenied("You do not have permission to edit this Counselor.")

    if request.method == 'POST':
        form = BranchHeadCounselorEditForm(request.POST, instance=counselor)
        if form.is_valid():
            form.save()
            log_activity(
                user=request.user,
                action="Counselor Updated",
                description=f"Branch Head updated Counselor profile for '{counselor.username}'.",
                object_type="User",
                object_id=counselor.pk,
                request=request
            )
            messages.success(request, f"Counselor '{counselor.username}' profile updated.")
            return redirect('branch_head_counselor_detail', pk=counselor.pk)
    else:
        form = BranchHeadCounselorEditForm(instance=counselor)

    return render(request, 'branch_head/counselor_edit.html', {'form': form, 'counselor': counselor})


@branch_head_required
def branch_head_counselor_toggle_status(request, pk):
    counselor = get_object_or_404(User, pk=pk, role=UserRole.COUNSELOR, branch_id=request.user.branch_id)
    if not can_manage_user(request.user, counselor):
        raise PermissionDenied("You do not have permission to manage this Counselor.")

    counselor.is_active = not counselor.is_active
    counselor.save()
    status_str = "activated" if counselor.is_active else "deactivated"
    log_activity(
        user=request.user,
        action="Counselor Status Changed",
        description=f"Branch Head {status_str} Counselor '{counselor.username}'.",
        object_type="User",
        object_id=counselor.pk,
        request=request
    )
    messages.success(request, f"Counselor '{counselor.username}' has been {status_str}.")
    return redirect('branch_head_counselors_list')


@branch_head_required
def branch_head_counselor_change_password(request, pk):
    counselor = get_object_or_404(User, pk=pk, role=UserRole.COUNSELOR, branch_id=request.user.branch_id)
    if not can_manage_user(request.user, counselor):
        raise PermissionDenied("You do not have permission to manage this Counselor.")

    if request.method == 'POST':
        form = SetPasswordForm(counselor, request.POST)
        if form.is_valid():
            form.save()
            log_activity(
                user=request.user,
                action="Password Reset by Branch Head",
                description=f"Branch Head reset password for Counselor '{counselor.username}'.",
                object_type="User",
                object_id=counselor.pk,
                request=request
            )
            messages.success(request, f"Password for Counselor '{counselor.username}' has been successfully changed.")
            from activities.services import create_notification
            create_notification(
                recipient=counselor,
                title="Password Changed",
                message="Your account password was updated by your Branch Head.",
                notification_type="password_changed"
            )
            return redirect('branch_head_counselor_detail', pk=counselor.pk)
    else:
        form = SetPasswordForm(counselor)

    return render(request, 'branch_head/counselor_change_password.html', {
        'form': form,
        'counselor': counselor,
    })


@branch_head_required
def branch_head_telecallers_list(request):
    branch_id = request.user.branch_id
    telecallers = User.objects.filter(role=UserRole.TELECALLER, branch_id=branch_id).select_related('counselor')
    lead_sub = Coalesce(Subquery(
        Lead.objects.filter(assigned_telecaller=OuterRef('pk')).values('assigned_telecaller').annotate(cnt=Count('id')).values('cnt')[:1],
        output_field=IntegerField()
    ), 0)
    call_sub = Coalesce(Subquery(
        CallHistory.objects.filter(telecaller=OuterRef('pk')).values('telecaller').annotate(cnt=Count('id')).values('cnt')[:1],
        output_field=IntegerField()
    ), 0)
    followup_sub = Coalesce(Subquery(
        FollowUp.objects.filter(telecaller=OuterRef('pk')).values('telecaller').annotate(cnt=Count('id')).values('cnt')[:1],
        output_field=IntegerField()
    ), 0)

    telecallers = telecallers.annotate(
        lead_count=lead_sub,
        call_count=call_sub,
        followup_count=followup_sub
    ).order_by('-date_joined')

    return render(request, 'branch_head/telecallers_list.html', {
        'telecallers': telecallers
    })
