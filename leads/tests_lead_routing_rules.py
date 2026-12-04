from __future__ import annotations

"""
feat/lead-routing-rules:
  1. walk-in -> lead.branch = the walk-in form's branch (new or existing lead), owner unchanged;
  2. Google call -> source "Google Call" (original_source kept), owner = the Google telecaller (the Call Sync
     phone's user); unavailable -> allocation engine; Enrolled keeps owner + status, owner + telecaller notified;
  3. Google Call Leads: verified calls only by default (toggle for unverified), repeats within 2 min collapsed;
     Google Call Numbers lists phones with app version and "sending number";
  5. re-enquiry window REENQUIRY_DAYS=30 from the LAST enquiry: inside = repeat only; after = New, fresh
     assigned_at, previous telecaller if available else allocation engine; Enrolled unchanged + owner notified.
"""

import datetime
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from activities.models import Notification
from branches.models import Branch
from calls.models import CallDevice, GoogleCallNumber
from calls.sync_services import ingest_calls
from lead_channels.models import Channel
from leads.intake import intake_lead
from leads.models import Lead, LeadStatus
from leads.models_enquiry import EnquirySource, LeadEnquiry

TNAGAR_NUM = '9884678282'


def ago(days):
    return timezone.now() - datetime.timedelta(days=days)


class Base(TestCase):
    def setUp(self):
        GoogleCallNumber.objects.all().delete()
        self.tn, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.an, _ = Branch.objects.get_or_create(name='Anna Nagar', defaults={'status': 'Active'})
        Channel.objects.get_or_create(name='Walk-in', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='lr_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.gtc = User.objects.create_user(username='lr_google_tc', password='x', role=UserRole.TELECALLER,
                                            branch=self.tn)
        self.other_tc = User.objects.create_user(username='lr_other_tc', password='x', role=UserRole.TELECALLER,
                                                 branch=self.tn)
        self.dev = CallDevice.objects.create(user=self.gtc, google_sim='1', app_version='1.3.1',
                                             reported_numbers=TNAGAR_NUM)
        self.gnum = GoogleCallNumber.objects.create(number=TNAGAR_NUM, branch=self.tn, device=self.dev,
                                                    sim_account_id='1')
        self.k = 0

    def lead(self, phone, days_old=0, **fields):
        fields.setdefault('branch', self.tn)
        fields.setdefault('source', 'Website')
        lead = Lead.objects.create(name=fields.pop('name', 'Student'), phone=phone, **fields)
        if days_old:
            Lead.all_objects.filter(pk=lead.pk).update(created_at=ago(days_old))
            lead.refresh_from_db()
        return lead

    def call(self, phone, call_type='incoming', duration=40, when=None):
        self.k += 1
        when = when or (timezone.now() - datetime.timedelta(minutes=30) + datetime.timedelta(seconds=self.k))
        return ingest_calls(self.dev, [{
            'number': phone, 'call_type': call_type, 'timestamp_ms': int(when.timestamp() * 1000),
            'duration_sec': duration, 'sim_account_id': '1', 'receiving_number': TNAGAR_NUM}])


# ------------------------------------------------------------------ rule 1
class WalkinBranchTests(Base):
    def submit(self, branch, name, phone):
        url = reverse('public_student_enquiry_branch', kwargs={'branch_id': branch.id})
        return self.client.post(url, {'name': name, 'phone': phone, 'branch_id': branch.id})

    def test_walkin_at_anna_nagar_moves_tnagar_lead_owner_unchanged(self):
        lead = self.lead('9840100001', days_old=5, name='Kumar', assigned_telecaller=self.other_tc)
        resp = self.submit(self.an, 'Kumar', '9840100001')
        self.assertEqual(resp.status_code, 200)
        lead.refresh_from_db()
        self.assertEqual(lead.branch, self.an)
        self.assertIn(self.tn, lead.secondary_branches.all())
        self.assertEqual(lead.assigned_telecaller, self.other_tc)

    def test_new_walkin_gets_form_branch(self):
        self.submit(self.an, 'Fresh', '9840100002')
        self.assertEqual(Lead.objects.get(normalized_phone='9840100002').branch, self.an)

    def test_enrolled_walkin_keeps_status(self):
        lead = self.lead('9840100003', days_old=50, name='Done', status='Enrolled', assigned_telecaller=self.other_tc)
        self.submit(self.an, 'Done', '9840100003')
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.assigned_telecaller), ('Enrolled', self.other_tc))
        self.assertEqual(lead.branch, self.an)


