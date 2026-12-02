from __future__ import annotations

"""
Call Sync app v1.3: receiving_number per call + X-Google-Numbers header.
  * receiving_number -> active GoogleCallNumber -> number + branch (device / SIM mapping and the receiver's
    branch ignored); not an active number (or not a number) -> normal call, not_google, no new lead;
  * absent (old app) -> unchanged (device + SIM, or the old fallback);
  * saved on the CallEvent and the enquiry payload; the header is stored per phone and shown on the
    Google Call Numbers page with the last call time; reclassify_google_calls uses it.
"""

import datetime
from io import StringIO

from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallDevice, CallEvent, GoogleCallNumber
from calls.sync_services import ingest_calls, parse_google_numbers_header
from leads.models import Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry


class Base(TestCase):
    def setUp(self):
        GoogleCallNumber.objects.all().delete()
        self.tn, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.vel, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='rn_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        # receiver is a T. Nagar counselor whose phone is mapped to the T. Nagar number (SIM 1)
        self.recv = User.objects.create_user(username='rn_recv', password='x', role=UserRole.COUNSELOR, branch=self.tn)
        self.dev = CallDevice.objects.create(user=self.recv, google_sim='1')
        self.tn_num = GoogleCallNumber.objects.create(number='9884678282', branch=self.tn, device=self.dev, sim_account_id='1')
        self.vel_num = GoogleCallNumber.objects.create(number='9884678383', branch=self.vel)
        self.ts = int((timezone.now() - datetime.timedelta(hours=1)).timestamp() * 1000)
        self.k = 0

    def item(self, phone, **extra):
        self.k += 1
        return {'number': phone, 'call_type': 'incoming', 'timestamp_ms': self.ts + self.k * 1000,
                'duration_sec': 30, 'sim_account_id': '1', **extra}


class IngestReceivingNumberTests(Base):
    def test_receiving_number_decides_number_and_branch(self):
        res = ingest_calls(self.dev, [self.item('+919840097001', receiving_number='+91 98846 78383')])
        self.assertEqual((res['created'], res['not_google']), (1, 0))
        enq = LeadEnquiry.objects.get(source=EnquirySource.GOOGLE_CALL)
        # device + SIM 1 would say T. Nagar; the reported receiving number says Velachery
        self.assertEqual((enq.google_call_number, enq.lead.branch), ('+91 98846 78383', self.vel))
        self.assertEqual(enq.payload['receiving_number'], '9884678383')
        self.assertEqual(CallEvent.objects.get().receiving_number, '9884678383')

    def test_unknown_or_inactive_receiving_number_is_normal_call(self):
        self.vel_num.is_active = False
        self.vel_num.save()
        before = Lead.objects.count()
        res = ingest_calls(self.dev, [self.item('+919840097002', receiving_number='9999911111'),
                                      self.item('+919840097003', receiving_number='9884678383'),     # inactive
                                      self.item('+919840097004', receiving_number='not-a-number')])
        self.assertEqual((res['created'], res['not_google']), (0, 3))
        self.assertFalse(LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL).exists())
        self.assertEqual(Lead.objects.count(), before)
        self.assertEqual(sorted(CallEvent.objects.values_list('receiving_number', flat=True)),
                         ['', '9884678383', '9999911111'])

    def test_without_receiving_number_old_app_unchanged(self):
        res = ingest_calls(self.dev, [self.item('+919840097005')])                          # SIM 1 -> T. Nagar
        self.assertEqual(res['created'], 1)
        enq = LeadEnquiry.objects.get(source=EnquirySource.GOOGLE_CALL)
        self.assertEqual((enq.google_call_number, enq.lead.branch), ('+91 98846 78282', self.tn))
        self.assertEqual(enq.payload['receiving_number'], '')
        res = ingest_calls(self.dev, [self.item('+919840097006', sim_account_id='2')])     # unmapped SIM
        self.assertEqual(res['not_google'], 1)

    def test_receiving_number_works_even_before_any_phone_is_mapped(self):
        self.tn_num.device = None
        self.tn_num.save()
        res = ingest_calls(self.dev, [self.item('+919840097007', receiving_number='9884678282')])
        self.assertEqual(res['created'], 1)
        self.assertEqual(LeadEnquiry.objects.get(source=EnquirySource.GOOGLE_CALL).google_call_number, '+91 98846 78282')


class HeaderAndApiTests(Base):
    def setUp(self):
        super().setUp()
        self.token = Token.objects.create(user=self.recv)
        self.api = Client()

    def post(self, calls, **headers):
        return self.api.post(reverse('app_calls_ingest'), {'calls': calls}, content_type='application/json',
                             HTTP_AUTHORIZATION=f'Token {self.token.key}', **headers)

    def test_parse_header(self):
        self.assertEqual(parse_google_numbers_header(' +91 98846 78282, 9884678383,98846-78282, x, 123'),
                         '9884678282,9884678383')
        self.assertEqual(parse_google_numbers_header(''), '')

    def test_header_stored_and_receiving_number_via_api(self):
        r = self.post([self.item('+919840097010', receiving_number='9884678383')],
                      HTTP_X_GOOGLE_NUMBERS='+91 98846 78282, 98846 78383')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()['created'], r.json()['not_google']), (1, 0))
        self.dev.refresh_from_db()
        self.assertEqual(self.dev.reported_numbers, '9884678282,9884678383')
        self.assertIsNotNone(self.dev.reported_numbers_at)
        r = self.post([])                                                                 # old app: no header
        self.dev.refresh_from_db()
        self.assertEqual(self.dev.reported_numbers, '9884678282,9884678383')               # unchanged

    def test_numbers_page_shows_reporting_phones_last_call_and_warning(self):
        self.post([self.item('+919840097011', receiving_number='9884678282')], HTTP_X_GOOGLE_NUMBERS='9884678282')
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('google_call_numbers'))
        self.assertEqual(resp.status_code, 200)
        rows = {n.number: n for n in resp.context['numbers']}
        self.assertEqual([d.pk for d in rows['9884678282'].reporting_phones], [self.dev.pk])
        self.assertIsNotNone(rows['9884678282'].last_call)
        self.assertEqual(rows['9884678383'].reporting_phones, [])
        self.assertIsNone(rows['9884678383'].last_call)
        self.assertContains(resp, 'data-testid="gn-unreported-warning"')
        self.assertContains(resp, 'No phone reports it')
        self.assertEqual([n.number for n in resp.context['unreported']], ['9884678383'])


class ReclassifyReceivingNumberTests(Base):
    def test_reclassify_uses_payload_receiving_number(self):
        lead = Lead.objects.create(name='Old call', phone='9840097020', source='Google Call')
        # enquiry stored with the WRONG (receiver-branch) number, but the app reported the Velachery SIM
        enq = LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=timezone.now(),
                                         google_call_number='+91 98846 78282', branch=self.tn,
                                         provider_event_id='rn-1', payload={'receiving_number': '9884678383'})
        other = LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=timezone.now(),
                                           google_call_number='+91 98846 78282', provider_event_id='rn-2',
                                           payload={'receiving_number': '9000000000'})
        out = StringIO()
        call_command('reclassify_google_calls', '--apply', stdout=out)
        self.assertIn('by receiving number (app v1.3+): 2', out.getvalue())
        enq.refresh_from_db(); other.refresh_from_db()
        self.assertEqual((enq.google_call_number, enq.branch), ('+91 98846 78383', self.vel))
        self.assertEqual(other.google_call_number, '')
        self.assertIn('9000000000', other.payload['not_google_call']['reason'])
