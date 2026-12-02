from __future__ import annotations

"""
Google Call Leads page (admin/google-call-leads/): every call to a branch Google Call number, from
LeadEnquiry(source='google_call'), including calls from people who are already leads.

Layout: KPI strip, filter bar (date chips, search, lead status, New / Repeat), branch pills with a
Google-number dropdown, and a table grouped by caller (default; a row expands to each call) or one row
per call. CSV export follows the filters. Query count is flat: aggregates for KPIs / pills, then one query
each for the page's leads, their calls, the matching CallEvents and recordings.
"""

import csv
import re
from datetime import datetime, time, timedelta

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Max, Q
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

PAGE_SIZE = 25
DATE_RANGES = (('today', 'Today'), ('yesterday', 'Yesterday'), ('7d', '7 days'), ('30d', '30 days'),
               ('custom', 'Custom'))
_SOURCE_WORDS = {'google', 'website', 'web', 'ads', 'ad', 'google ads', 'gcall', 'call', 'google call', 'seo',
                 'google seo', 'lead', 'enquiry'}
_PROVIDER_RE = re.compile(r'^gcall_(\d+)_(.+)_(\d{4}-\d\d-\d\d[T ].+)$')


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


def _branch_q(bdata):
    """Calls of one branch: its Google numbers, or (no number recorded) its branch name."""
    stored = list(bdata['numbers']) + list(bdata['clean_numbers'])
    name_q = Q()
    for alias in [bdata['branch_name']] + list(bdata['aliases']):
        name_q |= Q(branch__name__icontains=alias)
    return Q(google_call_number__in=stored) | (Q(google_call_number='') & name_q)


def _call_events(enquiries):
    """{enquiry.id: CallEvent} for the given enquiries, plus {CallEvent.id: recording id}. 2 queries."""
    from calls.models import CallEvent
    from drive.models import CallRecording
    lead_ids = {e.lead_id for e in enquiries}
    if not lead_ids:
        return {}, {}
    by_key, by_lead = {}, {}
    for ce in CallEvent.objects.filter(lead_id__in=lead_ids).select_related('telecaller'):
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
        if ce is None:   # backfilled enquiries: the lead's call closest in time (within 15 minutes)
            near = [c for c in by_lead.get(e.lead_id, []) if abs((c.started_at - e.occurred_at).total_seconds()) <= 900]
            ce = min(near, key=lambda c: abs((c.started_at - e.occurred_at).total_seconds())) if near else None
        if ce is not None:
            found[e.pk] = ce
    recordings = dict(CallRecording.objects.filter(call_event_id__in=[c.pk for c in found.values()])
                      .order_by('call_event_id', '-id').values_list('call_event_id', 'id'))
    return found, recordings


def _call_detail(e, ce, recordings):
    payload = e.payload if isinstance(e.payload, dict) else {}
    duration = ce.duration_sec if ce else payload.get('duration_sec')
    call_type = (ce.call_type if ce else payload.get('call_type')) or ''
    if ce and ce.telecaller_id:
        who = ce.telecaller.get_full_name() or ce.telecaller.username
        answered = who if (call_type == 'incoming' and (duration or 0) > 0) else f"{call_type.title() or 'Missed'} ({who}'s phone)"
    else:
        answered = call_type.title() if call_type else '-'
    minutes, seconds = divmod(int(duration or 0), 60)
    return {
        'enquiry': e,
        'time': e.occurred_at,
        'number': e.google_call_number,
        'duration': f"{minutes}:{seconds:02d}" if duration else '-',
        'answered_by': answered,
        'recording_id': recordings.get(ce.pk) if ce else None,
    }


