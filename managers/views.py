from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, OuterRef, Subquery, IntegerField
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator
from datetime import datetime, timedelta, time
from django.utils import timezone
from accounts.models import User, UserRole
from accounts.permissions import admin_required, sales_head_required, get_accessible_branch_ids
from branches.models import Branch
from leads.models import Lead, LeadStatus
from calls.models import CallHistory
from followups.models import FollowUp, FollowUpStatus
from activities.models import Activity
from activities.utils import log_activity
from branches.utils import get_admin_selected_branch
from django.contrib.auth.forms import SetPasswordForm
from accounts.services import send_user_welcome_email
from .forms import AdminManagerCreateForm, AdminManagerEditForm

# ==========================================
# ADMIN: MANAGER (SALES HEAD) MANAGEMENT
# ==========================================

@admin_required
def admin_managers_list(request):
    search_query = request.GET.get('search', '').strip()
    status_filter = request.GET.get('status', '').strip()
    branch_filter = request.GET.get('branch', '').strip()

    managers_qs = User.objects.filter(role=UserRole.SALES_HEAD).select_related('branch')

    if search_query:
        managers_qs = managers_qs.filter(
            Q(username__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query)
        )
    if status_filter == 'active':
        managers_qs = managers_qs.filter(is_active=True)
    elif status_filter == 'inactive':
        managers_qs = managers_qs.filter(is_active=False)

    selected_branch = get_admin_selected_branch(request)
    if selected_branch:
        managers_qs = managers_qs.filter(branch_access__branch=selected_branch)
    elif branch_filter:
        managers_qs = managers_qs.filter(branch_access__branch_id=branch_filter)

    managers_qs = managers_qs.annotate(
        telecaller_count=Count(
            'branch_access__branch__users',
            filter=Q(branch_access__branch__users__role=UserRole.TELECALLER),
            distinct=True
        ),
        lead_count=Count('manager_leads', filter=Q(manager_leads__is_deleted=False), distinct=True)
    ).order_by('-date_joined').distinct()

    total_count = managers_qs.count()
    active_count = managers_qs.filter(is_active=True).count()
    inactive_count = managers_qs.filter(is_active=False).count()

    paginator = Paginator(managers_qs, 12)
    page_obj = paginator.get_page(request.GET.get('page'))

    branches = Branch.objects.filter(status='Active')

    return render(request, 'admin/managers_list.html', {
        'page_obj': page_obj,
        'branches': branches,
        'search_query': search_query,
        'status_filter': status_filter,
        'branch_filter': branch_filter,
        'total_count': total_count,
        'active_count': active_count,
        'inactive_count': inactive_count,
    })

@admin_required
def admin_manager_create(request):
    if request.method == 'POST':
        form = AdminManagerCreateForm(request.POST)
        if form.is_valid():
            manager = form.save(created_by=request.user)
            log_activity(
                user=request.user,
                action="Sales Head Created",
                description=f"Admin created Sales Head account '{manager.username}' ({manager.email}).",
                object_type="User",
                object_id=manager.pk,
                request=request
            )
            email_sent, email_msg = send_user_welcome_email(manager, request=request)
            if email_sent:
                messages.success(request, f"Sales Head '{manager.username}' created successfully. A welcome email has been sent to {manager.email}.")
            else:
                messages.warning(request, f"Sales Head '{manager.username}' created successfully, but the welcome email could not be sent ({email_msg}). Please retry sending the invitation.")
            return redirect('admin_managers_list')
    else:
        form = AdminManagerCreateForm()

    return render(request, 'admin/manager_create.html', {'form': form})

