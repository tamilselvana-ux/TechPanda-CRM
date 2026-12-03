from __future__ import annotations

"""
Google Call Numbers master: model + seed, resolution (device + SIM -> number -> branch, never the receiver's
branch), ingest (unresolved = normal call: CallEvent kept, no Google enquiry), Master Setup page
(admin only, POST + CSRF, no hard delete), reclassify_google_calls (dry run / apply / restore).
"""

import datetime
import importlib
from io import StringIO

from django.apps import apps as django_apps
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.google_numbers import active_numbers, resolve_google_number
from calls.models import CallDevice, CallEvent, GoogleCallNumber, format_google_number, normalize_google_number
from calls.sync_services import ingest_calls
from leads.models import Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry


class Base(TestCase):
    def setUp(self):
        GoogleCallNumber.objects.all().delete()
        self.tn, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.vel, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='gn_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        # receiver is a branchless telecaller (the Centralized setup): the branch must come from the number
        self.recv = User.objects.create_user(username='gn_recv', password='x', role=UserRole.TELECALLER)
        self.recv2 = User.objects.create_user(username='gn_recv2', password='x', role=UserRole.COUNSELOR, branch=self.tn)
        self.dev = CallDevice.objects.create(user=self.recv, google_sim='3')
        self.dev2 = CallDevice.objects.create(user=self.recv2, google_sim='1')
        self.ts = int((timezone.now() - datetime.timedelta(hours=1)).timestamp() * 1000)

    def call(self, device, number, sim, call_type='incoming', duration=40, offset=0):
        return ingest_calls(device, [{'number': number, 'call_type': call_type, 'timestamp_ms': self.ts + offset,
                                      'duration_sec': duration, 'sim_account_id': sim}])


class ModelAndSeedTests(Base):
    def test_normalize_and_format(self):
        self.assertEqual(normalize_google_number('+91 98846 78282'), '9884678282')
        self.assertEqual(format_google_number('919884678282'), '+91 98846 78282')
        n = GoogleCallNumber.objects.create(number='+91 98846 78282', branch=self.tn, sim_account_id='  ')
        self.assertEqual((n.number, n.sim_account_id, n.formatted, n.is_active), ('9884678282', None, '+91 98846 78282', True))

    def test_seed_from_constants_only_for_existing_branches(self):
        mig = importlib.import_module('calls.migrations.0019_seed_google_call_numbers')
        mig.seed(django_apps, None)
        rows = {n.number: n.branch.name for n in GoogleCallNumber.objects.select_related('branch')}
        self.assertEqual(rows.get('9884678282'), 'T. Nagar')
        self.assertEqual(rows.get('8925875467'), 'T. Nagar')
        self.assertEqual(rows.get('9884678383'), 'Velachery')
        self.assertNotIn('7994500126', rows)                                     # Kochi: no such branch
        self.assertFalse(GoogleCallNumber.objects.exclude(device=None).exists())  # phones never guessed
        mig.seed(django_apps, None)                                               # idempotent
        self.assertEqual(GoogleCallNumber.objects.count(), len(rows))

    def test_active_numbers_fallback_only_while_table_empty(self):
        fallback = active_numbers()
        self.assertIn('9884678282', [n.number for n in fallback])                # constants while empty
        GoogleCallNumber.objects.create(number='9000000001', branch=self.vel, is_active=False)
        self.assertEqual(active_numbers(), [])                                    # table has data -> no fallback


class ResolutionTests(Base):
    def test_resolution_rules(self):
        one = GoogleCallNumber.objects.create(number='9884678383', branch=self.vel, device=self.dev)
        self.assertEqual(resolve_google_number(self.dev, ''), one)                # one number, no SIM id
        self.assertEqual(resolve_google_number(self.dev, '7'), one)               # unpinned single number
        one.sim_account_id = '3'
        one.save()
        self.assertEqual(resolve_google_number(self.dev, '3'), one)
        self.assertIsNone(resolve_google_number(self.dev, '7'))                   # pinned to another SIM
        a = GoogleCallNumber.objects.create(number='9884678282', branch=self.tn, device=self.dev2, sim_account_id='1')
        b = GoogleCallNumber.objects.create(number='8925875467', branch=self.tn, device=self.dev2, sim_account_id='2')
        self.assertEqual(resolve_google_number(self.dev2, '2'), b)
        self.assertEqual(resolve_google_number(self.dev2, '1'), a)
        self.assertIsNone(resolve_google_number(self.dev2, ''))                   # two numbers, no SIM id
        a.is_active = False
        a.save()
        self.assertIsNone(resolve_google_number(self.dev2, '1'))                  # inactive never resolves
        self.assertIsNone(resolve_google_number(None, '1'))