# ---------------------------------------------------------------- view
def google_call_leads(request):
    user = request.user
    if not (user.is_admin_user or user.is_sales_head_user or getattr(user, 'is_marketing_user', False)):
        raise PermissionDenied("Only Admin, Sales Head and Marketing can view Google Call leads.")
    from .constants import ALL_GOOGLE_CALL_NUMBERS_MAP, GOOGLE_CALL_BRANCH_NUMBERS, clean_google_phone_digits
    from .models import Lead, LeadStatus
    from .models_enquiry import EnquirySource, LeadEnquiry

    g = request.GET
    q = g.get('q', '').strip()
    status_filter = g.get('status', '').strip()
    kind = g.get('kind', '').strip()
    gbranch = g.get('gbranch', '').strip()
    number = clean_google_phone_digits(g.get('number', ''))
    view_mode = 'calls' if g.get('view') == 'calls' else 'caller'
    start, end, active_range = _date_window(g.get('range', '').strip(), g.get('date_from', '').strip(),
                                            g.get('date_to', '').strip())

    # Filters that apply to everything (pills show their counts under these).
    base_qs = LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL, lead__is_deleted=False)
    if start:
        base_qs = base_qs.filter(occurred_at__gte=start)
    if end:
        base_qs = base_qs.filter(occurred_at__lt=end)
    if status_filter:
        base_qs = base_qs.filter(lead__status=status_filter)
    if kind in ('new', 'repeat'):
        base_qs = base_qs.filter(is_new_lead=(kind == 'new'))
    if q:
        digits = re.sub(r'\D', '', q)
        search = Q(lead__name__icontains=q) | Q(lead__phone__icontains=q) | Q(google_call_number__icontains=q)
        if len(digits) >= 4:
            search |= Q(lead__phone__icontains=digits) | Q(lead__normalized_phone__icontains=digits)
        base_qs = base_qs.filter(search)

    # Branch pills + per-number counts: ONE aggregate. Each call matches at most one branch.
    branch_qs = {key: _branch_q(b) for key, b in GOOGLE_CALL_BRANCH_NUMBERS.items()}
    any_branch = Q()
    for bq in branch_qs.values():
        any_branch |= bq
    no_branch_q = ~any_branch
    agg = {f'b_{k}': Count('id', filter=bq) for k, bq in branch_qs.items()}
    agg.update({f'bb_{k}': Count('id', filter=bq & Q(google_call_number='')) for k, bq in branch_qs.items()})
    agg['b_none'] = Count('id', filter=no_branch_q)
    agg['bl_none'] = Count('lead_id', filter=no_branch_q, distinct=True)
    for clean, info in ALL_GOOGLE_CALL_NUMBERS_MAP.items():
        agg[f'n_{clean}'] = Count('id', filter=Q(google_call_number__in=[clean, info['formatted']]))
    agg['all'] = Count('id')
    agg['all_leads'] = Count('lead_id', distinct=True)
    counts = base_qs.aggregate(**agg)

    branch_cards = [{
        'key': key, 'name': b['branch_name'], 'count': counts[f'b_{key}'], 'no_number': counts[f'bb_{key}'],
        'numbers': [{'clean': c, 'formatted': b['numbers'][i], 'count': counts[f'n_{c}']}
                    for i, c in enumerate(b['clean_numbers'])],
    } for key, b in GOOGLE_CALL_BRANCH_NUMBERS.items()]

    # Branch / number selection (narrows the KPIs and the table, not the pills).
    rows_qs = base_qs
    if number and number in ALL_GOOGLE_CALL_NUMBERS_MAP:
        info = ALL_GOOGLE_CALL_NUMBERS_MAP[number]
        rows_qs = rows_qs.filter(google_call_number__in=[number, info['formatted']])
        gbranch = info['branch_key']
    elif gbranch in branch_qs:
        rows_qs, number = rows_qs.filter(branch_qs[gbranch]), ''
    elif gbranch == 'none':
        rows_qs, number = rows_qs.filter(no_branch_q), ''
    else:
        gbranch, number = '', ''
    selected_card = next((c for c in branch_cards if c['key'] == gbranch), None)

    # KPIs: ONE aggregate on the filtered calls.
    today_start = _local_day_start(timezone.localdate())
    kpi = rows_qs.aggregate(total=Count('id'), unique=Count('lead_id', distinct=True),
                            new=Count('id', filter=Q(is_new_lead=True)),
                            today=Count('id', filter=Q(occurred_at__gte=today_start,
                                                       occurred_at__lt=today_start + timedelta(days=1))))
    kpi['repeat'] = kpi['total'] - kpi['new']

    lead_related = ('lead', 'lead__branch', 'lead__assigned_telecaller', 'lead__assigned_counselor',
                    'lead__assigned_branch_head', 'lead__assigned_sales_head')
    if g.get('export') == 'csv':
        return _export_csv(rows_qs.select_related('branch', *lead_related).order_by('-occurred_at', '-id'))

    if view_mode == 'calls':
        page = Paginator(rows_qs.select_related('branch', *lead_related).order_by('-occurred_at', '-id'),
                         PAGE_SIZE).get_page(g.get('page'))
        enquiries = list(page.object_list)
        events, recordings = _call_events(enquiries)
        for e in enquiries:
            e.detail = _call_detail(e, events.get(e.pk), recordings)
            e.caller_display = clean_caller_name(e.lead.name, e.lead.phone)
        page.object_list = enquiries
    else:
        grouped = (rows_qs.values('lead_id')
                   .annotate(calls=Count('id'), last_call=Max('occurred_at'),
                             new_calls=Count('id', filter=Q(is_new_lead=True)))
                   .order_by('-last_call', '-lead_id'))
        page = Paginator(grouped, PAGE_SIZE).get_page(g.get('page'))
        groups = list(page.object_list)
        ids = [r['lead_id'] for r in groups]
        leads = {ld.pk: ld for ld in Lead.objects.filter(pk__in=ids).select_related(
            'branch', 'assigned_telecaller', 'assigned_counselor', 'assigned_branch_head', 'assigned_sales_head')}
        calls = list(rows_qs.filter(lead_id__in=ids).select_related('branch').order_by('-occurred_at', '-id'))
        events, recordings = _call_events(calls)
        per_lead = {}
        for e in calls:
            per_lead.setdefault(e.lead_id, []).append(_call_detail(e, events.get(e.pk), recordings))
        rows = []
        for r in groups:
            lead = leads.get(r['lead_id'])
            if lead is None:
                continue
            lead_calls = per_lead.get(lead.pk, [])
            last = lead_calls[0]['enquiry'] if lead_calls else None
            rows.append({
                'lead': lead,
                'caller': clean_caller_name(lead.name, lead.phone),
                'calls': r['calls'],
                'last_call': r['last_call'],
                'is_new': r['new_calls'] > 0,
                'branch': (last.branch.name if last and last.branch_id else
                           lead.branch.name if lead.branch_id else ''),
                'number': last.google_call_number if last else '',
                'owner': lead.owner_summary,
                'call_list': lead_calls,
            })
        page.object_list = rows

    params = g.copy()
    params.pop('page', None)
    base_params = params.copy()
    for k in ('gbranch', 'number'):
        base_params.pop(k, None)
    date_params = params.copy()
    for k in ('range', 'date_from', 'date_to'):
        date_params.pop(k, None)
    view_params = params.copy()
    view_params.pop('view', None)

    return render(request, 'admin/google_call_leads.html', {
        'page': page,
        'view_mode': view_mode,
        'kpi': kpi,
        'pills': [c for c in branch_cards if c['count']],
        'branch_cards': branch_cards,
        'no_branch_card': {'count': counts['b_none'], 'leads': counts['bl_none']},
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
        'view_query': view_params.urlencode(),
        'lead_url_name': 'admin_lead_detail' if user.is_admin_user else 'manager_lead_detail',
        'has_filters': bool(q or status_filter or kind or gbranch or active_range),
    })


