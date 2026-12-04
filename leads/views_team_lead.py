from __future__ import annotations

"""
Telecaller Lead pages: dashboard (landing page), team leads list with bulk reassign, lead page (status, notes,
follow-ups, reassign), team call log and the telecaller on-duty toggle.
Every view requires UserRole.TELECALLER_LEAD (403 otherwise) and checks the team scope on every object
(accounts.team_lead); the middleware additionally refuses every URL that is not on the role's allow-list.
"""

from datetime import datetime, time, timedelta
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import User, UserRole
from accounts.team_lead import in_scope, is_team_lead, is_team_telecaller, lead_scope_q, team_telecallers, unassigned_q
from activities.utils import log_activity
from calls.models import CallHistory
from followups.models import FollowUp, FollowUpStatus

from .handoff_service import change_lead_status, reassign_lead
from .models import Lead, LeadAssignmentHistory, LeadStatus, LeadStatusHistory

NOT_CALLED_MINUTES = 30
INTERESTED_STATUSES = (LeadStatus.INTERESTED,)
WALKIN_STATUSES = (LeadStatus.VISIT_SCHEDULED,)
ENROLLED_STATUSES = (LeadStatus.ENROLLED, LeadStatus.CONVERTED)
LEAD_METRICS = ('assigned', 'not_called', 'interested', 'walkins', 'enrolled', 'due', 'overdue')
CALL_METRICS = ('calls', 'connected', 'talk')
MAX_BULK = 500


def team_lead_required(view_func):
    @wraps(view_func)
    @login_required
    def wrapped(request, *args, **kwargs):
        if not is_team_lead(request.user):
            raise PermissionDenied("Only Telecaller Leads can open this page.")
        return view_func(request, *args, **kwargs)
    return wrapped


