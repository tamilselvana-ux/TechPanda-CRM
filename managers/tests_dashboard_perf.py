from __future__ import annotations

"""
Sales head dashboard latency: the telecaller performance table is built from one GROUP BY per table (cached 5 min)
instead of one query joining leads x calls x follow-ups with COUNT(DISTINCT). The numbers must be the same as the
old joined annotations, and every card must keep its old value.
"""

import datetime

from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Q
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User, UserRole
from branches.models import Branch, SalesHeadBranchAccess
from calls.models import CallHistory
from followups.models import FollowUp, FollowUpStatus
from leads.models import Lead


class ManagerDashboardPerfTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.br = Branch.objects.create(name='MD Branch', status='Active')
        cls.other = Branch.objects.create(name='MD Other', status='Active')
        cls.sh = User.objects.create_user(username='md_sh', password='x', role=UserRole.SALES_HEAD, branch=cls.br)
        SalesHeadBranchAccess.objects.create(sales_head=cls.sh, branch=cls.br)
        cls.tcs = [User.objects.create_user(username=f'md_tc{i}', password='x', role=UserRole.TELECALLER, branch=cls.br)
                   for i in range(3)]
        outsider = User.objects.create_user(username='md_out', password='x', role=UserRole.TELECALLER, branch=cls.other)
        today = datetime.date.today()
        k = 0
        for i, tc in enumerate(cls.tcs[:2]):              # tc2 has nothing: must show zeros
            for j in range(3 + i):
                k += 1
                lead = Lead.objects.create(name=f'MD {k}', phone=f'98406{k:05d}', branch=cls.br, assigned_telecaller=tc)
                for status in ('Completed', 'Completed', 'Missed')[: j + 1]:
                    CallHistory.objects.create(lead=lead, telecaller=tc, caller=tc, call_status=status)
                for d in range(j):
                    FollowUp.objects.create(lead=lead, telecaller=tc, assigned_user=tc, status=FollowUpStatus.PENDING,
                                            follow_up_date=today + datetime.timedelta(days=d - 1))
            deleted = Lead.objects.create(name=f'MD del {i}', phone=f'98407{i:05d}', branch=cls.br,
                                          assigned_telecaller=tc)
            CallHistory.objects.create(lead=deleted, telecaller=tc, call_status='Completed')
            FollowUp.objects.create(lead=deleted, telecaller=tc, status=FollowUpStatus.PENDING, follow_up_date=today)
            Lead.all_objects.filter(pk=deleted.pk).update(is_deleted=True)
        Lead.objects.create(name='MD out', phone='9840700099', branch=cls.other, assigned_telecaller=outsider)
        # the manager's own parts of the old ORs: a lead outside their branches, a call / follow-up as manager only
        own = Lead.objects.create(name='MD own', phone='9840700098', branch=None, assigned_sales_head=cls.sh)
        CallHistory.objects.create(lead=own, manager=cls.sh, call_status='Completed')
        FollowUp.objects.create(lead=own, manager=cls.sh, status=FollowUpStatus.PENDING,
                                follow_up_date=today - datetime.timedelta(days=2))

    def setUp(self):
        cache.clear()
        self.client.force_login(self.sh)

    def old_numbers(self):
        """The previous joined COUNT(DISTINCT) annotations, kept here as the reference."""
        qs = User.objects.filter(id__in=[t.id for t in self.tcs]).annotate(
            lead_count=Count('telecaller_leads', filter=Q(telecaller_leads__is_deleted=False), distinct=True),
            call_count=Count('telecaller_calls', distinct=True),
            followup_count=Count('telecaller_followups', distinct=True),
            completed_calls=Count('telecaller_calls', filter=Q(telecaller_calls__call_status='Completed'), distinct=True))
        return {u.id: (u.lead_count, u.call_count, u.followup_count, u.completed_calls) for u in qs}

    def test_performance_table_matches_old_joined_counts(self):
        r = self.client.get(reverse('manager_dashboard'))
        self.assertEqual(r.status_code, 200)
        new = {t.id: (t.lead_count, t.call_count, t.followup_count, t.completed_calls) for t in r.context['telecaller_perf']}
        self.assertEqual(new, self.old_numbers())
        self.assertEqual(new[self.tcs[2].id], (0, 0, 0, 0))
        self.assertEqual(new[self.tcs[0].id][0], 3)          # deleted lead not counted
        self.assertContains(r, 'md_tc0')

    def test_no_joined_count_distinct_and_cached(self):
        url = reverse('manager_dashboard')
        with CaptureQueriesContext(connection) as cold:
            self.client.get(url)
        # the pattern that multiplied rows: COUNT(DISTINCT ...) over joined tables (single-table counts elsewhere
        # on the page, e.g. the sidebar staff badges, are fine)
        bad = [q['sql'][:300] for q in cold.captured_queries
               if 'COUNT(DISTINCT' in q['sql'].upper() and ' JOIN ' in q['sql'].upper()]
        self.assertEqual(bad, [])
        with CaptureQueriesContext(connection) as warm:
            self.client.get(url)
        # cached: the 4 performance GROUP BYs + every card query (3 lead parts, 4 call and 4 follow-up counts)
        self.assertEqual(len(cold.captured_queries) - len(warm.captured_queries), 15)

    def test_cards_unchanged(self):
        r = self.client.get(reverse('manager_dashboard'))
        tc_ids = [t.id for t in self.tcs]
        leads = Lead.objects.filter(Q(branch_id=self.br.id) | Q(assigned_sales_head=self.sh) |
                                    Q(assigned_telecaller_id__in=tc_ids)).distinct()
        calls = CallHistory.objects.filter(Q(manager=self.sh) | Q(telecaller_id__in=tc_ids)).distinct()
        fus = FollowUp.objects.filter(Q(manager=self.sh) | Q(telecaller_id__in=tc_ids)).distinct()
        ctx = r.context
        self.assertEqual(ctx['my_leads_count'], leads.count())
        self.assertEqual(ctx['completed_calls_count'], calls.filter(call_status='Completed').count())
        self.assertEqual(ctx['pending_followups_count'], fus.filter(status=FollowUpStatus.PENDING).count())
        self.assertEqual(ctx['overdue_followups_count'],
                         fus.filter(status=FollowUpStatus.PENDING, follow_up_date__lt=datetime.date.today()).count())
        self.assertEqual([c.id for c in ctx['recent_calls']],
                         list(calls.order_by('-created_at', '-id').values_list('id', flat=True)[:8]))
        self.assertTrue(leads.filter(branch__isnull=True).exists() and calls.filter(telecaller__isnull=True).exists())
        r2 = self.client.get(reverse('manager_dashboard'), {'branch': str(self.br.id)})
        self.assertEqual(r2.context['my_leads_count'], leads.filter(branch_id=self.br.id).count())
