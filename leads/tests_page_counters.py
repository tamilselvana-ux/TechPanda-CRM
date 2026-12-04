from __future__ import annotations

"""Page-wide counters cached 60 s per viewer scope (leads/page_counters.py): admins and other roles, or two
telecallers, never share a number; within the TTL a cached number is served."""

from datetime import timedelta

from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.context_processors import crm_context
from accounts.models import User, UserRole
from followups.models import FollowUp, FollowUpStatus
from leads.models import Lead


@override_settings(PAGE_COUNTERS_CACHE_SECONDS=60)
class PageCounterCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(username='pc_admin', password='x', role=UserRole.ADMIN,
                                              is_staff=True, is_superuser=True)
        self.tc1 = User.objects.create_user(username='pc_tc1', password='x', role=UserRole.TELECALLER)
        self.tc2 = User.objects.create_user(username='pc_tc2', password='x', role=UserRole.TELECALLER)
        self.lead = Lead.objects.create(name='Pc Lead', phone='9840700001', assigned_telecaller=self.tc1)
        self.followup(self.tc1)

    def tearDown(self):
        cache.clear()

    def followup(self, telecaller):
        return FollowUp.objects.create(lead=self.lead, telecaller=telecaller, status=FollowUpStatus.PENDING,
                                       follow_up_date=timezone.now().date() + timedelta(days=1))

    def badges(self, user):
        request = RequestFactory().get('/')
        request.user = user
        request.session = {}
        ctx = crm_context(request)
        return ctx['pending_followups_count']

    def test_followup_badges_per_scope_and_cached(self):
        self.assertEqual(self.badges(self.tc1), 1)
        self.assertEqual(self.badges(self.tc2), 0)           # another telecaller: own number, not tc1's
        self.assertEqual(self.badges(self.admin), 1)         # admin: all follow-ups
        self.followup(self.tc2)
        self.followup(self.tc2)
        self.assertEqual(self.badges(self.tc1), 1)
        self.assertEqual(self.badges(self.tc2), 0)           # cached within the TTL
        self.assertEqual(self.badges(self.admin), 1)
        cache.clear()
        self.assertEqual((self.badges(self.tc2), self.badges(self.admin)), (2, 3))

    def test_all_leads_tabs_cached_and_assigned_to_me_per_user(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('admin_leads_list'), {'view': 'all'})
        self.assertEqual(resp.context['view_counts']['all'], 1)
        self.assertEqual(resp.context['view_counts']['assigned_to_me'], 0)
        Lead.objects.create(name='Pc Lead 2', phone='9840700002', assigned_telecaller=self.admin)
        resp = self.client.get(reverse('admin_leads_list'), {'view': 'all'})
        self.assertEqual(resp.context['view_counts']['all'], 1)             # cached
        admin2 = User.objects.create_user(username='pc_admin2', password='x', role=UserRole.ADMIN,
                                          is_staff=True, is_superuser=True)
        self.client.force_login(admin2)
        resp = self.client.get(reverse('admin_leads_list'), {'view': 'all'})
        self.assertEqual(resp.context['view_counts']['assigned_to_me'], 0)  # admin2's own, not admin's
        self.client.force_login(self.admin)
        cache.clear()
        resp = self.client.get(reverse('admin_leads_list'), {'view': 'all'})
        self.assertEqual((resp.context['view_counts']['all'], resp.context['view_counts']['assigned_to_me']), (2, 1))

    @override_settings(PAGE_COUNTERS_CACHE_SECONDS=0)
    def test_ttl_zero_is_uncached(self):
        self.assertEqual(self.badges(self.tc2), 0)
        self.followup(self.tc2)
        self.assertEqual(self.badges(self.tc2), 1)