# ------------------------------------------------------------------ helpers
def _parse_day(value):
    try:
        return datetime.strptime(str(value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def date_range(request):
    """(from_date, to_date, start_dt, end_dt): ?from / ?to (YYYY-MM-DD), default today; end exclusive."""
    today = timezone.localdate()
    d_from = _parse_day(request.GET.get('from')) or today
    d_to = _parse_day(request.GET.get('to')) or d_from
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    start = timezone.make_aware(datetime.combine(d_from, time.min))
    end = timezone.make_aware(datetime.combine(d_to + timedelta(days=1), time.min))
    return d_from, d_to, start, end


def _lead_metric_q(metric, tc_ids, start, end, d_from, d_to):
    """Q over Lead for a lead-based dashboard metric (same definitions as the dashboard counts)."""
    if metric in ('assigned', 'not_called'):
        q = Q(assigned_telecaller_id__in=tc_ids, assigned_at__gte=start, assigned_at__lt=end)
        if metric == 'not_called':
            q &= Q(assigned_at__lte=timezone.now() - timedelta(minutes=NOT_CALLED_MINUTES))
            q &= ~Q(Exists(CallHistory.objects.filter(
                lead_id=OuterRef('pk'), call_started_at__gte=OuterRef('assigned_at'),
                call_started_at__lte=OuterRef('assigned_at') + timedelta(minutes=NOT_CALLED_MINUTES))))
        return q
    if metric in ('interested', 'walkins', 'enrolled'):
        statuses = {'interested': INTERESTED_STATUSES, 'walkins': WALKIN_STATUSES, 'enrolled': ENROLLED_STATUSES}[metric]
        return Q(assigned_telecaller_id__in=tc_ids, id__in=LeadStatusHistory.objects.filter(
            new_status__in=statuses, created_at__gte=start, created_at__lt=end).values('lead_id'))
    if metric in ('due', 'overdue'):
        fu = FollowUp.objects.filter(status=FollowUpStatus.PENDING, telecaller_id__in=tc_ids)
        fu = (fu.filter(follow_up_date__gte=d_from, follow_up_date__lte=d_to) if metric == 'due'
              else fu.filter(follow_up_date__lt=timezone.localdate()))
        return Q(id__in=fu.values('lead_id'))
    return Q()


def _per_tc(qs, field, **agg):
    return {row[field]: row for row in qs.order_by().values(field).annotate(**agg)}


def dashboard_rows(user, d_from, d_to, start, end):
    """One row per team telecaller: every metric, a handful of GROUP BY queries for the whole team."""
    tcs = list(team_telecallers(user, active_only=True).values('id', 'first_name', 'last_name', 'username',
                                                                'is_on_duty'))
    ids = [t['id'] for t in tcs]
    leads = Lead.objects.all()
    counts = {}
    for metric in ('assigned', 'not_called', 'interested', 'walkins', 'enrolled', 'due', 'overdue'):
        q = _lead_metric_q(metric, ids, start, end, d_from, d_to)
        if metric in ('due', 'overdue'):
            fu = FollowUp.objects.filter(status=FollowUpStatus.PENDING, telecaller_id__in=ids)
            fu = (fu.filter(follow_up_date__gte=d_from, follow_up_date__lte=d_to) if metric == 'due'
                  else fu.filter(follow_up_date__lt=timezone.localdate()))
            counts[metric] = {r['telecaller_id']: r['n'] for r in _per_tc(fu, 'telecaller_id', n=Count('id')).values()}
        else:
            counts[metric] = {r['assigned_telecaller_id']: r['n'] for r in
                              _per_tc(leads.filter(q), 'assigned_telecaller_id', n=Count('id', distinct=True)).values()}
    calls = _per_tc(CallHistory.objects.filter(caller_id__in=ids, call_started_at__gte=start, call_started_at__lt=end),
                    'caller_id', calls=Count('id'), connected=Count('id', filter=Q(duration__gt=0)), talk=Sum('duration'))
    rows = []
    for t in tcs:
        c = calls.get(t['id'], {})
        rows.append({
            'id': t['id'], 'name': f"{t['first_name']} {t['last_name']}".strip() or t['username'],
            'on_duty': t['is_on_duty'],
            **{m: counts[m].get(t['id'], 0) for m in counts},
            'calls': c.get('calls', 0), 'connected': c.get('connected', 0), 'talk': c.get('talk') or 0,
        })
    totals = {k: sum(r[k] for r in rows) for k in (*counts, 'calls', 'connected', 'talk')}
    return rows, totals


def _talk(seconds):
    seconds = int(seconds or 0)
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m" if seconds >= 3600 else f"{seconds // 60}m {seconds % 60:02d}s"


# ------------------------------------------------------------------ pages
@team_lead_required
def team_lead_dashboard(request):
    from .page_counters import cached
    d_from, d_to, start, end = date_range(request)
    rows, totals = cached(('team-lead-dash', request.user.pk, d_from, d_to),
                          lambda: dashboard_rows(request.user, d_from, d_to, start, end))
    for r in rows:
        r['talk_display'] = _talk(r['talk'])
    unassigned = cached(('team-lead-unassigned', request.user.pk),
                        lambda: Lead.objects.filter(unassigned_q()).count())
    return render(request, 'team_lead/dashboard.html', {
        'rows': rows, 'totals': totals, 'talk_total': _talk(totals['talk']), 'unassigned_count': unassigned,
        'd_from': d_from, 'd_to': d_to, 'is_today': d_from == d_to == timezone.localdate(),
        'range_query': f"from={d_from.isoformat()}&to={d_to.isoformat()}",
        'not_called_minutes': NOT_CALLED_MINUTES,
    })


def team_leads_qs(request):
    """The team's leads filtered by ?tc= (id or 'unassigned'), ?status=, ?q=, ?metric= (+ ?from/?to)."""
    user = request.user
    team = team_telecallers(user)
    team_ids = list(team.values_list('id', flat=True))
    qs = Lead.objects.filter(lead_scope_q(user))
    tc = request.GET.get('tc', '').strip()
    if tc == 'unassigned':
        qs = qs.filter(unassigned_q())
        tc_ids = []
    elif tc.isdigit():
        if int(tc) not in team_ids:
            raise PermissionDenied("That telecaller is not in your team.")
        qs = qs.filter(assigned_telecaller_id=int(tc))
        tc_ids = [int(tc)]
    else:
        tc_ids = team_ids
    metric = request.GET.get('metric', '').strip()
    if metric in LEAD_METRICS:
        d_from, d_to, start, end = date_range(request)
        qs = qs.filter(_lead_metric_q(metric, tc_ids, start, end, d_from, d_to))
    status = request.GET.get('status', '').strip()
    if status:
        qs = qs.filter(status=status)
    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=q) | Q(email__icontains=q))
    return qs


@team_lead_required
def team_lead_leads(request):
    qs = team_leads_qs(request)
    paginator = CachedCountPaginator(qs.order_by('-assigned_at', '-created_at', '-id').values_list('id', flat=True), 25)
    paginator.count_key = ('team-lead-leads-count', request.user.pk,
                           '&'.join(f'{k}={v}' for k, v in sorted(request.GET.items()) if k != 'page'))
    page = paginator.get_page(request.GET.get('page'))
    ids = list(page.object_list)
    rows = {ld.pk: ld for ld in Lead.objects.filter(id__in=ids).select_related('assigned_telecaller', 'branch')}
    page.object_list = [rows[i] for i in ids if i in rows]
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'team_lead/leads.html', {
        'page_obj': page, 'telecallers': team_telecallers(request.user, active_only=True),
        'statuses': LeadStatus.choices, 'page_query': params.urlencode(),
        'f': {k: request.GET.get(k, '') for k in ('tc', 'status', 'q', 'metric', 'from', 'to')},
        'metric_label': dict(METRIC_LABELS).get(request.GET.get('metric', ''), ''),
    })


