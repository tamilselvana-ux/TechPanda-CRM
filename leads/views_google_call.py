from __future__ import annotations

"""
Google Call Leads page (admin/google-call-leads/): every call to a branch Google Call number, from
LeadEnquiry(source='google_call'), including calls from people who are already leads.

Only calls that rang on an ACTIVE GoogleCallNumber (Master Setup -> Google Call Numbers) are listed;
the branch comes from the number. Layout: KPI strip, filter bar (date chips, search, lead status, New / Repeat), branch pills with a
Google-number dropdown, and a table with ONE ROW PER CALL (latest first, 25 per page): call time, caller
(name opens the Lead 360 drawer; phone with copy), branch, Google number, call type, duration, answered by,
recording, New / Repeat, owner, lead status. No lead IDs on the page or in the CSV. Query count is flat:
two aggregates, the page query, then one query each for the matching CallEvents and recordings.

Verified calls only by default: the Call Sync app (v1.3+) reported the Google number the call rang on
(payload receiving_number). "Include unverified (old app)" adds the calls whose number was guessed from the
phone / SIM, badged "Unverified"; KPIs, pills and the table follow the toggle.
Repeat calls from the same caller to the same Google number, each within REPEAT_WINDOW of the previous one,
are ONE row ("N attempts", the latest attempt shown); KPIs, pills and New / Repeat count these collapsed calls.
"""

import csv
import re
from datetime import datetime, time, timedelta

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

PAGE_SIZE = 25
REPEAT_WINDOW = timedelta(minutes=2)
DATE_RANGES = (('today', 'Today'), ('yesterday', 'Yesterday'), ('7d', '7 days'), ('30d', '30 days'),
               ('custom', 'Custom'))
_SOURCE_WORDS = {'google', 'website', 'web', 'ads', 'ad', 'google ads', 'gcall', 'call', 'google call', 'seo',
                 'google seo', 'lead', 'enquiry'}


# ---------------------------------------------------------------- helpers
def clean_caller_name(name, phone='') -> str:
    """'MOHAN/ WEBSITE' -> 'MOHAN'; 'GOOGLE/', '', a phone number -> the phone (the name is junk)."""
    raw = str(name or '').strip()
    parts = [p.strip() for p in re.split(r'[/|]', raw)]
    kept = [p for p in parts if p and p.lower() not in _SOURCE_WORDS]
    cleaned = ' '.join(kept).strip(' -_.,')
    if not cleaned or len(cleaned) < 2 or re.fullmatch(r'[\d\s+()-]+', cleaned):
        return str(phone or raw or '-')
    return cleaned


def _local_day_start(d):
    return timezone.make_aware(datetime.combine(d, time.min))


