import json
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, OuterRef, Subquery, IntegerField
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator
from datetime import datetime, timedelta, time
from django.utils import timezone
from django.core.exceptions import PermissionDenied
from accounts.models import User, UserRole
from accounts.permissions import admin_required, telecaller_required, branch_head_required, can_create_user, role_required, get_accessible_branch_ids
from branches.models import Branch
from leads.models import Lead, TelecallerLeadSetup
from calls.models import CallHistory, CallStatus, CallOutcome
from followups.models import FollowUp, FollowUpStatus
from activities.models import Activity
from activities.utils import log_activity
from branches.utils import get_admin_selected_branch
from django.contrib.auth.forms import SetPasswordForm
from accounts.services import send_user_welcome_email
from .forms import (
    AdminTelecallerCreateForm, AdminTelecallerEditForm, TelecallerAssignForm,
    BranchHeadTelecallerCreateForm,
)

# ==========================================
# ADMIN: TELECALLER MANAGEMENT
# ==========================================

@role_required(UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD)
def admin_telecallers_list(request):
    search_query = request.GET.get('search', '').strip()
    status_filter = request.GET.get('status', '').strip()
    manager_filter = request.GET.get('manager', '').strip()
    branch_filter = request.GET.get('branch', '').strip()

    telecallers_qs = User.get_telecallers_queryset().select_related('counselor', 'branch')

    # Role-based branch scoping for Branch Head and Sales Head with restricted access
    if request.user.role == UserRole.BRANCH_HEAD:
        if request.user.branch_id:
            telecallers_qs = telecallers_qs.filter(branch_id=request.user.branch_id)
    elif request.user.role == UserRole.SALES_HEAD:
        from accounts.permissions import get_accessible_branch_ids
        accessible_branches = get_accessible_branch_ids(request.user)
        # Sales head sees telecallers in their accessible branches OR unassigned branch telecallers
        if accessible_branches:
            telecallers_qs = telecallers_qs.filter(Q(branch_id__in=accessible_branches) | Q(branch__isnull=True))

    if search_query:
        telecallers_qs = telecallers_qs.filter(
            Q(username__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query)
        )
    if status_filter == 'active':
        telecallers_qs = telecallers_qs.filter(is_active=True)
    elif status_filter == 'inactive':
        telecallers_qs = telecallers_qs.filter(is_active=False)

    if manager_filter == 'unassigned':
        telecallers_qs = telecallers_qs.filter(counselor__isnull=True)
    elif manager_filter:
        telecallers_qs = telecallers_qs.filter(counselor_id=manager_filter)
    
    selected_branch = get_admin_selected_branch(request)
    if selected_branch:
        telecallers_qs = telecallers_qs.filter(branch=selected_branch)
    elif branch_filter == 'unassigned':
        telecallers_qs = telecallers_qs.filter(branch__isnull=True)
    elif branch_filter:
        telecallers_qs = telecallers_qs.filter(branch_id=branch_filter)

    total_count = telecallers_qs.count()
    active_count = telecallers_qs.filter(is_active=True).count()
    inactive_count = telecallers_qs.filter(is_active=False).count()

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

    telecallers_qs = telecallers_qs.annotate(
        lead_count=lead_sub,
        call_count=call_sub,
        followup_count=followup_sub
    ).order_by('-date_joined')

    page_size_param = request.GET.get('page_size', '50').strip().lower()
    if page_size_param == 'all':
        per_page = max(total_count, 1)
    else:
        try:
            per_page = int(page_size_param)
            if per_page <= 0:
                per_page = 50
        except ValueError:
            per_page = 50

    paginator = Paginator(telecallers_qs, per_page)
    page_obj = paginator.get_page(request.GET.get('page'))

    managers = User.objects.filter(role=UserRole.COUNSELOR, is_active=True)
    if request.user.role == UserRole.BRANCH_HEAD and request.user.branch_id:
        managers = managers.filter(branch_id=request.user.branch_id)
        branches = Branch.objects.filter(id=request.user.branch_id, status='Active')
    elif request.user.role == UserRole.SALES_HEAD:
        from accounts.permissions import get_accessible_branch_ids
        accessible_branches = get_accessible_branch_ids(request.user)
        if accessible_branches:
            managers = managers.filter(Q(branch_id__in=accessible_branches) | Q(branch__isnull=True))
            branches = Branch.objects.filter(id__in=accessible_branches, status='Active')
        else:
            branches = Branch.objects.filter(status='Active')
    else:
        branches = Branch.objects.filter(status='Active')

    return render(request, 'admin/telecallers_list.html', {
        'page_obj': page_obj,
        'managers': managers,
        'branches': branches,
        'search_query': search_query,
        'status_filter': status_filter,
        'manager_filter': manager_filter,
        'branch_filter': branch_filter,
        'total_count': total_count,
        'active_count': active_count,
        'inactive_count': inactive_count,
        'page_size': page_size_param,
    })

