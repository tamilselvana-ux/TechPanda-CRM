from __future__ import annotations

"""
Tag old TeleCRM-imported leads as Google Call leads.

TeleCRM never stored which branch number a call came in on, so a lead is treated
as an old Google Call lead when:
  * its first TeleCRM action was an INCOMING_CALL or MISSED_CALL (the caller rang a
    branch phone, which are the Google Call numbers), or
  * staff tagged it "google" in the lead name (excluding "google sheet" leads).

The number is the branch's primary Google Call number, where the branch comes from
(in order): the staff member who took that first call / added the lead, the CRM
lead's branch, then the TeleCRM preferred/base branch. Only empty
google_call_number fields are filled; each change is marked in
custom_fields['google_call_backfill'] so it can be audited or undone (--undo).
"""

import re
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from leads.constants import get_google_call_numbers_for_branch
from leads.models import Lead
from telecrm_sync.models import TeleCRMAction, TeleCRMLead, TeleCRMUser

INBOUND_TYPES = ('INCOMING_CALL', 'MISSED_CALL')
GOOGLE_NAME_RE = re.compile(r'google', re.I)
EXCLUDE_NAME_RE = re.compile(r'google\s*sheet', re.I)
MARKER = 'google_call_backfill'

# TeleCRM staff-name branch suffixes / words -> branch name
STAFF_BRANCH_TOKENS = (
    (re.compile(r'_an\b|anna\s*nagar', re.I), 'Anna Nagar'),
    (re.compile(r'_vel\b|velachery', re.I), 'Velachery'),
    (re.compile(r'_tn\b|t\.?\s*nagar', re.I), 'T. Nagar'),
    (re.compile(r'_tm\b|tambaram', re.I), 'Tambaram'),
    (re.compile(r'_pr\b|porur', re.I), 'Porur'),
    (re.compile(r'_omr\b|sholinganallur', re.I), 'Sholinganallur'),
    (re.compile(r'_koc\b|kochi|cochin', re.I), 'Kochi'),
    (re.compile(r'_cmb\b|coimbatore', re.I), 'Coimbatore'),
)


def _branch_from_staff_name(name):
    for pat, branch in STAFF_BRANCH_TOKENS:
        if pat.search(name or ''):
            return branch
    return None


