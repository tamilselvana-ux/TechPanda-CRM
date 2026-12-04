from __future__ import annotations

"""
Cut-phone copies: leads whose phone is '91' + the first 8 digits of a real mobile (9193609690 for 9360969029,
cut upstream before the CRM read it) while the real person already has a lead with the full number.

find_cut_copies() pairs each cut lead with the leads whose OWN phone is a full number starting with the cut
lead's last 8 digits (the phone_health_report "strong" logic, own phones only: a number that is only someone's
alternate phone is listed for a human, never merged into). A cut phone only proves 8 digits, so the names must
match too (names_match); different / missing names go to the human list. merge_cut_copy() moves the copy's history to the full
lead and soft-deletes the copy. The full lead keeps its owner and status.
"""

import difflib
import re

from django.db import transaction
from django.utils import timezone

from .models import DuplicateLeadRecord, GoogleSheetRowMapping, Lead, LeadAssignmentHistory
from .models_enquiry import LeadEnquiry, enquiry_source_for

CUT_RE = re.compile(r'^91[6-9]\d{7}$')
# Tags people / connectors add to names: "Ravi /web", "Ravi // meta", "Ravi / glead", "Mr Ravi", "Lead 98400..."
NAME_TAGS = {'web', 'meta', 'glead', 'mr', 'mrs', 'ms'}
_LEAD_DIGITS_RE = re.compile(r'\blead\s*\(?\+?\d[\d\s)]*', re.IGNORECASE)
MARKER = 'merged_cut_phone_copy'


def _ten(value) -> str:
    digits = re.sub(r'\D', '', str(value or ''))
    return digits if len(digits) == 10 else ''


def name_tokens(name) -> list[str]:
    """'Prathap Suresh // META' -> ['prathap', 'suresh']; 'Lead 9840...' / emojis / symbols -> dropped."""
    text = _LEAD_DIGITS_RE.sub(' ', str(name or '').lower())
    return [t for t in re.findall(r'[a-z]+', text) if t not in NAME_TAGS]


def names_match(a, b) -> bool:
    """
    A cut phone only proves the first 8 digits, so the names must agree too: a token (3+ letters) of one name
    is the start of a token of the other, or the cleaned names are >= 60% similar. Unnamed -> no match.
    """
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return False
    for x, ys in ((ta, tb), (tb, ta)):
        if any(len(t) >= 3 and any(y.startswith(t) for y in ys) for t in x):
            return True
    return difflib.SequenceMatcher(None, ' '.join(ta), ' '.join(tb)).ratio() >= 0.6


def find_cut_copies():
    """
    Returns (pairs, review): pairs = [(cut_lead, full_lead)] with exactly ONE live lead owning a matching full
    number; review = [(cut_lead, reason, [lead ids])] for a human (2+ full-number leads, alternate-only match,
    or an enrollment on the copy).
    """
    rows = list(Lead.objects.values_list('id', 'phone', 'normalized_phone', 'alternate_phone').iterator(chunk_size=2000))
    own, alt = {}, {}
    for pk, phone, norm, alt_phone in rows:
        p = _ten(norm) or _ten(phone)
        if p:
            own.setdefault(p[:8], set()).add((p, pk))
        a = _ten(alt_phone)
        if a:
            alt.setdefault(a[:8], set()).add((a, pk))
    pairs, review = [], []
    for pk, phone, norm, _alt in rows:
        p = _ten(norm) or _ten(phone)
        if not CUT_RE.match(p):
            continue
        owners = sorted({lid for num, lid in own.get(p[2:], set()) if lid != pk and num != p})
        if len(owners) == 1:
            cut = Lead.objects.get(pk=pk)
            full = Lead.objects.get(pk=owners[0])
            if hasattr(cut, 'enrollment'):
                review.append((cut, 'the copy has an enrollment', owners))
            elif not names_match(cut.name, full.name):
                review.append((cut, f"names differ: {cut.name!r} vs {full.name!r}", owners))
            else:
                pairs.append((cut, full))
        elif len(owners) > 1:
            review.append((Lead.objects.get(pk=pk), f'full number on {len(owners)} leads', owners))
        else:
            alt_owners = sorted({lid for num, lid in alt.get(p[2:], set()) if lid != pk and num != p})
            if alt_owners:
                review.append((Lead.objects.get(pk=pk), 'full number only as an alternate phone', alt_owners))
    return pairs, review