@role_required(UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD)
def admin_telecaller_create(request):
    if request.method == 'POST':
        form = AdminTelecallerCreateForm(request.POST)
        if form.is_valid():
            telecaller = form.save()
            if telecaller.branch:
                from leads.models import TelecallerLeadSetup
                TelecallerLeadSetup.objects.get_or_create(
                    telecaller=telecaller,
                    branch=telecaller.branch,
                    defaults={'assignment_percentage': 0, 'lead_count': 0, 'is_active': False}
                )
            mgr_str = f" under Counselor '{telecaller.counselor.username}'" if telecaller.counselor else " (unassigned counselor)"
            log_activity(
                user=request.user,
                action="Telecaller Created",
                description=f"Admin created Telecaller '{telecaller.username}' ({telecaller.email}){mgr_str}.",
                object_type="User",
                object_id=telecaller.pk,
                request=request
            )
            email_sent, email_msg = send_user_welcome_email(telecaller, request=request)
            if email_sent:
                messages.success(request, f"Telecaller '{telecaller.username}' created successfully. A welcome email has been sent to {telecaller.email}.")
            else:
                messages.warning(request, f"Telecaller '{telecaller.username}' created successfully, but the welcome email could not be sent ({email_msg}). Please retry sending the invitation.")
            return redirect('admin_telecallers_list')
    else:
        form = AdminTelecallerCreateForm()

    return render(request, 'admin/telecaller_create.html', {'form': form})


