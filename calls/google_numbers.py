from __future__ import annotations

"""
Google Call numbers: which calls are Google calls, and which branch they belong to.

A call is a Google call only when it rang on an ACTIVE GoogleCallNumber. App v1.3+ sends the receiving
number with every call: that number decides (device / SIM mapping ignored). Older apps: the Call Sync device
(the staff phone) + the call's SIM account id resolve to the number, and the number gives the branch. Never the
receiver's branch. If the device has exactly one active number, that number is used even when the SIM id is
missing (or the number has no SIM id set). Anything else is a normal call (no Google enquiry).

Fallbacks while the master is being set up:
  * the page lists the hard-coded leads.constants numbers until the table has any row;
  * the Call Sync keeps the old behaviour (number from the receiver's branch) until at least one ACTIVE
    number has a phone assigned, so deploying the seeded table does not turn every call into a normal call.
"""

import re
from dataclasses import dataclass
from datetime import datetime

_PROVIDER_RE = re.compile(r'^gcall_(\d+)_(.+)_(\d{4}-\d\d-\d\d[T ].+)$')


@dataclass
class NumberInfo:
    """What the Google Call page needs about one number (from the table, or the constants fallback)."""
    number: str            # 10 digits
    formatted: str         # '+91 98846 78282'
    branch_id: int | None
    branch_name: str
    label: str = ''


def numbers_configured() -> bool:
    from .models import GoogleCallNumber
    return GoogleCallNumber.objects.exists()


def phones_mapped() -> bool:
    """True once an admin has assigned a phone to at least one active number (resolution goes live)."""
    from .models import GoogleCallNumber
    return GoogleCallNumber.objects.filter(is_active=True, device__isnull=False).exists()


def active_numbers() -> list[NumberInfo]:
    """Active numbers with their branch. Constants fallback only while the table is empty."""
    from .models import GoogleCallNumber
    rows = list(GoogleCallNumber.objects.filter(is_active=True).select_related('branch')
                .order_by('branch__name', 'number'))
    if rows or numbers_configured():
        return [NumberInfo(r.number, r.formatted, r.branch_id, r.branch.name, r.label) for r in rows]
    from leads.constants import GOOGLE_CALL_BRANCH_NUMBERS, resolve_branch_for_google_number
    out = []
    for bdata in GOOGLE_CALL_BRANCH_NUMBERS.values():
        for i, clean in enumerate(bdata['clean_numbers']):
            branch = resolve_branch_for_google_number(clean)
            if branch is not None:
                out.append(NumberInfo(clean, bdata['numbers'][i], branch.pk, branch.name))
    return out


def resolve_google_number(device, sim_account_id):
    """The active GoogleCallNumber a call on this device + SIM rang on, or None (not a Google call)."""
    from .models import GoogleCallNumber
    if device is None:
        return None
    nums = list(GoogleCallNumber.objects.filter(is_active=True, device=device).select_related('branch'))
    sim = str(sim_account_id or '').strip()
    if sim:
        by_sim = [n for n in nums if (n.sim_account_id or '') == sim]
        if len(by_sim) == 1:
            return by_sim[0]
    if len(nums) == 1:
        only = nums[0]
        # One Google SIM in this phone: use it unless it is pinned to a different SIM id.
        if not sim or not only.sim_account_id:
            return only
    return None


def resolve_receiving_number(receiving_number):
    """App v1.3+: the active GoogleCallNumber with this 10-digit number, or None (not a Google call)."""
    from .models import GoogleCallNumber, normalize_google_number
    number = normalize_google_number(receiving_number)
    if not number:
        return None
    return GoogleCallNumber.objects.filter(number=number, is_active=True).select_related('branch').first()


def match_call_events(enquiries):
    """
    {enquiry.id: CallEvent} for Google Call enquiries, plus {CallEvent.id: recording id}. Two queries.
    Matched by the provider id (gcall_<device>_<raw number>_<started_at>); backfilled enquiries without
    one get the lead's call closest in time (within 15 minutes).
    """
    from drive.models import CallRecording
    from .models import CallEvent
    lead_ids = {e.lead_id for e in enquiries}
    if not lead_ids:
        return {}, {}
    by_key, by_lead = {}, {}
    for ce in CallEvent.objects.filter(lead_id__in=lead_ids).select_related('telecaller', 'device'):
        by_key[(ce.device_id, ce.raw_number, ce.started_at)] = ce
        by_lead.setdefault(ce.lead_id, []).append(ce)
    found = {}
    for e in enquiries:
        ce = None
        m = _PROVIDER_RE.match(e.provider_event_id or '')
        if m:
            try:
                started = datetime.fromisoformat(m.group(3))
            except ValueError:
                started = None
            if started is not None:
                ce = by_key.get((int(m.group(1)), m.group(2), started))
        if ce is None:
            near = [c for c in by_lead.get(e.lead_id, []) if abs((c.started_at - e.occurred_at).total_seconds()) <= 900]
            ce = min(near, key=lambda c: abs((c.started_at - e.occurred_at).total_seconds())) if near else None
        if ce is not None:
            found[e.pk] = ce
    recordings = dict(CallRecording.objects.filter(call_event_id__in=[c.pk for c in found.values()])
                      .order_by('call_event_id', '-id').values_list('call_event_id', 'id'))
    return found, recordings
