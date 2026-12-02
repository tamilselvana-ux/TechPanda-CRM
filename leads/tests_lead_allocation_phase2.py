from __future__ import annotations

"""
Phase 2 - Lead Allocation Setup (fix/lead-allocation):
seeding gone, general rule, equal split + lock, 100% + audit on every save path, untick redistributes,
engine (on leave skipped, no-branch -> Centralized, cascade), Google Call receiver wins, receiver
assignments don't move counters, sheet sync keeps the owner, 3-day retry, Google Sheets page
(disabled connections listed, Enable/Disable POST, JSON errors).
"""

import datetime
from collections import Counter
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from leads.allocation_rules import CENTRAL_BRANCH_NAME, equal_split, resplit
from leads.assignment import assign_new_lead, retry_pending_assignments
from leads.models import (GoogleSheetConnection, Lead, LeadAllocationConfigAudit, LeadStatus,
                          TelecallerLeadSetup)

AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


class AllocBase(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name="T Nagar P2", status="Active")
        self.admin = User.objects.create_user(username="p2_admin", password="x", role=UserRole.ADMIN, is_staff=True)
        self.tcs = [self.tc(f"p2_tc{i}") for i in range(3)]

    def tc(self, username, branch=None, **kw):
        return User.objects.create_user(username=username, password="x", role=UserRole.TELECALLER,
                                        branch=branch or self.branch, **kw)

    def rule(self, tc, pct, branch=None, source='', **kw):
        return TelecallerLeadSetup.objects.create(telecaller=tc, branch=branch or self.branch, source=source,
                                                  assignment_percentage=pct, is_active=pct > 0, **kw)

    def lead(self, n, branch='default', source='Website', **kw):
        return Lead.objects.create(name=f"L{n}", phone=f"98400{n:05d}", source=source,
                                   branch=self.branch if branch == 'default' else branch, **kw)

    def owners(self, leads):
        return Counter(Lead.objects.get(pk=l.pk).assigned_telecaller.username for l in leads)


# ---------------------------------------------------------------- engine
class EngineTests(AllocBase):
    def test_50_30_20_over_10_leads(self):
        for tc, pct in zip(self.tcs, (50, 30, 20)):
            self.rule(tc, pct)
        leads = [self.lead(i) for i in range(10)]
        for l in leads:
            self.assertTrue(assign_new_lead(l, source="Website"))
        self.assertEqual(self.owners(leads), Counter({'p2_tc0': 5, 'p2_tc1': 3, 'p2_tc2': 2}))

    def test_on_leave_telecaller_skipped(self):
        self.rule(self.tcs[0], 50)
        self.rule(self.tcs[1], 50)
        User.objects.filter(pk=self.tcs[0].pk).update(is_on_duty=False)
        leads = [self.lead(i) for i in range(4)]
        for l in leads:
            self.assertTrue(assign_new_lead(l))
        self.assertEqual(self.owners(leads), Counter({'p2_tc1': 4}))

    def test_cascade_source_then_general(self):
        self.rule(self.tcs[0], 90, source='Facebook')          # broken override (90%) -> general rule
        self.rule(self.tcs[1], 100)
        l = self.lead(1, source='Facebook')
        self.assertTrue(assign_new_lead(l))
        self.assertEqual(Lead.objects.get(pk=l.pk).assigned_telecaller, self.tcs[1])
        TelecallerLeadSetup.objects.filter(source='Facebook').update(assignment_percentage=100)
        l2 = self.lead(2, source='Facebook')
        self.assertTrue(assign_new_lead(l2))
        self.assertEqual(Lead.objects.get(pk=l2.pk).assigned_telecaller, self.tcs[0])

    def test_no_branch_uses_centralized(self):
        central, _ = Branch.objects.get_or_create(name=CENTRAL_BRANCH_NAME, defaults={"status": "Active"})   # data migration creates it
        self.rule(self.tcs[2], 100, branch=central)
        l = self.lead(1, branch=None)
        self.assertTrue(assign_new_lead(l))
        l.refresh_from_db()
        self.assertEqual(l.assigned_telecaller, self.tcs[2])
        self.assertIsNone(l.branch)
        self.assertEqual(l.assignment_status, 'Assigned')

    def test_no_branch_without_central_rule_is_pending(self):
        l = self.lead(1, branch=None)
        self.assertFalse(assign_new_lead(l))
        self.assertEqual(Lead.objects.get(pk=l.pk).assignment_status, 'Pending Assignment')