@require_POST
def telecaller_bulk_assign(request):
    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'error': 'Authentication required.'}, status=401)

    allowed_roles = (UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD)
    if not (request.user.is_superuser or request.user.role in allowed_roles):
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Invalid JSON body.'}, status=400)

    telecaller_ids = data.get('telecaller_ids', [])
    action = (data.get('action') or '').strip()
    counselor_id = data.get('counselor_id')
    branch_id = data.get('branch_id')
    sync_branch = data.get('sync_branch', True)

    if not isinstance(telecaller_ids, list) or not telecaller_ids:
        return JsonResponse({'ok': False, 'error': 'No telecallers selected.'}, status=400)

    if len(telecaller_ids) > 500:
        return JsonResponse({'ok': False, 'error': 'Cannot process more than 500 telecallers at once.'}, status=400)

    valid_actions = ('assign_counselor', 'set_branch', 'remove_counselor', 'remove_branch')
    if action not in valid_actions:
        return JsonResponse({'ok': False, 'error': f'Invalid action. Supported: {", ".join(valid_actions)}'}, status=400)

    accessible_branches = get_accessible_branch_ids(request.user)
    target_counselor = None
    target_branch = None

    if action == 'assign_counselor':
        if not counselor_id:
            return JsonResponse({'ok': False, 'error': 'Counselor is required.'}, status=400)
        try:
            target_counselor = User.objects.get(pk=counselor_id, role=UserRole.COUNSELOR, is_active=True)
        except User.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'Target counselor not found or inactive.'}, status=404)
        
        if request.user.role == UserRole.BRANCH_HEAD and request.user.branch_id:
            if target_counselor.branch_id != request.user.branch_id:
                return JsonResponse({'ok': False, 'error': 'Selected counselor belongs to another branch.'}, status=403)
        elif request.user.role == UserRole.SALES_HEAD and accessible_branches:
            if target_counselor.branch_id and target_counselor.branch_id not in accessible_branches:
                return JsonResponse({'ok': False, 'error': 'Selected counselor is outside your branch scope.'}, status=403)

    elif action == 'set_branch':
        if not branch_id:
            return JsonResponse({'ok': False, 'error': 'Branch is required.'}, status=400)
        try:
            target_branch = Branch.objects.get(pk=branch_id, status='Active')
        except Branch.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'Target branch not found or inactive.'}, status=404)

        if request.user.role == UserRole.BRANCH_HEAD and request.user.branch_id:
            if target_branch.id != request.user.branch_id:
                return JsonResponse({'ok': False, 'error': 'Cannot assign to a branch other than your own.'}, status=403)
        elif request.user.role == UserRole.SALES_HEAD and accessible_branches:
            if target_branch.id not in accessible_branches:
                return JsonResponse({'ok': False, 'error': 'Target branch is outside your branch scope.'}, status=403)

    # Fetch and validate all telecallers
    telecallers = list(User.objects.filter(id__in=telecaller_ids, role=UserRole.TELECALLER).select_related('counselor', 'branch'))
    if len(telecallers) != len(set(telecaller_ids)):
        return JsonResponse({'ok': False, 'error': 'One or more selected IDs are invalid or not telecallers.'}, status=400)

    # Permission check per telecaller
    for tc in telecallers:
        if request.user.role == UserRole.BRANCH_HEAD and request.user.branch_id:
            if tc.branch_id and tc.branch_id != request.user.branch_id:
                return JsonResponse({'ok': False, 'error': f'Telecaller {tc.username} belongs to another branch.'}, status=403)
        elif request.user.role == UserRole.SALES_HEAD and accessible_branches:
            if tc.branch_id and tc.branch_id not in accessible_branches:
                return JsonResponse({'ok': False, 'error': f'Telecaller {tc.username} is outside your branch scope.'}, status=403)

    # Execute all-or-nothing transaction
    updated_count = 0
    with transaction.atomic():
        for tc in telecallers:
            old_c = tc.counselor.username if tc.counselor else "None"
            old_b = tc.branch.name if tc.branch else "None"

            if action == 'assign_counselor':
                tc.counselor = target_counselor
                if sync_branch and target_counselor.branch:
                    tc.branch = target_counselor.branch
            elif action == 'set_branch':
                tc.branch = target_branch
                if tc.counselor and tc.counselor.branch_id and tc.counselor.branch_id != target_branch.id:
                    tc.counselor = None
            elif action == 'remove_counselor':
                tc.counselor = None
            elif action == 'remove_branch':
                tc.branch = None

            tc.save()
            updated_count += 1

            new_c = tc.counselor.username if tc.counselor else "None"
            new_b = tc.branch.name if tc.branch else "None"

            log_activity(
                user=request.user,
                action="Telecaller Bulk Reassigned",
                description=f"Bulk action '{action}' on '{tc.username}': Counselor ({old_c} -> {new_c}), Branch ({old_b} -> {new_b}).",
                object_type="User",
                object_id=tc.id,
                request=request
            )

    return JsonResponse({
        'ok': True,
        'updated': updated_count,
        'skipped': []
    })

@role_required(UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD)
def admin_telecaller_detail(request, pk):
    telecaller = get_object_or_404(User.objects.select_related('counselor', 'branch'), pk=pk, role=UserRole.TELECALLER)
    if request.user.role == UserRole.BRANCH_HEAD and request.user.branch_id:
        if telecaller.branch_id and telecaller.branch_id != request.user.branch_id:
            raise PermissionDenied("Access denied to telecallers in another branch.")
    elif request.user.role == UserRole.SALES_HEAD:
        accessible_branches = get_accessible_branch_ids(request.user)
        if accessible_branches and telecaller.branch_id and telecaller.branch_id not in accessible_branches:
            raise PermissionDenied("Access denied to telecallers outside your branch scope.")

    leads = Lead.objects.filter(assigned_telecaller=telecaller).select_related('channel', 'product')[:10]
    calls = CallHistory.objects.filter(caller=telecaller).select_related('lead')[:10]
    followups = FollowUp.objects.filter(telecaller=telecaller).select_related('lead')[:10]
    activities = Activity.objects.filter(user=telecaller)[:10]

    all_leads = Lead.objects.filter(assigned_telecaller=telecaller)
    total_leads = all_leads.count()
    total_calls = CallHistory.objects.filter(caller=telecaller).count()
    completed_calls = CallHistory.objects.filter(caller=telecaller, call_status='Completed').count()
    pending_followups = FollowUp.objects.filter(telecaller=telecaller, status=FollowUpStatus.PENDING).count()

    # Real-data lead breakdown (Section 21: Assigned / Attended / Pending / New / Follow-ups / Completed)
    from leads.models import LeadStatus
    new_leads_count = all_leads.filter(status=LeadStatus.NEW).count()
    attended_leads_count = all_leads.exclude(status=LeadStatus.NEW).count()
    completed_leads_count = all_leads.filter(status__in=[LeadStatus.CONVERTED, LeadStatus.JOINED]).count()
    pending_leads_count = total_leads - completed_leads_count - all_leads.filter(status=LeadStatus.LOST).count() - all_leads.filter(status=LeadStatus.NOT_INTERESTED).count() - all_leads.filter(status=LeadStatus.NOT_JOINED).count()

    return render(request, 'admin/telecaller_detail.html', {
        'telecaller': telecaller,
        'leads': leads,
        'calls': calls,
        'followups': followups,
        'activities': activities,
        'total_leads': total_leads,
        'total_calls': total_calls,
        'completed_calls': completed_calls,
        'pending_followups': pending_followups,
        'new_leads_count': new_leads_count,
        'attended_leads_count': attended_leads_count,
        'pending_leads_count': pending_leads_count,
        'completed_leads_count': completed_leads_count,
    })

