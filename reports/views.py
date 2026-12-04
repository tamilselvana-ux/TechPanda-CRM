import csv
from django.shortcuts import render
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Avg, Sum
from django.utils import timezone
from datetime import datetime, time, timedelta
from accounts.models import User, UserRole
from accounts.permissions import admin_required, sales_head_required, role_required, get_accessible_branch_ids
from branches.models import Branch
from lead_channels.models import Channel
from products.models import Product
from decimal import Decimal
from leads.models import (
    Lead, LeadStatus, Enrollment, PaymentTransaction, Installment, InstallmentStatus
)
from followups.models import FollowUp, FollowUpStatus
from calls.models import CallHistory, CallStatus
from activities.models import Activity
from branches.utils import get_admin_selected_branch
from .services import (
    get_dashboard_report_data, sync_google_sheets_data,
    get_telecaller_rnr_report_data, get_telecaller_rnr_lead_details, get_management_chart_data
)

# ==========================================
# ADMIN DASHBOARD (Section 15)
# ==========================================

PERFORMANCE_CACHE_SECONDS = 300


def _performance_counts():
    """
    Per-user lead / call / follow-up counts for the admin dashboard performance tables: one GROUP BY query per
    table (all-time, same numbers as the old joined Count(distinct) annotations), cached for 5 minutes.
    """
    from django.core.cache import cache
    key = 'admin_dashboard:performance_counts:v1'
    cached = cache.get(key)
    if cached is not None:
        return cached

    def per_user(qs, field):
        return dict(qs.exclude(**{f'{field}__isnull': True}).order_by().values(field)
                    .annotate(n=Count('id')).values_list(field, 'n'))

    live_leads = Lead.objects.all()                        # default manager: soft-deleted leads excluded
    all_calls = CallHistory._base_manager.all()
    all_followups = FollowUp._base_manager.all()
    counts = {
        'mgr_leads': per_user(live_leads, 'assigned_sales_head'),
        'mgr_converted': per_user(live_leads.filter(status=LeadStatus.CONVERTED), 'assigned_sales_head'),
        'mgr_calls': per_user(all_calls, 'manager'),
        'mgr_followups': per_user(all_followups, 'manager'),
        'tc_leads': per_user(live_leads, 'assigned_telecaller'),
        'tc_calls': per_user(all_calls, 'telecaller'),
        'tc_followups': per_user(all_followups, 'telecaller'),
    }
    cache.set(key, counts, PERFORMANCE_CACHE_SECONDS)
    return counts