@admin_required
def admin_manager_detail(request, pk):
    manager = get_object_or_404(User.objects.select_related('branch'), pk=pk, role=UserRole.SALES_HEAD)
    branch_ids = get_accessible_branch_ids(manager)

    # Branch Access -> Branch Head drill-down (Admin -> Sales Head -> Branch Access -> Branch Head)
    branch_heads_by_branch = {
        bh.branch_id: bh
        for bh in User.objects.filter(role=UserRole.BRANCH_HEAD, branch_id__in=branch_ids)
    }
    branch_access_rows = [
        {
            'branch': access.branch,
            'branch_head': branch_heads_by_branch.get(access.branch_id),
        }
        for access in manager.branch_access.select_related('branch').order_by('branch__name')
    ]

    # Hierarchy is progressive (Sales Head -> Branch Head -> Counselor -> Telecaller): this
    # page shows only the next level down (Branch Access / Branch Head) via branch_access_rows
    # above. Telecaller-level detail is reached by drilling through the Branch Head page, not
    # dumped here. Only an aggregate count is needed for the KPI card.
    telecallers_count = User.objects.filter(role=UserRole.TELECALLER, branch_id__in=branch_ids).count()

    total_leads = Lead.objects.filter(Q(assigned_sales_head=manager) | Q(assigned_telecaller__branch_id__in=branch_ids)).count()
    total_calls = CallHistory.objects.filter(Q(manager=manager) | Q(telecaller__branch_id__in=branch_ids)).count()
    pending_followups = FollowUp.objects.filter(
        Q(manager=manager) | Q(telecaller__branch_id__in=branch_ids),
        status=FollowUpStatus.PENDING
    ).count()
    completed_followups = FollowUp.objects.filter(
        Q(manager=manager) | Q(telecaller__branch_id__in=branch_ids),
        status=FollowUpStatus.COMPLETED
    ).count()

    recent_activities = Activity.objects.filter(user=manager)[:10]
    recent_calls = CallHistory.objects.filter(
        Q(manager=manager) | Q(telecaller__branch_id__in=branch_ids)
    ).select_related('lead', 'caller')[:10]

    return render(request, 'admin/manager_detail.html', {
        'manager': manager,
        'branch_access_rows': branch_access_rows,
        'telecallers_count': telecallers_count,
        'total_leads': total_leads,
        'total_calls': total_calls,
        'pending_followups': pending_followups,
        'completed_followups': completed_followups,
        'recent_activities': recent_activities,
        'recent_calls': recent_calls,
    })

@admin_required
def admin_manager_edit(request, pk):
    manager = get_object_or_404(User, pk=pk, role=UserRole.SALES_HEAD)
    if request.method == 'POST':
        form = AdminManagerEditForm(request.POST, instance=manager)
        if form.is_valid():
            form.save(created_by=request.user)
            log_activity(
                user=request.user,
                action="Sales Head Updated",
                description=f"Admin updated Sales Head profile for '{manager.username}'.",
                object_type="User",
                object_id=manager.pk,
                request=request
            )
            messages.success(request, f"Sales Head '{manager.username}' profile updated.")
            return redirect('admin_manager_detail', pk=manager.pk)
    else:
        form = AdminManagerEditForm(instance=manager)
        form.initial['branches'] = list(manager.branch_access.values_list('branch_id', flat=True))

    return render(request, 'admin/manager_edit.html', {'form': form, 'manager': manager})

@admin_required
def admin_manager_toggle_status(request, pk):
    manager = get_object_or_404(User, pk=pk, role=UserRole.SALES_HEAD)
    old_status = manager.is_active
    manager.is_active = not old_status
    manager.save()

    status_str = "activated" if manager.is_active else "deactivated"
    log_activity(
        user=request.user,
        action="Sales Head Status Changed",
        description=f"Admin {status_str} Sales Head '{manager.username}'.",
        object_type="User",
        object_id=manager.pk,
        request=request
    )
    messages.success(request, f"Sales Head '{manager.username}' has been {status_str}.")
    return redirect('admin_managers_list')

@admin_required
def admin_manager_change_password(request, pk):
    manager = get_object_or_404(User, pk=pk, role=UserRole.SALES_HEAD)
    from accounts.permissions import can_manage_user
    if not can_manage_user(request.user, manager):
        raise PermissionDenied("You do not have permission to manage this Sales Head's password.")

    if request.method == 'POST':
        form = SetPasswordForm(manager, request.POST)
        if form.is_valid():
            form.save()
            manager.must_change_password = False
            manager.save(update_fields=['must_change_password'])
            log_activity(
                user=request.user,
                action="Administrator Set Password",
                description=f"Admin reset password for Sales Head '{manager.username}'.",
                object_type="User",
                object_id=manager.pk,
                request=request
            )
            messages.success(request, f"Password for Sales Head '{manager.username}' has been successfully changed.")
            from activities.services import create_notification
            create_notification(
                recipient=manager,
                title="Password Changed",
                message="Your account password was updated by the Administrator.",
                notification_type="password_changed"
            )
            return redirect('admin_manager_detail', pk=manager.pk)
    else:
        form = SetPasswordForm(manager)

    return render(request, 'admin/manager_change_password.html', {
        'form': form,
        'manager': manager
    })


