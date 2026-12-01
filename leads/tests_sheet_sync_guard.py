from __future__ import annotations

"""
Sheet sync guard:
1. the sync never changes an existing lead's phone; a different (e.g. ".0"-fixed) phone is recorded
   in custom_fields['sheet_phone_mismatch'] and counted in GoogleSheetSyncHistory.phone_mismatches;
2. a new row whose fixed phone matches an existing lead's broken "+<10 digits>0" phone is the same lead;
3. status / branch / owner of an existing lead are never overwritten, only filled when blank.
"""

from unittest import mock

from django.test import TestCase

from accounts.models import User, UserRole
from branches.models import Branch
from leads.intake import intake_lead
from leads.models import GoogleSheetConnection, GoogleSheetRowMapping, GoogleSheetSyncHistory, Lead, LeadStatus
from services.google_sheets_sync_service import sync_connection

HEADERS = ["Name", "Mobile", "Source", "Channel", "Status", "Branch", "Counselor"]


def row(idx, name, mobile, status="", branch="", counselor="", source="popup", channel="SEO"):
    return {"_row_index": idx, "Name": name, "Mobile": mobile, "Source": source, "Channel": channel,
            "Status": status, "Branch": branch, "Counselor": counselor}


def old_normalisation():
    """The sync as it behaved before the spreadsheet ".0" fix."""
    return mock.patch("leads.duplicates._strip_spreadsheet_number", side_effect=lambda raw: raw)


class SheetSyncGuardBase(TestCase):
    def setUp(self):
        self.tnagar, _ = Branch.objects.get_or_create(name="T. Nagar", defaults={"status": "Active"})
        self.velachery, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="guard_admin", password="x", role=UserRole.ADMIN)
        self.counselor = User.objects.create_user(username="guard_co", password="x", role=UserRole.COUNSELOR,
                                                  first_name="Arshiya", branch=self.velachery)
        self.telecaller = User.objects.create_user(username="guard_tc", password="x", role=UserRole.TELECALLER,
                                                   first_name="Swathi", branch=self.tnagar)
        self.conn = GoogleSheetConnection.objects.create(
            name="Tnagar main website", spreadsheet_url="https://docs.google.com/spreadsheets/d/guard/edit#gid=0",
            spreadsheet_id="guard", gid="0", worksheet_name="Sheet1", branch=self.tnagar, created_by=self.admin)

    def sync(self, rows):
        res = sync_connection(self.conn, triggered_by=self.admin, headers=HEADERS, rows=rows)
        self.assertTrue(res.get("success"), res)
        return res

    def old_sync(self, rows):
        with old_normalisation():
            return self.sync(rows)


class PhoneNeverChangedTests(SheetSyncGuardBase):
    def test_dot0_fix_alone_leaves_lead_alone_and_records_mismatch(self):
        self.old_sync([row(2, "Justin", "7339123649.0")])
        lead = Lead.objects.get(name="Justin")
        self.assertEqual(lead.phone, "+73391236490")               # the old bug, reproduced
        Lead.objects.filter(pk=lead.pk).update(status=LeadStatus.INTERESTED, branch=self.velachery)
        notes_before = Lead.objects.get(pk=lead.pk).notes

        res = self.sync([row(2, "Justin", "7339123649.0")])          # same row, fixed normalisation

        self.assertEqual((res["updated"], res["unchanged"], res["phone_mismatches"]), (0, 1, 1))
        lead.refresh_from_db()
        self.assertEqual(lead.phone, "+73391236490")               # never changed by the sync
        self.assertEqual(lead.status, LeadStatus.INTERESTED)
        self.assertEqual(lead.branch, self.velachery)
        self.assertEqual(lead.notes, notes_before)                 # no "[Sheet Update]" churn
        mm = lead.custom_fields["sheet_phone_mismatch"]
        self.assertEqual((mm["stored"], mm["sheet"], mm["kind"], mm["row"]),
                         ("+73391236490", "7339123649", "float_artifact", 2))
        self.assertEqual(GoogleSheetSyncHistory.objects.filter(connection=self.conn).latest("timestamp").phone_mismatches, 1)

        # Next sync: the row hash is now the new one -> plain unchanged, nothing written.
        res = self.sync([row(2, "Justin", "7339123649.0")])
        self.assertEqual((res["updated"], res["unchanged"]), (0, 1))
        self.assertEqual(Lead.objects.get(pk=lead.pk).phone, "+73391236490")

    def test_changed_row_still_never_changes_phone(self):
        self.old_sync([row(2, "Rohith", "7358887325.0")])
        lead = Lead.objects.get(name="Rohith")
        res = self.sync([row(2, "Rohith S", "9840099999")])          # row edited in the sheet, new number
        self.assertEqual(res["updated"], 1)
        lead.refresh_from_db()
        self.assertEqual(lead.name, "Rohith S")
        self.assertEqual(lead.phone, "+73588873250")
        mm = lead.custom_fields["sheet_phone_mismatch"]
        self.assertEqual((mm["sheet"], mm["kind"]), ("9840099999", "different"))
        self.assertEqual(res["phone_mismatches"], 1)


