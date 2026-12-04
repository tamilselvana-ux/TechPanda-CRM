from __future__ import annotations

"""
Lead Allocation Setup - POST handlers for admin_lead_setup (leads/views.py).

Every save path validates that each touched (branch, source) group adds up to exactly 100% (or has no
active row at all) and writes a LeadAllocationConfigAudit row:
  * save_branch_allocation  - the page form: ticked telecallers, % per row, lock per row.
                              source '' / '__all__' = branch GENERAL rule ("All sources", the default).
                              Unticking a telecaller with open leads in the branch needs
                              confirm_redistribute=1 (the page asks with the count); those leads are
                              then redistributed to the remaining telecallers by the engine.
  * save_assignment         - the Edit modal: one telecaller, one or more sources.
  * save_all_assignments    - inline % edits by setup id.
After a save the group's counters restart at 0 and recent Pending leads (ALLOCATION_RETRY_DAYS) of the
branch are assigned. Already-assigned leads are never reshuffled.
"""

from django.contrib import messages
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from accounts.models import User, UserRole
from accounts.permissions import get_accessible_branch_ids
from branches.models import Branch

from .allocation_rules import (
    CENTRAL_BRANCH_NAME, group_error, open_leads_qs, parse_rule_source, redistribute_open_leads,
    reset_group_counters, retry_candidates, snapshot, source_key, source_label, write_audit,
)
from .models import TelecallerLeadSetup

TRUE = ('1', 'true', 'on', 'yes', 'checked')


class _Invalid(Exception):
    def __init__(self, message, status=400, extra=None):
        super().__init__(message)
        self.message, self.status, self.extra = message, status, extra or {}


def _is_ajax(request):
    return (request.headers.get('x-requested-with') == 'XMLHttpRequest'
            or request.content_type == 'application/json')


def _page(branch=None, source=None):
    url = reverse('admin_lead_setup')
    if branch is not None:
        url += f"?branch_id={branch.id}&source={source_key(source or '')}"
    return url


def _reply(request, ok, message, *, status=200, back=None, extra=None):
    if _is_ajax(request):
        payload = {'success': ok, ('message' if ok else 'error'): message}
        payload.update(extra or {})
        return JsonResponse(payload, status=status)
    (messages.success if ok else messages.error)(request, message)
    return redirect(back or _page())


def _check_branch_access(user, branch):
    if not (user.is_admin_user or user.is_superuser) and branch.id not in get_accessible_branch_ids(user):
        raise _Invalid("Access denied: you do not have permission to manage lead allocation for this branch.", 403)


def _check_team_rows(user, changed_telecaller_ids):
    """Telecaller Lead: may only change allocation rows of their own team's telecallers."""
    from accounts.team_lead import is_team_lead, team_telecaller_ids
    if not is_team_lead(user):
        return
    outside = set(changed_telecaller_ids) - set(team_telecaller_ids(user))
    if outside:
        raise _Invalid("Access denied: you can only change the allocation of your own team's telecallers.", 403)


def _assign_recent_pending(branch, user):
    """After a save: assign this branch's recent Pending leads (never already-assigned ones)."""
    from .assignment import assign_new_lead
    qs = retry_candidates(branch=branch)
    if branch.name != CENTRAL_BRANCH_NAME:
        qs = qs.filter(branch=branch)
    assigned = 0
    for lead in list(qs.order_by('id')[:2000]):
        if assign_new_lead(lead, branch=lead.branch, source="Lead Setup saved", triggered_by=user):
            assigned += 1
    return assigned


def handle_lead_setup_post(request, action):
    try:
        if action == 'save_branch_allocation':
            return _save_branch_allocation(request)
        if action == 'save_assignment':
            return _save_assignment(request)
        if action == 'save_all_assignments':
            return _save_all_assignments(request)
    except _Invalid as exc:
        return _reply(request, False, exc.message, status=exc.status, back=request.META.get('HTTP_REFERER'),
                      extra=exc.extra)
    return _reply(request, False, "Unknown action.", status=400)


def _active_rule_source(raw) -> str:
    """'' (All sources) or the name of an ACTIVE channel (Master Setup -> Channels); anything else is refused."""
    from .allocation_rules import GENERAL_SOURCE, allocation_source_names
    source = parse_rule_source(raw)
    if source != GENERAL_SOURCE and source not in allocation_source_names():
        raise _Invalid(f"'{source}' is not an active channel in Master Setup -> Channels.")
    return source