@role_required(UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD)
def admin_telecaller_edit(request, pk):
    telecaller = get_object_or_404(User, pk=pk, role=UserRole.TELECALLER)
    if request.user.role == UserRole.BRANCH_HEAD and request.user.branch_id:
        if telecaller.branch_id and telecaller.branch_id != request.user.branch_id:
            raise PermissionDenied("You do not have permission to edit telecallers in another branch.")
    elif request.user.role == UserRole.SALES_HEAD:
        accessible_branches = get_accessible_branch_ids(request.user)
        if accessible_branches and telecaller.branch_id and telecaller.branch_id not in accessible_branches:
            raise PermissionDenied("You do not have permission to edit telecallers outside your branch scope.")
    if request.method == 'POST':
        form = AdminTelecallerEditForm(request.POST, instance=telecaller)
        if form.is_valid():
            form.save()
            log_activity(
                user=request.user,
                action="Telecaller Updated",
                description=f"Admin updated Telecaller profile for '{telecaller.username}'.",
                object_type="User",
                object_id=telecaller.pk,
                request=request
            )
            messages.success(request, f"Telecaller '{telecaller.username}' updated.")
            return redirect('admin_telecaller_detail', pk=telecaller.pk)
    else:
        form = AdminTelecallerEditForm(instance=telecaller)

    return render(request, 'admin/telecaller_edit.html', {'form': form, 'telecaller': telecaller})

@admin_required
def admin_telecaller_assign(request, pk):
    telecaller = get_object_or_404(User.objects.select_related('counselor'), pk=pk, role=UserRole.TELECALLER)
    old_manager = telecaller.counselor

    if request.method == 'POST':
        form = TelecallerAssignForm(request.POST)
        if form.is_valid():
            new_manager = form.cleaned_data['counselor']
            telecaller.counselor = new_manager
            telecaller.save()

            old_name = old_manager.get_full_name() or old_manager.username if old_manager else "None"
            new_name = new_manager.get_full_name() or new_manager.username

            log_activity(
                user=request.user,
                action="Telecaller Reassigned",
                description=f"Admin reassigned Telecaller '{telecaller.username}' from Counselor '{old_name}' to Counselor '{new_name}'.",
                object_type="User",
                object_id=telecaller.pk,
                request=request
            )
            messages.success(request, f"Telecaller '{telecaller.username}' successfully assigned to Counselor '{new_name}'.")
            return redirect('admin_telecallers_list')
    else:
        initial_data = {'counselor': old_manager.pk if old_manager else None}
        form = TelecallerAssignForm(initial=initial_data)

    return render(request, 'admin/telecaller_assign.html', {
        'form': form,
        'telecaller': telecaller,
        'old_manager': old_manager
    })

