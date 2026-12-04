from __future__ import annotations

"""call_sync_status "By Google number" section: read-only per-number and per-branch call counts."""

import datetime
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallDevice, CallEvent, GoogleCallNumber
from leads.models import Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry


class ByGoogleNumberTests(TestCase):
    def setUp(self):
        GoogleCallNumber.objects.all().delete()
        self.tn, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.vel, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        user = User.objects.create_user(username='bn_tc', password='x', role=UserRole.TELECALLER,
                                        first_name='Priya', last_name='K', branch=self.tn)
        self.dev = CallDevice.objects.create(user=user, app_version='1.3.1')
        GoogleCallNumber.objects.create(number='9884678282', branch=self.tn, device=self.dev)
        GoogleCallNumber.objects.create(number='9884678383', branch=self.vel)
        now = timezone.now()
        for i, when in enumerate([now - datetime.timedelta(minutes=10), now - datetime.timedelta(days=3)]):
            CallEvent.objects.create(device=self.dev, phone=f'98400000{i:02d}', raw_number='x', call_type='incoming',
                                     started_at=when, receiving_number='9884678282')
        lead = Lead.objects.create(name='Guessed', phone='9840000099')
        LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=now, branch=self.vel,
                                   payload={'receiving_number': ''})
        LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL,
                                   occurred_at=now - datetime.timedelta(days=2), branch=self.vel, payload={})
        LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=now, branch=self.tn,
                                   payload={'receiving_number': '9884678282'})      # verified: not counted

    def run_cmd(self):
        out = StringIO()
        with CaptureQueriesContext(connection) as ctx:
            call_command('call_sync_status', stdout=out)
        return out.getvalue(), ctx.captured_queries

    def test_section(self):
        text, _ = self.run_cmd()
        self.assertIn('By Google number', text)
        self.assertIn('+91 98846 78282 (T. Nagar): today 1, 7 days 2, last call', text)
        self.assertIn('sent by Priya K (app 1.3.1)', text)
        self.assertIn('+91 98846 78383 (Velachery): NO CALLS in 7 days (last call: never)', text)
        self.assertIn('Velachery: today 1, 7 days 2', text)
        self.assertNotIn('T. Nagar: today', text.split('Unverified Google calls by branch')[1])

    def test_read_only(self):
        _, queries = self.run_cmd()
        writes = [q['sql'] for q in queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'ALTER', 'DROP', 'CREATE'))]
        self.assertEqual(writes, [])
