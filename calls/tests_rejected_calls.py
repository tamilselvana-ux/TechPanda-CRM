from __future__ import annotations

"""
Calls the CRM refuses are saved with the reason (calls.RejectedCall) instead of only being returned
to the app: a number that is not a phone number, an unknown call type, missing data, a call before
the sync cutoff date. Sending the same call again (app retry / "Resend 7 days") bumps times_seen and
adds no row. The Call Sync status command shows the counts and reasons.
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
from calls.models import CallDevice, CallEvent, GoogleCallNumber, RejectedCall, RejectedCallReason
from calls.sync_services import ingest_calls


class Base(TestCase):
    def setUp(self):
        GoogleCallNumber.objects.all().delete()
        self.branch, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.user = User.objects.create_user(username='rj_recv', password='x', role=UserRole.COUNSELOR,
                                             branch=self.branch)
        self.dev = CallDevice.objects.create(user=self.user, google_sim='1')
        GoogleCallNumber.objects.create(number='9884678282', branch=self.branch, device=self.dev, sim_account_id='1')
        self.ts = int((timezone.now() - datetime.timedelta(hours=1)).timestamp() * 1000)

    def item(self, number, **extra):
        return {'number': number, 'call_type': 'incoming', 'timestamp_ms': self.ts, 'duration_sec': 20,
                'sim_account_id': '1', 'receiving_number': '9884678282', **extra}


class RecordRejectedTests(Base):
    def test_international_number_is_accepted_not_refused(self):
        res = ingest_calls(self.dev, [self.item('+971501234567')])
        self.assertEqual((res['created'], res['errors']), (1, []))
        self.assertFalse(RejectedCall.objects.exists())

    def test_bad_number_saved_with_reason_and_still_reported_to_app(self):
        res = ingest_calls(self.dev, [self.item('5551234'), self.item('9840011122')])
        self.assertEqual(res['created'], 1)
        self.assertEqual(len(res['errors']), 1)
        self.assertIn('bad number', res['errors'][0]['error'])
        rej = RejectedCall.objects.get()
        self.assertEqual((rej.device, rej.raw_number, rej.reason_code, rej.call_type),
                         (self.dev, '5551234', RejectedCallReason.BAD_NUMBER, 'incoming'))
        self.assertEqual(int(rej.started_at.timestamp() * 1000), self.ts)
        self.assertEqual(rej.payload['receiving_number'], '9884678282')
        self.assertEqual(CallEvent.objects.count(), 1)

    def test_same_call_sent_again_counts_instead_of_adding_rows(self):
        for _ in range(3):
            ingest_calls(self.dev, [self.item('12345')])
        rej = RejectedCall.objects.get()
        self.assertEqual(rej.times_seen, 3)
        self.assertGreaterEqual(rej.last_seen_at, rej.first_seen_at)

    def test_bad_call_type_and_missing_data(self):
        res = ingest_calls(self.dev, [self.item('9840011133', call_type='outgoing'),
                                      {'number': '9840011144', 'call_type': 'missed'},     # no timestamp_ms
                                      'not-an-object'])
        self.assertEqual(len(res['errors']), 3)
        self.assertEqual(res['errors'][1]['error'], 'missing field: timestamp_ms')
        codes = sorted(RejectedCall.objects.values_list('reason_code', flat=True))
        self.assertEqual(codes, sorted([RejectedCallReason.BAD_CALL_TYPE, RejectedCallReason.BAD_DATA,
                                        RejectedCallReason.BAD_DATA]))
        no_time = RejectedCall.objects.get(raw_number='9840011144')
        self.assertIsNone(no_time.started_at)

    def test_call_before_cutoff_is_saved(self):
        self.dev.sync_cutoff_date = timezone.localdate()
        self.dev.save()
        old_ts = int((timezone.now() - datetime.timedelta(days=3)).timestamp() * 1000)
        res = ingest_calls(self.dev, [self.item('9840011155', timestamp_ms=old_ts)])
        self.assertEqual(res['skipped_cutoff'], 1)
        rej = RejectedCall.objects.get()
        self.assertEqual(rej.reason_code, RejectedCallReason.BEFORE_CUTOFF)
        self.assertIn('cutoff', rej.reason)

    def test_good_calls_create_no_rejected_rows(self):
        ingest_calls(self.dev, [self.item('9840011166'), self.item('9840011177', receiving_number='9000000000')])
        self.assertFalse(RejectedCall.objects.exists())     # not_google is a saved normal call, not refused


class ApiAndStatusTests(Base):
    def test_api_saves_rejected_call(self):
        token = Token.objects.create(user=self.user)
        r = Client().post(reverse('app_calls_ingest'), {'calls': [self.item('*121#')]},
                          content_type='application/json', HTTP_AUTHORIZATION=f'Token {token.key}')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(len(r.json()['errors']), 1)
        self.assertEqual(RejectedCall.objects.get().reason_code, RejectedCallReason.BAD_NUMBER)

    def test_status_command_shows_counts_reasons_and_masks_numbers(self):
        ingest_calls(self.dev, [self.item('555-1234')])
        ingest_calls(self.dev, [self.item('555-1234')])
        ingest_calls(self.dev, [self.item('9840011188', call_type='weird')])
        out = StringIO()
        call_command('call_sync_status', stdout=out)
        text = out.getvalue()
        self.assertIn('refused calls: 2 (last 7 days: 2)', text)
        self.assertIn('Not a valid phone number: 1', text)
        self.assertIn('Unknown call type: 1', text)
        self.assertIn('...1234', text)
        self.assertIn('(sent 2x)', text)
        self.assertNotIn('555-1234', text)                   # full number never printed

    def test_status_command_device_without_refusals(self):
        out = StringIO()
        call_command('call_sync_status', stdout=out)
        self.assertIn('refused calls: none', out.getvalue())