# ------------------------------------------------------------------ page form
def _save_branch_allocation(request):
    branch_id = request.POST.get('branch_id', '')
    if not str(branch_id).isdigit():
        raise _Invalid("Please select a valid branch.")
    branch = get_object_or_404(Branch, pk=int(branch_id))
    _check_branch_access(request.user, branch)
    source = _active_rule_source(request.POST.get('source', ''))
    label = source_label(source)
    back = _page(branch, source)

    active_ids = []
    for raw in request.POST.getlist('active_telecallers'):
        if str(raw).isdigit() and int(raw) not in active_ids:
            active_ids.append(int(raw))
    for k in request.POST.keys():
        if k.startswith('active_tc_') and str(request.POST.get(k)).lower() in TRUE:
            part = k[len('active_tc_'):]
            if part.isdigit() and int(part) not in active_ids:
                active_ids.append(int(part))
    if not active_ids:
        raise _Invalid(f"No telecallers selected for '{branch.name}' ({label}). Tick at least one telecaller.")

    telecallers = {u.id: u for u in User.objects.filter(id__in=active_ids, role=UserRole.TELECALLER)}
    if len(telecallers) != len(active_ids):
        raise _Invalid("Only telecallers can be added to a lead allocation.")

    pct_map, lock_map = {}, {}
    for tc_id in active_ids:
        raw = request.POST.get(f'percentage_{tc_id}') or request.POST.get(f'pct_{tc_id}')
        try:
            pct = int(str(raw).strip())
        except (TypeError, ValueError):
            raise _Invalid(f"Enter a percentage for every ticked telecaller in '{branch.name}' ({label}).")
        if pct < 1 or pct > 100:
            raise _Invalid("Each ticked telecaller needs a percentage between 1 and 100.")
        pct_map[tc_id] = pct
        lock_map[tc_id] = str(request.POST.get(f'locked_{tc_id}', '')).lower() in TRUE
    total = sum(pct_map.values())
    if total != 100:
        raise _Invalid(f"Total allocation for '{branch.name}' ({label}) is {total}%. It must equal exactly 100%.")

    existing = {s.telecaller_id: s for s in TelecallerLeadSetup.objects.filter(branch=branch, source=source)}
    unticked = [s.telecaller for s in existing.values() if s.is_active and s.telecaller_id not in pct_map]
    before = {tc_id: s.assignment_percentage for tc_id, s in existing.items() if s.is_active}
    _check_team_rows(request.user, [tc_id for tc_id in set(before) | set(pct_map)
                                    if before.get(tc_id) != pct_map.get(tc_id)])
    open_count = sum(open_leads_qs(tc, branch).count() for tc in unticked)
    if open_count and str(request.POST.get('confirm_redistribute', '')).lower() not in TRUE:
        names = ', '.join(tc.get_full_name() or tc.username for tc in unticked)
        raise _Invalid(f"{open_count} open lead(s) of {names} in '{branch.name}' will be redistributed to the "
                       f"remaining telecallers. Confirm to continue.", 409,
                       {'needs_confirm': True, 'open_leads': open_count})

    with transaction.atomic():
        previous = snapshot(branch, source)
        for tc_id, pct in pct_map.items():
            row = existing.get(tc_id) or TelecallerLeadSetup(telecaller=telecallers[tc_id], branch=branch, source=source)
            row.assignment_percentage, row.lead_count = pct, 0
            row.is_active, row.is_locked = True, lock_map[tc_id]
            row.save()
        for tc in unticked:
            TelecallerLeadSetup.objects.filter(pk=existing[tc.id].pk).update(
                assignment_percentage=0, lead_count=0, is_active=False, is_locked=False)
        reset_group_counters(branch, source)
        write_audit(branch, source, request.user, previous,
                    f"Saved {label} allocation for {branch.name} (100%)"
                    + (f"; removed {len(unticked)} telecaller(s), {open_count} open lead(s) redistributed" if unticked else ''))
        moved = {'moved': 0, 'pending': 0}
        for tc in unticked:
            r = redistribute_open_leads(tc, branch, request.user)
            moved['moved'] += r['moved']
            moved['pending'] += r['pending']
        assigned = _assign_recent_pending(branch, request.user)

    msg = f"Allocation for '{branch.name}' ({label}) saved (100%)."
    if moved['moved'] or moved['pending']:
        msg += f" {moved['moved']} open lead(s) redistributed" + (f", {moved['pending']} pending" if moved['pending'] else '') + "."
    if assigned:
        msg += f" {assigned} pending lead(s) assigned."
    return _reply(request, True, msg, back=back)


