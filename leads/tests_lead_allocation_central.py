from __future__ import annotations

"""
One Centralized pool of BRANCHLESS telecallers (no branch, no counselor) allocates every lead, unless the
lead's branch has its own valid rule. The lead keeps its branch; the Sales Head comes from the lead's branch.
"""

from collections import Counter

from django.test import TestCase
from django.urls import reverse

from accounts.models import User, UserRole
from branches.models import Branch, SalesHeadBranchAccess
from leads.allocation_rules import CENTRAL_BRANCH_NAME
from leads.assignment import assign_new_lead
from leads.models import Lead, TelecallerLeadSetup

AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


class CentralPoolTests(TestCase):
    def setUp(self):
        self.central, _ = Branch.objects.get_or_create(name=CENTRAL_BRANCH_NAME, defaults={'status': 'Active'})
        self.branches = [Branch.objects.create(name=n, status='Active') for n in ('TN Central', 'VEL Central', 'OMR Central')]
        self.admin = User.objects.create_user(username='cp_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        # branchless, counselor-less telecallers (the production setup)
        self.a = User.objects.create_user(username='cp_a', password='x', role=UserRole.TELECALLER)
        self.b = User.objects.create_user(username='cp_b', password='x', role=UserRole.TELECALLER)
        self.c = User.objects.create_user(username='cp_c', password='x', role=UserRole.TELECALLER)
        self.sh = User.objects.create_user(username='cp_sh', password='x', role=UserRole.SALES_HEAD)
        SalesHeadBranchAccess.objects.create(sales_head=self.sh, branch=self.branches[1])
        self.client.force_login(self.admin)
        self.n = 0

    def save_central(self, pcts, branch=None, **extra):
        branch = branch or self.central
        data = {'action': 'save_branch_allocation', 'branch_id': branch.pk, 'source': '__all__',
                'active_telecallers': [u.pk for u in pcts]}
        for u, p in pcts.items():
            data[f'percentage_{u.pk}'] = p
        data.update(extra)
        return self.client.post(reverse('admin_lead_setup'), data, **AJAX)

    def leads(self, count, branches=None, **kw):
        out = []
        for i in range(count):
            self.n += 1
            br = (branches or self.branches)[i % len(branches or self.branches)]
            out.append(Lead.objects.create(name=f'C{self.n}', phone=f'97000{self.n:05d}', source='Meta Ads', branch=br, **kw))
        return out

    def assign_all(self, leads):
        for l in leads:
            self.assertTrue(assign_new_lead(l), Lead.objects.get(pk=l.pk).pending_assignment_reason)
        return Counter(Lead.objects.get(pk=l.pk).assigned_telecaller.username for l in leads)

    def test_branchless_50_50_then_70_30_lead_keeps_branch(self):
        self.assertEqual(self.save_central({self.a: 50, self.b: 50}).status_code, 200)
        batch = self.leads(10)                                     # 3 different branches, none has a rule
        self.assertEqual(self.assign_all(batch), Counter({'cp_a': 5, 'cp_b': 5}))
        for l in batch:
            fresh = Lead.objects.get(pk=l.pk)
            self.assertEqual(fresh.branch_id, l.branch_id)          # keeps its own branch
            self.assertNotEqual(fresh.branch_id, self.central.pk)
            if l.branch_id == self.branches[1].pk:
                self.assertEqual(fresh.assigned_sales_head, self.sh)   # Sales Head from the lead's branch
        self.assertEqual(self.save_central({self.a: 70, self.b: 30}).status_code, 200)
        self.assertEqual(self.assign_all(self.leads(10)), Counter({'cp_a': 7, 'cp_b': 3}))

    def test_no_branch_lead_and_on_leave_skipped(self):
        self.save_central({self.a: 50, self.b: 50})
        User.objects.filter(pk=self.a.pk).update(is_on_duty=False)
        nobranch = Lead.objects.create(name='NB', phone='9700099999', source='Website')
        self.assertEqual(self.assign_all(self.leads(4) + [nobranch]), Counter({'cp_b': 5}))
        self.assertIsNone(Lead.objects.get(pk=nobranch.pk).branch)

    def test_branch_rule_overrides_central(self):
        self.save_central({self.a: 50, self.b: 50})
        tn = self.branches[0]
        TelecallerLeadSetup.objects.create(telecaller=self.c, branch=tn, source='', assignment_percentage=100)
        counts = self.assign_all(self.leads(3, branches=[tn]) + self.leads(2, branches=[self.branches[2]]))
        self.assertEqual(counts, Counter({'cp_c': 3, 'cp_a': 1, 'cp_b': 1}))

    def test_sla_style_exclude_within_central(self):
        self.save_central({self.a: 50, self.b: 50})
        l = self.leads(1)[0]
        self.assertTrue(assign_new_lead(l, exclude_telecaller=self.a))
        self.assertEqual(Lead.objects.get(pk=l.pk).assigned_telecaller, self.b)

    def test_untick_in_central_redistributes_across_branches(self):
        self.save_central({self.a: 34, self.b: 33, self.c: 33})
        open_a = self.leads(4, assigned_telecaller=self.a, assignment_status='Assigned')   # in 3 branches
        r = self.save_central({self.b: 50, self.c: 50})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()['open_leads'], 4)
        r = self.save_central({self.b: 50, self.c: 50}, confirm_redistribute='1')
        self.assertEqual(r.status_code, 200, r.content)
        owners = Counter(Lead.objects.get(pk=l.pk).assigned_telecaller.username for l in open_a)
        self.assertEqual(owners, Counter({'cp_b': 2, 'cp_c': 2}))
        self.assertEqual({Lead.objects.get(pk=l.pk).branch_id for l in open_a}, {b.pk for b in self.branches})

    def test_page_central_first_default_and_lists_branchless(self):
        resp = self.client.get(reverse('admin_lead_setup'))
        html = resp.content.decode()
        self.assertIn('DEFAULT FOR ALL LEADS', html)
        grid = html.index('INDIVIDUAL BRANCH CARDS GRID')          # branch cards come after the hub
        self.assertLess(html.index('Centralized Lead Allocation Hub'), grid)
        self.assertIn('TN Central', html[grid:])
        resp = self.client.get(reverse('admin_lead_setup'), {'branch_id': self.central.pk})
        for u in (self.a, self.b, self.c):
            self.assertContains(resp, f'@{u.username}')
        self.assertContains(resp, 'name="locked_')
