from __future__ import annotations

"""
fix/sheet-duplicates:
- re-syncing / re-connecting a sheet never creates a lead whose number already exists (".0", "+...0",
  +91 forms); phone stored normalised; source by the website rule, not the connection name;
- cleanup_sheet_duplicates (dry run / apply / idempotent).
"""

import datetime
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from followups.models import FollowUp, FollowUpStatus
from leads.duplicates import find_duplicate_lead, process_spreadsheet_row_duplicate_rules
from leads.models import GoogleSheetConnection, GoogleSheetRowMapping, Lead, LeadEnquiry
from services.google_sheets_sync_service import sync_connection

HEADERS = ["Name", "Email", "Mobile", "Course", "Timestamp", "Source", "Channel", "Location", "City"]


def row(idx, name, mobile, source="popup", channel="SEO"):
    return {"_row_index": idx, "Name": name, "Email": "", "Mobile": mobile, "Course": "", "Timestamp": "",
            "Source": source, "Channel": channel, "Location": "", "City": ""}


def old_normalisation():
    return mock.patch("leads.duplicates._strip_spreadsheet_number", side_effect=lambda raw: raw)


class SheetBase(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="T. Nagar", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="dup_admin", password="x", role=UserRole.ADMIN)
        self.conn = GoogleSheetConnection.objects.create(
            name="T-nagar main website", spreadsheet_url="https://docs.google.com/spreadsheets/d/dupsheet/edit#gid=0",
            spreadsheet_id="dupsheet", gid="0", worksheet_name="Sheet1", branch=self.branch, created_by=self.admin)

    def connect_flow(self, rows):
        """What admin_google_sheet_connect does: every row through the duplicate rules, then the sync."""
        for r in rows:
            process_spreadsheet_row_duplicate_rules(dict(r), headers=HEADERS, connection=self.conn, user=self.admin)
        res = sync_connection(self.conn, triggered_by=self.admin, headers=HEADERS, rows=rows)
        self.assertTrue(res.get("success"), res)


class ResyncNeverDuplicatesTests(SheetBase):
    ROWS = [row(2, "Asha", "8778951135.0"), row(3, "Bala", "9840011122.0", "Home popup | google / cpc", "Ads"),
            row(4, "Chitra", "9840011133")]

    def test_resync_after_dot0_fix_creates_no_new_leads(self):
        with old_normalisation():                       # state left by main: broken "+...0" phones
            self.connect_flow(self.ROWS)
        # The broken state main left: "+<10 digits>0" (sync) or the raw ".0" cell (connect path).
        self.assertIn(Lead.objects.get(name="Asha").phone, ("+87789511350", "8778951135.0"))
        # A TeleCRM-imported lead stored in the "+91" form, for a number that is only in the sheet now.
        divya = Lead.objects.create(name="Divya", phone="9840011144", source="TeleCRM")
        Lead.objects.filter(pk=divya.pk).update(phone="+919840011144", normalized_phone="+919840011144")
        rows = self.ROWS + [row(5, "Divya", "9840011144.0")]
        before = Lead.objects.count()

        self.connect_flow(rows)                          # fixed code, twice
        self.connect_flow(rows)
        self.assertEqual(Lead.objects.count(), before)

        # Even with fingerprints cleared and all row mappings gone, nothing new is created.
        GoogleSheetRowMapping.objects.filter(connection=self.conn).update(row_data_hash="")
        self.connect_flow(rows)
        GoogleSheetRowMapping.objects.filter(connection=self.conn).delete()
        self.connect_flow(rows)
        self.assertEqual(Lead.objects.count(), before)

    def test_new_row_phone_normalised_and_website_source(self):
        self.connect_flow([row(2, "Esha", "9840022233.0", "Home popup | google / cpc / {{campaign.name}}", "Ads"),
                           row(3, "Farah", "9840022244.0", "Course Page modal", "")])
        esha, farah = Lead.objects.get(name="Esha"), Lead.objects.get(name="Farah")
        self.assertEqual((esha.phone, esha.source, esha.source_detail), ("9840022233", "Google Ads", "Home popup | google / cpc"))
        self.assertEqual((farah.phone, farah.source, farah.source_detail), ("9840022244", "Website", "Course Page modal"))
        self.assertNotEqual(esha.source, self.conn.name)

    def test_find_duplicate_lead_matches_all_forms_oldest_first_skips_deleted(self):
        orig = Lead.objects.create(name="O", phone="9840033344", source="TeleCRM")
        Lead.objects.filter(pk=orig.pk).update(phone="+919840033344", normalized_phone="+919840033344")   # bulk-import form
        Lead.objects.create(name="Newer", phone="9840033344", source="Facebook")
        self.assertEqual(find_duplicate_lead(phone="9840033344.0").pk, orig.pk)
        broken = Lead.objects.create(name="B", phone="+98400555550", source="x")
        self.assertEqual(find_duplicate_lead(phone="9840055555").pk, broken.pk)
        Lead.objects.filter(pk=orig.pk).update(is_deleted=True)
        self.assertNotEqual(find_duplicate_lead(phone="9840033344").pk, orig.pk)