# ---------------------------------------------------------------- receiver / counters / sheet
class ReceiverAndCounterTests(AllocBase):
    def test_google_call_receiver_keeps_lead_and_counters_untouched(self):
        from calls.models import CallDevice
        from calls.sync_services import ingest_calls
        setup = self.rule(self.tcs[0], 100)                 # engine would give it to tc0
        receiver = self.tcs[1]
        device = CallDevice.objects.create(user=receiver)
        ts = int(timezone.now().timestamp() * 1000)
        ingest_calls(device, [{"number": "9840099911", "call_type": "incoming", "timestamp_ms": ts,
                               "duration_sec": 40, "contact_name": "Caller"}])
        lead = Lead.objects.get(phone__endswith="9840099911")
        self.assertEqual(lead.assigned_telecaller, receiver)
        setup.refresh_from_db()
        self.assertEqual(setup.current_leads_assigned, 0)

    def test_direct_assign_does_not_move_counters(self):
        from leads.intake import direct_assign
        setup = self.rule(self.tcs[0], 100)
        direct_assign(self.lead(1), self.tcs[0], reason="Front desk")
        setup.refresh_from_db()
        self.assertEqual(setup.current_leads_assigned, 0)

    def test_sheet_sync_keeps_owner_status(self):
        from services.google_sheets_sync_service import sync_connection
        self.rule(self.tcs[0], 100)
        conn = GoogleSheetConnection.objects.create(
            name="P2 sheet", spreadsheet_url="https://docs.google.com/spreadsheets/d/p2sheet/edit#gid=0",
            spreadsheet_id="p2sheet", gid="0", worksheet_name="Sheet1", branch=self.branch, created_by=self.admin)
        headers = ["Name", "Mobile"]
        res = sync_connection(conn, triggered_by=self.admin, headers=headers,
                              rows=[{"_row_index": 2, "Name": "Sheet Lead", "Mobile": "9840077712"}])
        self.assertTrue(res.get("success"), res)
        lead = Lead.objects.get(phone__endswith="9840077712")
        self.assertIsNotNone(lead.assigned_telecaller)
        self.assertEqual(lead.assignment_status, 'Assigned')


# ---------------------------------------------------------------- retry window
class RetryTests(AllocBase):
    def test_retry_only_recent_not_deleted(self):
        self.rule(self.tcs[0], 100)
        recent = self.lead(1, assignment_status='Pending Assignment')
        old = self.lead(2, assignment_status='Pending Assignment')
        deleted = self.lead(3, assignment_status='Pending Assignment', is_deleted=True)
        Lead.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=4))
        assigned, pending = retry_pending_assignments()
        self.assertEqual((assigned, pending), (1, 0))
        self.assertEqual(Lead.objects.get(pk=recent.pk).assigned_telecaller, self.tcs[0])
        self.assertIsNone(Lead.objects.get(pk=old.pk).assigned_telecaller)
        self.assertIsNone(Lead.all_objects.get(pk=deleted.pk).assigned_telecaller)
        self.assertEqual(retry_pending_assignments(include_older=True), (1, 0))   # old one, never the deleted
        self.assertIsNone(Lead.all_objects.get(pk=deleted.pk).assigned_telecaller)

    @override_settings(ALLOCATION_RETRY_DAYS=3)
    def test_scheduler_command_and_button(self):
        from io import StringIO
        from django.core.management import call_command
        self.rule(self.tcs[0], 100)
        self.lead(1, assignment_status='Pending Assignment')
        out = StringIO()
        call_command('retry_recent_assignments', stdout=out)
        self.assertIn("1 candidate(s) from the last 3 day(s), 1 assigned", out.getvalue())
        self.client.force_login(self.admin)
        old = self.lead(2, assignment_status='Pending Assignment')
        Lead.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=10))
        url = reverse('admin_retry_pending_assignments')
        self.assertEqual(self.client.get(url, {'preview': 1}).json(), {'success': True, 'recent': 0, 'older': 1, 'days': 3})
        self.client.get(url)                                        # a GET never writes
        self.assertIsNone(Lead.objects.get(pk=old.pk).assigned_telecaller)
        self.client.post(url, {'include_older': '1'})                # no second confirm -> nothing
        self.assertIsNone(Lead.objects.get(pk=old.pk).assigned_telecaller)
        self.client.post(url, {'include_older': '1', 'confirm': '1'})
        self.assertEqual(Lead.objects.get(pk=old.pk).assigned_telecaller, self.tcs[0])