@admin_required
def admin_dashboard(request):
    today = timezone.now().date()

    # Filter parameters
    manager_filter = request.GET.get('manager', '').strip()
    telecaller_filter = request.GET.get('telecaller', '').strip()
    branch_filter = request.GET.get('branch', '').strip()
    channel_filter = request.GET.get('channel', '').strip()
    product_filter = request.GET.get('product', '').strip()
    status_filter = request.GET.get('status', '').strip()
    from leads.utils_date_filter import extract_normalized_date_range
    _date_info = extract_normalized_date_range(request, default_period=None)
    from_date = _date_info['start_date']
    to_date = _date_info['end_date']
    period = _date_info['period']
    if not from_date and not to_date and not request.GET.get('period'):
        period = ''

    # Base QuerySets
    leads_qs = Lead.objects.all()
    calls_qs = CallHistory.objects.all()
    followups_qs = FollowUp.objects.all()

    # Apply filters dynamically
    selected_branch = get_admin_selected_branch(request)
    if selected_branch:
        leads_qs = leads_qs.filter(branch=selected_branch)
        calls_qs = calls_qs.filter(lead__branch=selected_branch)
        followups_qs = followups_qs.filter(lead__branch=selected_branch)
    elif branch_filter:
        leads_qs = leads_qs.filter(branch_id=branch_filter)
        calls_qs = calls_qs.filter(lead__branch_id=branch_filter)
        followups_qs = followups_qs.filter(lead__branch_id=branch_filter)

    if manager_filter:
        leads_qs = leads_qs.filter(assigned_sales_head_id=manager_filter)
        calls_qs = calls_qs.filter(manager_id=manager_filter)
        followups_qs = followups_qs.filter(manager_id=manager_filter)
    if telecaller_filter:
        leads_qs = leads_qs.filter(assigned_telecaller_id=telecaller_filter)
        calls_qs = calls_qs.filter(telecaller_id=telecaller_filter)
        followups_qs = followups_qs.filter(telecaller_id=telecaller_filter)
    if channel_filter:
        leads_qs = leads_qs.filter(channel_id=channel_filter)
    if product_filter:
        leads_qs = leads_qs.filter(product_id=product_filter)
    if status_filter:
        leads_qs = leads_qs.filter(status=status_filter)
    if from_date:
        try:
            fd = datetime.strptime(from_date, "%Y-%m-%d").date()
            fd_start = timezone.make_aware(datetime.combine(fd, time.min))
            leads_qs = leads_qs.filter(created_at__gte=fd_start)
            calls_qs = calls_qs.filter(call_started_at__gte=fd_start)
            followups_qs = followups_qs.filter(follow_up_date__gte=fd)
        except ValueError:
            pass
    if to_date:
        try:
            td = datetime.strptime(to_date, "%Y-%m-%d").date()
            td_end = timezone.make_aware(datetime.combine(td, time.max))
            leads_qs = leads_qs.filter(created_at__lte=td_end)
            calls_qs = calls_qs.filter(call_started_at__lte=td_end)
            followups_qs = followups_qs.filter(follow_up_date__lte=td)
        except ValueError:
            pass

    # Real DB Metrics (Section 15 KPI cards)
    lead_kpis = leads_qs.aggregate(
        total=Count('id'),
        new=Count('id', filter=Q(status=LeadStatus.NEW)),
        active=Count('id', filter=~Q(status__in=[LeadStatus.LOST, LeadStatus.CONVERTED])),
    )
    total_leads, new_leads, active_leads = lead_kpis['total'], lead_kpis['new'], lead_kpis['active']

    manager_performance = User.objects.filter(role=UserRole.SALES_HEAD)
    telecaller_performance = User.objects.filter(role=UserRole.TELECALLER).select_related('counselor')
    activities_qs = Activity.objects.select_related('user')

    if selected_branch:
        total_managers = User.objects.filter(role=UserRole.SALES_HEAD, branch_access__branch=selected_branch).distinct().count()
        total_branch_heads = User.objects.filter(role=UserRole.BRANCH_HEAD, branch=selected_branch).count()
        total_branch_admins = User.objects.filter(role=UserRole.BRANCH_ADMIN, branch=selected_branch).count()
        total_counselors = User.objects.filter(role=UserRole.COUNSELOR, branch=selected_branch).count()
        total_telecallers = User.objects.filter(role=UserRole.TELECALLER, branch=selected_branch).count()
        total_receptionists = User.objects.filter(role=UserRole.RECEPTIONIST, branch=selected_branch).count()
        total_accountants = User.objects.filter(role=UserRole.ACCOUNTANT, branch=selected_branch).count()
        total_staff = User.objects.filter(Q(branch=selected_branch) | Q(branch_access__branch=selected_branch)).distinct().count()
        manager_performance = manager_performance.filter(branch_access__branch=selected_branch).distinct()
        telecaller_performance = telecaller_performance.filter(branch=selected_branch)
        activities_qs = activities_qs.filter(user__branch=selected_branch)
    else:
        by_role = dict(User.objects.order_by().values('role').annotate(n=Count('id')).values_list('role', 'n'))
        total_managers = by_role.get(UserRole.SALES_HEAD, 0)
        total_branch_heads = by_role.get(UserRole.BRANCH_HEAD, 0)
        total_branch_admins = by_role.get(UserRole.BRANCH_ADMIN, 0)
        total_counselors = by_role.get(UserRole.COUNSELOR, 0)
        total_telecallers = by_role.get(UserRole.TELECALLER, 0)
        total_receptionists = by_role.get(UserRole.RECEPTIONIST, 0)
        total_accountants = by_role.get(UserRole.ACCOUNTANT, 0)
        total_staff = sum(by_role.values())

    pending_followups = followups_qs.filter(status=FollowUpStatus.PENDING, follow_up_date__gte=today).count()
    overdue_followups = followups_qs.filter(
        Q(status=FollowUpStatus.OVERDUE) | Q(status=FollowUpStatus.PENDING, follow_up_date__lt=today)
    ).count()

    total_calls = calls_qs.count()
    completed_calls = calls_qs.filter(call_status='Completed').count()

    total_products = Product.objects.count()
    total_channels = Channel.objects.count()
    total_branches = Branch.objects.count()

    # Manager / Telecaller Performance Tables.
    # One GROUP BY query per related table (cached 5 min) instead of one query joining leads x calls x
    # follow-ups per user: that join multiplied the rows (191 s on prod with ~99k leads).
    counts = _performance_counts()
    manager_performance = list(manager_performance)
    for m in manager_performance:
        m.lead_count = counts['mgr_leads'].get(m.pk, 0)
        m.call_count = counts['mgr_calls'].get(m.pk, 0)
        m.followup_count = counts['mgr_followups'].get(m.pk, 0)
        m.converted_count = counts['mgr_converted'].get(m.pk, 0)
    telecaller_performance = list(telecaller_performance)
    for t in telecaller_performance:
        t.lead_count = counts['tc_leads'].get(t.pk, 0)
        t.call_count = counts['tc_calls'].get(t.pk, 0)
        t.followup_count = counts['tc_followups'].get(t.pk, 0)

    # Recent Records
    recent_leads = leads_qs.select_related('channel', 'assigned_sales_head', 'assigned_telecaller').order_by('-created_at')[:6]
    recent_activities = activities_qs.order_by('-timestamp')[:6]
    recent_calls = calls_qs.select_related('lead', 'caller', 'manager', 'telecaller').order_by('-call_started_at')[:6]

    # Dropdown collections for filter form
    managers = User.objects.filter(role=UserRole.SALES_HEAD, is_active=True)
    telecallers = User.objects.filter(role=UserRole.TELECALLER, is_active=True)
    branches = Branch.objects.filter(status='Active')
    channels = Channel.objects.filter(status='Active')
    products = Product.objects.filter(status='Active')

    # Financial & Enrollment Metrics (Section 15 & Master Flow)
    enrollments_qs = Enrollment.objects.all()
    if selected_branch:
        enrollments_qs = enrollments_qs.filter(branch=selected_branch)
    elif branch_filter:
        enrollments_qs = enrollments_qs.filter(branch_id=branch_filter)
    if product_filter:
        enrollments_qs = enrollments_qs.filter(product_id=product_filter)
    if from_date:
        try:
            fd = datetime.strptime(from_date, "%Y-%m-%d").date()
            enrollments_qs = enrollments_qs.filter(enrollment_date__gte=fd)
        except ValueError:
            pass
    if to_date:
        try:
            td = datetime.strptime(to_date, "%Y-%m-%d").date()
            enrollments_qs = enrollments_qs.filter(enrollment_date__lte=td)
        except ValueError:
            pass

    enr = enrollments_qs.aggregate(n=Count('id'), revenue=Sum('total_payable'), paid=Sum('total_paid'),
                                   outstanding=Sum('outstanding_balance'))
    total_enrolled = enr['n']
    total_revenue = enr['revenue'] or Decimal('0.00')
    total_collections = enr['paid'] or Decimal('0.00')
    total_outstanding = enr['outstanding'] or Decimal('0.00')
    total_overdue_installments = Installment.objects.filter(enrollment__in=enrollments_qs, status=InstallmentStatus.OVERDUE).count()

    return render(request, 'admin_dashboard/dashboard.html', {
        'total_leads': total_leads,
        'new_leads': new_leads,
        'active_leads': active_leads,
        'total_managers': total_managers,
        'total_branch_heads': total_branch_heads,
        'total_branch_admins': total_branch_admins,
        'total_counselors': total_counselors,
        'total_telecallers': total_telecallers,
        'total_receptionists': total_receptionists,
        'total_accountants': total_accountants,
        'total_staff': total_staff,
        'pending_followups': pending_followups,
        'overdue_followups': overdue_followups,
        'total_calls': total_calls,
        'completed_calls': completed_calls,
        'total_products': total_products,
        'total_channels': total_channels,
        'total_branches': total_branches,
        'total_enrolled': total_enrolled,
        'total_revenue': total_revenue,
        'total_collections': total_collections,
        'total_outstanding': total_outstanding,
        'total_overdue_installments': total_overdue_installments,
        'manager_performance': manager_performance,
        'telecaller_performance': telecaller_performance,
        'recent_leads': recent_leads,
        'recent_activities': recent_activities,
        'recent_calls': recent_calls,
        'managers': managers,
        'telecallers': telecallers,
        'branches': branches,
        'channels': channels,
        'products': products,
        'statuses': LeadStatus.choices,
        'manager_filter': manager_filter,
        'telecaller_filter': telecaller_filter,
        'branch_filter': branch_filter,
        'channel_filter': channel_filter,
        'product_filter': product_filter,
        'status_filter': status_filter,
        'from_date': from_date,
        'to_date': to_date,
        'start_date': from_date,
        'end_date': to_date,
        'date_from': from_date,
        'date_to': to_date,
        'period': period,
    })