# ------------------------------------------------------------------ Edit modal
def _save_assignment(request):
    sources = request.POST.getlist('sources') or request.POST.getlist('sources[]')
    if not sources and request.POST.get('source') is not None:
        sources = [request.POST.get('source', '')]
    if not sources:
        raise _Invalid("At least one lead source must be selected.")
    branch = Branch.objects.filter(pk=request.POST.get('branch_id') or 0).first()
    if branch is None:
        raise _Invalid("Please select a valid branch.")
    _check_branch_access(request.user, branch)
    telecaller = User.objects.filter(pk=request.POST.get('telecaller_id') or 0, role=UserRole.TELECALLER).first()
    if telecaller is None:
        raise _Invalid("Please select a telecaller.")
    _check_team_rows(request.user, [telecaller.pk])
    try:
        pct = int(str(request.POST.get('assignment_percentage', '0')).strip() or 0)
    except ValueError:
        raise _Invalid("Percentage must be a whole number between 0 and 100.")
    if pct < 0 or pct > 100:
        raise _Invalid("Percentage must be a whole number between 0 and 100.")
    is_active = str(request.POST.get('is_active', '1')).lower() not in ('0', 'false', 'off') and pct > 0

    saved = []
    with transaction.atomic():
        for raw in sources:
            source = _active_rule_source(raw)
            previous = snapshot(branch, source)
            row, _ = TelecallerLeadSetup.objects.get_or_create(telecaller=telecaller, branch=branch, source=source)
            row.assignment_percentage, row.lead_count = (pct if is_active else 0), 0
            row.is_active, row.is_locked = is_active, is_active
            row.save()
            error = group_error(branch, source)
            if error:
                transaction.set_rollback(True)
                raise _Invalid(error + " Adjust the other telecallers on the allocation page.")
            reset_group_counters(branch, source)
            write_audit(branch, source, request.user, previous,
                        f"{telecaller.username}: {pct}% ({'active' if is_active else 'excluded'}) via Edit")
            saved.append(source_label(source))
    name = telecaller.get_full_name() or telecaller.username
    return _reply(request, True, f"Lead setup saved for {name} ({branch.name} - {', '.join(saved)}): {pct}%.",
                  back=_page(branch, parse_rule_source(sources[0])))


# ------------------------------------------------------------------ inline edits
def _save_all_assignments(request):
    changes = {}
    for key, val in request.POST.items():
        if key.startswith('pct_') and key[4:].isdigit():
            try:
                pct = int(str(val).strip() or 0)
            except ValueError:
                raise _Invalid("Percentages must be whole numbers between 0 and 100.")
            if pct < 0 or pct > 100:
                raise _Invalid("Percentages must be whole numbers between 0 and 100.")
            changes[int(key[4:])] = pct
    if not changes:
        raise _Invalid("Nothing to save.")
    rows = list(TelecallerLeadSetup.objects.select_related('branch').filter(pk__in=changes))
    if len(rows) != len(changes):
        raise _Invalid("Some allocation rows no longer exist. Reload the page.")
    for row in rows:
        _check_branch_access(request.user, row.branch)
    _check_team_rows(request.user, [row.telecaller_id for row in rows if changes[row.pk] != row.assignment_percentage])

    groups = {}
    for row in rows:
        groups.setdefault((row.branch_id, row.source), row.branch)
    with transaction.atomic():
        previous = {g: snapshot(b, g[1]) for g, b in groups.items()}
        for row in rows:
            pct = changes[row.pk]
            if pct != row.assignment_percentage:
                row.is_locked = pct > 0
            row.assignment_percentage, row.lead_count = pct, 0
            row.is_active = pct > 0
            row.save(update_fields=['assignment_percentage', 'lead_count', 'is_active', 'is_locked', 'updated_at'])
        for (bid, src), branch in groups.items():
            error = group_error(branch, src)
            if error:
                transaction.set_rollback(True)
                raise _Invalid(error)
        for (bid, src), branch in groups.items():
            reset_group_counters(branch, src)
            write_audit(branch, src, request.user, previous[(bid, src)], "Inline percentage edit")
    return _reply(request, True, "Lead setup configurations saved successfully.")