# ---------------------------------------------------------------- setup page
class SetupPageTests(AllocBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url = reverse('admin_lead_setup')

    def post_branch(self, pcts, source='__all__', locked=(), **extra):
        data = {'action': 'save_branch_allocation', 'branch_id': self.branch.pk, 'source': source,
                'active_telecallers': [tc.pk for tc in pcts]}
        for tc, pct in pcts.items():
            data[f'percentage_{tc.pk}'] = pct
            data[f'locked_{tc.pk}'] = '1' if tc in locked else '0'
        data.update(extra)
        return self.client.post(self.url, data, **AJAX)

    def test_seeding_gone(self):
        users, branches = User.objects.count(), Branch.objects.count()
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual((User.objects.count(), Branch.objects.count()), (users, branches))
        self.assertFalse(User.objects.filter(username__in=['ravi_tc', 'meena_tc', 'suresh_tc']).exists())
        self.assertContains(resp, 'data-testid="lead-setup-empty-hint"')
        import leads.views as v
        self.assertFalse(hasattr(v, '_seed_default_lead_setup_if_needed'))
        self.assertFalse(hasattr(v, '_fetch_or_seed_google_form_leads'))

    def test_general_rule_is_default_and_saved(self):
        resp = self.client.get(self.url, {'branch_id': self.branch.pk})
        self.assertEqual(resp.context['selected_branch_data']['source'], '')
        self.assertContains(resp, 'All sources')
        r = self.post_branch({self.tcs[0]: 34, self.tcs[1]: 33, self.tcs[2]: 33})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(TelecallerLeadSetup.objects.filter(branch=self.branch, source='', is_active=True).count(), 3)
        self.assertTrue(LeadAllocationConfigAudit.objects.filter(branch=self.branch, source='').exists())

    def test_equal_split_and_lock(self):
        self.assertEqual(equal_split(3), [34, 33, 33])
        rows = [{'id': 1, 'active': True, 'locked': True, 'pct': 50},
                {'id': 2, 'active': True, 'locked': False, 'pct': 0},
                {'id': 3, 'active': True, 'locked': False, 'pct': 0},
                {'id': 4, 'active': False, 'locked': False, 'pct': 40}]
        self.assertEqual([r['pct'] for r in resplit(rows)], [50, 25, 25, 0])
        r = self.post_branch({self.tcs[0]: 50, self.tcs[1]: 25, self.tcs[2]: 25}, locked=[self.tcs[0]])
        self.assertEqual(r.status_code, 200, r.content)
        locks = dict(TelecallerLeadSetup.objects.filter(branch=self.branch, source='').values_list('telecaller__username', 'is_locked'))
        self.assertEqual(locks, {'p2_tc0': True, 'p2_tc1': False, 'p2_tc2': False})

    def test_every_save_path_validates_100_and_audits(self):
        r = self.post_branch({self.tcs[0]: 50, self.tcs[1]: 40})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(TelecallerLeadSetup.objects.exists())
        self.post_branch({self.tcs[0]: 50, self.tcs[1]: 50})
        audits = LeadAllocationConfigAudit.objects.count()
        # Edit modal: 60% for tc0 -> total 110 -> rejected, nothing changed
        r = self.client.post(self.url, {'action': 'save_assignment', 'branch_id': self.branch.pk,
                                        'telecaller_id': self.tcs[0].pk, 'sources': ['__all__'],
                                        'assignment_percentage': 60}, **AJAX)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(TelecallerLeadSetup.objects.get(telecaller=self.tcs[0], source='').assignment_percentage, 50)
        # Inline edit: 70/30 valid -> saved + audit; 70/40 -> rejected
        ids = {s.telecaller_id: s.pk for s in TelecallerLeadSetup.objects.filter(source='')}
        r = self.client.post(self.url, {'action': 'save_all_assignments', f'pct_{ids[self.tcs[0].pk]}': 70,
                                        f'pct_{ids[self.tcs[1].pk]}': 30}, **AJAX)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(LeadAllocationConfigAudit.objects.count(), audits + 1)
        r = self.client.post(self.url, {'action': 'save_all_assignments', f'pct_{ids[self.tcs[1].pk]}': 40}, **AJAX)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(TelecallerLeadSetup.objects.get(pk=ids[self.tcs[1].pk]).assignment_percentage, 30)

    def test_untick_redistributes_after_confirm(self):
        self.post_branch({self.tcs[0]: 50, self.tcs[1]: 50})
        leads = [self.lead(i, assigned_telecaller=self.tcs[0], assignment_status='Assigned') for i in range(3)]
        closed = self.lead(9, assigned_telecaller=self.tcs[0], status=LeadStatus.CONVERTED)
        r = self.post_branch({self.tcs[1]: 100})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()['open_leads'], 3)
        self.assertEqual(self.owners(leads), Counter({'p2_tc0': 3}))           # nothing moved yet
        r = self.post_branch({self.tcs[1]: 100}, confirm_redistribute='1')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.owners(leads), Counter({'p2_tc1': 3}))
        self.assertEqual(Lead.objects.get(pk=closed.pk).assigned_telecaller, self.tcs[0])  # closed lead stays

    def test_save_does_not_reshuffle_assigned_leads(self):
        self.post_branch({self.tcs[0]: 100})
        mine = self.lead(1, assigned_telecaller=self.tcs[0], assignment_status='Assigned', status=LeadStatus.NEW)
        self.post_branch({self.tcs[0]: 50, self.tcs[1]: 50})
        self.assertEqual(Lead.objects.get(pk=mine.pk).assigned_telecaller, self.tcs[0])