# ==========================================
# ADMIN REPORTS (Problem 7: 10 Dynamic Charts + Full Working Filters)
# ==========================================

# ==========================================
# ADMIN & EXECUTIVE MARKETING DASHBOARD REPORT
# ==========================================

@admin_required
def admin_reports(request):
    """
    Executive Marketing Performance Dashboard report for Administrators.
    Integrated from CRM-Dashboard.zip, backed by live CRM database models.
    """
    data = get_dashboard_report_data(request.user, request.GET)
    return render(request, 'reports/dashboard_report.html', {
        **data,
        'page_title': 'Executive Marketing & Performance Reports',
        'is_admin': True,
    })


# ==========================================
# SALES HEAD & MANAGER REPORTS
# ==========================================

@sales_head_required
def manager_reports(request):
    """
    Team Marketing Performance Dashboard report for Sales Heads and Managers.
    Scoped strictly to the branches and telecallers accessible to the manager.
    """
    data = get_dashboard_report_data(request.user, request.GET)
    return render(request, 'reports/dashboard_report.html', {
        **data,
        'page_title': 'Team Marketing & Performance Reports',
        'is_admin': False,
    })


# ==========================================
# ASYNCHRONOUS DASHBOARD REPORT APIS
# ==========================================

@login_required
def reports_api_data(request):
    """
    Dynamic JSON API returning filtered KPI cards, channel counts, branch summaries,
    and Chart.js datasets without requiring full page reloads.
    """
    data = get_dashboard_report_data(request.user, request.GET)
    # Serialize branch models for JSON safety
    serialized_branches = [
        {'id': b.id, 'name': b.name} for b in data.get('accessible_branches', [])
    ]
    data['accessible_branches'] = serialized_branches
    return JsonResponse(data)