def _date_window(rng, date_from, date_to):
    """(start, end_exclusive, active_range) for a date chip / custom range. No chip = all time."""
    today = timezone.localdate()
    if rng == 'today':
        return _local_day_start(today), _local_day_start(today + timedelta(days=1)), rng
    if rng == 'yesterday':
        return _local_day_start(today - timedelta(days=1)), _local_day_start(today), rng
    if rng in ('7d', '30d'):
        days = 7 if rng == '7d' else 30
        return _local_day_start(today - timedelta(days=days - 1)), _local_day_start(today + timedelta(days=1)), rng

    def parse(value):
        try:
            return datetime.strptime(value, '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return None
    start, end = parse(date_from), parse(date_to)
    if start or end:
        return (_local_day_start(start) if start else None,
                _local_day_start(end + timedelta(days=1)) if end else None, 'custom')
    return None, None, ''


def _verified_q():
    """Calls whose Google number was reported by the app (receiving_number), not guessed."""
    return Q(payload__has_key='receiving_number') & ~Q(payload__receiving_number='')


def is_verified(enquiry) -> bool:
    payload = enquiry.payload if isinstance(enquiry.payload, dict) else {}
    return bool(str(payload.get('receiving_number') or '').strip())


def collapse_repeats(qs):
    """
    Groups calls from the same lead to the same Google number where each call came within REPEAT_WINDOW of
    the previous one. Returns (hidden_ids, attempts_by_shown_id, new_shown_ids): the latest call of a group
    is shown, the others are hidden; a group is "new" when any of its calls created the lead.
    """
    from .constants import clean_google_phone_digits
    rows = (qs.order_by('lead_id', 'occurred_at', 'id')
            .values_list('id', 'lead_id', 'google_call_number', 'occurred_at', 'is_new_lead'))
    hidden, attempts, new_shown = [], {}, set()
    group = []

    def close(grp):
        if not grp:
            return
        shown = grp[-1]
        hidden.extend(r[0] for r in grp[:-1])
        if len(grp) > 1:
            attempts[shown[0]] = len(grp)
        if any(r[4] for r in grp):
            new_shown.add(shown[0])

    last_key = None
    for row in rows:
        key = (row[1], clean_google_phone_digits(row[2]))
        if group and key == last_key and row[3] - group[-1][3] <= REPEAT_WINDOW:
            group.append(row)
        else:
            close(group)
            group = [row]
        last_key = key
    close(group)
    return hidden, attempts, new_shown


def _call_events(enquiries):
    from calls.google_numbers import match_call_events
    return match_call_events(enquiries)


def _call_detail(e, ce, recordings):
    """Call type / duration / answered by / recording of one call, from its CallEvent (else the payload)."""
    payload = e.payload if isinstance(e.payload, dict) else {}
    duration = int((ce.duration_sec if ce else payload.get('duration_sec')) or 0)
    raw_type = str((ce.call_type if ce else payload.get('call_type')) or '').lower()
    answered = raw_type == 'incoming' and duration > 0
    if not raw_type:
        call_type = '-'
    else:
        call_type = 'Incoming' if answered else 'Missed'      # missed, rejected, or incoming with 0 seconds
    who = ''
    if ce and ce.telecaller_id:
        who = ce.telecaller.get_full_name() or ce.telecaller.username
    # Android stores the RING time as the duration of a missed / rejected call: never show it as talk time.
    minutes, seconds = divmod(duration, 60)
    return {
        'call_type': call_type,
        'duration': f"{minutes}:{seconds:02d}" if (duration and answered) else '-',
        'ring_seconds': duration if not answered else 0,
        'answered_by': who if answered and who else '-',
        'rang_on': '' if answered else who,              # whose phone a missed call rang on
        'recording_id': recordings.get(ce.pk) if ce else None,
    }


# ---------------------------------------------------------------- view
def google_call_leads(request):
    user = request.user
    from accounts.team_lead import is_team_lead, lead_scope_q
    team_lead = is_team_lead(user)
    if not (user.is_admin_user or user.is_sales_head_user or getattr(user, 'is_marketing_user', False) or team_lead):
        raise PermissionDenied("Only Admin, Sales Head, Marketing and Telecaller Leads can view Google Call leads.")
    if team_lead and request.GET.get('export'):
        raise PermissionDenied("Telecaller Leads cannot export lead lists.")
    from calls.google_numbers import active_numbers
    from .constants import clean_google_phone_digits
    from .models import LeadStatus
    from .models_enquiry import EnquirySource, LeadEnquiry

    g = request.GET
    q = g.get('q', '').strip()
    status_filter = g.get('status', '').strip()
    kind = g.get('kind', '').strip()
    include_unverified = g.get('unverified') == '1'
    gbranch = g.get('gbranch', '').strip()
    number = clean_google_phone_digits(g.get('number', ''))
    start, end, active_range = _date_window(g.get('range', '').strip(), g.get('date_from', '').strip(),
                                            g.get('date_to', '').strip())

    # Only calls on an ACTIVE Google number; the number gives the branch.
    numbers = active_numbers()
    by_number = {n.number: n for n in numbers}
    def stored_forms(nums):
        return [v for n in nums for v in (n.number, n.formatted)]

    # Filters that apply to everything (pills show their counts under these).
    base_qs = LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL, lead__is_deleted=False,
                                         google_call_number__in=stored_forms(numbers))
    if start:
        base_qs = base_qs.filter(occurred_at__gte=start)
    if end:
        base_qs = base_qs.filter(occurred_at__lt=end)
    if status_filter:
        base_qs = base_qs.filter(lead__status=status_filter)
    if not include_unverified:
        base_qs = base_qs.filter(_verified_q())
    if team_lead:   # the team's leads + unassigned ones only
        base_qs = base_qs.filter(lead_scope_q(user, 'lead__'))
    if q:
        digits = re.sub(r'\D', '', q)
        search = Q(lead__name__icontains=q) | Q(lead__phone__icontains=q) | Q(google_call_number__icontains=q)
        if len(digits) >= 4:
            search |= Q(lead__phone__icontains=digits) | Q(lead__normalized_phone__icontains=digits)
        base_qs = base_qs.filter(search)

    # Repeat calls within 2 minutes -> one row (the latest); New / Repeat is decided per collapsed call.
    hidden_ids, attempts, new_shown = collapse_repeats(base_qs)
    if hidden_ids:
        base_qs = base_qs.exclude(id__in=hidden_ids)
    new_q = Q(id__in=list(new_shown) or [-1])
    if kind == 'new':
        base_qs = base_qs.filter(new_q)
    elif kind == 'repeat':
        base_qs = base_qs.exclude(new_q)

    # Branch pills + per-number counts: ONE aggregate (a call belongs to its number's branch).
    branches = {}
    for n in numbers:
        branches.setdefault(n.branch_id, {'key': str(n.branch_id), 'name': n.branch_name, 'numbers': []})['numbers'].append(n)
    agg = {f'n_{n.number}': Count('id', filter=Q(google_call_number__in=[n.number, n.formatted])) for n in numbers}
    agg['all'] = Count('id')
    agg['all_leads'] = Count('lead_id', distinct=True)
    counts = base_qs.aggregate(**agg)
    branch_cards = []
    for b in sorted(branches.values(), key=lambda b: b['name'].lower()):
        nums = [{'clean': n.number, 'formatted': n.formatted, 'label': n.label, 'count': counts[f'n_{n.number}']}
                for n in b['numbers']]
        branch_cards.append({'key': b['key'], 'name': b['name'], 'count': sum(x['count'] for x in nums), 'numbers': nums})

    # Branch / number selection (narrows the KPIs and the table, not the pills).
    rows_qs = base_qs
    card_by_key = {c['key']: c for c in branch_cards}
    if number and number in by_number:
        info = by_number[number]
        rows_qs = rows_qs.filter(google_call_number__in=[info.number, info.formatted])
        gbranch = str(info.branch_id)
    elif gbranch in card_by_key:
        rows_qs = rows_qs.filter(google_call_number__in=stored_forms(branches[int(gbranch)]['numbers']))
        number = ''
    else:
        gbranch, number = '', ''
    selected_card = card_by_key.get(gbranch)

    # KPIs: ONE aggregate on the filtered calls.
    today_start = _local_day_start(timezone.localdate())
    kpi = rows_qs.aggregate(total=Count('id'), unique=Count('lead_id', distinct=True),
                            new=Count('id', filter=new_q),
                            today=Count('id', filter=Q(occurred_at__gte=today_start,
                                                       occurred_at__lt=today_start + timedelta(days=1))))
    kpi['repeat'] = kpi['total'] - kpi['new']

    lead_related = ('lead', 'lead__branch', 'lead__assigned_telecaller', 'lead__assigned_counselor',
                    'lead__assigned_branch_head', 'lead__assigned_sales_head')
    if g.get('export') == 'csv':
        return _export_csv(rows_qs.select_related('branch', *lead_related).order_by('-occurred_at', '-id'), by_number,
                           attempts, new_shown)

    page = Paginator(rows_qs.select_related('branch', *lead_related).order_by('-occurred_at', '-id'),
                     PAGE_SIZE).get_page(g.get('page'))
    calls = list(page.object_list)
    events, recordings = _call_events(calls)
    for e in calls:
        e.detail = _call_detail(e, events.get(e.pk), recordings)
        e.caller_display = clean_caller_name(e.lead.name, e.lead.phone)
        num = by_number.get(clean_google_phone_digits(e.google_call_number))
        e.number_branch = num.branch_name if num else ''
        e.attempts = attempts.get(e.pk, 1)
        e.group_new = e.pk in new_shown
        e.verified = is_verified(e)
    page.object_list = calls

    params = g.copy()
    params.pop('page', None)
    base_params = params.copy()
    for k in ('gbranch', 'number'):
        base_params.pop(k, None)
    date_params = params.copy()
    for k in ('range', 'date_from', 'date_to'):
        date_params.pop(k, None)

    return render(request, 'admin/google_call_leads.html', {
        'page': page,
        'kpi': kpi,
        'pills': [c for c in branch_cards if c['count']],
        'branch_cards': branch_cards,
        'total': counts['all'],
        'total_leads': counts['all_leads'],
        'selected_card': selected_card,
        'q': q, 'gbranch': gbranch, 'number': number, 'status_filter': status_filter, 'kind': kind,
        'active_range': active_range,
        'date_from': g.get('date_from', '').strip() if active_range == 'custom' else '',
        'date_to': g.get('date_to', '').strip() if active_range == 'custom' else '',
        'date_ranges': DATE_RANGES,
        'lead_statuses': LeadStatus.choices,
        'page_query': params.urlencode(),
        'pill_query': base_params.urlencode(),
        'date_query': date_params.urlencode(),
        'lead_url_name': ('admin_lead_detail' if user.is_admin_user
                          else 'team_lead_lead_detail' if team_lead else 'manager_lead_detail'),
        'can_export': not team_lead,
        'has_filters': bool(q or status_filter or kind or gbranch or active_range or include_unverified),
        'include_unverified': include_unverified,
    })


