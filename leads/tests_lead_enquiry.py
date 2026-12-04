from __future__ import annotations

import datetime
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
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

    @override_settings(REENQUIRY_DAYS=10)   # checks the after-the-window path with a 10-day window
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
        resp = self.client.get(reverse("google_call_leads"), {"view": "calls", "unverified": "1"})   # one row per call
        self.assertEqual(resp.status_code, 200)
        rows = list(resp.context["page"].object_list)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.lead_id, meta.lead.pk)
        self.assertFalse(row.is_new_lead)
        self.assertEqual(row.occurred_at.date(), call_time.date())
        self.assertEqual(row.google_call_number, "+91 98846 78282")
        self.assertContains(resp, "Repeat")
        self.assertContains(resp, f'data-open-360="{meta.lead.pk}"')   # caller opens Lead 360 (no lead ID shown)

        # Date filter is on the call date, not the lead's creation date.
        d = timezone.localtime(row.occurred_at).date().isoformat()
        resp = self.client.get(reverse("google_call_leads"), {"date_from": d, "date_to": d, "view": "calls", "unverified": "1"})
        self.assertEqual(len(resp.context["page"].object_list), 1)
        today = timezone.localdate().isoformat()
        resp = self.client.get(reverse("google_call_leads"), {"date_from": today, "date_to": today, "view": "calls", "unverified": "1"})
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


class LeadOwnerSummaryTests(TestCase):
    """Owner shown on list pages: a person, the branch pool, or Unassigned - never just 'Assigned'."""

    def setUp(self):
        from leads.models import LeadOwnerType
        self.OT = LeadOwnerType
        self.branch, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.tc = User.objects.create_user(username="own_tc", password="x", role=UserRole.TELECALLER,
                                           first_name="Karthik", last_name="B", branch=self.branch)
        self.co = User.objects.create_user(username="own_co", password="x", role=UserRole.COUNSELOR,
                                           first_name="Arshiya", last_name="Anjum", branch=self.branch)
        self.sh = User.objects.create_user(username="own_sh", password="x", role=UserRole.SALES_HEAD,
                                           first_name="Suga", last_name="T", branch=self.branch)

    def _lead(self, phone, **kw):
        return Lead.objects.create(name="Owner test", phone=phone, source="Google Call", branch=self.branch, **kw)

    def test_counselor_owned_lead_shows_counselor_not_assigned(self):
        ld = self._lead("9840066001", assigned_counselor=self.co, assigned_sales_head=self.sh,
                        current_owner_type=self.OT.COUNSELOR, assignment_status="Assigned")
        self.assertEqual(ld.owner_summary, {"name": "Arshiya Anjum", "kind": "Counselor", "title": ""})

    def test_telecaller_owned_lead(self):
        ld = self._lead("9840066002", assigned_telecaller=self.tc, current_owner_type=self.OT.TELECALLER)
        self.assertEqual(ld.owner_summary["name"], "Karthik B")
        self.assertEqual(ld.owner_summary["kind"], "Telecaller")

    def test_owner_type_wins_when_both_set(self):
        ld = self._lead("9840066003", assigned_telecaller=self.tc, assigned_counselor=self.co,
                        current_owner_type=self.OT.COUNSELOR)
        self.assertEqual(ld.owner_summary["name"], "Arshiya Anjum")

    def test_pending_lead_shows_branch_pool(self):
        ld = self._lead("9840066004", assigned_sales_head=self.sh, current_owner_type=self.OT.TELECALLER,
                        assignment_status="Pending Assignment", pending_assignment_reason="No active telecallers")
        o = ld.owner_summary
        self.assertEqual(o["name"], "Pending · Velachery pool")
        self.assertEqual(o["kind"], "Pool")
        self.assertIn("No active telecallers", o["title"])
        self.assertIn("Suga T", o["title"])

    def test_nobody_is_unassigned(self):
        ld = self._lead("9840066005", current_owner_type=self.OT.UNASSIGNED, assignment_status="Assigned")
        self.assertEqual(ld.owner_summary["name"], "Unassigned")


