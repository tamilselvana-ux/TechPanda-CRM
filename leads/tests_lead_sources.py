from __future__ import annotations

import datetime
from io import StringIO

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from lead_channels.models import Channel
from leads.models import GoogleSheetConnection, GoogleSheetRowMapping, Lead, normalize_lead_source
from leads.models_enquiry import EnquirySource, LeadEnquiry
from leads.sources import (
    parse_note_fields, sheet_form_value, sheet_website_source, telecrm_label_source,
    telecrm_note_source, website_source,
)
from reports.services.legacy import map_lead_to_canonical_channel, resolve_canonical_channel_q
from telecrm_sync.mapper import determine_lead_source_and_platform, determine_lead_source_details, ingest_or_merge_lead
from telecrm_sync.models import TeleCRMAction, TeleCRMLead

T0 = 1_795_700_000_000  # ms


def note(text, ts=T0, type_="SYSTEM_NOTE"):
    return {"type": type_, "text": text, "creationTimestamp": ts}


class WebsiteSourceTests(SimpleTestCase):
    def test_channel_decides(self):
        self.assertEqual(website_source("SEO", form="Home enroll"), ("Google SEO", "Home enroll"))
        self.assertEqual(website_source("Ads", form="Home popup"), ("Google Ads", "Home popup"))
        self.assertEqual(website_source("seo", form="Course Page modal"), ("Google SEO", "Course Page modal"))

    def test_cpc_text_means_ads_without_channel(self):
        self.assertEqual(website_source("", form="popup | google / cpc / {{campaign.name}}"),
                         ("Google Ads", "popup | google / cpc"))

    def test_channel_wins_over_text(self):
        self.assertEqual(website_source("SEO", form="popup | google / cpc")[0], "Google SEO")

    def test_no_channel_no_marker_is_website_not_seo(self):
        self.assertEqual(website_source("", form="Course Page modal"), ("Website", "Course Page modal"))
        self.assertEqual(website_source("", page="https://itechpanda.com/about-us"),
                         ("Website", "https://itechpanda.com/about-us"))

    def test_ads_markers_in_urls(self):
        src, detail = website_source("", page="https://www.itechpanda.com/course/x?gclid=Cj0KCQ&utm_source=google")
        self.assertEqual((src, detail), ("Google Ads", "https://www.itechpanda.com/course/x"))
        self.assertEqual(website_source("", page="https://itechpanda.com/?utm_source=google&utm_medium=cpc")[0], "Google Ads")

    def test_placeholders_dropped_and_page_plus_form_kept(self):
        self.assertEqual(website_source("Ads", page="Home", form="{{campaign.name}}"), ("Google Ads", "Home"))
        self.assertEqual(website_source("SEO", page="https://itechpanda.com/etl?gclid=1", form="popup"),
                         ("Google SEO", "https://itechpanda.com/etl | popup"))


class TeleCRMLabelTests(SimpleTestCase):
    def test_variable_part_moves_to_detail(self):
        self.assertEqual(telecrm_label_source("Whatsapp Number: 916374955931"), ("Whatsapp Number", "916374955931"))
        self.assertEqual(telecrm_label_source("Excel alllead"), ("Excel import", "alllead"))
        self.assertEqual(telecrm_label_source("Excel"), ("Excel import", ""))
        self.assertEqual(telecrm_label_source("Call Logs"), ("Call Logs", ""))
        self.assertEqual(telecrm_label_source("Whatsapp Cloud API"), ("Whatsapp Cloud API", ""))

    def test_note_parsing(self):
        f = parse_note_fields("Lead Source: iTechPanda Website | Page: Home | Channel: Ads | Form: popup | google / cpc / {{campaign.name}}")
        self.assertEqual(f["form"], "popup | google / cpc / {{campaign.name}}")
        self.assertEqual(telecrm_note_source("Lead Source: iTechPanda Website | Page: Data Science LP | Channel: SEO | Mode: Offline"),
                         ("Google SEO", "Data Science LP"))
        self.assertEqual(telecrm_note_source("Lead Source: Whatsapp Number: 918925976438 | Assignee: x"),
                         ("Whatsapp Number", "918925976438"))
        self.assertIsNone(telecrm_note_source("Lead Added by Eswari P_AN"))