@admin_required
def admin_telecaller_toggle_status(request, pk):
    telecaller = get_object_or_404(User, pk=pk, role=UserRole.TELECALLER)
    old_status = telecaller.is_active
    telecaller.is_active = not old_status
    telecaller.save()

    status_str = "activated" if telecaller.is_active else "deactivated"
    reassign_msg = ""
    if not telecaller.is_active:
        # Also mark inactive in lead setup configuration so they cannot receive leads
        TelecallerLeadSetup.objects.filter(telecaller=telecaller).update(is_active=False, assignment_percentage=0)
        from leads.assignment import reassign_ineligible_telecaller_work
        res = reassign_ineligible_telecaller_work(telecaller, branch=telecaller.branch, triggered_by=request.user)
        if res.get('reassigned_leads'):
            reassign_msg = f" {res['reassigned_leads']} active lead(s) and {res['reassigned_followups']} follow-up(s) reassigned."
        elif res.get('pending_leads'):
            reassign_msg = f" {res['pending_leads']} lead(s) marked Pending Assignment (no eligible replacement in branch)."

    log_activity(
        user=request.user,
        action="Telecaller Status Changed",
        description=f"Admin {status_str} Telecaller '{telecaller.username}'.{reassign_msg}",
        object_type="User",
        object_id=telecaller.pk,
        request=request
    )
    messages.success(request, f"Telecaller '{telecaller.username}' has been {status_str}.{reassign_msg}")
    return redirect('admin_telecallers_list')

@admin_required
def admin_telecaller_change_password(request, pk):
    telecaller = get_object_or_404(User, pk=pk, role=UserRole.TELECALLER)
    from accounts.permissions import can_manage_user
    if not can_manage_user(request.user, telecaller):
        raise PermissionDenied("You do not have permission to manage this telecaller's password.")

    if request.method == 'POST':
        form = SetPasswordForm(telecaller, request.POST)
        if form.is_valid():
            form.save()
            telecaller.must_change_password = False
            telecaller.save(update_fields=['must_change_password'])
            log_activity(
                user=request.user,
                action="Administrator Set Password",
                description=f"Administrator '{request.user.username}' reset password for Telecaller '{telecaller.username}'.",
                object_type="User",
                object_id=telecaller.pk,
                request=request
            )
            messages.success(request, f"Password for Telecaller '{telecaller.username}' has been successfully changed.")
            from activities.services import create_notification
            create_notification(
                recipient=telecaller,
                title="Password Changed",
                message="Your account password was updated by the Administrator.",
                notification_type="password_changed"
            )
            return redirect('admin_telecaller_detail', pk=telecaller.pk)
    else:
        form = SetPasswordForm(telecaller)

    return render(request, 'admin/telecaller_change_password.html', {
        'form': form,
        'telecaller': telecaller
    })

@admin_required
def admin_telecaller_delete(request, pk):
    telecaller = User.objects.filter(pk=pk, role=UserRole.TELECALLER).first()
    if not telecaller:
        messages.error(request, "Telecaller not found.")
        return redirect('admin_telecallers_list')

    if telecaller.pk == request.user.pk:
        messages.error(request, "You cannot delete your own account.")
        return redirect('admin_telecallers_list')

    if request.method == 'POST':
        with transaction.atomic():
            username = telecaller.username
            full_name = telecaller.get_full_name() or username

            # 1. Preserve existing leads: unassign telecaller, set status to Unassigned
            assigned_leads = Lead.objects.filter(assigned_telecaller=telecaller)
            affected_leads_count = assigned_leads.count()
            assigned_leads.update(
                assigned_telecaller=None,
                assignment_status='Unassigned',
                pending_assignment_reason=f"Previous telecaller '{full_name}' was deleted."
            )

            # 2. Preserve follow-ups: detach telecaller references
            FollowUp.objects.filter(telecaller=telecaller).update(telecaller=None)
            FollowUp.objects.filter(assigned_user=telecaller).update(assigned_user=None)

            # 3. Preserve calls: detach telecaller and caller references
            CallHistory.objects.filter(telecaller=telecaller).update(telecaller=None)
            CallHistory.objects.filter(caller=telecaller).update(caller=None)

            # 4. Preserve activities: detach user reference
            Activity.objects.filter(user=telecaller).update(user=None)

            # 5. Remove any LeadSetup allocation configurations
            TelecallerLeadSetup.objects.filter(telecaller=telecaller).delete()

            # 6. Audit activity log
            log_activity(
                user=request.user,
                action="Telecaller Deleted",
                description=f"Admin deleted Telecaller '{username}' ({full_name}). {affected_leads_count} lead(s) set to Unassigned.",
                object_type="User",
                object_id=str(pk),
                request=request
            )

            # 7. Delete the telecaller user account
            telecaller.delete()

        messages.success(request, "Telecaller deleted successfully.")
        return redirect('admin_telecallers_list')

    # If GET, render confirmation page fallback
    assigned_leads_count = Lead.objects.filter(assigned_telecaller=telecaller).count()
    return render(request, 'admin/telecaller_confirm_delete.html', {
        'telecaller': telecaller,
        'assigned_leads_count': assigned_leads_count
    })


