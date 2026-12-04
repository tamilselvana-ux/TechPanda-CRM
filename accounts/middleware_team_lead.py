from __future__ import annotations

"""
Deny-by-default guard for Telecaller Leads (UserRole.TELECALLER_LEAD): a signed-in team lead can open only
the URL names below; every other page or API answers 403 (JSON for API-style requests). The allowed views
then check the team scope on every lead / telecaller / recording (accounts.team_lead).
"""

from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.urls import Resolver404, resolve

ALLOWED_URL_NAMES = frozenset({
    # Team lead pages (leads/views_team_lead.py)
    'team_lead_dashboard', 'team_lead_leads', 'team_lead_lead_detail', 'team_lead_lead_action',
    'team_lead_reassign', 'team_lead_calls', 'team_lead_duty_toggle',
    # Shared pages, team-scoped inside the view
    'admin_lead_setup',                     # Lead Allocation Setup (Centralized branch only)
    'google_call_leads',                    # no CSV export for this role
    'missed_calls_list',
    'call_recordings_list', 'drive_dashboard', 'drive_stream_recording',
    # Own account / session
    'login', 'login_redirect', 'logout', 'telecaller_logout', 'user_profile', 'change_password',
    'toggle_duty_status', 'check_device_status',
    'get_notifications_api', 'mark_notification_read_api', 'mark_all_notifications_read_api',
    'password_reset', 'password_reset_done', 'password_reset_confirm', 'password_reset_complete',
    'account_setup', 'root',
})


def _wants_json(request) -> bool:
    return ('/api/' in request.path or request.headers.get('x-requested-with') == 'XMLHttpRequest'
            or 'application/json' in request.headers.get('accept', ''))


class TeamLeadAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = getattr(request, 'user', None)
        if not (user is not None and user.is_authenticated and getattr(user, 'role', None) == 'TELECALLER_LEAD'
                and not user.is_superuser):
            return None
        try:
            name = resolve(request.path_info).url_name
        except Resolver404:
            return None
        if name in ALLOWED_URL_NAMES:
            return None
        if _wants_json(request):
            return JsonResponse({'success': False, 'error': 'Telecaller Leads cannot use this.'}, status=403)
        raise PermissionDenied('Telecaller Leads cannot open this page.')
