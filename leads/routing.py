from __future__ import annotations

"""
Lead routing rules (feat/lead-routing-rules).

  * Re-enquiry window: settings.REENQUIRY_DAYS (default 30), counted from the lead's LAST enquiry
    (latest LeadEnquiry, else created_at). Inside it an enquiry is only a repeat (no status / owner change);
    after it the lead becomes New again with a fresh assigned_at (see leads.intake rule B).
  * Google Call: every Google call makes the lead a "Google Call" lead (the previous source is kept in
    custom_fields['original_source'] and in the LeadEnquiry history) owned by the Google telecaller - the user
    of the Call Sync phone that took / reports the call. Unavailable (inactive / off duty) or unknown ->
    allocation engine. Enrolled leads keep owner + status; owner and Google telecaller are notified.
"""

from django.conf import settings
from django.utils import timezone

TERMINAL_STATUSES = ('Enrolled', 'Converted', 'Payment Completed', 'Joined')


def reenquiry_days() -> int:
    return int(getattr(settings, 'REENQUIRY_DAYS', 30))


def last_enquiry_at(lead):
    """When this lead last enquired (any source): latest LeadEnquiry, else when the lead was created."""
    from .models_enquiry import LeadEnquiry
    last = (LeadEnquiry.objects.filter(lead=lead).order_by('-occurred_at')
            .values_list('occurred_at', flat=True).first())
    return last or lead.created_at


def days_since_last_enquiry(lead, now=None) -> float:
    ref = last_enquiry_at(lead)
    if not ref:
        return 0.0
    return max(0.0, ((now or timezone.now()) - ref).total_seconds() / 86400.0)


def is_available(user) -> bool:
    """Active and on duty (is_on_duty=False = on leave)."""
    return bool(user is not None and user.is_active and getattr(user, 'is_on_duty', True))


def google_telecaller_for_number(number):
    """
    The user who takes calls on this Google number: the phone mapped to it on Google Call Numbers, else the
    Call Sync phone whose app reports it (X-Google-Numbers, most recent report). None when unknown.
    """
    from calls.models import CallDevice, GoogleCallNumber, normalize_google_number
    num = normalize_google_number(number or '')
    if not num:
        return None
    gnum = GoogleCallNumber.objects.filter(number=num, is_active=True).select_related('device__user').first()
    if gnum and gnum.device_id:
        return gnum.device.user
    for dev in (CallDevice.objects.exclude(reported_numbers='').select_related('user')
                .order_by('-reported_numbers_at')):
        if num in dev.reported_numbers.split(','):
            return dev.user
    return None


def _notify(user, title, message, lead):
    if user is None:
        return
    try:
        from activities.services import create_notification
        create_notification(recipient=user, title=title, message=message, notification_type='info',
                            link=f"/admin/leads/{lead.pk}/")
    except Exception:
        pass


def route_google_call(lead, google_telecaller, by=None) -> str:
    """
    Applies the Google Call rule to a lead that just received a Google call. Returns what happened:
    'enrolled_kept' | 'google_telecaller' | 'unchanged' | 'allocation_engine'.
    """
    from calls import conf
    from .assignment import assign_new_lead
    from .intake import direct_assign, direct_assign_counselor

    source = conf.get('GOOGLE_CALL_SOURCE')
    if lead.source != source:
        cf = dict(lead.custom_fields or {})
        cf.setdefault('original_source', lead.source or '')
        lead.custom_fields = cf
        lead.source = source
        lead.save(update_fields=['source', 'custom_fields', 'updated_at'])

    if lead.status in TERMINAL_STATUSES:
        owner = lead.assigned_telecaller or lead.assigned_counselor
        msg = (f"{lead.name} ({lead.phone}) is {lead.status} and called the Google number again. "
               f"Owner and status were not changed.")
        _notify(owner, "Google call from an enrolled student", msg, lead)
        if google_telecaller is not None and google_telecaller != owner:
            _notify(google_telecaller, "Google call from an enrolled student", msg, lead)
        return 'enrolled_kept'

    reason = f"{source}: the Google telecaller takes the lead"
    if is_available(google_telecaller):
        if getattr(google_telecaller, 'is_telecaller_user', False):
            if lead.assigned_telecaller_id == google_telecaller.pk:
                return 'unchanged'
            direct_assign(lead, google_telecaller, reason=reason, by=by)
            return 'google_telecaller'
        if getattr(google_telecaller, 'is_counselor_user', False):
            if lead.assigned_counselor_id == google_telecaller.pk:
                return 'unchanged'
            direct_assign_counselor(lead, google_telecaller, reason=reason, by=by)
            return 'google_telecaller'

    assign_new_lead(lead, branch=lead.branch or getattr(google_telecaller, 'branch', None), source=source,
                    triggered_by=by)
    return 'allocation_engine'