@login_required
def reports_api_sync_sheets(request):
    """
    Server-side Google Sheets synchronization trigger.
    Pulls the latest tab data from the configured Google Spreadsheet.
    """
    if not (getattr(request.user, 'is_admin_user', False) or getattr(request.user, 'is_sales_head_user', False)):
        return JsonResponse({'status': 'error', 'message': 'Permission denied.'}, status=403)

    result = sync_google_sheets_data(request.user)
    return JsonResponse(result)


# ==========================================
# TELECALLER RNR REPORT & CHARTS API (REQ 10 & 13)
# ==========================================

@role_required(UserRole.ADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD)
def telecaller_rnr_report(request):
    """
    Telecaller-wise RNR Reporting (Req 10).
    Displays telecaller call attempts, unique RNR leads, repeat RNRs,
    average attempts per RNR lead, connection rates, and CSV export.
    """
    user = request.user
    accessible_branches = get_accessible_branch_ids(user)

    period = request.GET.get('period', 'all').strip().lower()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    branch_filter = request.GET.get('branch', '').strip()
    counselor_filter = request.GET.get('counselor', '').strip()
    search_query = request.GET.get('search', '').strip()

    today = timezone.localdate()
    start_dt, end_dt = None, None

    if period == 'today':
        start_dt = timezone.make_aware(datetime.combine(today, time.min))
        end_dt = timezone.make_aware(datetime.combine(today, time.max))
    elif period == 'week':
        start_of_week = today - timedelta(days=today.weekday())
        start_dt = timezone.make_aware(datetime.combine(start_of_week, time.min))
        end_dt = timezone.make_aware(datetime.combine(today, time.max))
    elif period == 'month':
        start_of_month = today.replace(day=1)
        start_dt = timezone.make_aware(datetime.combine(start_of_month, time.min))
        end_dt = timezone.make_aware(datetime.combine(today, time.max))
    elif period == 'custom' and start_date_str and end_date_str:
        try:
            s_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            e_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            start_dt = timezone.make_aware(datetime.combine(s_date, time.min))
            end_dt = timezone.make_aware(datetime.combine(e_date, time.max))
        except ValueError:
            pass

    target_branch_ids = accessible_branches
    if branch_filter and branch_filter.isdigit():
        b_id = int(branch_filter)
        if b_id in accessible_branches:
            target_branch_ids = [b_id]

    counselor_id = int(counselor_filter) if counselor_filter.isdigit() else None

    data = get_telecaller_rnr_report_data(
        branch_ids=target_branch_ids,
        counselor_id=counselor_id,
        start_dt=start_dt,
        end_dt=end_dt,
        search_query=search_query
    )

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="telecaller_rnr_report_{today.strftime("%Y%m%d")}.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'Telecaller Name', 'Username', 'Branch', 'Supervising Counselor',
            'Total Calls', 'Connected Calls', 'RNR Calls', 'Unique RNR Leads',
            'Repeat RNR Leads (>=2)', 'Avg Attempts / RNR Lead', 'Connection Rate (%)', 'RNR Rate (%)'
        ])
        for r in data['rows']:
            tc = r['telecaller']
            writer.writerow([
                tc.get_full_name() or tc.username,
                tc.username,
                tc.branch.name if tc.branch else 'General',
                tc.counselor.get_full_name() if tc.counselor else '-',
                r['total_calls'],
                r['connected_calls'],
                r['rnr_calls'],
                r['unique_rnr_leads'],
                r['repeat_rnr_leads'],
                r['avg_attempts_per_rnr'],
                f"{r['connection_rate']}%",
                f"{r['rnr_rate']}%",
            ])
        return response

    counselors_qs = User.objects.filter(role=UserRole.COUNSELOR, branch_id__in=accessible_branches)
    branches_qs = Branch.objects.filter(id__in=accessible_branches, status='Active')

    return render(request, 'reports/telecaller_rnr_report.html', {
        'rows': data['rows'],
        'summary': data['summary'],
        'branches': branches_qs,
        'counselors': counselors_qs,
        'period': period,
        'start_date': start_date_str,
        'end_date': end_date_str,
        'branch_filter': branch_filter,
        'counselor_filter': counselor_filter,
        'search_query': search_query,
    })


