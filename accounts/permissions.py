from functools import wraps
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.contrib import messages
from .models import UserRole

_ROLE_DASHBOARD_URL_NAMES = {
    UserRole.SUPERADMIN: 'admin_dashboard',
    UserRole.ADMIN: 'admin_dashboard',
    UserRole.SALES_HEAD: 'manager_dashboard',
    UserRole.BRANCH_HEAD: 'branch_head_dashboard',
    UserRole.BRANCH_ADMIN: 'admin_enrolled_students',
    UserRole.COUNSELOR: 'counselor_dashboard',
    UserRole.TELECALLER: 'telecaller_dashboard',
    UserRole.TELECALLER_LEAD: 'team_lead_dashboard',
    UserRole.RECEPTIONIST: 'receptionist_dashboard',
    UserRole.ACCOUNTANT: 'accountant_dashboard',
    UserRole.FINANCE_HEAD: 'finance_dashboard',
    UserRole.MARKETING: 'marketing_dashboard',
}

def role_required(*allowed_roles):
    """Decorator ensuring logged in user has one of the allowed roles."""
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def _wrapped_view(request, *args, **kwargs):
            if not request.user.is_active:
                messages.error(request, "Your account has been deactivated. Please contact support.")
                return redirect('login')

            if request.user.is_superuser or request.user.role == UserRole.SUPERADMIN or request.user.role in allowed_roles:
                return view_func(request, *args, **kwargs)

            if request.user.role == UserRole.TELECALLER_LEAD:
                raise PermissionDenied("Telecaller Leads cannot open this page.")
            messages.error(request, "Access denied: You do not have permission to access this resource.")
            if request.user.is_superuser or request.user.role in (UserRole.ADMIN, UserRole.SUPERADMIN):
                return redirect('admin_dashboard')
            from django.urls import reverse
            target = _ROLE_DASHBOARD_URL_NAMES.get(request.user.role, 'root')
            if reverse(target) == request.path:
                raise PermissionDenied
            return redirect(target)
        return _wrapped_view
    return decorator
	

def admin_required(view_func):
    return role_required(UserRole.ADMIN, UserRole.SUPERADMIN)(view_func)

def lead_allocation_setup_required(view_func):
    # TELECALLER_LEAD: Lead Allocation Setup only (the middleware blocks every other view using this decorator)
    return role_required(UserRole.ADMIN, UserRole.SUPERADMIN, UserRole.SALES_HEAD, UserRole.BRANCH_HEAD,
                         UserRole.TELECALLER_LEAD)(view_func)

def sales_head_required(view_func):
    return role_required(UserRole.SALES_HEAD)(view_func)

def branch_admin_required(view_func):
    return role_required(UserRole.BRANCH_ADMIN)(view_func)

def branch_head_required(view_func):
    return role_required(UserRole.BRANCH_HEAD, UserRole.BRANCH_ADMIN)(view_func)

def counselor_required(view_func):
    return role_required(UserRole.COUNSELOR)(view_func)

def telecaller_required(view_func):
    return role_required(UserRole.TELECALLER)(view_func)

def receptionist_required(view_func):
    return role_required(UserRole.RECEPTIONIST)(view_func)

def marketing_required(view_func):
    return role_required(UserRole.MARKETING, UserRole.ADMIN, UserRole.SUPERADMIN)(view_func)

def accountant_required(view_func):
    return role_required(UserRole.ACCOUNTANT, UserRole.ADMIN, UserRole.SUPERADMIN)(view_func)

def finance_head_required(view_func):
    return role_required(UserRole.FINANCE_HEAD, UserRole.ADMIN, UserRole.SUPERADMIN)(view_func)

def get_accessible_branch_ids(user):
    """Branch ids this user can see/operate within, under the hierarchy."""
    if not user.is_authenticated:
        return []
    if user.is_admin_user:
        from branches.models import Branch
        return list(Branch.objects.values_list('id', flat=True))
    if user.role == UserRole.TELECALLER_LEAD:
        # Branch-scoped pages (Lead Allocation Setup) show only the Centralized branch; lead access is by team.
        from branches.models import Branch
        return list(Branch.objects.filter(name__icontains='Centralized').values_list('id', flat=True)[:1])
    if user.role == UserRole.SALES_HEAD:
        from branches.models import Branch
        central_branch = Branch.objects.filter(name__icontains='Centralized').first()
        assigned = list(user.branch_access.values_list('branch_id', flat=True))
        is_central = (
            (central_branch and (user.branch_id == central_branch.id or central_branch.id in assigned))
            or (not user.branch_id and not assigned)
        )
        if is_central:
            return list(Branch.objects.values_list('id', flat=True))
        if assigned:
            return assigned
        if user.branch_id:
            return [user.branch_id]
        return list(Branch.objects.values_list('id', flat=True))
    if user.role in (UserRole.ACCOUNTANT, UserRole.FINANCE_HEAD):
        from branches.models import Branch
        central_branch = Branch.objects.filter(name__icontains='Centralized').first()
        if central_branch and user.branch_id == central_branch.id:
            return list(Branch.objects.values_list('id', flat=True))
        if user.branch_id:
            return [user.branch_id]
        from branches.models import Branch
        return list(Branch.objects.values_list('id', flat=True))
    if user.branch_id:
        return [user.branch_id]
    return []