def _csv_text(value):
    """Free text from callers can start with = + - @ (spreadsheet formulas): prefix it with a quote."""
    text = str(value or '')
    return f"'{text}" if text[:1] in ('=', '+', '-', '@') else text


def _export_csv(qs):
    resp = HttpResponse(content_type='text/csv; charset=utf-8')
    resp['Content-Disposition'] = f'attachment; filename="google_call_leads_{timezone.localdate().isoformat()}.csv"'
    resp.write('﻿')
    w = csv.writer(resp)
    w.writerow(['Call time', 'Caller', 'Phone', 'Google number', 'Branch', 'New/Repeat', 'Lead ID',
                'First source', 'Owner', 'Owner role', 'Lead status', 'Duration', 'Answered by'])
    rows = list(qs)
    events, recordings = _call_events(rows)
    for e in rows:
        d = _call_detail(e, events.get(e.pk), recordings)
        lead = e.lead
        owner = lead.owner_summary
        w.writerow([
            timezone.localtime(e.occurred_at).strftime('%Y-%m-%d %H:%M'), _csv_text(clean_caller_name(lead.name, lead.phone)),
            lead.phone, e.google_call_number, e.branch.name if e.branch_id else (lead.branch.name if lead.branch_id else ''),
            'New' if e.is_new_lead else 'Repeat', lead.pk, lead.source, owner.get('name', ''), owner.get('kind', ''),
            lead.get_status_display(), d['duration'], d['answered_by'],
        ])
    return resp