@login_required
def management_charts_api(request):
    """
    JSON API for management charts (Req 13):
    Status distribution, Training vs Placement, Telecaller RNR, Counselor Workload.
    """
    user = request.user
    accessible_branches = get_accessible_branch_ids(user)

    branch_filter = request.GET.get('branch', '').strip()
    from leads.utils_date_filter import extract_normalized_date_range
    _date_info = extract_normalized_date_range(request, default_period=None)
    start_dt = _date_info.get('start_dt')
    end_dt = _date_info.get('end_dt')

    from branches.utils import get_admin_selected_branch
    selected_branch = get_admin_selected_branch(request) if getattr(user, 'is_admin_user', False) else None

    effective_branch_id = None
    if selected_branch:
        effective_branch_id = selected_branch.id
    elif branch_filter and branch_filter.isdigit():
        effective_branch_id = int(branch_filter)

    if effective_branch_id and effective_branch_id in accessible_branches:
        branch_ids = [effective_branch_id]
        include_unassigned = False
    else:
        branch_ids = accessible_branches
        # When viewing organization-wide overview as Admin/Superadmin, include unassigned pool leads
        include_unassigned = bool(getattr(user, 'is_admin_user', False))

    chart_data = get_management_chart_data(
        branch_ids=branch_ids,
        start_dt=start_dt,
        end_dt=end_dt,
        include_unassigned=include_unassigned
    )
    return JsonResponse(chart_data)