@admin_required
def admin_manager_delete(request, pk):
    """
    Admin-only Sales Head deletion. The @admin_required decorator already rejects
    any non-admin role before this body runs (Sales Head/Branch Head/Counselor/Telecaller
    posting directly to this URL get redirected with a permission-denied message), so
    there is no separate manual role check needed here - mirrors admin_telecaller_delete.
    Dependent records are unassigned/detached, never deleted, preserving real CRM data.
    """
    manager = User.objects.filter(pk=pk, role=UserRole.SALES_HEAD).first()
    if not manager:
        messages.error(request, "Sales Head not found.")
        return redirect('admin_managers_list')

    if manager.pk == request.user.pk:
        messages.error(request, "You cannot delete your own account.")
        return redirect('admin_managers_list')

    if request.method == 'POST':
        with transaction.atomic():
            username = manager.username
            full_name = manager.get_full_name() or username

            # 1. Preserve existing leads: unassign the Sales Head, keep branch/channel/history intact
            affected_leads_count = Lead.objects.filter(assigned_sales_head=manager).update(
                assigned_sales_head=None
            )

            # 2. Preserve calls & follow-ups: detach the Sales Head reference
            CallHistory.objects.filter(manager=manager).update(manager=None)
            FollowUp.objects.filter(manager=manager).update(manager=None)

            # 3. Preserve activities: detach user reference
            Activity.objects.filter(user=manager).update(user=None)

            # 4. Branch access grants (SalesHeadBranchAccess) cascade-delete with the user;
            #    the Branches and Branch Heads themselves are untouched.

            log_activity(
                user=request.user,
                action="Sales Head Deleted",
                description=f"Admin deleted Sales Head '{username}' ({full_name}). {affected_leads_count} lead(s) unassigned from this Sales Head.",
                object_type="User",
                object_id=str(pk),
                request=request
            )

            manager.delete()

        messages.success(request, "Sales Head deleted successfully.")
        return redirect('admin_managers_list')

    assigned_leads_count = Lead.objects.filter(assigned_sales_head=manager).count()
    return render(request, 'admin/manager_confirm_delete.html', {
        'manager': manager,
        'assigned_leads_count': assigned_leads_count,
    })


# ==========================================
# MANAGER (SALES HEAD) PORTAL (SCOPED TO LOGGED-IN SALES HEAD)
# ==========================================

@sales_head_required
def manager_dashboard(request):
    manager = request.user
    today = timezone.localdate()

    from leads.utils_date_filter import extract_normalized_date_range
    _date_info = extract_normalized_date_range(request, default_period='all')
    start_date = _date_info['start_date']
    end_date = _date_info['end_date']
    period = _date_info['period']
    start_dt = _date_info['start_dt']
    end_dt = _date_info['end_dt']

    all_branch_ids = get_accessible_branch_ids(manager)
    my_branches = Branch.objects.filter(id__in=all_branch_ids)

    branch_filter = request.GET.get('branch', '').strip()
    selected_branch_id = None
    if branch_filter and branch_filter.isdigit() and int(branch_filter) in all_branch_ids:
        selected_branch_id = int(branch_filter)
        branch_ids = [selected_branch_id]
    else:
        branch_ids = all_branch_ids

    selected_branch = my_branches.filter(id=selected_branch_id).first() if selected_branch_id else None

    # Telecallers within this Sales Head's accessible branches
    telecallers = User.objects.filter(role=UserRole.TELECALLER, branch_id__in=branch_ids)
    telecaller_ids = list(telecallers.values_list('id', flat=True))

    # Real database metrics scoped to Sales Head and selected branch
    if selected_branch_id:
        leads_base = Lead.objects.filter(branch_id=selected_branch_id).filter(
            Q(assigned_sales_head=manager) | Q(assigned_telecaller_id__in=telecaller_ids) | Q(branch_id__in=all_branch_ids)
        ).distinct()
    else:
        leads_base = Lead.objects.filter(
            Q(branch_id__in=all_branch_ids) | Q(assigned_sales_head=manager) | Q(assigned_telecaller_id__in=telecaller_ids)
        ).distinct()

    if start_dt and end_dt:
        leads_base = leads_base.filter(created_at__range=(start_dt, end_dt))

    my_leads_count = leads_base.count()
    my_telecallers_count = telecallers.count()

    if selected_branch_id:
        calls_base = CallHistory.objects.filter(
            Q(lead__branch_id=selected_branch_id) | Q(telecaller_id__in=telecaller_ids)
        ).filter(
            Q(manager=manager) | Q(telecaller_id__in=telecaller_ids)
        ).distinct()
    else:
        calls_base = CallHistory.objects.filter(
            Q(manager=manager) | Q(telecaller_id__in=telecaller_ids)
        ).distinct()

    if start_dt and end_dt:
        calls_base = calls_base.filter(call_started_at__range=(start_dt, end_dt))

    today_start = timezone.make_aware(datetime.combine(today, time.min))
    today_end = timezone.make_aware(datetime.combine(today, time.max))
    todays_calls_count = calls_base.filter(call_started_at__range=(today_start, today_end)).count() if not (start_dt and end_dt) else calls_base.count()
    completed_calls_count = calls_base.filter(call_status='Completed').count()

    if selected_branch_id:
        followups_base = FollowUp.objects.filter(
            Q(lead__branch_id=selected_branch_id) | Q(telecaller_id__in=telecaller_ids)
        ).filter(
            Q(manager=manager) | Q(telecaller_id__in=telecaller_ids)
        ).distinct()
    else:
        followups_base = FollowUp.objects.filter(
            Q(manager=manager) | Q(telecaller_id__in=telecaller_ids)
        ).distinct()

    if start_dt and end_dt:
        followups_base = followups_base.filter(follow_up_date__range=(start_dt.date(), end_dt.date()))

    pending_followups_count = followups_base.filter(status=FollowUpStatus.PENDING).count()
    overdue_followups_count = followups_base.filter(
        status=FollowUpStatus.PENDING,
        follow_up_date__lt=today
    ).count()

    # Telecaller performance table
    telecaller_perf = telecallers.annotate(
        lead_count=Count('telecaller_leads', filter=Q(telecaller_leads__is_deleted=False), distinct=True),
        call_count=Count('telecaller_calls', distinct=True),
        followup_count=Count('telecaller_followups', distinct=True),
        completed_calls=Count('telecaller_calls', filter=Q(telecaller_calls__call_status='Completed'), distinct=True)
    )

    # Lead status distribution for chart
    status_counts = leads_base.values('status').annotate(total=Count('id'))
    status_dict = {item['status']: item['total'] for item in status_counts}

    if selected_branch_id:
        recent_calls = CallHistory.objects.filter(
            Q(lead__branch_id=selected_branch_id) | Q(telecaller_id__in=telecaller_ids)
        ).filter(
            Q(manager=manager) | Q(telecaller_id__in=telecaller_ids)
        ).select_related('lead', 'caller', 'telecaller')[:8]

        recent_activities = Activity.objects.filter(
            Q(user=manager) | Q(user_id__in=telecaller_ids)
        ).select_related('user')[:8]
    else:
        recent_calls = CallHistory.objects.filter(
            Q(manager=manager) | Q(telecaller_id__in=telecaller_ids)
        ).select_related('lead', 'caller', 'telecaller')[:8]

        recent_activities = Activity.objects.filter(
            Q(user=manager) | Q(user_id__in=telecaller_ids)
        ).select_related('user')[:8]

    return render(request, 'manager_dashboard/dashboard.html', {
        'period': period,
        'start_date': start_date,
        'end_date': end_date,
        'my_branches': my_branches,
        'my_leads_count': my_leads_count,
        'my_telecallers_count': my_telecallers_count,
        'todays_calls_count': todays_calls_count,
        'completed_calls_count': completed_calls_count,
        'pending_followups_count': pending_followups_count,
        'overdue_followups_count': overdue_followups_count,
        'telecaller_perf': telecaller_perf,
        'status_dict': status_dict,
        'recent_calls': recent_calls,
        'recent_activities': recent_activities,
        'selected_branch_id': selected_branch_id,
        'selected_branch': selected_branch,
        'branch_filter': branch_filter,
    })