class BrokenPhoneMatchingTests(SheetSyncGuardBase):
    def test_new_row_matches_lead_with_broken_phone(self):
        existing = Lead.objects.create(name="Justin", phone="+73391236490", source="Facebook", branch=self.tnagar)
        before = Lead.objects.count()
        self.sync([row(5, "Justin", "7339123649.0")])
        self.assertEqual(Lead.objects.count(), before)              # no duplicate lead
        mapping = GoogleSheetRowMapping.objects.get(connection=self.conn, row_index=5)
        self.assertEqual(mapping.lead_id, existing.pk)
        existing.refresh_from_db()
        self.assertEqual((existing.source, existing.phone), ("Facebook", "+73391236490"))

    def test_intake_matches_broken_phone(self):
        existing = Lead.objects.create(name="Meena", phone="+98450984500", source="Google Sheets")
        res = intake_lead(phone="9845098450", source="Website", name="Meena")
        self.assertFalse(res.created)
        self.assertEqual(res.lead.pk, existing.pk)


class FillBlanksOnlyTests(SheetSyncGuardBase):
    def test_crm_edits_win_over_sheet(self):
        self.old_sync([row(2, "Kavya", "9840011111")])
        lead = Lead.objects.get(name="Kavya")
        Lead.objects.filter(pk=lead.pk).update(status=LeadStatus.INTERESTED, branch=self.tnagar,
                                               assigned_telecaller=self.telecaller)
        self.sync([row(2, "Kavya", "9840011111", status="Not interested", branch="Velachery", counselor="Arshiya")])
        lead.refresh_from_db()
        self.assertEqual(lead.status, LeadStatus.INTERESTED)
        self.assertEqual(lead.branch, self.tnagar)
        self.assertEqual(lead.assigned_telecaller, self.telecaller)
        self.assertIsNone(lead.assigned_counselor)

    def test_blanks_are_filled(self):
        self.old_sync([row(2, "Deepa", "9840022222")])
        lead = Lead.objects.get(name="Deepa")
        Lead.objects.filter(pk=lead.pk).update(status=LeadStatus.NEW, branch=None, assigned_telecaller=None,
                                               assigned_counselor=None)
        self.sync([row(2, "Deepa", "9840022222", status="Interested", branch="Velachery", counselor="Arshiya")])
        lead.refresh_from_db()
        self.assertEqual(lead.status, LeadStatus.INTERESTED)
        self.assertEqual(lead.branch, self.velachery)
        self.assertEqual(lead.assigned_counselor, self.counselor)

    def test_no_status_cell_never_resets_status(self):
        self.old_sync([row(2, "Hari", "9840033333")])
        lead = Lead.objects.get(name="Hari")
        Lead.objects.filter(pk=lead.pk).update(status=LeadStatus.FOLLOW_UP)
        self.sync([row(2, "Hari K", "9840033333")])                  # row changed, no status cell
        lead.refresh_from_db()
        self.assertEqual(lead.status, LeadStatus.FOLLOW_UP)         # main reset this to New
