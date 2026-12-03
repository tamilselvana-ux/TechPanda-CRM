from __future__ import annotations

"""
Rule 4 (feat/lead-routing-rules): telecaller / counselor lead lists show newly assigned leads first
(assigned_at desc, created_at when never stamped) with a "New" badge for assignments in the last 24 hours;
the telecaller dashboard's fresh-leads count and date filter use assigned_at. Admin / All Leads unchanged.
"""

import datetime
from importlib import import_module

from django.apps import apps as django_apps
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from leads.models import Lead, LeadAssignmentHistory


def ago(**kw):
    return timezone.now() - datetime.timedelta(**kw)


class Base(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.tc = User.objects.create_user(username='ao_tc', password='x', role=UserRole.TELECALLER, branch=self.branch)
        self.cs = User.objects.create_user(username='ao_cs', password='x', role=UserRole.COUNSELOR, branch=self.branch)

    def lead(self, name, phone, created, assigned, **owner):
        lead = Lead.objects.create(name=name, phone=phone, branch=self.branch, **owner)
        Lead.all_objects.filter(pk=lead.pk).update(created_at=created, assigned_at=assigned)
        lead.refresh_from_db()
        return lead


class TelecallerListsTests(Base):
    def setUp(self):
        super().setUp()
        # old lead re-assigned 1 hour ago; recent lead assigned 3 days ago; never-stamped lead created 2 days ago
        self.old_reassigned = self.lead('Old reassigned', '9840500001', ago(days=90), ago(hours=1),
                                        assigned_telecaller=self.tc)
        self.recent = self.lead('Recent', '9840500002', ago(days=3), ago(days=3), assigned_telecaller=self.tc)
        self.unstamped = self.lead('Unstamped', '9840500003', ago(days=2), None, assigned_telecaller=self.tc)
        self.client.force_login(self.tc)

    def test_my_leads_newly_assigned_first_with_badge(self):
        resp = self.client.get(reverse('telecaller_leads_list'))
        names = [ld.name for ld in resp.context['page_obj'].object_list]
        self.assertEqual(names[:3], ['Old reassigned', 'Unstamped', 'Recent'])
        self.assertContains(resp, 'data-testid="new-assignment-badge"', count=1)

    def test_dashboard_order_fresh_count_and_date_filter_use_assigned_at(self):
        resp = self.client.get(reverse('telecaller_dashboard'))
        self.assertEqual(resp.context['my_leads'][0].name, 'Old reassigned')
        self.assertGreaterEqual(resp.context['fresh_leads_today_count'], 1)   # created 90 days ago, assigned today


class CounselorListsTests(Base):
    def test_counselor_my_leads_newly_assigned_first(self):
        self.lead('Earlier', '9840500011', ago(days=1), ago(hours=20), assigned_counselor=self.cs)
        self.lead('Just now', '9840500012', ago(days=40), ago(minutes=5), assigned_counselor=self.cs)
        self.client.force_login(self.cs)
        resp = self.client.get(reverse('counselor_leads_list'))
        names = [ld.name for ld in resp.context['page_obj'].object_list]
        self.assertEqual(names[:2], ['Just now', 'Earlier'])
        self.assertContains(resp, 'data-testid="new-assignment-badge"', count=2)   # both within 24 h


class BadgeAndBackfillTests(Base):
    def test_is_newly_assigned(self):
        self.assertTrue(self.lead('A', '9840500021', ago(days=5), ago(hours=23)).is_newly_assigned)
        self.assertFalse(self.lead('B', '9840500022', ago(days=5), ago(hours=25)).is_newly_assigned)
        self.assertFalse(self.lead('C', '9840500023', ago(days=5), None).is_newly_assigned)

    def test_backfill_from_latest_history(self):
        lead = self.lead('Backfill', '9840500031', ago(days=20), None, assigned_telecaller=self.tc)
        LeadAssignmentHistory.objects.create(lead=lead, to_user=self.tc, reason='first')
        latest = LeadAssignmentHistory.objects.create(lead=lead, to_user=self.tc, reason='second')
        LeadAssignmentHistory.objects.filter(pk=latest.pk).update(created_at=ago(days=2))
        LeadAssignmentHistory.objects.exclude(pk=latest.pk).filter(lead=lead).update(created_at=ago(days=10))
        mig = import_module('leads.migrations.0045_backfill_assigned_at')
        mig.backfill_assigned_at(django_apps, None)
        lead.refresh_from_db()
        self.assertAlmostEqual(lead.assigned_at.timestamp(), ago(days=2).timestamp(), delta=60)