class IngestTests(Base):
    def test_google_call_branch_from_number_not_receiver(self):
        GoogleCallNumber.objects.create(number='9884678383', branch=self.vel, device=self.dev, sim_account_id='3')
        res = self.call(self.dev, '+919840096001', '3')
        self.assertEqual((res['created'], res['not_google']), (1, 0))
        enq = LeadEnquiry.objects.get(source=EnquirySource.GOOGLE_CALL)
        self.assertEqual(enq.google_call_number, '+91 98846 78383')
        self.assertEqual(Lead.objects.get(pk=enq.lead_id).branch, self.vel)      # receiver has no branch

    def test_counselor_receiver_gets_number_branch(self):
        GoogleCallNumber.objects.create(number='9884678383', branch=self.vel, device=self.dev2)   # TN counselor's phone
        self.call(self.dev2, '+919840096002', '1')
        enq = LeadEnquiry.objects.get(source=EnquirySource.GOOGLE_CALL)
        self.assertEqual((enq.google_call_number, enq.lead.branch), ('+91 98846 78383', self.vel))

    def test_unresolved_is_a_normal_call(self):
        GoogleCallNumber.objects.create(number='9884678383', branch=self.vel, device=self.dev, sim_account_id='3')
        existing = Lead.objects.create(name='Known', phone='9840096003', source='Facebook')
        before = Lead.objects.count()
        res = self.call(self.dev, '+919840096003', '1', call_type='missed', duration=0)    # other SIM
        res2 = self.call(self.dev2, '+919840096004', '1')                                  # unmapped phone
        self.assertEqual((res['not_google'], res2['not_google'], res['created']), (1, 1, 0))
        self.assertFalse(LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL).exists())
        self.assertEqual(Lead.objects.count(), before)                                     # no new leads
        ev = CallEvent.objects.get(device=self.dev)
        self.assertEqual((ev.lead_id, ev.needs_callback), (existing.pk, False))           # kept, linked
        self.assertIsNone(CallEvent.objects.get(device=self.dev2).lead_id)
        self.assertEqual(self.call(self.dev, '+919840096003', '1', call_type='missed', duration=0)['duplicates'], 1)

    def test_no_phone_assigned_yet_keeps_old_behaviour(self):
        GoogleCallNumber.objects.create(number='9884678282', branch=self.tn)               # seeded, no phone
        res = self.call(self.dev2, '+919840096005', '1')                                  # TN counselor
        self.assertEqual(res['created'], 1)
        enq = LeadEnquiry.objects.get(source=EnquirySource.GOOGLE_CALL)
        self.assertEqual(enq.google_call_number, '+91 98846 78282')                       # constants fallback