class MapperSourceTests(SimpleTestCase):
    def test_capture_note_first(self):
        self.assertEqual(determine_lead_source_details([note("Lead Source: Call Logs")])[:1], ("Call Logs",))
        src, plat, _b, detail = determine_lead_source_details(
            [note("Lead Source: iTechPanda Website | Page: https://itechpanda.com/x?gclid=1")])
        self.assertEqual((src, plat, detail), ("Google Ads", "google", "https://itechpanda.com/x"))

    def test_capture_note_right_after_first_action(self):
        acts = [{"type": "OUTGOING_CALL", "creationTimestamp": T0},
                note("Lead Source: Excel Velammal 9", ts=T0 + 30_000)]
        self.assertEqual(determine_lead_source_details(acts)[::3], ("Excel import", "Velammal 9"))

    def test_whatsapp_first_keeps_source_and_stores_label(self):
        wa_ad = {"type": "INCOMING_WHATSAPP_MSG", "creationTimestamp": T0, "referralMsg": {"sourceUrl": "https://fb.me/x"}}
        acts = [wa_ad, note("Lead Source: Whatsapp Number: 916374955931", ts=T0 + 5_000)]
        self.assertEqual(determine_lead_source_details(acts), ("Meta Ads", "whatsapp", None, "Whatsapp Number: 916374955931"))
        wa = {"type": "INCOMING_WHATSAPP_MSG", "creationTimestamp": T0}
        self.assertEqual(determine_lead_source_details([wa, note("Lead Source: Whatsapp Number: 91800", ts=T0 + 1)])[::3],
                         ("WhatsApp", "Whatsapp Number: 91800"))
        # Backward-compatible 3-tuple
        self.assertEqual(determine_lead_source_and_platform(acts), ("Meta Ads", "whatsapp", None))

    def test_late_note_and_manual(self):
        acts = [{"type": "USER_NOTE", "text": "Lead Added by X", "creationTimestamp": T0, "employeeid": "x@itechpanda.com"},
                note("Lead Source: Call Logs", ts=T0 + 3_600_000)]
        self.assertEqual(determine_lead_source_details(acts)[0], "Manual")
        self.assertEqual(determine_lead_source_details([]), ("TeleCRM", "other", None, ""))


class MapperIngestTests(TestCase):
    def test_new_telecrm_lead_gets_exact_source_and_detail(self):
        raw = {"id": "tc-src-1", "employeeid": "", "status": "Fresh",
               "fields": {"name": "Arun", "phone": "+919840050001", "created_on": T0, "modified_on": T0}}
        lead, _m, created = ingest_or_merge_lead(raw, [note("Lead Source: Excel alllead")])
        self.assertTrue(created)
        lead.refresh_from_db()
        self.assertEqual((lead.source, lead.source_detail), ("Excel import", "alllead"))

    def test_existing_crm_lead_keeps_its_source(self):
        existing = Lead.objects.create(name="Bala", phone="9840050002", source="Instagram")
        raw = {"id": "tc-src-2", "employeeid": "", "status": "Fresh",
               "fields": {"name": "Bala", "phone": "+919840050002", "created_on": T0, "modified_on": T0}}
        lead, _m, created = ingest_or_merge_lead(raw, [note("Lead Source: Call Logs")])
        self.assertFalse(created)
        lead.refresh_from_db()
        self.assertEqual(lead.pk, existing.pk)
        self.assertEqual((lead.source, lead.source_detail), ("Instagram", ""))


