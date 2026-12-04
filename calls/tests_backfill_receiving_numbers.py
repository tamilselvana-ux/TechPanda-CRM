from __future__ import annotations

"""backfill_google_receiving_numbers: learn phone + SIM -> Google number from verified calls, fix old calls."""

import datetime
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallDevice, CallEvent, GoogleCallNumber
from leads.models import Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry
from leads.views_google_call import is_verified


class BackfillReceivingNumbersTests(TestCase):
    def setUp(self):
        GoogleCallNumber.objects.all().delete()
        self.tn, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.vel, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        ua = User.objects.create_user(username='bf_a', password='x', role=UserRole.TELECALLER, first_name='Anu')
        ub = User.objects.create_user(username='bf_b', password='x', role=UserRole.TELECALLER, first_name='Bala')
        self.a = CallDevice.objects.create(user=ua, app_version='1.3.1')
        self.b = CallDevice.objects.create(user=ub, app_version='1.3.1')
        GoogleCallNumber.objects.create(number='9884678282', branch=self.tn)
        GoogleCallNumber.objects.create(number='9884678383', branch=self.vel)
        self.k = 0

    def call(self, dev, sim, receiving='', with_enquiry=False):
        self.k += 1
        when = timezone.now() - datetime.timedelta(days=2, minutes=self.k)
        ce = CallEvent.objects.create(device=dev, phone=f'98400{self.k:05d}', raw_number=f'+9198400{self.k:05d}',
                                      call_type='incoming', started_at=when, sim_account_id=sim,
                                      receiving_number=receiving)
        enq = None
        if with_enquiry:
            lead = Lead.objects.create(name=f'Caller {self.k}', phone=ce.phone)
            enq = LeadEnquiry.objects.create(
                lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=when, google_call_number='',
                provider_event_id=f"gcall_{dev.id}_{ce.raw_number}_{when.isoformat()}", payload={})
        return ce, enq

    def run_cmd(self, *args):
        out = StringIO()
        call_command('backfill_google_receiving_numbers', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_then_apply(self):
        self.call(self.a, '1', receiving='9884678282')                 # verified: phone A, SIM 1 -> T. Nagar
        old1, enq1 = self.call(self.a, '1', with_enquiry=True)
        old2, _ = self.call(self.a, '1')                                 # recorded as a normal call: no enquiry
        self.call(self.a, '2')                                           # SIM 2 never verified
        self.call(self.b, '1', receiving='9884678282')                   # phone B, SIM 1 seen with 2 numbers
        self.call(self.b, '1', receiving='9884678383')
        amb, _ = self.call(self.b, '1')
        nosim, _ = self.call(self.a, '')

        text = self.run_cmd()
        self.assertIn('+91 98846 78282 (T. Nagar): 2 call(s), 1 with a Google Call enquiry', text)
        self.assertIn('SIM 2: 1 call(s) - no verified call from this phone + SIM yet', text)
        self.assertIn('Bala (app 1.3.1) SIM 1: 1 call(s) - seen with +91 98846 78282, +91 98846 78383 - not guessing', text)
        self.assertIn('SIM -: 1 call(s) - no SIM id on the call', text)
        self.assertIn('Would fix 2 call(s)', text)
        old1.refresh_from_db()
        self.assertEqual(old1.receiving_number, '')                      # dry run wrote nothing

        self.run_cmd('--apply')
        old1.refresh_from_db(); old2.refresh_from_db(); amb.refresh_from_db(); nosim.refresh_from_db()
        enq1.refresh_from_db()
        self.assertEqual((old1.receiving_number, old2.receiving_number), ('9884678282', '9884678282'))
        self.assertEqual((amb.receiving_number, nosim.receiving_number), ('', ''))
        self.assertEqual(enq1.branch, self.tn)
        self.assertEqual(enq1.google_call_number, '+91 98846 78282')
        self.assertEqual(enq1.payload['receiving_number'], '9884678282')
        self.assertIn('learned', enq1.payload['receiving_number_source'])
        self.assertTrue(is_verified(enq1))                               # counted as verified on the page

        self.assertIn('Would fix 0 call(s)', self.run_cmd())             # idempotent