@sales_head_required
def manager_telecallers_list(request):
    manager = request.user
    branch_ids = get_accessible_branch_ids(manager)
    telecallers = User.objects.filter(role=UserRole.TELECALLER, branch_id__in=branch_ids)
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

    return render(request, 'manager/telecallers_list.html', {
        'telecallers': telecallers
    })

@sales_head_required
def manager_telecaller_detail(request, pk):
    manager = request.user
    branch_ids = get_accessible_branch_ids(manager)
    # Ensure telecaller belongs to an accessible branch or central pool
    telecaller = get_object_or_404(User, Q(branch_id__in=branch_ids) | Q(branch__isnull=True), pk=pk, role=UserRole.TELECALLER)

    leads = Lead.objects.filter(assigned_telecaller=telecaller).select_related('channel', 'product')[:15]
    calls = CallHistory.objects.filter(caller=telecaller).select_related('lead')[:15]
    followups = FollowUp.objects.filter(telecaller=telecaller).select_related('lead')[:15]
    activities = Activity.objects.filter(user=telecaller)[:15]

    total_leads = Lead.objects.filter(assigned_telecaller=telecaller).count()
    total_calls = CallHistory.objects.filter(caller=telecaller).count()
    completed_calls = CallHistory.objects.filter(caller=telecaller, call_status='Completed').count()
    pending_followups = FollowUp.objects.filter(telecaller=telecaller, status=FollowUpStatus.PENDING).count()
    completed_followups = FollowUp.objects.filter(telecaller=telecaller, status=FollowUpStatus.COMPLETED).count()

    return render(request, 'manager/telecaller_detail.html', {
        'telecaller': telecaller,
        'leads': leads,
        'calls': calls,
        'followups': followups,
        'activities': activities,
        'total_leads': total_leads,
        'total_calls': total_calls,
        'completed_calls': completed_calls,
        'pending_followups': pending_followups,
        'completed_followups': completed_followups,
    })