def can_access_lead(user, lead):
    """Enforce object-level visibility for leads."""
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.TELECALLER_LEAD:
        from .team_lead import in_scope
        return in_scope(user, lead)
    if user.role == UserRole.SALES_HEAD:
        if lead.assigned_sales_head_id == user.id:
            return True
        if not lead.branch_id:
            return True
        from branches.models import Branch
        central_branch = Branch.objects.filter(name__icontains='Centralized').first()
        assigned = list(user.branch_access.values_list('branch_id', flat=True))
        is_central = (
            (central_branch and (user.branch_id == central_branch.id or central_branch.id in assigned))
            or (not user.branch_id and not assigned)
        )
        if is_central:
            return True
        return lead.branch_id in get_accessible_branch_ids(user)
    if user.role == UserRole.COUNSELOR:
        from leads.models import LeadOwnerType
        if lead.assigned_counselor_id:
            return lead.assigned_counselor_id == user.id and lead.current_owner_type != LeadOwnerType.TELECALLER
        if lead.assigned_telecaller and getattr(lead.assigned_telecaller, 'counselor_id', None) == user.id:
            return True
        return False
    if user.role in (UserRole.BRANCH_HEAD, UserRole.BRANCH_ADMIN, UserRole.RECEPTIONIST, UserRole.ACCOUNTANT, UserRole.FINANCE_HEAD, UserRole.MARKETING):
        return not user.branch_id or lead.branch_id == user.branch_id
    if user.is_telecaller_user:
        return lead.assigned_telecaller_id == user.id
    return False

def can_access_telecaller(user, telecaller_user):
    """Check if a manager-level user can access telecaller data."""
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.TELECALLER_LEAD:
        from .team_lead import is_team_telecaller
        return is_team_telecaller(user, telecaller_user)
    if user.role == UserRole.SALES_HEAD:
        if not telecaller_user.branch_id:
            return True
        from branches.models import Branch
        central_branch = Branch.objects.filter(name__icontains='Centralized').first()
        assigned = list(user.branch_access.values_list('branch_id', flat=True))
        is_central = (
            (central_branch and (user.branch_id == central_branch.id or central_branch.id in assigned))
            or (not user.branch_id and not assigned)
        )
        if is_central:
            return True
        return telecaller_user.branch_id in get_accessible_branch_ids(user)
    if user.role in (UserRole.BRANCH_HEAD, UserRole.COUNSELOR):
        return telecaller_user.branch_id == user.branch_id
    return False


def can_view_lead(user, lead):
    return can_access_lead(user, lead)


def can_edit_lead(user, lead):
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.TELECALLER_LEAD:
        from .team_lead import in_scope
        return in_scope(user, lead)
    if user.role == UserRole.SALES_HEAD:
        if lead.assigned_sales_head_id == user.id:
            return True
        if not lead.branch_id:
            return True
        from branches.models import Branch
        central_branch = Branch.objects.filter(name__icontains='Centralized').first()
        assigned = list(user.branch_access.values_list('branch_id', flat=True))
        is_central = (
            (central_branch and (user.branch_id == central_branch.id or central_branch.id in assigned))
            or (not user.branch_id and not assigned)
        )
        if is_central:
            return True
        return lead.branch_id in get_accessible_branch_ids(user)
    if user.role in (UserRole.BRANCH_HEAD, UserRole.COUNSELOR):
        return lead.branch_id == user.branch_id
    if user.is_telecaller_user:
        return lead.assigned_telecaller_id == user.id
    return False