class CachedCountPaginator(Paginator):
    """Paginator whose total is cached 60 s per user + filters (leads/page_counters.py)."""
    count_key = None

    @property
    def count(self):
        if not hasattr(self, '_cached_total'):
            from .page_counters import cached
            self._cached_total = (cached(self.count_key, lambda: self.object_list.count())
                                  if self.count_key else self.object_list.count())
        return self._cached_total


METRIC_LABELS = (
    ('assigned', 'Leads assigned'), ('not_called', f'New leads not called within {NOT_CALLED_MINUTES} min'),
    ('interested', 'Interested'), ('walkins', 'Walk-ins booked'), ('enrolled', 'Enrolled'),
    ('due', 'Follow-ups due'), ('overdue', 'Follow-ups overdue'),
)


def _scoped_lead(request, pk):
    lead = get_object_or_404(Lead, pk=pk)
    if not in_scope(request.user, lead):
        raise PermissionDenied("This lead is not in your team.")
    return lead


@team_lead_required
def team_lead_lead_detail(request, pk):
    lead = _scoped_lead(request, pk)
    from drive.services import get_user_recordings_queryset
    calls = list(CallHistory.objects.filter(lead=lead).select_related('caller').order_by('-call_started_at')[:50])
    recordings = list(get_user_recordings_queryset(request.user).filter(lead=lead).order_by('-id')[:50])
    return render(request, 'team_lead/lead_detail.html', {
        'lead': lead,
        'statuses': [c for c in LeadStatus.choices if c[0] not in ENROLLED_STATUSES],
        'followups': lead.followups.order_by('-follow_up_date', '-id')[:50],
        'calls': calls, 'recordings': recordings,
        'history': LeadAssignmentHistory.objects.filter(lead=lead).select_related(
            'from_user', 'to_user', 'assigned_by').order_by('-created_at')[:30],
        'status_history': lead.status_history.select_related('changed_by').order_by('-created_at')[:30]
        if hasattr(lead, 'status_history') else [],
        'telecallers': team_telecallers(request.user, active_only=True),
        'today': timezone.localdate(),
    })