# ------------------------------------------------------------------ rule 2
class GoogleCallRuleTests(Base):
    def test_new_google_call_lead_goes_to_google_telecaller(self):
        self.call('9840200001')
        lead = Lead.objects.get(normalized_phone='9840200001')
        self.assertEqual((lead.source, lead.assigned_telecaller), ('Google Call', self.gtc))

    def test_existing_lead_becomes_google_call_and_keeps_original_source(self):
        lead = self.lead('9840200002', days_old=5, assigned_telecaller=self.other_tc, status=LeadStatus.FOLLOW_UP)
        self.call('9840200002')
        lead.refresh_from_db()
        self.assertEqual(lead.source, 'Google Call')
        self.assertEqual(lead.custom_fields['original_source'], 'Website')
        self.assertEqual(lead.assigned_telecaller, self.gtc)
        self.assertEqual(lead.status, LeadStatus.FOLLOW_UP)             # within 30 days: status unchanged
        self.assertTrue(LeadEnquiry.objects.filter(lead=lead, source=EnquirySource.GOOGLE_CALL).exists())

    def test_google_call_on_40_day_old_lead_goes_to_google_telecaller_and_new(self):
        lead = self.lead('9840200003', days_old=40, assigned_telecaller=self.other_tc, status='Not Interested')
        self.call('9840200003')
        lead.refresh_from_db()
        self.assertEqual(lead.assigned_telecaller, self.gtc)            # Google call beats the 30-day owner rule
        self.assertEqual(lead.status, LeadStatus.NEW)
        self.assertGreater(lead.assigned_at, timezone.now() - datetime.timedelta(minutes=1))

    def test_missed_call_same_rule(self):
        lead = self.lead('9840200004', days_old=3, assigned_telecaller=self.other_tc)
        self.call('9840200004', call_type='missed', duration=0)
        lead.refresh_from_db()
        self.assertEqual((lead.source, lead.assigned_telecaller), ('Google Call', self.gtc))

    def test_off_duty_google_telecaller_uses_allocation_engine(self):
        User.objects.filter(pk=self.gtc.pk).update(is_on_duty=False)
        self.dev = CallDevice.objects.select_related('user').get(pk=self.dev.pk)   # as a new sync request loads it
        with mock.patch('leads.assignment.assign_new_lead', return_value=True) as engine:
            self.call('9840200005')
        self.assertTrue(engine.called)
        self.assertEqual(Lead.objects.get(normalized_phone='9840200005').source, 'Google Call')

    def test_enrolled_lead_keeps_owner_and_status_and_notifies(self):
        lead = self.lead('9840200006', days_old=60, assigned_telecaller=self.other_tc, status='Enrolled')
        self.call('9840200006')
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.assigned_telecaller), ('Enrolled', self.other_tc))
        self.assertEqual(lead.source, 'Google Call')
        self.assertTrue(Notification.objects.filter(recipient=self.other_tc, title__icontains='enrolled').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.gtc, title__icontains='enrolled').exists())