@login_required
def telecaller_rnr_lead_drilldown_view(request):
    """
    Returns distinct leads drilldown for Telecaller RNR report (Module 2).
    Accepts:
    - type: 'unique_rnr' or 'repeat_rnr'
    - period, start_date, end_date
    - branch, counselor, telecaller, search, lead_search
    - export: 'csv'
    """
    user = request.user
    accessible_branches = get_accessible_branch_ids(user)
    if not accessible_branches:
        if request.GET.get('export') == 'csv':
            return HttpResponseForbidden("Permission denied.")
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    detail_type = request.GET.get('type', 'unique_rnr').strip().lower()
    period = request.GET.get('period', 'all').strip().lower()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    branch_filter = request.GET.get('branch', '').strip()
    counselor_filter = request.GET.get('counselor', '').strip()
    telecaller_filter = request.GET.get('telecaller', '').strip()
    search_query = request.GET.get('search', '').strip()
    lead_search = request.GET.get('lead_search', '').strip()

    today = timezone.localdate()
    start_dt, end_dt = None, None

    if period == 'today':
        start_dt = timezone.make_aware(datetime.combine(today, time.min))
        end_dt = timezone.make_aware(datetime.combine(today, time.max))
    elif period == 'week':
        start_of_week = today - timedelta(days=today.weekday())
        start_dt = timezone.make_aware(datetime.combine(start_of_week, time.min))
        end_dt = timezone.make_aware(datetime.combine(today, time.max))
    elif period == 'month':
        start_of_month = today.replace(day=1)
        start_dt = timezone.make_aware(datetime.combine(start_of_month, time.min))
        end_dt = timezone.make_aware(datetime.combine(today, time.max))
    elif period == 'custom' and start_date_str and end_date_str:
        try:
            s_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            e_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            start_dt = timezone.make_aware(datetime.combine(s_date, time.min))
            end_dt = timezone.make_aware(datetime.combine(e_date, time.max))
        except ValueError:
            pass

    target_branch_ids = accessible_branches
    if branch_filter and branch_filter.isdigit():
        b_id = int(branch_filter)
        if b_id in accessible_branches:
            target_branch_ids = [b_id]

    counselor_id = int(counselor_filter) if counselor_filter.isdigit() else None
    telecaller_id = int(telecaller_filter) if telecaller_filter.isdigit() else None

    drilldown_data = get_telecaller_rnr_lead_details(
        detail_type=detail_type,
        branch_ids=target_branch_ids,
        counselor_id=counselor_id,
        start_dt=start_dt,
        end_dt=end_dt,
        search_query=search_query,
        telecaller_id=telecaller_id,
        lead_search=lead_search,
    )

    if request.GET.get('export') == 'csv':
        filename = f"{detail_type}_leads_{today.strftime('%Y%m%d')}.csv"
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        writer = csv.writer(response)
        writer.writerow([
            'Lead ID', 'Lead Name', 'Phone', 'Email', 'Branch',
            'Assigned Telecaller', 'Assigned Counselor', 'Status',
            'RNR Attempts in Period', 'Total Attempts in Period',
            'First RNR At', 'Latest RNR At', 'Latest Outcome'
        ])
        for lead in drilldown_data['leads']:
            writer.writerow([
                lead['lead_id'],
                lead['name'],
                lead['phone'],
                lead['email'],
                lead['branch_name'],
                lead['assigned_telecaller_name'],
                lead['assigned_counselor_name'],
                lead['status'],
                lead['rnr_count'],
                lead['total_calls_count'],
                lead['first_rnr_at'],
                lead['latest_rnr_at'],
                lead['latest_call_outcome'],
            ])
        return response

    return JsonResponse(drilldown_data)
 
 
@admin_required
def trigger_lead_sla_escalation_api(request):
    """
    API endpoint allowing Admin to manually trigger SLA escalation engine.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    from leads.assignment import run_lead_sla_escalation
    summary = run_lead_sla_escalation(stale_hours=24, untouched_days=7, triggered_by=request.user)
    return JsonResponse({
        'success': True,
        'summary': summary,
        'message': f"SLA Escalation executed: {summary['total_escalated']} leads escalated/reassigned, {summary['notified_managers']} managers alerted."
    })