def can_assign_lead(user, lead):
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.TELECALLER_LEAD:
        from .team_lead import in_scope
        return in_scope(user, lead)
    if user.role in (UserRole.SALES_HEAD, UserRole.BRANCH_HEAD, UserRole.BRANCH_ADMIN):
        if not lead.branch_id:
            return True
        return lead.branch_id in get_accessible_branch_ids(user)
    if user.role == UserRole.COUNSELOR:
        if lead.branch_id and user.branch_id:
            return lead.branch_id == user.branch_id
        if lead.assigned_counselor_id == user.id:
            return True
        if lead.assigned_telecaller and lead.assigned_telecaller.counselor_id == user.id:
            return True
        return not lead.branch_id
    if user.role == UserRole.RECEPTIONIST:
        return user.branch_id is not None and lead.branch_id == user.branch_id
    return False


def can_reassign_lead(user, lead, target_user):
    """target_user is who the lead would be reassigned TO."""
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.TELECALLER_LEAD:
        # Only leads in the team scope, only to an active telecaller of the team.
        from .team_lead import in_scope, is_team_telecaller
        return in_scope(user, lead) and is_team_telecaller(user, target_user) and target_user.is_active
    if not can_assign_lead(user, lead):
        if user.is_telecaller_user and lead.assigned_telecaller_id == user.id:
            if target_user.role == UserRole.COUNSELOR:
                if user.counselor_id and target_user.id == user.counselor_id:
                    return True
                if not user.counselor_id and target_user.branch_id == user.branch_id:
                    return True
        return False
    accessible_branches = get_accessible_branch_ids(user)
    if accessible_branches and lead.branch_id and lead.branch_id not in accessible_branches:
        return False
    if target_user.branch_id and lead.branch_id and target_user.branch_id != lead.branch_id:
        return False
    if user.role == UserRole.COUNSELOR:
        if target_user.role == UserRole.COUNSELOR:
            return not target_user.branch_id or not user.branch_id or target_user.branch_id == user.branch_id
        return target_user.counselor_id == user.id
    if user.role == UserRole.RECEPTIONIST:
        return (
            target_user.role == UserRole.COUNSELOR
            and target_user.branch_id == user.branch_id
            and lead.branch_id == user.branch_id
        )
    return True



def can_change_lead_status(user, lead, new_status):
    if not user or not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.RECEPTIONIST:
        return False

    # Global Enrolled Status Check: Only assigned Counselor or authorized higher management
    status_str = str(new_status).strip()
    if status_str in ('Enrolled', 'ENROLLED'):
        if user.is_sales_head_user:
            return lead.branch_id in get_accessible_branch_ids(user)
        if user.is_branch_head_user:
            return lead.branch_id == user.branch_id or user.branch is None
        if user.role == UserRole.COUNSELOR:
            return lead.assigned_counselor_id == user.id
        return False  # Telecallers and all other roles are strictly denied

    return can_edit_lead(user, lead)


def can_view_branch(user, branch):
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    return branch.id in get_accessible_branch_ids(user)


def can_manage_user(user, target_user):
    """Can `user` administer (edit/deactivate/reset password/etc.) `target_user`?"""
    if not user.is_authenticated:
        return False
    # Superadmin accounts receive strict protection: only a Superadmin can manage them
    if getattr(target_user, 'is_superuser', False) and not getattr(user, 'is_superuser', False):
        return False
    # Admin accounts can only be managed by a Superadmin (or self for profile updates)
    if getattr(target_user, 'role', None) == UserRole.ADMIN and not getattr(user, 'is_superuser', False) and user.id != target_user.id:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.SALES_HEAD:
        if target_user.role not in (UserRole.COUNSELOR, UserRole.TELECALLER):
            return False
        accessible = get_accessible_branch_ids(user)
        if not accessible or not target_user.branch_id:
            return True
        return target_user.branch_id in accessible
    if user.role in (UserRole.BRANCH_HEAD, UserRole.BRANCH_ADMIN):
        return target_user.role in (UserRole.COUNSELOR, UserRole.TELECALLER, UserRole.RECEPTIONIST) and target_user.branch_id == user.branch_id
    return False


def can_create_user(user, target_role, branch):
    """Can `user` create a new user with role `target_role` in `branch`?"""
    if not user.is_authenticated:
        return False
    if user.is_admin_user:
        return True
    if user.role == UserRole.SALES_HEAD:
        if target_role not in (UserRole.TELECALLER, UserRole.COUNSELOR):
            return False
        accessible = get_accessible_branch_ids(user)
        if branch is not None:
            return not accessible or branch.id in accessible
        return True
    if user.role in (UserRole.BRANCH_HEAD, UserRole.BRANCH_ADMIN):
        return target_role in (UserRole.COUNSELOR, UserRole.TELECALLER, UserRole.RECEPTIONIST) and branch is not None and branch.id == user.branch_id
    if user.role == UserRole.COUNSELOR:
        return target_role == UserRole.TELECALLER and branch is not None and branch.id == user.branch_id
    return False
