from __future__ import annotations

"""
Only VALID rule groups (active rows, pct > 0, exactly 100%) are used on every engine path: new lead,
untick redistribution and SLA-style exclude. An invalid branch rule is ignored -> Centralized.
Pending reasons name Centralized when the lead fell through to it. "Include older" Retry: read-only
per-telecaller preview, a second confirm, at most RETRY_BATCH_SIZE leads per click (newest first).
"""

import datetime
from collections import Counter
from unittest import mock

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from leads import assignment
from leads.allocation_rules import CENTRAL_BRANCH_NAME
from leads.assignment import assign_new_lead
from leads.models import Lead, LeadAssignmentHistory, TelecallerLeadSetup

AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


class ValidBase(TestCase):
    def setUp(self):
        self.central, _ = Branch.objects.get_or_create(name=CENTRAL_BRANCH_NAME, defaults={'status': 'Active'})
        self.vel = Branch.objects.create(name='Velachery VG', status='Active')
        self.omr = Branch.objects.create(name='OMR VG', status='Active')
        self.admin = User.objects.create_user(username='vg_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.a, self.b, self.c = (User.objects.create_user(username=f'vg_{n}', password='x', role=UserRole.TELECALLER)
                                  for n in 'abc')
        self.v = User.objects.create_user(username='vg_vel', password='x', role=UserRole.TELECALLER, branch=self.vel)
        # Velachery general rule: one telecaller at 50% -> INVALID, must be ignored everywhere
        TelecallerLeadSetup.objects.create(telecaller=self.v, branch=self.vel, source='', assignment_percentage=50)
        self.client.force_login(self.admin)
        self.n = 0

    def save_central(self, pcts, **extra):
        data = {'action': 'save_branch_allocation', 'branch_id': self.central.pk, 'source': '__all__',
                'active_telecallers': [u.pk for u in pcts]}
        for u, p in pcts.items():
            data[f'percentage_{u.pk}'] = p
        data.update(extra)
        return self.client.post(reverse('admin_lead_setup'), data, **AJAX)

    def lead(self, branch, age_days=0, **kw):
        self.n += 1
        lead = Lead.objects.create(name=f'VG{self.n}', phone=f'96100{self.n:05d}', source='Meta Ads',
                                   branch=branch, **kw)
        if age_days:
            Lead.objects.filter(pk=lead.pk).update(created_at=timezone.now() - datetime.timedelta(days=age_days))
        return lead

    def owner(self, lead):
        tc = Lead.objects.get(pk=lead.pk).assigned_telecaller
        return tc.username if tc else None


class ValidGroupOnlyTests(ValidBase):
    def test_untick_in_central_ignores_invalid_branch_rule(self):
        self.assertEqual(self.save_central({self.a: 34, self.b: 33, self.c: 33}).status_code, 200)
        open_a = [self.lead(self.vel if i % 2 else self.omr, assigned_telecaller=self.a, assignment_status='Assigned')
                  for i in range(8)]
        r = self.save_central({self.b: 50, self.c: 50}, confirm_redistribute='1')
        self.assertEqual(r.status_code, 200, r.content)
        owners = Counter(self.owner(l) for l in open_a)
        self.assertEqual(owners, Counter({'vg_b': 4, 'vg_c': 4}))      # none to vg_vel via the 50% rule
        self.assertEqual({Lead.objects.get(pk=l.pk).branch_id for l in open_a}, {self.vel.pk, self.omr.pk})

    def test_new_lead_with_invalid_branch_rule_goes_to_central(self):
        self.save_central({self.a: 100})
        lead = self.lead(self.vel)
        self.assertTrue(assign_new_lead(lead))
        self.assertEqual(self.owner(lead), 'vg_a')
        self.assertEqual(Lead.objects.get(pk=lead.pk).branch, self.vel)

    def test_sla_exclude_with_invalid_branch_rule_falls_to_central(self):
        self.save_central({self.a: 50, self.b: 50})
        lead = self.lead(self.vel, assigned_telecaller=self.a, assignment_status='Assigned')
        self.assertTrue(assign_new_lead(lead, exclude_telecaller=self.a))
        self.assertEqual(self.owner(lead), 'vg_b')

    def test_exclude_judges_validity_with_excluded_row(self):
        # valid 50/50 branch rule incl. the excluded telecaller -> stays in the branch with the other one
        w = User.objects.create_user(username='vg_w', password='x', role=UserRole.TELECALLER, branch=self.vel)
        TelecallerLeadSetup.objects.create(telecaller=w, branch=self.vel, source='', assignment_percentage=50)
        self.save_central({self.a: 100})
        lead = self.lead(self.vel, assigned_telecaller=self.v, assignment_status='Assigned')
        self.assertTrue(assign_new_lead(lead, exclude_telecaller=self.v))
        self.assertEqual(self.owner(lead), 'vg_w')


