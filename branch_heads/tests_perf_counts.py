from __future__ import annotations

"""
Branch head dashboard performance tables and the staff lists (admin / sales head branch heads, branch head and
admin counselors, admin sales heads): counts come from one GROUP BY per table, never from a joined COUNT(DISTINCT),
and equal the old joined annotations (kept below as the reference).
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
from leads.models import Lead, LeadStatus

STATUSES = [LeadStatus.NEW, LeadStatus.NEW, LeadStatus.VISITED, LeadStatus.JOINED, LeadStatus.VISIT_SCHEDULED]
CALLS = [('Completed', 'Interested'), ('Missed', 'Follow-up Required'), ('Completed', 'RNR'), ('No Answer', 'Busy')]


class PerfCountsBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.br = Branch.objects.create(name='PC Branch', status='Active')
        cls.br2 = Branch.objects.create(name='PC Branch 2', status='Active')
        cls.admin = User.objects.create_user(username='pc_admin', password='x', role=UserRole.ADMIN,
                                             is_staff=True, is_superuser=True)
        cls.bh = User.objects.create_user(username='pc_bh', password='x', role=UserRole.BRANCH_HEAD, branch=cls.br)
        cls.bh2 = User.objects.create_user(username='pc_bh2', password='x', role=UserRole.BRANCH_HEAD, branch=cls.br2)
        cls.sh = User.objects.create_user(username='pc_sh', password='x', role=UserRole.SALES_HEAD, branch=cls.br)
        SalesHeadBranchAccess.objects.create(sales_head=cls.sh, branch=cls.br)
        SalesHeadBranchAccess.objects.create(sales_head=cls.sh, branch=cls.br2)
        cls.couns = [User.objects.create_user(username=f'pc_c{i}', password='x', role=UserRole.COUNSELOR, branch=cls.br)
                     for i in range(3)]
        cls.tcs = [User.objects.create_user(username=f'pc_t{i}', password='x', role=UserRole.TELECALLER, branch=cls.br,
                                            counselor=cls.couns[i % 2]) for i in range(3)]
        User.objects.create_user(username='pc_t_b2', password='x', role=UserRole.TELECALLER, branch=cls.br2)
        today = datetime.date.today()
        k = 0
        for i in range(12):
            k += 1
            tc, coun = cls.tcs[i % 2], cls.couns[i % 2]
            lead = Lead.objects.create(name=f'PC {k}', phone=f'98408{k:05d}', branch=cls.br, status=STATUSES[i % 5],
                                       assigned_telecaller=tc, assigned_counselor=coun,
                                       assigned_branch_head=cls.bh, assigned_sales_head=cls.sh)
            for status, outcome in CALLS[: i % 5]:
                # calls by another telecaller too: lead "attended" counts any call, telecaller calls only theirs
                CallHistory.objects.create(lead=lead, telecaller=cls.tcs[(i + len(outcome)) % 3], call_status=status,
                                           call_outcome=outcome)
            for d in range(i % 3):
                FollowUp.objects.create(lead=lead, telecaller=tc, status=FollowUpStatus.PENDING,
                                        follow_up_date=today + datetime.timedelta(days=d))
        gone = Lead.objects.create(name='PC del', phone='9840899999', branch=cls.br, assigned_telecaller=cls.tcs[0],
                                   assigned_counselor=cls.couns[0], assigned_branch_head=cls.bh, assigned_sales_head=cls.sh)
        CallHistory.objects.create(lead=gone, telecaller=cls.tcs[0], call_status='Missed')
        FollowUp.objects.create(lead=gone, telecaller=cls.tcs[0], status=FollowUpStatus.PENDING, follow_up_date=today)
        Lead.all_objects.filter(pk=gone.pk).update(is_deleted=True)

    def setUp(self):
        cache.clear()

    def assert_no_joined_distinct(self, url, user, params=None):
        self.client.force_login(user)
        with CaptureQueriesContext(connection) as q:
            r = self.client.get(url, params or {})
        self.assertEqual(r.status_code, 200)
        bad = [x['sql'][:300] for x in q.captured_queries
               if 'COUNT(DISTINCT' in x['sql'].upper() and ' JOIN ' in x['sql'].upper()]
        self.assertEqual(bad, [])
        return r


class BranchHeadDashboardTests(PerfCountsBase):
    def old_counselors(self):
        rnr = Q(counselor_leads__calls__call_outcome__in=['RNR', 'No Answer', 'Busy']) | Q(
            counselor_leads__calls__call_status__in=['No Answer', 'Busy', 'Missed', 'Failed'])
        live = Q(counselor_leads__is_deleted=False)
        qs = User.objects.filter(role=UserRole.COUNSELOR, branch=self.br).annotate(
            lead_count=Count('counselor_leads', filter=live, distinct=True),
            attended_count=Count('counselor_leads', filter=(Q(counselor_leads__calls__isnull=False) | ~Q(
                counselor_leads__status=LeadStatus.NEW)) & live, distinct=True),
            visits_count=Count('counselor_leads', filter=Q(counselor_leads__status__in=[
                LeadStatus.VISIT_SCHEDULED, LeadStatus.VISITED]) & live, distinct=True),
            joined_count=Count('counselor_leads', filter=Q(counselor_leads__status__in=[
                LeadStatus.JOINED, LeadStatus.ENROLLED]) & live, distinct=True),
            rnr_count=Count('counselor_leads', filter=rnr & live, distinct=True))
        return {u.id: (u.lead_count, u.attended_count, u.visits_count, u.joined_count, u.rnr_count) for u in qs}

    def old_telecallers(self):
        rnr = Q(telecaller_calls__call_outcome__in=['RNR', 'No Answer', 'Busy']) | Q(
            telecaller_calls__call_status__in=['No Answer', 'Busy', 'Missed', 'Failed'])
        qs = User.objects.filter(role=UserRole.TELECALLER, branch=self.br).annotate(
            lead_count=Count('telecaller_leads', filter=Q(telecaller_leads__is_deleted=False), distinct=True),
            call_count=Count('telecaller_calls', distinct=True),
            followup_count=Count('telecaller_followups', distinct=True),
            attended_count=Count('telecaller_leads', filter=(Q(telecaller_leads__calls__isnull=False) | ~Q(
                telecaller_leads__status=LeadStatus.NEW)) & Q(telecaller_leads__is_deleted=False), distinct=True),
            rnr_count=Count('telecaller_calls', filter=rnr, distinct=True))
        return {u.id: (u.lead_count, u.call_count, u.followup_count, u.attended_count, u.rnr_count) for u in qs}

    def test_tables_and_kpis_equal_old_numbers(self):
        r = self.assert_no_joined_distinct(reverse('branch_head_dashboard'), self.bh)
        ctx = r.context
        coun = {c.id: (c.lead_count, c.attended_count, c.visits_count, c.joined_count, c.rnr_count)
                for c in ctx['counselor_perf']}
        tcs = {t.id: (t.lead_count, t.call_count, t.followup_count, t.attended_count, t.rnr_count)
               for t in ctx['telecaller_perf']}
        self.assertEqual(coun, self.old_counselors())
        self.assertEqual(tcs, self.old_telecallers())
        self.assertEqual(coun[self.couns[2].id], (0, 0, 0, 0, 0))
        self.assertTrue(any(v[4] for v in tcs.values()) and any(v[4] for v in coun.values()))   # RNR exercised
        lead_counts = [c.lead_count for c in ctx['counselor_perf']]
        self.assertEqual(lead_counts, sorted(lead_counts, reverse=True))
        leads = Lead.objects.filter(branch_id=self.br.id)
        self.assertEqual(ctx['attended_leads_count'],
                         leads.filter(Q(calls__isnull=False) | ~Q(status=LeadStatus.NEW)).distinct().count())
        self.assertEqual(ctx['rnr_leads_count'], leads.filter(
            Q(calls__call_outcome__in=['RNR', 'No Answer', 'Busy']) |
            Q(calls__call_status__in=['No Answer', 'Busy', 'Missed', 'Failed'])).distinct().count())
        self.assertEqual(ctx['pending_followups_count'], FollowUp.objects.filter(
            Q(lead__branch_id=self.br.id) | Q(telecaller__branch_id=self.br.id) | Q(assigned_user__branch_id=self.br.id),
            status=FollowUpStatus.PENDING).distinct().count())

    def test_tables_cached(self):
        self.client.force_login(self.bh)
        url = reverse('branch_head_dashboard')
        with CaptureQueriesContext(connection) as cold:
            self.client.get(url)
        with CaptureQueriesContext(connection) as warm:
            self.client.get(url)
        # cached: 1 counselor + 3 telecaller GROUP BYs, and the cards (status, attended, RNR, follow-ups)
        self.assertEqual(len(cold.captured_queries) - len(warm.captured_queries), 8)


class StaffListTests(PerfCountsBase):
    def test_branch_heads_lists(self):
        old = {u.id: (u.counselor_count, u.telecaller_count, u.lead_count) for u in User.objects.filter(
            role=UserRole.BRANCH_HEAD).annotate(
            counselor_count=Count('branch__users', filter=Q(branch__users__role=UserRole.COUNSELOR), distinct=True),
            telecaller_count=Count('branch__users', filter=Q(branch__users__role=UserRole.TELECALLER), distinct=True),
            lead_count=Count('branch_head_leads', filter=Q(branch_head_leads__is_deleted=False), distinct=True))}
        self.assertEqual(old[self.bh.id], (3, 3, 12))
        for user, url in ((self.admin, 'admin_branch_heads_list'), (self.sh, 'sales_head_branch_heads_list')):
            r = self.assert_no_joined_distinct(reverse(url), user)
            new = {h.id: (h.counselor_count, h.telecaller_count, h.lead_count) for h in r.context['page_obj']}
            self.assertEqual(new, {k: old[k] for k in new}, url)
            self.assertEqual(set(new), {self.bh.id, self.bh2.id})
        self.assertContains(r, '<span class="badge badge-manager">3</span>', html=False)

    def test_counselor_lists(self):
        old = {u.id: (u.telecaller_count, u.lead_count) for u in User.objects.filter(role=UserRole.COUNSELOR).annotate(
            telecaller_count=Count('assigned_telecallers', distinct=True),
            lead_count=Count('counselor_leads', filter=Q(counselor_leads__is_deleted=False), distinct=True))}
        self.assertEqual(old[self.couns[0].id], (2, 6))
        for user, url in ((self.bh, 'branch_head_counselors_list'), (self.admin, 'admin_counselors_list')):
            r = self.assert_no_joined_distinct(reverse(url), user)
            new = {c.id: (c.telecaller_count, c.lead_count) for c in r.context['page_obj']}
            self.assertEqual(new, old, url)
            self.assertEqual(r.context['page_obj'].paginator.count, 3)

    def test_sales_heads_list(self):
        r = self.assert_no_joined_distinct(reverse('admin_managers_list'), self.admin)
        self.assertEqual([m.id for m in r.context['page_obj']], [self.sh.id])
        self.assertEqual((r.context['total_count'], r.context['active_count']), (1, 1))
        r = self.client.get(reverse('admin_managers_list'), {'branch': str(self.br2.id)})
        self.assertEqual([m.id for m in r.context['page_obj']], [self.sh.id])      # one row despite 2 access rows
        self.assertEqual(r.context['total_count'], 1)
