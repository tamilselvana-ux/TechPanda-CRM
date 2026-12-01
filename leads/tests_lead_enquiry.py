from __future__ import annotations

import datetime
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallDevice
from calls.sync_services import ingest_calls
from fb_leads.crm import clean_meta_phone, push_to_crm
from fb_leads.models import FacebookLead
from leads.intake import intake_lead
from leads.models import DuplicateLeadRecord, Lead, LeadStatus
from leads.models_enquiry import EnquirySource, LeadEnquiry


class LeadEnquiryIntakeTests(TestCase):
    """intake_lead writes exactly one LeadEnquiry per real enquiry; dedup behaviour unchanged."""

    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})

    def test_create_writes_one_new_enquiry(self):
        res = intake_lead(phone="9840011001", source="Facebook", channel_name="Facebook",
                          name="Asha", branch=self.branch, provider_event_id="lg-1")
        self.assertTrue(res.created)
        enqs = list(LeadEnquiry.objects.filter(lead=res.lead))
        self.assertEqual(len(enqs), 1)
        e = enqs[0]
        self.assertTrue(e.is_new_lead)
        self.assertEqual(e.source, EnquirySource.META)
        self.assertEqual(e.provider_event_id, "lg-1")
        self.assertEqual(e.branch, self.branch)
        self.assertIsNone(e.duplicate_record)

    def test_merge_within_10_days_writes_one_repeat_enquiry(self):
        first = intake_lead(phone="9840011002", source="Facebook", name="Bala", branch=self.branch)
        before_leads = Lead.objects.count()
        res = intake_lead(phone="+91 98400 11002", source="Google Call", channel_name="Google Ads",
                          name="Bala", provider_event_id="gcall_x_1")
        self.assertEqual(res.action_taken, "RETAINED_WITHIN_10_DAYS")
        self.assertEqual(res.lead.pk, first.lead.pk)
        self.assertEqual(Lead.objects.count(), before_leads)          # still one lead per phone
        self.assertEqual(LeadEnquiry.objects.filter(lead=first.lead).count(), 2)
        repeat = LeadEnquiry.objects.get(lead=first.lead, is_new_lead=False)
        self.assertEqual(repeat.source, EnquirySource.GOOGLE_CALL)
        self.assertEqual(repeat.duplicate_record, res.duplicate_record)
        self.assertIsNotNone(repeat.duplicate_record)

    def test_merge_after_10_days_writes_one_repeat_enquiry(self):
        old = Lead.objects.create(name="Chitra", phone="9840011003", source="Manual Entry",
                                  status=LeadStatus.LOST, branch=self.branch)
        Lead.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=25))
        with self.captureOnCommitCallbacks(execute=True):
            res = intake_lead(phone="9840011003", source="Instagram", name="Chitra",
                              incoming_timestamp=timezone.now())
        self.assertEqual(res.action_taken, "UPDATED_AFTER_10_DAYS")
        self.assertEqual(res.lead.pk, old.pk)
        enqs = list(LeadEnquiry.objects.filter(lead=old))
        self.assertEqual(len(enqs), 1)
        self.assertFalse(enqs[0].is_new_lead)
        self.assertEqual(enqs[0].source, EnquirySource.META)
        self.assertEqual(enqs[0].duplicate_record, res.duplicate_record)

    def test_resync_same_event_adds_nothing(self):
        intake_lead(phone="9840011004", source="Facebook", name="Divya", provider_event_id="lg-dup")
        res = intake_lead(phone="9840011004", source="Facebook", name="Divya", provider_event_id="lg-dup")
        self.assertEqual(res.action_taken, "IDEMPOTENT_IGNORED")
        self.assertEqual(LeadEnquiry.objects.filter(provider_event_id="lg-dup").count(), 1)

    def test_enquiry_failure_never_blocks_intake(self):
        with mock.patch("leads.models_enquiry.LeadEnquiry.objects.create", side_effect=RuntimeError("boom")):
            with self.assertLogs("crm", level="ERROR"):
                res = intake_lead(phone="9840011005", source="Facebook", name="Esha")
        self.assertTrue(res.created)
        self.assertTrue(Lead.objects.filter(pk=res.lead.pk).exists())
        self.assertEqual(LeadEnquiry.objects.filter(lead=res.lead).count(), 0)