# ---------------------------------------------------------------- Google Sheets page
class SheetsPageTests(AllocBase):
    def setUp(self):
        super().setUp()
        self.conn = GoogleSheetConnection.objects.create(
            name="Disabled sheet", spreadsheet_url="https://docs.google.com/spreadsheets/d/offsheet/edit",
            spreadsheet_id="offsheet", worksheet_name="Sheet1", branch=self.branch, created_by=self.admin,
            is_active=False, last_sync_status='Paused')

    def test_disabled_connection_listed_with_toggle(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('admin_offline_leads_list'))
        self.assertContains(resp, 'Disabled sheet')
        self.assertContains(resp, f'data-testid="sheet-toggle-{self.conn.pk}"')
        self.assertContains(resp, 'data-testid="all-connections-disabled"')
        toggle = reverse('admin_google_sheet_toggle', args=[self.conn.pk])
        self.client.get(toggle)                                        # GET never toggles
        self.assertFalse(GoogleSheetConnection.objects.get(pk=self.conn.pk).is_active)
        self.client.post(toggle)
        self.assertTrue(GoogleSheetConnection.objects.get(pk=self.conn.pk).is_active)

    def test_test_link_always_json(self):
        url = reverse('admin_google_sheet_test_new')
        sheet = 'https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEF/edit'
        r = self.client.post(url, {'url': sheet})                      # not signed in -> JSON 401, not a login page
        self.assertEqual((r.status_code, r['Content-Type']), (401, 'application/json'))
        self.client.force_login(self.admin)
        with mock.patch('leads.views.fetch_sheet_data', return_value=([], [])):
            r = self.client.post(url, {'url': sheet})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()['success'])                         # no "Connection successful! 0 column(s)"
        with mock.patch('leads.views.extract_spreadsheet_id', side_effect=RuntimeError("boom")):
            r = self.client.post(url, {'url': sheet})
        self.assertEqual((r.status_code, r['Content-Type']), (500, 'application/json'))