class MasterPageTests(Base):
    URL = 'google_call_numbers'

    def test_admin_only(self):
        for role in (UserRole.SALES_HEAD, UserRole.TELECALLER):
            u = User.objects.create_user(username=f'gn_{role}', password='x', role=role)
            self.client.force_login(u)
            self.assertNotEqual(self.client.get(reverse(self.URL)).status_code, 200, role)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse(self.URL))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'csrfmiddlewaretoken')
        self.assertContains(resp, f'href="{reverse(self.URL)}"')                          # Master Setup link

    def test_add_edit_validate_deactivate(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse(self.URL), {'number': '+91 98846 78282', 'label': 'TN main', 'branch': self.tn.pk,
                                                 'device': self.dev2.pk, 'sim_account_id': '1', 'is_active': 'on'})
        self.assertEqual(r.status_code, 302)
        n = GoogleCallNumber.objects.get(number='9884678282')
        self.assertEqual((n.branch, n.device, n.sim_account_id, n.is_active), (self.tn, self.dev2, '1', True))
        dup = self.client.post(reverse(self.URL), {'number': '98846-78282', 'branch': self.vel.pk, 'is_active': 'on'})
        self.assertContains(dup, 'already in the list')
        clash = self.client.post(reverse(self.URL), {'number': '8925875467', 'branch': self.tn.pk, 'device': self.dev2.pk,
                                                     'sim_account_id': '1', 'is_active': 'on'})
        self.assertContains(clash, 'same SIM account id')
        self.assertContains(self.client.post(reverse(self.URL), {'number': '123', 'branch': self.tn.pk}), '10-digit')
        r = self.client.post(reverse('google_call_number_edit', args=[n.pk]),
                             {'number': '9884678282', 'label': 'TN main', 'branch': self.vel.pk, 'device': '',
                              'sim_account_id': '', 'is_active': 'on'})
        self.assertEqual(r.status_code, 302)
        n.refresh_from_db()
        self.assertEqual((n.branch, n.device, n.sim_account_id), (self.vel, None, None))
        toggle = reverse('google_call_number_toggle', args=[n.pk])
        self.assertEqual(self.client.get(toggle).status_code, 405)                        # POST only
        self.client.post(toggle)
        n.refresh_from_db()
        self.assertFalse(n.is_active)
        self.assertTrue(GoogleCallNumber.objects.filter(pk=n.pk).exists())                # never deleted
        self.assertContains(self.client.get(reverse(self.URL)), 'Activate')

    def test_post_requires_csrf(self):
        from django.test import Client
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.admin)
        self.assertEqual(c.post(reverse(self.URL), {'number': '9884678282', 'branch': self.tn.pk}).status_code, 403)


class ReclassifyTests(Base):
    def setUp(self):
        super().setUp()
        # Two Google calls ingested the OLD way (empty table: number from the receiver's branch).
        self.call(self.dev2, '+919840096010', '1')
        self.call(self.dev, '+919840096011', '3', offset=1000)
        self.e_tn = LeadEnquiry.objects.get(lead__phone__endswith='9840096010')
        self.e_tc = LeadEnquiry.objects.get(lead__phone__endswith='9840096011')
        self.assertEqual((self.e_tn.google_call_number, self.e_tc.google_call_number), ('+91 98846 78282', ''))

    def run_cmd(self, *args):
        out = StringIO()
        call_command('reclassify_google_calls', *args, stdout=out)
        return out.getvalue()

    def test_refuses_without_numbers_or_phones(self):
        with self.assertRaises(CommandError):
            self.run_cmd()
        GoogleCallNumber.objects.create(number='9884678282', branch=self.tn)
        self.assertIn('DRY RUN', self.run_cmd())
        with self.assertRaises(CommandError):
            self.run_cmd('--apply')                                                        # no phone mapped

    def test_dry_run_then_apply_then_restore(self):
        GoogleCallNumber.objects.create(number='9884678383', branch=self.vel, device=self.dev, sim_account_id='3')
        out = self.run_cmd()
        self.assertIn('number / branch set from the number: 1', out)
        self.assertIn('hidden (not Google): 1', out)
        self.assertIn('NOT MAPPED', out)
        self.e_tc.refresh_from_db()
        self.assertEqual(self.e_tc.google_call_number, '')                                 # dry run wrote nothing
        self.run_cmd('--apply')
        self.e_tc.refresh_from_db(); self.e_tn.refresh_from_db()
        self.assertEqual((self.e_tc.google_call_number, self.e_tc.branch), ('+91 98846 78383', self.vel))
        self.assertEqual(self.e_tn.google_call_number, '')                                 # TN phone not mapped
        self.assertEqual(self.e_tn.payload['not_google_call']['old_google_call_number'], '+91 98846 78282')
        self.assertTrue(LeadEnquiry.objects.filter(pk=self.e_tn.pk).exists())             # hidden, not deleted
        self.assertIn('already correct: 1', self.run_cmd('--apply'))                       # idempotent
        GoogleCallNumber.objects.create(number='9884678282', branch=self.tn, device=self.dev2)
        out = self.run_cmd('--apply')
        self.assertIn('restored (was hidden): 1', out)
        self.e_tn.refresh_from_db()
        self.assertEqual(self.e_tn.google_call_number, '+91 98846 78282')
        self.assertNotIn('not_google_call', self.e_tn.payload)
        self.client.force_login(self.admin)
        # these calls came without receiving_number (old app): listed with "Include unverified"
        resp = self.client.get(reverse('google_call_leads'), {'unverified': '1'})
        self.assertEqual(resp.context['kpi']['total'], 2)