@team_lead_required
@require_POST
def team_lead_lead_action(request, pk):
    """POST action=status | note | followup_add | followup_done | followup_cancel."""
    lead = _scoped_lead(request, pk)
    action = request.POST.get('action', '')
    back = reverse('team_lead_lead_detail', args=[lead.pk])
    if action == 'status':
        new_status = request.POST.get('status', '').strip()
        if new_status not in dict(LeadStatus.choices):
            messages.error(request, "Choose a valid status.")
            return redirect(back)
        change_lead_status(lead, new_status, request.user,
                           remarks=request.POST.get('remarks', '').strip() or 'Updated by telecaller lead')
        messages.success(request, f"Status changed to {new_status}.")
    elif action == 'note':
        text = request.POST.get('note', '').strip()
        if not text:
            messages.error(request, "Write a note first.")
            return redirect(back)
        stamp = timezone.localtime().strftime('%d %b %Y %H:%M')
        who = request.user.get_full_name() or request.user.username
        lead.notes = f"{lead.notes or ''}\n[Note {stamp} by {who}]: {text}".strip()
        lead.save(update_fields=['notes', 'updated_at'])
        messages.success(request, "Note added.")
    elif action == 'followup_add':
        day = _parse_day(request.POST.get('follow_up_date'))
        if not day:
            messages.error(request, "Choose a follow-up date.")
            return redirect(back)
        tm = None
        try:
            tm = datetime.strptime(request.POST.get('follow_up_time', '').strip(), '%H:%M').time()
        except ValueError:
            pass
        FollowUp.objects.create(lead=lead, telecaller=lead.assigned_telecaller, assigned_user=lead.assigned_telecaller,
                                follow_up_date=day, follow_up_time=tm, status=FollowUpStatus.PENDING,
                                notes=request.POST.get('notes', '').strip())
        messages.success(request, "Follow-up scheduled.")
    elif action in ('followup_done', 'followup_cancel'):
        fu = get_object_or_404(FollowUp, pk=request.POST.get('followup_id') or 0, lead=lead)
        fu.status = FollowUpStatus.COMPLETED if action == 'followup_done' else FollowUpStatus.CANCELLED
        fu.save(update_fields=['status', 'updated_at'])
        messages.success(request, "Follow-up updated.")
    else:
        messages.error(request, "Unknown action.")
        return redirect(back)
    log_activity(request.user, f"Team lead: {action}", f"Lead #{lead.pk} {lead.name}", 'Lead', str(lead.pk), request)
    return redirect(back)