class CleanupSheetDuplicatesTests(SheetBase):
    SINCE = "2026-12-01T09:00:00Z"

    def _sheet_lead(self, name, phone, row_idx, **kw):
        lead = Lead.objects.create(name=name, phone=phone, source=self.conn.name, **kw)
        Lead.objects.filter(pk=lead.pk).update(created_at=datetime.datetime(2026, 12, 1, 10, 0, tzinfo=datetime.timezone.utc))
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=lead, row_index=row_idx,
                                             row_identifier=f"dupsheet_0_Sheet1_row_{row_idx}")
        return lead

    def setUp(self):
        super().setUp()
        old = datetime.datetime(2026, 10, 1, tzinfo=datetime.timezone.utc)
        self.orig = Lead.objects.create(name="Original", phone="8778951135", source="TeleCRM")
        self.orig2 = Lead.objects.create(name="Original2", phone="9840044455", source="TeleCRM")
        # As the bulk TeleCRM import stores them ("+91" normalized form, bypassing Lead.save).
        Lead.objects.filter(pk=self.orig.pk).update(created_at=old, phone="+918778951135", normalized_phone="+918778951135")
        Lead.objects.filter(pk=self.orig2.pk).update(created_at=old, phone="+919840044455", normalized_phone="+919840044455")
        self.dup = self._sheet_lead("Dup", "8778951135.0", 2)
        self.dup_worked = self._sheet_lead("Dup worked", "9840044455.0", 3)
        FollowUp.objects.create(lead=self.dup_worked, follow_up_date=timezone.localdate(), status=FollowUpStatus.PENDING)
        self.single = self._sheet_lead("Single", "9840066677.0", 4,
                                       custom_fields={"sheet_channel": "Ads", "sheet_form": "Home popup | google / cpc / {{campaign.name}}"})

    def _run(self, *args):
        out = StringIO()
        call_command("cleanup_sheet_duplicates", "--connection", str(self.conn.pk), "--since", self.SINCE, *args, stdout=out)
        return out.getvalue()

    def test_dry_run_writes_nothing(self):
        out = self._run()
        self.assertIn("DRY RUN", out)
        self.assertIn("duplicate, no activity -> merged into original + soft-deleted: 1", out)
        self.assertIn("duplicate WITH activity (listed, not touched): 1", out)
        self.assertIn("not a duplicate -> fixed: 1", out)
        self.dup.refresh_from_db()
        self.assertFalse(self.dup.is_deleted)
        self.assertEqual(Lead.objects.get(pk=self.single.pk).phone, "9840066677.0")

    def test_apply_and_idempotent(self):
        self._run("--apply")
        self.dup.refresh_from_db(); self.dup_worked.refresh_from_db(); self.single.refresh_from_db()
        self.assertTrue(self.dup.is_deleted)
        self.assertIsNotNone(self.dup.deleted_at)
        self.assertEqual(self.dup.custom_fields["sheet_duplicate_cleanup"]["original_lead"], self.orig.pk)
        self.assertTrue(Lead.all_objects.filter(pk=self.dup.pk).exists())                 # soft, not hard delete
        self.assertEqual(GoogleSheetRowMapping.objects.get(row_index=2, connection=self.conn).lead_id, self.orig.pk)
        repeat = LeadEnquiry.objects.get(lead=self.orig, provider_event_id=f"sheet_dup_cleanup:{self.dup.pk}")
        self.assertFalse(repeat.is_new_lead)
        self.assertFalse(self.dup_worked.is_deleted)                                    # has a follow-up
        self.assertEqual((self.single.phone, self.single.source, self.single.source_detail),
                         ("9840066677", "Google Ads", "Home popup | google / cpc"))
        before = (Lead.all_objects.filter(is_deleted=True).count(), LeadEnquiry.objects.count())
        out = self._run("--apply")
        self.assertIn("duplicate WITH activity (listed, not touched): 1", out)
        self.assertNotIn("merged into original", out)
        self.assertNotIn("not a duplicate -> fixed", out)
        self.assertEqual((Lead.all_objects.filter(is_deleted=True).count(), LeadEnquiry.objects.count()), before)