class PendingReasonTests(ValidBase):
    def test_reason_names_centralized(self):
        TelecallerLeadSetup.objects.filter(branch=self.vel).delete()
        self.save_central({self.a: 100})
        User.objects.filter(pk=self.a.pk).update(is_on_duty=False)
        lead = self.lead(self.vel)
        self.assertFalse(assign_new_lead(lead))
        self.assertEqual(Lead.objects.get(pk=lead.pk).pending_assignment_reason,
                         'Centralized (All Branches): no telecaller on duty.')

    def test_reason_names_centralized_before_skipped_branch_rule(self):
        self.save_central({self.a: 100})
        User.objects.filter(pk=self.a.pk).update(is_on_duty=False)
        lead = self.lead(self.vel)
        self.assertFalse(assign_new_lead(lead))
        reason = Lead.objects.get(pk=lead.pk).pending_assignment_reason
        self.assertTrue(reason.startswith('Centralized (All Branches): no telecaller on duty.'), reason)
        self.assertIn("Branch 'Velachery VG': telecaller allocation total is 50%", reason)


class RetryOlderTests(ValidBase):
    def setUp(self):
        super().setUp()
        self.url = reverse('admin_retry_pending_assignments')
        self.save_central({self.a: 50, self.b: 50})
        self.old = [self.lead(self.vel if i % 2 else self.omr, age_days=10 + i,
                              assignment_status='Pending Assignment') for i in range(4)]
        self.recent = [self.lead(self.omr, assignment_status='Pending Assignment') for _ in range(2)]

    def test_preview_counts_per_telecaller_without_writes(self):
        history = LeadAssignmentHistory.objects.count()
        counters = list(TelecallerLeadSetup.objects.order_by('id').values_list('current_leads_assigned', flat=True))
        d = self.client.get(self.url, {'preview': 1, 'include_older': 1}).json()
        self.assertEqual((d['recent'], d['older']), (2, 4))
        plan = d['plan']
        self.assertEqual((plan['batch'], plan['assignable'], plan['pending'], plan['batch_size'],
                          plan['remaining_after']), (6, 6, 0, 200, 0))
        self.assertEqual({r['username']: r['count'] for r in plan['per_telecaller']}, {'vg_a': 3, 'vg_b': 3})
        # nothing written
        self.assertEqual(LeadAssignmentHistory.objects.count(), history)
        self.assertEqual(list(TelecallerLeadSetup.objects.order_by('id')
                              .values_list('current_leads_assigned', flat=True)), counters)
        self.assertFalse(Lead.objects.filter(pk__in=[l.pk for l in self.old + self.recent],
                                             assigned_telecaller__isnull=False).exists())
        # the confirmed run matches the preview
        self.client.post(self.url, {'include_older': '1', 'confirm': '1'})
        self.assertEqual(Counter(self.owner(l) for l in self.old + self.recent), Counter({'vg_a': 3, 'vg_b': 3}))

    def test_post_without_second_confirm_does_nothing(self):
        r = self.client.post(self.url, {'include_older': '1'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual([self.owner(l) for l in self.old + self.recent], [None] * 6)
        self.assertIn('not assigned', ' '.join(str(m) for m in get_messages(r.wsgi_request)))

    def test_default_recent_path_unchanged(self):
        self.client.post(self.url)
        self.assertEqual([self.owner(l) for l in self.old], [None] * 4)
        self.assertNotIn(None, [self.owner(l) for l in self.recent])

    def test_cap_per_click_newest_first_with_remaining(self):
        self.assertEqual(assignment.RETRY_BATCH_SIZE, 200)
        with mock.patch.object(assignment, 'RETRY_BATCH_SIZE', 4):
            plan = self.client.get(self.url, {'preview': 1, 'include_older': 1}).json()['plan']
            self.assertEqual((plan['batch'], plan['remaining_after']), (4, 2))
            r = self.client.post(self.url, {'include_older': '1', 'confirm': '1'})
        msg = ' '.join(str(m) for m in get_messages(r.wsgi_request))
        self.assertIn('4 assigned', msg)
        self.assertIn('2 pending lead(s) remain', msg)
        # newest first: both recent + the 2 newest older leads; the 2 oldest wait for the next click
        self.assertNotIn(None, [self.owner(l) for l in self.recent + self.old[:2]])
        self.assertEqual([self.owner(l) for l in self.old[2:]], [None, None])