# ==========================================
# TELECALLER WORKSPACE & DASHBOARD
# ==========================================

@telecaller_required
def telecaller_dashboard(request):
    telecaller = request.user
    today = timezone.localdate()

    from leads.utils_date_filter import extract_normalized_date_range
    _date_info = extract_normalized_date_range(request, default_period='all')
    start_date = _date_info['start_date']
    end_date = _date_info['end_date']
    period = _date_info['period']
    start_dt = _date_info['start_dt']
    end_dt = _date_info['end_dt']

    start_of_today = timezone.make_aware(datetime.combine(today, time.min))
    end_of_today = timezone.make_aware(datetime.combine(today, time.max))

    # 1. Fresh Leads Today: assigned today (created today if never stamped with assigned_at)
    from leads.assigned_order import assigned_between, newest_assigned_first
    fresh_leads_qs = Lead.objects.filter(assigned_telecaller=telecaller).filter(
        assigned_between(start_of_today, end_of_today))
    fresh_leads_today_count = fresh_leads_qs.count()

    # 2. Today's Follow-ups: scheduled for today, pending
    todays_followups_qs = FollowUp.objects.filter(
        Q(telecaller=telecaller) | Q(assigned_user=telecaller),
        follow_up_date=today,
        status=FollowUpStatus.PENDING
    ).select_related('lead')
    todays_followups_count = todays_followups_qs.count()

    # 3. Pending Calls Today: calls initiated/created today by caller that are not completed or cancelled, or notes pending
    pending_calls_qs = CallHistory.objects.filter(
        caller=telecaller
    ).filter(
        Q(call_started_at__range=(start_of_today, end_of_today)) |
        Q(created_at__range=(start_of_today, end_of_today))
    ).filter(
        Q(notes_completed=False) | ~Q(call_status__in=[CallStatus.COMPLETED, CallStatus.CANCELLED])
    )
    pending_calls_today_count = pending_calls_qs.count()

    # 4. Leads Not Touched for 7 Days
    cutoff_7 = today - timedelta(days=7)
    cutoff_7_dt = timezone.make_aware(datetime.combine(cutoff_7, time.max))
    touched_7_ids = CallHistory.objects.filter(
        call_started_at__gt=cutoff_7_dt
    ).values_list('lead_id', flat=True)
    not_touched_7_count = Lead.objects.filter(
        assigned_telecaller=telecaller,
        created_at__lte=cutoff_7_dt
    ).exclude(id__in=touched_7_ids).count()

    # 5. Leads Not Touched for 15 Days
    cutoff_15 = today - timedelta(days=15)
    cutoff_15_dt = timezone.make_aware(datetime.combine(cutoff_15, time.max))
    touched_15_ids = CallHistory.objects.filter(
        call_started_at__gt=cutoff_15_dt
    ).values_list('lead_id', flat=True)
    not_touched_15_count = Lead.objects.filter(
        assigned_telecaller=telecaller,
        created_at__lte=cutoff_15_dt
    ).exclude(id__in=touched_15_ids).count()

    # 6. Call Not Picked: leads where call outcome in ['No Answer', 'Busy'] or status in ['Missed', 'Failed']
    not_picked_lead_ids = CallHistory.objects.filter(
        caller=telecaller
    ).filter(
        Q(call_outcome__in=[CallOutcome.NO_ANSWER, CallOutcome.BUSY]) |
        Q(call_status__in=[CallStatus.MISSED, CallStatus.FAILED])
    ).values_list('lead_id', flat=True)
    call_not_picked_count = Lead.objects.filter(
        assigned_telecaller=telecaller,
        id__in=not_picked_lead_ids
    ).distinct().count()

    # Real DB scoped metrics for leads table
    my_leads_qs = Lead.objects.filter(assigned_telecaller=telecaller).select_related('channel', 'product', 'branch')
    if start_dt and end_dt:
        my_leads_qs = my_leads_qs.filter(assigned_between(start_dt, end_dt))   # by assignment date
    my_leads_count = my_leads_qs.count()

    search_query = request.GET.get('search', '').strip()
    if search_query:
        my_leads_qs = my_leads_qs.filter(
            Q(name__icontains=search_query) |
            Q(phone__icontains=search_query) |
            Q(email__icontains=search_query)
        )
    my_leads = newest_assigned_first(my_leads_qs)   # newly assigned first

    todays_followups = todays_followups_qs

    pending_followups_count = FollowUp.objects.filter(
        Q(telecaller=telecaller) | Q(assigned_user=telecaller),
        status=FollowUpStatus.PENDING
    ).count()

    overdue_followups_count = FollowUp.objects.filter(
        Q(telecaller=telecaller) | Q(assigned_user=telecaller),
        status=FollowUpStatus.PENDING,
        follow_up_date__lt=today
    ).count()

    calls_qs = CallHistory.objects.filter(caller=telecaller)
    if start_dt and end_dt:
        calls_qs = calls_qs.filter(call_started_at__range=(start_dt, end_dt))
    todays_calls_count = calls_qs.filter(call_started_at__range=(start_of_today, end_of_today)).count() if not (start_dt and end_dt) else calls_qs.count()

    completed_calls_count = calls_qs.filter(call_status='Completed').count()

    recent_calls = CallHistory.objects.filter(
        caller=telecaller
    ).select_related('lead')[:8]

    # Lead status counts
    lead_status_counts = Lead.objects.filter(
        assigned_telecaller=telecaller
    )
    if start_dt and end_dt:
        lead_status_counts = lead_status_counts.filter(assigned_between(start_dt, end_dt))
    lead_status_counts = lead_status_counts.values('status').annotate(total=Count('id'))
    status_dict = {item['status']: item['total'] for item in lead_status_counts}

    recent_activities = Activity.objects.filter(user=telecaller)[:8]

    return render(request, 'telecaller_dashboard/dashboard.html', {
        'period': period,
        'start_date': start_date,
        'end_date': end_date,
        'my_leads': my_leads,
        'my_leads_count': my_leads_count,
        'search_query': search_query,
        'fresh_leads_today_count': fresh_leads_today_count,
        'todays_followups_count': todays_followups_count,
        'pending_calls_today_count': pending_calls_today_count,
        'not_touched_7_count': not_touched_7_count,
        'not_touched_15_count': not_touched_15_count,
        'call_not_picked_count': call_not_picked_count,
        'todays_followups': todays_followups,
        'pending_followups_count': pending_followups_count,
        'overdue_followups_count': overdue_followups_count,
        'todays_calls_count': todays_calls_count,
        'completed_calls_count': completed_calls_count,
        'recent_calls': recent_calls,
        'status_dict': status_dict,
        'recent_activities': recent_activities,
    })