def _csv_text(value):
    """Free text from callers can start with = + - @ (spreadsheet formulas): prefix it with a quote."""
    text = str(value or '')
    return f"'{text}" if text[:1] in ('=', '+', '-', '@') else text


CSV_COLUMNS = ['Call time', 'Caller', 'Phone', 'Branch', 'Google number', 'Call type', 'Duration', 'Answered by',
               'Recording', 'New/Repeat', 'Attempts', 'Verified', 'Owner', 'Owner role', 'Lead status']


def _export_csv(qs, by_number, attempts=None, new_shown=None):
    resp = HttpResponse(content_type='text/csv; charset=utf-8')
    resp['Content-Disposition'] = f'attachment; filename="google_call_leads_{timezone.localdate().isoformat()}.csv"'
    resp.write('﻿')
    w = csv.writer(resp)
    w.writerow(CSV_COLUMNS)
    from .constants import clean_google_phone_digits
    rows = list(qs)
    events, recordings = _call_events(rows)
    for e in rows:
        d = _call_detail(e, events.get(e.pk), recordings)
        lead = e.lead
        owner = lead.owner_summary
        w.writerow([
            timezone.localtime(e.occurred_at).strftime('%Y-%m-%d %H:%M'), _csv_text(clean_caller_name(lead.name, lead.phone)),
            lead.phone, getattr(by_number.get(clean_google_phone_digits(e.google_call_number)), 'branch_name', ''),
            e.google_call_number, d['call_type'], d['duration'], d['answered_by'],
            'Yes' if d['recording_id'] else '',
            'New' if (e.pk in new_shown if new_shown is not None else e.is_new_lead) else 'Repeat',
            (attempts or {}).get(e.pk, 1), 'Yes' if is_verified(e) else 'No',
            _csv_text(owner.get('name', '')), owner.get('kind', ''), lead.get_status_display(),
        ])
    return resp