def what_moves(cut) -> dict:
    """Row counts that merge_cut_copy() would move from the cut copy."""
    from activities.models import Activity
    from calls.models import CallEvent, CallHistory, RemoteOutgoingCall
    from followups.models import FollowUp
    counts = {
        'enquiries': LeadEnquiry.objects.filter(lead=cut).count(),
        'calls': CallHistory.objects.filter(lead=cut).count(),
        'call events': CallEvent.objects.filter(lead=cut).count(),
        'remote dials': RemoteOutgoingCall.objects.filter(lead=cut).count(),
        'follow-ups': FollowUp.objects.filter(lead=cut).count(),
        'assignment history': LeadAssignmentHistory.objects.filter(lead=cut, to_user__isnull=False).count(),
        'activities': Activity.objects.filter(object_type='Lead', object_id=cut.pk).count(),
        'sheet rows': GoogleSheetRowMapping.objects.filter(lead=cut).count(),
        'duplicate records': DuplicateLeadRecord.objects.filter(original_lead=cut).count(),
        'notes': 1 if (cut.notes or '').strip() else 0,
    }
    try:
        from drive.models import CallRecording
        counts['recordings'] = CallRecording.objects.filter(lead=cut).count()
    except Exception:
        pass
    try:
        from fb_leads.models import FacebookLead
        counts['facebook leads'] = FacebookLead.objects.filter(lead=cut).count()
    except Exception:
        pass
    try:
        from chat.models import WhatsAppCampaignRecipient
        counts['whatsapp campaign rows'] = WhatsAppCampaignRecipient.objects.filter(lead=cut).count()
    except Exception:
        pass
    return counts


@transaction.atomic
def merge_cut_copy(cut, full, by=None) -> dict:
    """
    Moves the cut copy's enquiries, calls, follow-ups, notes, activities, assignment history (and sheet rows,
    duplicate records, recordings, Facebook leads) to the full-number lead; the full lead keeps its owner and
    status. The earlier created_at is kept in full.custom_fields['first_seen_at']; the copy is soft-deleted with
    a note. TeleCRM's link (TeleCRMLead) stays on the copy so a TeleCRM sync never changes the full lead's owner
    or status. Returns the counts moved.
    """
    from activities.models import Activity
    from calls.models import CallEvent, CallHistory, RemoteOutgoingCall
    from calls.sync_services import add_lead_note
    from followups.models import FollowUp

    cut = Lead.objects.select_for_update().get(pk=cut.pk)
    full = Lead.objects.select_for_update().get(pk=full.pk)
    now = timezone.now()
    moved = what_moves(cut)

    if moved['enquiries']:
        LeadEnquiry.objects.filter(lead=cut).update(lead=full, is_new_lead=False)
    else:
        # the copy had no enquiry row: keep its enquiry on the full lead so reports still count it
        LeadEnquiry.objects.get_or_create(
            source=enquiry_source_for(cut.source or ''), provider_event_id=f"cut_phone_merge:{cut.pk}",
            defaults={'lead': full, 'occurred_at': cut.created_at, 'branch_id': cut.branch_id,
                      'source_detail': (cut.source_detail or '')[:255], 'is_new_lead': False,
                      'payload': {'moved_from_cut_phone_copy': cut.pk, 'cut_phone': cut.phone}})
    CallHistory.objects.filter(lead=cut).update(lead=full)
    CallEvent.objects.filter(lead=cut).update(lead=full)
    RemoteOutgoingCall.objects.filter(lead=cut).update(lead=full)
    FollowUp.objects.filter(lead=cut).update(lead=full)
    # only real assignments; pending / unassigned retry rows (no assignee) stay with the copy
    LeadAssignmentHistory.objects.filter(lead=cut, to_user__isnull=False).update(lead=full)
    Activity.objects.filter(object_type='Lead', object_id=cut.pk).update(object_id=full.pk)
    GoogleSheetRowMapping.objects.filter(lead=cut).update(lead=full)
    DuplicateLeadRecord.objects.filter(original_lead=cut).update(original_lead=full)
    for path, model in (('drive.models', 'CallRecording'), ('fb_leads.models', 'FacebookLead'),
                        ('chat.models', 'WhatsAppCampaignRecipient')):
        try:
            mod = __import__(path, fromlist=[model])
            getattr(mod, model).objects.filter(lead=cut).update(lead=full)
        except Exception:
            pass

    # full lead: owner + status untouched; first-seen info + the copy's notes
    cf = dict(full.custom_fields) if isinstance(full.custom_fields, dict) else {}
    first = min(d for d in (full.created_at, cut.created_at) if d)
    cf['first_seen_at'] = timezone.localtime(first).isoformat()
    copies = list(cf.get('merged_cut_phone_copies') or [])
    copies.append({'lead': cut.pk, 'phone': cut.phone, 'created_at': cut.created_at.isoformat() if cut.created_at else None,
                   'source': cut.source or '', 'merged_at': now.isoformat()})
    cf['merged_cut_phone_copies'] = copies
    Lead.objects.filter(pk=full.pk).update(custom_fields=cf, updated_at=now)
    if (cut.notes or '').strip():
        add_lead_note(full, f"Notes of merged cut-phone copy #{cut.pk}:\n{cut.notes.strip()}")
    add_lead_note(full, f"merged cut-phone copy #{cut.pk} ({cut.phone}, {cut.source or 'unknown source'})")

    # soft-delete the copy
    ccf = dict(cut.custom_fields) if isinstance(cut.custom_fields, dict) else {}
    ccf[MARKER] = {'into': full.pk, 'full_phone': full.normalized_phone or full.phone, 'at': now.isoformat()}
    add_lead_note(cut, f"merged cut-phone copy #{cut.pk} into #{full.pk} ({full.normalized_phone or full.phone})")
    Lead.all_objects.filter(pk=cut.pk).update(
        is_deleted=True, deleted_at=now, deleted_by=by if getattr(by, 'pk', None) else None, custom_fields=ccf)
    return moved