class Command(BaseCommand):
    help = ("DEPRECATED: use backfill_lead_enquiries (Google Call Leads now lists LeadEnquiry rows). "
            "Mark old TeleCRM inbound-call / 'google'-tagged leads as Google Call leads with their branch number.")

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report only, change nothing.')
        parser.add_argument('--undo', action='store_true', help='Clear numbers previously set by this command.')
        parser.add_argument('--verbose-list', action='store_true', help='Print every lead that would be tagged.')

    def handle(self, *args, **opts):
        if opts['undo']:
            return self._undo(opts['dry_run'])

        dry = opts['dry_run']
        uid_branch, email_branch = self._staff_branches()

        # First action per TeleCRM lead
        first_action = {}
        for lid, typ, uid in (TeleCRMAction.objects.order_by('occurred_at', 'id')
                              .values_list('lead_id', 'type', 'employee_uid').iterator(chunk_size=5000)):
            if lid not in first_action:
                first_action[lid] = (typ, uid)

        reasons = Counter()
        branch_src = Counter()
        by_number = Counter()
        skipped = Counter()
        updates = []

        mirrors = TeleCRMLead.objects.exclude(crm_lead=None).select_related('crm_lead', 'crm_lead__branch')
        for t in mirrors.iterator(chunk_size=500):
            lead = t.crm_lead
            fields = (t.raw or {}).get('fields') or {}
            name = str(fields.get('name') or lead.name or '')
            typ, uid = first_action.get(t.id, ('', ''))

            if typ in INBOUND_TYPES:
                reason = f'first action {typ}'
            elif GOOGLE_NAME_RE.search(name) and not EXCLUDE_NAME_RE.search(name):
                reason = 'tagged "google" in name'
            else:
                continue

            if lead.google_call_number:
                skipped['already has number'] += 1
                continue

            number, src, stop = '', '', ''
            for label, branch in (
                ('staff branch', uid_branch.get(uid)),
                ('telecrm assignee branch', email_branch.get(str((t.raw or {}).get('employeeid') or '').strip().lower())),
                ('lead branch', lead.branch),
                ('telecrm preferred branch', fields.get('preferred_branch') or (lead.custom_fields or {}).get('telecrm_preferred_branch')),
                ('telecrm base branch', fields.get('base_branch') or (lead.custom_fields or {}).get('telecrm_base_branch')),
            ):
                if not branch:
                    continue
                number = get_google_call_numbers_for_branch(branch)
                if number:
                    src = label
                    break
                if label in ('staff branch', 'telecrm assignee branch'):
                    # Known branch with no Google Call number (e.g. Coimbatore): don't guess another.
                    stop = f'{label} is {getattr(branch, "name", branch)}'
                    break

            if not number:
                why = stop or 'no branch found'
                skipped[why] += 1
                if opts['verbose_list']:
                    self.stdout.write(f"  SKIP #{lead.pk} {name!r}: {reason}, {why}")
                continue

            reasons[reason.split(' ')[0] if reason.startswith('tagged') else reason] += 1
            branch_src[src] += 1
            by_number[number] += 1
            cf = dict(lead.custom_fields or {}) if isinstance(lead.custom_fields, dict) else {}
            cf[MARKER] = {'reason': reason, 'branch_from': src, 'telecrm_id': t.telecrm_id}
            lead.custom_fields = cf
            lead.google_call_number = number
            updates.append(lead)
            if opts['verbose_list']:
                self.stdout.write(f"  #{lead.pk} {name[:30]!r}: {number} ({reason}; {src})")

        self.stdout.write(self.style.NOTICE(f"{'Would tag' if dry else 'Tagging'} {len(updates)} leads"))
        self.stdout.write(f"  why:          {dict(reasons)}")
        self.stdout.write(f"  branch from:  {dict(branch_src)}")
        self.stdout.write(f"  skipped:      {dict(skipped)}")
        self.stdout.write("  per number:")
        for num, n in sorted(by_number.items(), key=lambda x: -x[1]):
            self.stdout.write(f"    {num}: {n}")

        if dry or not updates:
            return
        with transaction.atomic():
            # bulk_update skips auto_now, so updated_at is left untouched.
            Lead.objects.bulk_update(updates, ['google_call_number', 'custom_fields'], batch_size=500)
        self.stdout.write(self.style.SUCCESS(f"Updated {len(updates)} leads."))

    def _staff_branches(self):
        """Map TeleCRM employee UIDs and emails to CRM branches (read-only).

        Uses TeleCRMUser links when present; otherwise infers UID -> email the same way
        telecrm_remap_actions does (the email of the lead owner a UID works on most).
        """
        from accounts.models import User

        email_branch = {
            (u.email or '').strip().lower(): u.branch
            for u in User.objects.exclude(email='').exclude(branch=None).select_related('branch')
        }
        # TeleCRM staff names carry a branch suffix ("Eswari P_AN", "Aravindh_VEL"); prefer it.
        for u in TeleCRMUser.objects.exclude(email=''):
            b = _branch_from_staff_name(u.name)
            if b:
                email_branch[u.email.strip().lower()] = b
        uid_branch = {}
        for u in TeleCRMUser.objects.select_related('crm_user__branch'):
            b = (_branch_from_staff_name(u.name)
                 or (u.crm_user.branch if u.crm_user_id else None)
                 or email_branch.get((u.email or '').lower()))
            if b:
                uid_branch[u.uid] = b

        co = defaultdict(Counter)
        for uid, lead_raw in (TeleCRMAction.objects
                              .filter(type__in=('OUTGOING_CALL', 'INCOMING_CALL', 'USER_NOTE', 'TASK_CREATION_ACTION'))
                              .exclude(employee_uid='').exclude(employee_uid__startswith='__')
                              .values_list('employee_uid', 'lead__raw').iterator(chunk_size=5000)):
            if uid in uid_branch or not isinstance(lead_raw, dict):
                continue
            owner = str(lead_raw.get('employeeid') or '').strip().lower()
            if '@' in owner:
                co[uid][owner] += 1
        for uid, cnt in co.items():
            email, _ = cnt.most_common(1)[0]
            if email in email_branch:
                uid_branch[uid] = email_branch[email]
        return uid_branch, email_branch

    def _undo(self, dry):
        qs = Lead.objects.filter(**{f'custom_fields__has_key': MARKER})
        leads = list(qs)
        for lead in leads:
            cf = dict(lead.custom_fields)
            cf.pop(MARKER, None)
            lead.custom_fields = cf
            lead.google_call_number = ''
        self.stdout.write(f"{'Would clear' if dry else 'Clearing'} {len(leads)} leads")
        if not dry and leads:
            Lead.objects.bulk_update(leads, ['google_call_number', 'custom_fields'], batch_size=500)