# ==========================================
# BRANCH HEAD: CREATE TELECALLER (OWN BRANCH)
# ==========================================

@branch_head_required
def branch_head_telecaller_create(request):
    branch_head = request.user
    if request.method == 'POST':
        form = BranchHeadTelecallerCreateForm(request.POST, branch=branch_head.branch)
        if form.is_valid():
            if not can_create_user(branch_head, UserRole.TELECALLER, branch_head.branch):
                raise PermissionDenied("You do not have permission to create a Telecaller for this branch.")
            telecaller = form.save()
            TelecallerLeadSetup.objects.get_or_create(
                telecaller=telecaller,
                branch=telecaller.branch,
                defaults={'assignment_percentage': 0, 'lead_count': 0, 'is_active': False}
            )
            mgr_str = f" under Counselor '{telecaller.counselor.username}'" if telecaller.counselor else " (unassigned counselor)"
            log_activity(
                user=branch_head,
                action="Telecaller Created",
                description=f"Branch Head created Telecaller '{telecaller.username}' ({telecaller.email}){mgr_str}.",
                object_type="User",
                object_id=telecaller.pk,
                request=request
            )
            email_sent, email_msg = send_user_welcome_email(telecaller, request=request)
            if email_sent:
                messages.success(request, f"Telecaller '{telecaller.username}' created successfully. A welcome email has been sent to {telecaller.email}.")
            else:
                messages.warning(request, f"Telecaller '{telecaller.username}' created successfully, but the welcome email could not be sent ({email_msg}). Please retry sending the invitation.")
            return redirect('branch_head_telecallers_list')
    else:
        form = BranchHeadTelecallerCreateForm(branch=branch_head.branch)

    return render(request, 'branch_head/telecaller_create.html', {'form': form})