# ------------------------------------------------------------------ rule 5
class ReenquiryWindowTests(Base):
    def test_within_30_days_repeat_only(self):
        lead = self.lead('9840300001', days_old=20, assigned_telecaller=self.other_tc, status='Lost')
        res = intake_lead(phone='9840300001', name='Student', source='Website', branch=self.tn)
        self.assertEqual(res.action_taken, 'RETAINED_WITHIN_10_DAYS')     # stored code kept for reports
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.assigned_telecaller), ('Lost', self.other_tc))

    def test_after_30_days_new_previous_telecaller_fresh_assigned_at(self):
        lead = self.lead('9840300002', days_old=40, assigned_telecaller=self.other_tc, status='Not Interested',
                         assigned_at=ago(40))
        intake_lead(phone='9840300002', name='Student', source='Website', branch=self.tn)
        lead.refresh_from_db()
        self.assertEqual(lead.status, LeadStatus.NEW)
        self.assertEqual(lead.assigned_telecaller, self.other_tc)
        self.assertGreater(lead.assigned_at, timezone.now() - datetime.timedelta(minutes=1))
        self.assertIn('re-enquiry after 40 days', lead.status_history.order_by('-id').first().remarks)

    def test_after_30_days_unavailable_telecaller_uses_allocation_engine(self):
        self.other_tc.is_active = False
        self.other_tc.save()
        self.lead('9840300003', days_old=45, assigned_telecaller=self.other_tc, status='Junk')
        with mock.patch('leads.intake.auto_assign', return_value=True) as engine:
            intake_lead(phone='9840300003', name='Student', source='Website', branch=self.tn)
        self.assertTrue(engine.called)
        self.assertEqual(Lead.objects.get(normalized_phone='9840300003').status, LeadStatus.NEW)

    def test_after_30_days_enrolled_unchanged_owner_notified(self):
        lead = self.lead('9840300004', days_old=90, assigned_telecaller=self.other_tc, status='Enrolled')
        intake_lead(phone='9840300004', name='Student', source='Website', branch=self.tn)
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.assigned_telecaller), ('Enrolled', self.other_tc))
        self.assertTrue(Notification.objects.filter(recipient=self.other_tc, title__icontains='re-enquiry').exists())

    def test_window_counts_from_last_enquiry_not_creation(self):
        lead = self.lead('9840300005', days_old=60, assigned_telecaller=self.other_tc, status='Lost')
        LeadEnquiry.objects.create(lead=lead, source=EnquirySource.WEBSITE, occurred_at=ago(10))
        intake_lead(phone='9840300005', name='Student', source='Website', branch=self.tn)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'Lost')                            # 10 days since the last enquiry

    @override_settings(REENQUIRY_DAYS=5)
    def test_window_is_a_setting(self):
        lead = self.lead('9840300006', days_old=7, assigned_telecaller=self.other_tc, status='Lost')
        intake_lead(phone='9840300006', name='Student', source='Website', branch=self.tn)
        lead.refresh_from_db()
        self.assertEqual(lead.status, LeadStatus.NEW)


# ------------------------------------------------------------------ rule 3
class GoogleCallLeadsPageTests(Base):
    def enquiry(self, lead, when, verified=True, new=False):
        return LeadEnquiry.objects.create(
            lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=when, branch=self.tn, is_new_lead=new,
            google_call_number='+91 98846 78282',
            payload={'receiving_number': TNAGAR_NUM if verified else ''})

    def get(self, **params):
        self.client.force_login(self.admin)
        return self.client.get(reverse('google_call_leads'), params)

    def test_verified_only_by_default_toggle_shows_unverified(self):
        a = self.lead('9840400001')
        b = self.lead('9840400002')
        self.enquiry(a, ago(1), verified=True, new=True)
        self.enquiry(b, ago(2), verified=False, new=True)
        resp = self.get()
        self.assertEqual(resp.context['kpi']['total'], 1)
        self.assertEqual(resp.context['total'], 1)                       # pills follow the toggle
        self.assertNotContains(resp, 'data-testid="gc-unverified"')
        resp = self.get(unverified='1')
        self.assertEqual(resp.context['kpi']['total'], 2)
        self.assertContains(resp, 'data-testid="gc-unverified"', count=1)

    def test_repeats_within_two_minutes_collapse(self):
        lead = self.lead('9840400003')
        base = ago(1)
        first = self.enquiry(lead, base, new=True)
        self.enquiry(lead, base + datetime.timedelta(seconds=50))
        last = self.enquiry(lead, base + datetime.timedelta(seconds=150))      # 100 s after the previous
        later = self.enquiry(lead, base + datetime.timedelta(minutes=10))
        resp = self.get()
        rows = list(resp.context['page'].object_list)
        self.assertEqual([r.pk for r in rows], [later.pk, last.pk])
        self.assertEqual(rows[1].attempts, 3)
        self.assertTrue(rows[1].group_new)                                 # the burst created the lead
        self.assertEqual(resp.context['kpi']['total'], 2)
        self.assertEqual((resp.context['kpi']['new'], resp.context['kpi']['repeat']), (1, 1))
        self.assertContains(resp, '3 attempts')
        self.assertFalse(any(r.pk == first.pk for r in rows))

    def test_numbers_page_lists_phones_with_version_and_sending_number(self):
        old_user = User.objects.create_user(username='lr_old_app', password='x', role=UserRole.TELECALLER)
        old = CallDevice.objects.create(user=old_user, google_sim='1', app_version='1.2')
        GoogleCallNumber.objects.create(number='9884678383', branch=self.an, device=old, sim_account_id='1')
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('google_call_numbers'))
        phones = {p['device'].pk: p for p in resp.context['phones']}
        self.assertTrue(phones[self.dev.pk]['sending_number'])
        self.assertFalse(phones[old.pk]['sending_number'])
        self.assertContains(resp, '1.3.1')
        self.assertContains(resp, f'data-testid="gn-sending-{old.pk}"')