class FixLeadSourcesTelecrmTests(TestCase):
    def _telecrm_lead(self, tc_id, phone, source, actions, channel=None, created_ms=T0):
        lead = Lead.objects.create(name=f"L {tc_id}", phone=phone, source=source, channel=channel)
        Lead.objects.filter(pk=lead.pk).update(created_at=datetime.datetime.fromtimestamp(created_ms / 1000, tz=datetime.timezone.utc))
        mirror = TeleCRMLead.objects.create(telecrm_id=tc_id, phone=phone, crm_lead=lead,
                                            raw={"id": tc_id, "fields": {"created_on": created_ms}})
        for i, a in enumerate(actions):
            TeleCRMAction.objects.create(telecrm_id=f"{tc_id}-a{i}", lead=mirror, type=a["type"], raw=a,
                                         occurred_at=datetime.datetime.fromtimestamp(a["creationTimestamp"] / 1000, tz=datetime.timezone.utc))
        LeadEnquiry.objects.create(lead=lead, source=EnquirySource.TELECRM, occurred_at=timezone.now(), is_new_lead=True)
        return lead

    def setUp(self):
        self.web = self._telecrm_lead("t1", "9840060001", "TeleCRM",
                                      [note("Lead Source: iTechPanda Website | Page: Home enroll | Channel: SEO")])
        self.calls = self._telecrm_lead("t2", "9840060002", "TeleCRM", [note("Lead Source: Call Logs")])
        self.wa = self._telecrm_lead("t3", "9840060003", "Meta Ads",
                                     [{"type": "INCOMING_WHATSAPP_MSG", "creationTimestamp": T0, "referralMsg": {"sourceUrl": "x"}},
                                      note("Lead Source: Whatsapp Number: 916374955931", ts=T0 + 2_000)])
        insta = Channel.objects.create(name="Instagram")
        self.crm_first = self._telecrm_lead("t4", "9840060004", "Instagram", [note("Lead Source: Call Logs")], channel=insta)
        self.edited = self._telecrm_lead("t5", "9840060005", "Referral", [note("Lead Source: Call Logs")])

    def _run(self, *args):
        out = StringIO()
        call_command("fix_lead_sources", "--only", "telecrm", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_counts_and_writes_nothing(self):
        out = self._run("--dry-run")
        self.assertIn("3 leads would change", out)
        self.assertRegex(out, r"'TeleCRM'\s+-> 'Google SEO'")
        self.assertRegex(out, r"'Meta Ads'\s+-> 'Meta Ads'")
        self.assertIn("source unchanged, detail added", out)
        self.web.refresh_from_db()
        self.assertEqual(self.web.source, "TeleCRM")

    def test_apply_then_rerun(self):
        self._run("--apply")
        for lead in (self.web, self.calls, self.wa, self.crm_first, self.edited):
            lead.refresh_from_db()
        self.assertEqual((self.web.source, self.web.source_detail), ("Google SEO", "Home enroll"))
        self.assertEqual((self.calls.source, self.calls.source_detail), ("Call Logs", ""))
        self.assertEqual((self.wa.source, self.wa.source_detail), ("Meta Ads", "Whatsapp Number: 916374955931"))
        self.assertEqual(self.crm_first.source, "Instagram")      # came through a CRM channel first
        self.assertEqual(self.edited.source, "Referral")          # edited by staff after import
        enq = LeadEnquiry.objects.get(lead=self.web, is_new_lead=True)
        self.assertEqual((enq.source, enq.source_detail), (EnquirySource.WEBSITE, "Home enroll"))
        self.assertIn("0 leads changed", self._run("--apply"))
        self.assertEqual(Lead.objects.count(), 5)                  # nothing deleted or merged


class GoogleSheetWebsiteTests(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="sheet_admin", password="x", role=UserRole.ADMIN)
        self.sheets_channel = Channel.objects.create(name="Google Sheets")
        self.ads_channel = Channel.objects.get_or_create(name="Google Ads", defaults={"status": "Active"})[0]
        self.conn = GoogleSheetConnection.objects.create(
            name="Website Leads", spreadsheet_url="https://docs.google.com/spreadsheets/d/websiteSheet1/edit#gid=0",
            spreadsheet_id="websiteSheet1", gid="0", worksheet_name="Sheet1", branch=self.branch,
            channel=self.sheets_channel, created_by=self.admin)
        self.headers = ["name", "email", "phone", "course", "timestamp", "form/page", "channel"]

    def _row(self, idx, name, phone, form, channel):
        return {"_row_index": idx, "name": name, "email": "", "phone": phone, "course": "",
                "timestamp": "2026-11-30 10:00", "form/page": form, "channel": channel}

    def _sync(self, rows):
        from services.google_sheets_sync_service import sync_connection
        res = sync_connection(self.conn, triggered_by=self.admin, headers=self.headers, rows=rows)
        self.assertTrue(res.get("success"), res)
        return res

    def test_helpers(self):
        self.assertEqual(sheet_form_value({"Form / Page": "Home popup"}), "Home popup")
        self.assertIsNone(sheet_website_source("", "", "Walk-in sheet"))
        self.assertEqual(sheet_website_source("", "", "Website enquiries"), ("Website", ""))

    def test_new_sheet_rows_get_website_sources(self):
        self._sync([
            self._row(2, "Asha", "9840070001", "Home enroll", "SEO"),
            self._row(3, "Bala", "9840070002", "Home popup", "Ads"),
            self._row(4, "Chitra", "9840070003", "popup | google / cpc / {{campaign.name}}", ""),
            self._row(5, "Divya", "9840070004", "Course Page modal", ""),
        ])
        got = {l.name: (l.source, l.source_detail) for l in Lead.objects.filter(phone__startswith="98400700")}
        self.assertEqual(got["Asha"], ("Google SEO", "Home enroll"))
        self.assertEqual(got["Bala"], ("Google Ads", "Home popup"))
        self.assertEqual(got["Chitra"], ("Google Ads", "popup | google / cpc"))
        self.assertEqual(got["Divya"], ("Website", "Course Page modal"))
        asha = Lead.objects.get(name="Asha")
        self.assertEqual(asha.custom_fields.get("sheet_channel"), "SEO")
        enq = LeadEnquiry.objects.get(lead=asha)
        self.assertEqual((enq.source, enq.source_detail, enq.is_new_lead), (EnquirySource.WEBSITE, "Home enroll", True))

    def test_lead_from_another_source_keeps_source_but_enquiry_is_website(self):
        meta = Lead.objects.create(name="Esha", phone="9840070005", source="Facebook")
        self._sync([self._row(2, "Esha", "9840070005", "Home popup", "Ads")])
        meta.refresh_from_db()
        self.assertEqual(meta.source, "Facebook")
        enq = LeadEnquiry.objects.get(lead=meta)
        self.assertEqual((enq.source, enq.source_detail, enq.is_new_lead), (EnquirySource.WEBSITE, "Home popup", False))

    def _old_sheet_lead(self, phone, name, row_idx, channel=None, custom=None):
        lead = Lead.objects.create(name=name, phone=phone, source="Google Sheets", channel=channel,
                                   custom_fields=custom or {})
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=lead,
                                             row_identifier=f"websiteSheet1_0_Sheet1_row_{row_idx}", row_index=row_idx)
        return lead

    def test_fix_existing_sheet_leads(self):
        with_channel = self._old_sheet_lead("9840070011", "Old SEO", 11,
                                            custom={"sheet_channel": "SEO", "all_answers": {"form/page": "Home enroll"}})
        ads_by_channel = self._old_sheet_lead("9840070012", "Old Ads", 12, channel=self.ads_channel,
                                              custom={"all_answers": {"form/page": "Home popup"}})
        cpc = self._old_sheet_lead("9840070013", "Old cpc", 13,
                                   custom={"all_answers": {"form/page": "popup | google / cpc / {{campaign.name}}"}})
        unknown = self._old_sheet_lead("9840070014", "Old unknown", 14, channel=self.sheets_channel,
                                       custom={"all_answers": {"form/page": "Course Page modal"}})
        other_first = Lead.objects.create(name="Was Meta", phone="9840070015", source="Facebook")
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=other_first,
                                             row_identifier="websiteSheet1_0_Sheet1_row_15", row_index=15)

        out = StringIO()
        call_command("fix_lead_sources", "--only", "sheets", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertIn("3 leads would change", text)
        self.assertIn("website row, channel never saved (kept, not guessed; use --refetch): 1", text)
        self.assertIn("rows with no channel (never saved): 2", text)   # 'unknown' and the cpc row
        self.assertIn("first source from another channel (kept): 1", text)

        call_command("fix_lead_sources", "--only", "sheets", "--apply", stdout=StringIO())
        for lead in (with_channel, ads_by_channel, cpc, unknown, other_first):
            lead.refresh_from_db()
        self.assertEqual((with_channel.source, with_channel.source_detail), ("Google SEO", "Home enroll"))
        self.assertEqual((ads_by_channel.source, ads_by_channel.source_detail), ("Google Ads", "Home popup"))
        self.assertEqual((cpc.source, cpc.source_detail), ("Google Ads", "popup | google / cpc"))
        self.assertEqual(unknown.source, "Google Sheets")
        self.assertEqual(other_first.source, "Facebook")


class SourceDisplayAndReportTests(TestCase):
    def test_report_buckets(self):
        self.assertEqual(map_lead_to_canonical_channel("Google Ads", "Google Call"), "Google Calls")
        self.assertEqual(map_lead_to_canonical_channel("", "Google Ads"), "Website (Google Ad)")
        self.assertEqual(map_lead_to_canonical_channel("", "Google SEO"), "Website (Google SEO)")
        self.assertEqual(map_lead_to_canonical_channel("", "Website"), "Website (Google SEO)")
        self.assertEqual(map_lead_to_canonical_channel("", "Call Logs"), "Other")
        ads = Channel.objects.get_or_create(name="Google Ads", defaults={"status": "Active"})[0]
        gc = Lead.objects.create(name="GC", phone="9840080001", source="Google Call", channel=ads)
        web = Lead.objects.create(name="Web", phone="9840080002", source="Google Ads")
        logs = Lead.objects.create(name="Logs", phone="9840080003", source="Call Logs")
        self.assertEqual(set(Lead.objects.filter(resolve_canonical_channel_q("Website (Google Ad)"))), {web})
        self.assertEqual(set(Lead.objects.filter(resolve_canonical_channel_q("Google Calls"))), {gc})
        self.assertNotIn(logs, Lead.objects.filter(resolve_canonical_channel_q("Google Calls")))

    def test_allocation_source_for_call_logs_unchanged(self):
        self.assertEqual(normalize_lead_source("Call Logs"), "Call Logs")
        self.assertEqual(normalize_lead_source("Google Call"), "Google Call")
        self.assertEqual(normalize_lead_source("Google SEO"), "Google SEO")   # own source now
        self.assertEqual(normalize_lead_source("Google Ads"), "Google Ads")

    def test_lists_show_source_tag_not_detail_and_filters(self):
        admin = User.objects.create_user(username="src_admin", password="x", role=UserRole.ADMIN)
        self.client.force_login(admin)
        ads = Channel.objects.get_or_create(name="Google Ads", defaults={"status": "Active"})[0]
        web = Lead.objects.create(name="Zeta WebAds Person", phone="9840080011", source="Google Ads",
                                  source_detail="Home counsel zq")
        Lead.objects.create(name="Zeta Caller Person", phone="9840080012", source="Google Call", channel=ads)
        # Lead lists show the source tag, never the source detail.
        for url_name in ("admin_leads_list", "admin_new_leads"):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200, url_name)
            self.assertContains(resp, "Zeta WebAds Person")
            self.assertNotContains(resp, "Home counsel zq")
        resp = self.client.get(reverse("admin_leads_list"))
        self.assertContains(resp, ">Google Ads</span>")
        self.assertContains(resp, '<option value="Google Ads"')
        # The detail is still saved and shown on the lead detail page.
        web.refresh_from_db()
        self.assertEqual(web.source_detail, "Home counsel zq")
        detail = self.client.get(reverse("admin_lead_detail", args=[web.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Home counsel zq")
        resp = self.client.get(reverse("admin_leads_list"), {"source": "Google Ads"})
        self.assertContains(resp, "Zeta WebAds Person")
        self.assertNotContains(resp, "Zeta Caller Person")


class SheetRefetchAndPhoneTests(TestCase):
    """--refetch reads the live rows (mocked here); the phone check only reports."""

    def setUp(self):
        self.admin = User.objects.create_user(username="refetch_admin", password="x", role=UserRole.ADMIN)
        self.conn = GoogleSheetConnection.objects.create(
            name="Tnagar main website", spreadsheet_url="https://docs.google.com/spreadsheets/d/tn1/edit#gid=0",
            spreadsheet_id="tn1", gid="0", worksheet_name="Sheet1", created_by=self.admin)

    def _lead(self, phone, name, row):
        lead = Lead.objects.create(name=name, phone=phone, source="Google Sheets")
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=lead, row_identifier=f"tn1_0_Sheet1_row_{row}", row_index=row)
        return lead

    def test_refetch_uses_live_channel_and_reports_headers_and_phones(self):
        from unittest import mock
        seo = self._lead("9840090001", "Asha", 2)
        blank = self._lead("9840090002", "Bala", 3)
        justin = self._lead("+73391236490", "Justin", 4)
        headers = ["name", "email", "phone", "course", "timestamp", "form/page", "channel"]
        rows = [
            {"_row_index": 2, "name": "Asha", "form/page": "Home enroll", "channel": "SEO"},
            {"_row_index": 3, "name": "Bala", "form/page": "Course Page modal", "channel": ""},
            {"_row_index": 4, "name": "Justin", "form/page": "Home popup", "channel": "Ads"},
        ]
        out = StringIO()
        with mock.patch("leads.google_sheets_service.fetch_sheet_data", return_value=(headers, rows)):
            call_command("fix_lead_sources", "--only", "sheets", "--dry-run", "--refetch", stdout=out)
        text = out.getvalue()
        self.assertIn("'Tnagar main website'", text)
        self.assertIn("headers (live sheet (read-only fetch)): ['name', 'email', 'phone', 'course', 'timestamp', 'form/page', 'channel']", text)
        self.assertRegex(text, r"'Google Sheets'\s+-> 'Google SEO'")
        self.assertRegex(text, r"'Google Sheets'\s+-> 'Google Ads'")
        self.assertRegex(text, r"'Google Sheets'\s+-> 'Website'")
        self.assertIn("rows with no channel (blank in sheet): 1", text)
        self.assertIn("1 with a non-+91 country code [1 look like a sheet number cell", text)
        self.assertIn("would be 7339123649", text)
        for lead in (seo, blank, justin):
            lead.refresh_from_db()
            self.assertEqual(lead.source, "Google Sheets")       # dry run
        self.assertEqual(justin.phone, "+73391236490")           # phones are never changed

    def test_classify_stored_phone(self):
        from leads.sources import classify_stored_phone
        self.assertEqual(classify_stored_phone("7339123649"), ("india", "7339123649"))
        self.assertEqual(classify_stored_phone("+917339123649"), ("india", "7339123649"))
        self.assertEqual(classify_stored_phone("+73391236490"), ("float_artifact", "7339123649"))
        self.assertEqual(classify_stored_phone("+447700900123")[0], "foreign")


class SheetPhoneFloatTests(SimpleTestCase):
    """Google Sheets returns number-formatted phone cells as floats ('8190956764.0')."""

    def test_float_and_scientific_cells(self):
        from leads.duplicates import normalize_phone
        self.assertEqual(normalize_phone("7339123649.0"), "7339123649")
        self.assertEqual(normalize_phone("8190956764.00"), "8190956764")
        self.assertEqual(normalize_phone("917339123649.0"), "7339123649")
        self.assertEqual(normalize_phone("7.339123649E9"), "7339123649")
        self.assertEqual(normalize_phone("7.339123649e+09"), "7339123649")

    def test_other_values_unchanged(self):
        from leads.duplicates import normalize_phone
        self.assertEqual(normalize_phone("7339123649"), "7339123649")
        self.assertEqual(normalize_phone("+91 73391 23649"), "7339123649")
        self.assertEqual(normalize_phone("+447911123456"), "+447911123456")
        self.assertEqual(normalize_phone("NoPhone-12"), "NoPhone-12")
        # Only an exact spreadsheet number (digits + ".0") is rewritten; other dotted values keep old behaviour.
        self.assertEqual(normalize_phone("98765.43210"), "9876543210")


class WebsiteSheetColumnsTests(SimpleTestCase):
    def test_source_column_is_form_only_next_to_channel(self):
        from leads.sources import sheet_channel_value
        row = {"Name": "A", "Source": "Home popup | google / cpc / {{campaign.name}}", "Channel": ""}
        self.assertEqual(sheet_form_value(row), "Home popup | google / cpc / {{campaign.name}}")
        self.assertEqual(sheet_channel_value(row, fallback="popup"), "")      # blank Channel column wins
        self.assertEqual(sheet_form_value({"Name": "A", "Source": "Facebook"}), "")   # no Channel column
        self.assertEqual(sheet_channel_value({"Source": "Facebook"}, fallback="Facebook"), "Facebook")

    def test_undefined_dropped(self):
        self.assertEqual(website_source("Ads", form="undefined | google / cpc / {{campaign.name}}"),
                         ("Google Ads", "google / cpc"))
        self.assertEqual(website_source("SEO", form="undefined"), ("Google SEO", ""))


class RealWebsiteSheetSyncTests(TestCase):
    """Same headers as the live 'Tnagar main website' sheet."""

    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="T. Nagar", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="tn_sheet_admin", password="x", role=UserRole.ADMIN)
        self.conn = GoogleSheetConnection.objects.create(
            name="Tnagar main website", spreadsheet_url="https://docs.google.com/spreadsheets/d/tnweb/edit#gid=0",
            spreadsheet_id="tnweb", gid="0", worksheet_name="Sheet1", branch=self.branch, created_by=self.admin)
        self.headers = ["Name", "Email", "Mobile", "Course", "Timestamp", "Source", "Channel", "Location", "City"]

    def test_sync_reads_source_channel_and_fixes_float_phone(self):
        from services.google_sheets_sync_service import sync_connection
        rows = [
            {"_row_index": 2, "Name": "Rohith S", "Email": "", "Mobile": "7358887325.0", "Course": "", "Timestamp": "",
             "Source": "popup", "Channel": "SEO", "Location": "", "City": ""},
            {"_row_index": 3, "Name": "Thilo", "Email": "", "Mobile": "9845098450.0", "Course": "", "Timestamp": "",
             "Source": "Home popup | google / cpc / {{campaign.name}}", "Channel": "Ads", "Location": "", "City": ""},
            {"_row_index": 4, "Name": "Manju", "Email": "", "Mobile": "+918340670618", "Course": "", "Timestamp": "",
             "Source": "Course Page modal", "Channel": "", "Location": "", "City": ""},
        ]
        res = sync_connection(self.conn, triggered_by=self.admin, headers=self.headers, rows=rows)
        self.assertTrue(res.get("success"), res)
        got = {l.name: (l.source, l.source_detail, l.phone) for l in Lead.objects.filter(name__in=["Rohith S", "Thilo", "Manju"])}
        self.assertEqual(got["Rohith S"], ("Google SEO", "popup", "7358887325"))
        self.assertEqual(got["Thilo"], ("Google Ads", "Home popup | google / cpc", "9845098450"))
        self.assertEqual(got["Manju"], ("Website", "Course Page modal", "8340670618"))
        self.assertEqual(Lead.objects.get(name="Rohith S").custom_fields.get("sheet_channel"), "SEO")


class InstagramAdsRowsTests(SimpleTestCase):
    """Website 'Ads' rows whose utm part is Instagram are Meta / Instagram, not Google Ads."""

    def test_ig_paid_is_meta_ads(self):
        self.assertEqual(website_source("Ads", form="popup | ig / paid / 120249159355000593"),
                         ("Meta Ads", "popup | ig / paid / 120249159355000593"))
        self.assertEqual(website_source("Ads", form="main | ig / paid / {{campaign.name}}"),
                         ("Meta Ads", "main | ig / paid"))

    def test_ig_social_is_instagram(self):
        self.assertEqual(website_source("Ads", form="Home popup | ig / social"), ("Instagram", "Home popup | ig / social"))

    def test_google_cpc_still_google_ads_and_seo_untouched(self):
        self.assertEqual(website_source("Ads", form="popup | google / cpc")[0], "Google Ads")
        self.assertEqual(website_source("SEO", form="popup | ig / social")[0], "Google SEO")
        self.assertEqual(website_source("", form="popup | ig / paid")[0], "Meta Ads")