class BackfillLeadEnquiriesTests(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="T. Nagar", defaults={"status": "Active"})
        a = intake_lead(phone="9840022001", source="Facebook", name="Farah", branch=self.branch)
        intake_lead(phone="9840022001", source="Google Call", channel_name="Google Ads", name="Farah")
        intake_lead(phone="9840022002", source="TeleCRM", name="Gopi")
        Lead.objects.create(name="Hari", phone="9840022003", source="Manual")    # no enquiry yet
        # Simulate history from before the enquiry log existed.
        LeadEnquiry.objects.all().delete()
        self.lead_a = a.lead

    def _run(self, *args):
        out = StringIO()
        call_command("backfill_lead_enquiries", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_writes_nothing(self):
        out = self._run()
        self.assertIn("Would add 4 enquiries", out)
        self.assertEqual(LeadEnquiry.objects.count(), 0)

    def test_apply_then_rerun_adds_nothing(self):
        self._run("--apply")
        self.assertEqual(LeadEnquiry.objects.filter(is_new_lead=True).count(), 3)   # one per lead
        self.assertEqual(LeadEnquiry.objects.filter(is_new_lead=False).count(),
                         DuplicateLeadRecord.objects.count())
        first_total = LeadEnquiry.objects.count()
        out = self._run("--apply")
        self.assertIn("Added 0 enquiries", out)
        self.assertEqual(LeadEnquiry.objects.count(), first_total)
        repeat = LeadEnquiry.objects.get(lead=self.lead_a, is_new_lead=False)
        self.assertEqual(repeat.source, EnquirySource.GOOGLE_CALL)


class GoogleCallPageTests(TestCase):
    """A Meta-first lead that later calls a branch Google number shows on Google Call Leads under the call date."""

    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="T. Nagar", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="gc_admin", password="x", role=UserRole.ADMIN)
        self.receiver = User.objects.create_user(username="gc_recv", password="x",
                                                 role=UserRole.COUNSELOR, branch=self.branch)

    def test_meta_first_lead_listed_under_call_date(self):
        meta = intake_lead(phone="9840033001", source="Facebook", channel_name="Facebook",
                           name="Indu", branch=self.branch, provider_event_id="lg-indu")
        call_time = timezone.now() - datetime.timedelta(days=2)
        device = CallDevice.objects.create(user=self.receiver, google_sim="all")
        res = ingest_calls(device, [{
            "number": "+919840033001", "call_type": "incoming",
            "timestamp_ms": int(call_time.timestamp() * 1000), "duration_sec": 42, "sim_account_id": "1",
        }])
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["new_leads"], 0)
        self.assertEqual(Lead.objects.filter(phone__endswith="9840033001").count(), 1)

        self.client.force_login(self.admin)
        resp = self.client.get(reverse("google_call_leads"))
        self.assertEqual(resp.status_code, 200)
        rows = list(resp.context["page"].object_list)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.lead_id, meta.lead.pk)
        self.assertFalse(row.is_new_lead)
        self.assertEqual(row.occurred_at.date(), call_time.date())
        self.assertEqual(row.google_call_number, "+91 98846 78282")
        self.assertContains(resp, "Repeat")
        self.assertContains(resp, f"#{meta.lead.pk}")

        # Date filter is on the call date, not the lead's creation date.
        d = timezone.localtime(row.occurred_at).date().isoformat()
        resp = self.client.get(reverse("google_call_leads"), {"date_from": d, "date_to": d})
        self.assertEqual(len(resp.context["page"].object_list), 1)
        today = timezone.localdate().isoformat()
        resp = self.client.get(reverse("google_call_leads"), {"date_from": today, "date_to": today})
        self.assertEqual(len(resp.context["page"].object_list), 0)


class MetaPhoneCleanupTests(TestCase):
    def test_clean_meta_phone(self):
        self.assertEqual(clean_meta_phone("9876543210"), ("9876543210", ""))
        self.assertEqual(clean_meta_phone("+91 98765-43210"), ("9876543210", ""))
        raw = "+91 98765 43210 / 9123456789 (whatsapp)"
        self.assertEqual(clean_meta_phone(raw), ("9876543210", raw))
        self.assertEqual(clean_meta_phone("+447700900123"), ("+447700900123", ""))   # foreign, fits
        self.assertEqual(clean_meta_phone("call me after 6pm on my office line"), ("", "call me after 6pm on my office line"))

    def test_push_long_phone_value_no_1406(self):
        raw = "+91 98765 43210 / 9123456789 (whatsapp)"
        self.assertGreater(len(raw), 20)
        fb = FacebookLead.objects.create(leadgen_id="lg-long", full_name="Jaya", phone=raw, form_name="Velachery DS")
        lead = push_to_crm(fb)
        fb.refresh_from_db()
        self.assertIsNotNone(lead, fb.crm_error)
        self.assertEqual(lead.phone, "9876543210")
        self.assertIn(raw, lead.notes)
        enq = LeadEnquiry.objects.get(lead=lead)
        self.assertEqual(enq.facebook_lead_id, fb.pk)
        self.assertEqual(enq.source, EnquirySource.META)

    def test_push_unusable_long_phone_reports_error(self):
        fb = FacebookLead.objects.create(leadgen_id="lg-bad", full_name="Kala",
                                         phone="call me after 6pm on my office line")
        self.assertIsNone(push_to_crm(fb))
        fb.refresh_from_db()
        self.assertEqual(fb.crm_result, "error")
        self.assertIn("No valid 10-digit Indian mobile", fb.crm_error)