class GoogleCallCardsAddUpTests(TestCase):
    """
    No GoogleCallNumber rows yet -> the hard-coded numbers are the fallback. Only calls on a known number
    count (no "No branch" card); All = sum of the branch pills; a branch = the sum of its numbers.
    """

    def setUp(self):
        from calls.models import GoogleCallNumber
        GoogleCallNumber.objects.all().delete()
        self.tn, _ = Branch.objects.get_or_create(name="T. Nagar", defaults={"status": "Active"})
        self.vel, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="cards_admin", password="x", role=UserRole.ADMIN)
        now = timezone.now()
        mk = lambda phone, **kw: Lead.objects.create(name="Card test", phone=phone, source="Google Call", **kw)
        l1, l2, l3, l4 = mk("9840077001", branch=self.tn), mk("9840077002", branch=self.vel), mk("9840077003"), mk("9840077004")
        E = lambda lead, **kw: LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=now, **kw)
        E(l1, google_call_number="+91 98846 78282", branch=self.tn, provider_event_id="c1")    # T. Nagar number
        E(l1, google_call_number="+91 89258 75467", branch=self.tn, provider_event_id="c2")    # T. Nagar 2nd number
        E(l2, branch=self.vel, provider_event_id="c3")                                        # no number: not counted
        E(l3, provider_event_id="c4")                                                         # no number: not counted
        E(l4, provider_event_id="c5")
        E(l4, google_call_number="+91 98846 78383", provider_event_id="c6")                    # Velachery number

    def test_fallback_numbers_cards_add_up_no_branch_card(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("google_call_leads"), {"unverified": "1"})
        ctx = resp.context
        self.assertEqual(ctx["total"], 3)
        self.assertNotIn("no_branch_card", ctx)
        self.assertEqual(sum(c["count"] for c in ctx["pills"]), ctx["total"])
        cards = {c["name"]: c for c in ctx["branch_cards"]}
        self.assertEqual(cards["T. Nagar"]["count"], 2)
        self.assertEqual([n["count"] for n in cards["T. Nagar"]["numbers"]], [1, 1])
        self.assertEqual(cards["Velachery"]["count"], 1)
        for c in ctx["branch_cards"]:
            self.assertEqual(sum(n["count"] for n in c["numbers"]), c["count"], c["name"])
        self.assertNotContains(resp, "No branch")
        self.assertNotContains(resp, "No number recorded")


def _owner_rows(branch, n, start=0):
    """n leads owned by n different branch heads / sales heads (worst case for owner lookups)."""
    from leads.models import LeadOwnerType
    leads = []
    for i in range(start, start + n):
        u = User.objects.create_user(username=f"qc_owner_{i}", password="x", branch=branch,
                                     role=UserRole.BRANCH_HEAD if i % 3 == 0 else UserRole.SALES_HEAD,
                                     first_name="Owner", last_name=str(i))
        kw = ({"assigned_branch_head": u, "current_owner_type": LeadOwnerType.BRANCH_HEAD} if i % 3 == 0 else
              {"assigned_sales_head": u, "current_owner_type": LeadOwnerType.SALES_HEAD} if i % 3 == 1 else
              {"assigned_sales_head": u, "assignment_status": "Pending Assignment"})
        leads.append(Lead.objects.create(name=f"QC {i}", phone=f"98400{88000 + i}", source="Google Call",
                                         branch=branch, **kw))
    return leads


class GoogleCallPageQueryCountTests(TestCase):
    """Owner names must not cost one query per row (owner_summary + select_related)."""

    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="qc_admin", password="x", role=UserRole.ADMIN)
        self.client.force_login(self.admin)

    def _add_enquiries(self, leads):
        for ld in leads:
            LeadEnquiry.objects.create(lead=ld, source=EnquirySource.GOOGLE_CALL, occurred_at=timezone.now(),
                                       google_call_number="+91 98846 78383", provider_event_id=f"qc-{ld.pk}")

    def _count(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.get(reverse("google_call_leads"), {"unverified": "1"})
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("google_call_leads"), {"unverified": "1"})
        self.assertEqual(resp.status_code, 200)
        return len(ctx.captured_queries), resp

    def test_query_count_does_not_grow_with_rows(self):
        self._add_enquiries(_owner_rows(self.branch, 1))
        one, _ = self._count()
        self._add_enquiries(_owner_rows(self.branch, 24, start=1))
        many, resp = self._count()
        self.assertEqual(len(resp.context["page"].object_list), 25)
        self.assertEqual(many, one, f"1 row: {one} queries, 25 rows: {many} queries (N+1 on owners)")
        self.assertContains(resp, "Owner 24")