@team_lead_required
@require_POST
def team_lead_reassign(request):
    """Reassign one or many leads (lead_ids) to a team telecaller; reason required; one history row per lead."""
    reason = request.POST.get('reason', '').strip()
    target = User.objects.filter(pk=request.POST.get('telecaller_id') or 0).first()
    ids = [int(i) for i in request.POST.getlist('lead_ids') if str(i).isdigit()][:MAX_BULK]
    back = request.POST.get('next') or reverse('team_lead_leads')
    if not back.startswith('/'):
        back = reverse('team_lead_leads')
    wants_json = request.headers.get('x-requested-with') == 'XMLHttpRequest'

    def fail(msg, status=400):
        if wants_json:
            return JsonResponse({'success': False, 'error': msg}, status=status)
        messages.error(request, msg)
        return redirect(back)

    if not reason:
        return fail("A reason is required to reassign leads.")
    if not ids:
        return fail("Select at least one lead.")
    if target is None or not is_team_telecaller(request.user, target) or not target.is_active:
        return fail("Choose an active telecaller from your team.", 403)
    leads = list(Lead.objects.filter(id__in=ids))
    if len(leads) != len(set(ids)) or not all(in_scope(request.user, ld) for ld in leads):
        return fail("Some of these leads are not in your team.", 403)
    now = timezone.now()
    moved = 0
    with transaction.atomic():
        for ld in leads:
            if ld.assigned_telecaller_id == target.pk:
                continue
            previous = ld.assigned_telecaller
            reassign_lead(ld, to_user=target, to_role='TELECALLER', reason=reason[:255], assigned_by=request.user)
            if previous is not None:
                # reassign_lead takes "from" from current_owner_type, which older assignment paths left as
                # unassigned; the previous telecaller is the real "from" here.
                row = LeadAssignmentHistory.objects.filter(lead=ld, assigned_by=request.user).order_by('-pk').first()
                if row and row.from_user_id is None:
                    LeadAssignmentHistory.objects.filter(pk=row.pk).update(from_user=previous, from_role='TELECALLER')
            Lead.objects.filter(pk=ld.pk).update(assignment_status='Assigned', assigned_at=now,
                                                pending_assignment_reason='')
            moved += 1
    log_activity(request.user, "Team lead reassign",
                 f"{moved} lead(s) to {target.get_full_name() or target.username}: {reason[:200]}", 'Lead', '', request)
    msg = f"{moved} lead(s) reassigned to {target.get_full_name() or target.username}."
    if wants_json:
        return JsonResponse({'success': True, 'moved': moved, 'message': msg})
    messages.success(request, msg)
    return redirect(back)


@team_lead_required
def team_lead_calls(request):
    d_from, d_to, start, end = date_range(request)
    ids = list(team_telecallers(request.user).values_list('id', flat=True))
    tc = request.GET.get('tc', '').strip()
    if tc.isdigit():
        if int(tc) not in ids:
            raise PermissionDenied("That telecaller is not in your team.")
        ids = [int(tc)]
    qs = CallHistory.objects.filter(caller_id__in=ids, call_started_at__gte=start, call_started_at__lt=end)
    if request.GET.get('connected') == '1':
        qs = qs.filter(duration__gt=0)
    # Two-step page: the page's call ids from the (caller, time) index, then those 50 rows with lead + caller.
    page = Paginator(qs.order_by('-call_started_at', '-id').values_list('id', flat=True), 50).get_page(
        request.GET.get('page'))
    page_ids = list(page.object_list)
    rows = {c.pk: c for c in CallHistory.objects.filter(id__in=page_ids).select_related('lead', 'caller')}
    from drive.models import CallRecording
    with_recording = set(CallRecording.objects.filter(
        lead_id__in={r.lead_id for r in rows.values() if r.lead_id}).values_list('lead_id', flat=True))
    page.object_list = [rows[i] for i in page_ids if i in rows]
    for c in page.object_list:
        c.has_recording = c.lead_id in with_recording
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'team_lead/calls.html', {
        'page_obj': page, 'telecallers': team_telecallers(request.user, active_only=True),
        'd_from': d_from, 'd_to': d_to, 'page_query': params.urlencode(),
        'f': {k: request.GET.get(k, '') for k in ('tc', 'connected')},
    })


@team_lead_required
@require_POST
def team_lead_duty_toggle(request, pk):
    tc = get_object_or_404(User, pk=pk)
    if not is_team_telecaller(request.user, tc):
        raise PermissionDenied("That telecaller is not in your team.")
    tc.is_on_duty = not tc.is_on_duty
    tc.save(update_fields=['is_on_duty'])
    log_activity(request.user, "Team lead duty toggle",
                 f"{tc.get_full_name() or tc.username}: {'On Duty' if tc.is_on_duty else 'Out of Office'}",
                 'User', str(tc.pk), request)
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'is_on_duty': tc.is_on_duty})
    return redirect(request.POST.get('next') if str(request.POST.get('next', '')).startswith('/')
                    else reverse('team_lead_dashboard'))
