from __future__ import annotations

import datetime

from django.test import TestCase, override_settings
from django.utils import timezone

from fb_leads.crm import push_to_crm
from fb_leads.models import FacebookLead
from leads.models import Lead, LeadEnquiry


@override_settings(REENQUIRY_DAYS=10)   # these tests check submission time vs push time with a 10-day window
class FacebookSubmissionTimeTenDayRuleTests(TestCase):
    """
    The 10-day duplicate comparison uses when the person submitted the Meta form
    (FacebookLead.created_on_facebook), not when the CRM happened to push it.
    """

    def _existing_lead(self, phone, days_old, name="Meena"):
        # Same name as the form, so intake doesn't flag a family member sharing the phone.
        lead = Lead.objects.create(name=name, phone=phone, source="Manual")
        Lead.objects.filter(pk=lead.pk).update(created_at=timezone.now() - datetime.timedelta(days=days_old))
        return lead

    def _push(self, leadgen_id, phone, submitted_days_ago):
        fb = FacebookLead.objects.create(
            leadgen_id=leadgen_id, full_name="Meena", phone=phone,
            created_on_facebook=timezone.now() - datetime.timedelta(days=submitted_days_ago),
        )
        with self.captureOnCommitCallbacks(execute=True):
            lead = push_to_crm(fb)
        fb.refresh_from_db()
        self.assertIsNotNone(lead, fb.crm_error)
        return fb, lead

    def test_submitted_12_days_ago_pushed_today_follows_over_10_day_path(self):
        existing = self._existing_lead("9840055001", days_old=24)
        fb, lead = self._push("lg-12d", "9840055001", submitted_days_ago=12)   # 24 - 12 = 12 days
        self.assertEqual(lead.pk, existing.pk)
        enq = LeadEnquiry.objects.get(facebook_lead=fb)
        self.assertEqual(enq.payload["action_taken"], "UPDATED_AFTER_10_DAYS")
        self.assertEqual(enq.duplicate_record.action_taken, "UPDATED_AFTER_10_DAYS")
        self.assertAlmostEqual(enq.duplicate_record.elapsed_days, 12, delta=0.1)
        self.assertEqual(enq.occurred_at, fb.created_on_facebook)

    def test_late_push_uses_submission_time_not_push_time(self):
        # Lead 20 days old; the form was submitted 12 days ago (8 days after the lead) and only
        # pushed today. Measured from submission it is a <=10-day repeat. Measured from the push
        # time (the old bug) it would wrongly be treated as a >10-day re-enquiry (20 days).
        existing = self._existing_lead("9840055002", days_old=20)
        fb, lead = self._push("lg-8d", "9840055002", submitted_days_ago=12)
        self.assertEqual(lead.pk, existing.pk)
        enq = LeadEnquiry.objects.get(facebook_lead=fb)
        self.assertEqual(enq.duplicate_record.action_taken, "RETAINED_WITHIN_10_DAYS")
        self.assertAlmostEqual(enq.duplicate_record.elapsed_days, 8, delta=0.1)

    def test_missing_submission_time_falls_back_to_now(self):
        existing = self._existing_lead("9840055003", days_old=5, name="Nila")
        fb = FacebookLead.objects.create(leadgen_id="lg-none", full_name="Nila", phone="9840055003")
        with self.captureOnCommitCallbacks(execute=True):
            lead = push_to_crm(fb)
        self.assertEqual(lead.pk, existing.pk)
        self.assertEqual(LeadEnquiry.objects.get(facebook_lead=fb).duplicate_record.action_taken,
                         "RETAINED_WITHIN_10_DAYS")
