from __future__ import annotations

"""
fix/dashboard-latency: admin dashboard performance tables use one GROUP BY per table (no leads x calls x
follow-ups join), KPI counts are combined; the reception desk batches its per-lead checks; query counts do not
grow with the number of rows.
"""

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallHistory
from followups.models import FollowUp
from leads.models import Lead, LeadAssignmentHistory, LeadStatus


class AdminDashboardTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(username='dl_admin', password='x', role=UserRole.ADMIN,
                                              is_staff=True, is_superuser=True)
        self.mgr = User.objects.create_user(username='dl_mgr', password='x', role=UserRole.SALES_HEAD)
        self.tc = User.objects.create_user(username='dl_tc', password='x', role=UserRole.TELECALLER)
        self.client.force_login(self.admin)

    def make(self, n, start=0):
        for i in range(start, start + n):
            lead = Lead.objects.create(name=f'L{i}', phone=f'98402{i:05d}', assigned_telecaller=self.tc,
                                       assigned_sales_head=self.mgr,
                                       status=LeadStatus.CONVERTED if i % 3 == 0 else LeadStatus.NEW)
            CallHistory.objects.create(lead=lead, caller=self.tc, telecaller=self.tc, manager=self.mgr)
            CallHistory.objects.create(lead=lead, caller=self.tc, telecaller=self.tc)
            FollowUp.objects.create(lead=lead, telecaller=self.tc, manager=self.mgr, follow_up_date=timezone.localdate())

    def test_performance_counts_are_exact(self):
        self.make(6)
        deleted = Lead.objects.create(name='Gone', phone='9840299999', assigned_telecaller=self.tc,
                                      assigned_sales_head=self.mgr)
        Lead.all_objects.filter(pk=deleted.pk).update(is_deleted=True)
        resp = self.client.get(reverse('admin_dashboard'))
        tc = next(t for t in resp.context['telecaller_performance'] if t.pk == self.tc.pk)
        mgr = next(m for m in resp.context['manager_performance'] if m.pk == self.mgr.pk)
        self.assertEqual((tc.lead_count, tc.call_count, tc.followup_count), (6, 12, 6))
        self.assertEqual((mgr.lead_count, mgr.call_count, mgr.followup_count, mgr.converted_count), (6, 6, 6, 2))
        self.assertEqual(resp.context['total_leads'], Lead.objects.count())
        self.assertEqual(resp.context['new_leads'], Lead.objects.filter(status=LeadStatus.NEW).count())

    def test_query_count_does_not_grow_with_data(self):
        self.make(2)
        cache.clear()
        with CaptureQueriesContext(connection) as small:
            self.client.get(reverse('admin_dashboard'))
        self.make(20, start=10)
        cache.clear()
        with CaptureQueriesContext(connection) as big:
            self.client.get(reverse('admin_dashboard'))
        self.assertEqual(len(big.captured_queries), len(small.captured_queries))
        joined = [q['sql'] for q in big.captured_queries
                  if 'calls_callhistory' in q['sql'] and 'followups_followup' in q['sql'] and 'accounts_user' in q['sql']]
        self.assertEqual(joined, [])                                     # no leads x calls x follow-ups join


class ReceptionDeskTests(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='dl_admin2', password='x', role=UserRole.ADMIN,
                                              is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)

    def walkins(self, n, start=0):
        return [Lead.objects.create(name=f'W{i}', phone=f'98403{i:05d}', branch=self.branch, source='Walk-in',
                                    is_offline=True, center_visit_date=timezone.now()) for i in range(start, start + n)]

    def get(self):
        return self.client.get(reverse('receptionist_dashboard'), {'branch': self.branch.pk})

    def test_lead_types_from_batched_checks(self):
        fresh, by_phone, by_email, by_history = self.walkins(4)
        Lead.objects.create(name='Other', phone='9999900001', alternate_phone=by_phone.phone)
        Lead.objects.filter(pk=by_email.pk).update(email='Same@Example.com')
        Lead.objects.create(name='Other2', phone='9999900002', email='same@example.com')
        LeadAssignmentHistory.objects.create(lead=by_history, reason='a')
        LeadAssignmentHistory.objects.create(lead=by_history, reason='b')
        types = {l.pk: l.lead_type for l in self.get().context['page_obj'].object_list}
        self.assertEqual(types[fresh.pk], 'New Lead')
        self.assertEqual(types[by_phone.pk], 'Existing Lead')
        self.assertEqual(types[by_email.pk], 'Existing Lead')
        self.assertEqual(types[by_history.pk], 'Existing Lead')

    def test_query_count_does_not_grow_with_rows(self):
        self.walkins(2)
        self.get()
        with CaptureQueriesContext(connection) as small:
            self.get()
        self.walkins(18, start=10)
        with CaptureQueriesContext(connection) as big:
            resp = self.get()
        self.assertEqual(len(resp.context['page_obj'].object_list), 20)
        self.assertEqual(len(big.captured_queries), len(small.captured_queries))
