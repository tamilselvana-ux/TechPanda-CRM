from __future__ import annotations

"""sheet_phone_audit: read-only comparison of CRM phones with the sheet's own cells."""

from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from leads.models import DuplicateLeadRecord, GoogleSheetConnection, GoogleSheetRowMapping, Lead

SID = '1Sp7tuwOBsJGAH61ESCyuPQuARXGVZL4H8zrOAY6Smxc'


class SheetPhoneAuditTests(TestCase):
    def setUp(self):
        GoogleSheetConnection.objects.all().delete()
        self.conn = GoogleSheetConnection.objects.create(
            name='Meta Ads', spreadsheet_url=f'https://docs.google.com/spreadsheets/d/{SID}/edit', spreadsheet_id=SID,
            worksheet_name='Sheet1', gid='0', is_active=True)
        # row 307: CRM has the cut number, sheet has the full one; the real number is also on another lead
        self.cut = Lead.objects.create(name='Cut', phone='9193609690')
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=self.cut, row_index=307,
                                             row_identifier=f'{SID}_0_Sheet1_row_307')
        self.real = Lead.objects.create(name='Real', phone='9360969029')
        # row 308: matches
        ok = Lead.objects.create(name='Fine', phone='9840011122')
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=ok, row_index=308,
                                             row_identifier=f'{SID}_0_Sheet1_row_308')
        # row 422: duplicate record, and the sheet cell itself is already cut
        self.dup = DuplicateLeadRecord.objects.create(name='Dup', phone='9193607897',
                                                      provider_event_id=f'{SID}_0_Sheet1_row_422')
        self.rows = [
            {'_row_index': 307, 'full_name': 'Cut', 'phone_number': '919360969029'},
            {'_row_index': 308, 'full_name': 'Fine', 'phone_number': "'+919840011122"},
            {'_row_index': 422, 'full_name': 'Dup', 'phone_number': '9193607897'},
        ]

    def run_audit(self):
        out = StringIO()
        with mock.patch('services.google_sheets_service.fetch_sheet',
                        return_value=(['full_name', 'phone_number'], self.rows)) as fetch, \
                CaptureQueriesContext(connection) as ctx:
            call_command('sheet_phone_audit', '--sheet', SID, stdout=out)
        return out.getvalue(), ctx.captured_queries, fetch

    def test_report(self):
        text, _, fetch = self.run_audit()
        fetch.assert_called_once_with(spreadsheet_id=SID, gid='0', sheet_name='Sheet1')
        self.assertIn(f"lead #{self.cut.pk} row 307: sheet cell '919360969029' | CRM 9193609690 | correct 9360969029  MISMATCH",
                      text)
        self.assertIn(f"correct phone on lead #{self.real.pk}", text)
        self.assertNotIn('row 308', text)                                  # matching rows hidden by default
        self.assertIn(f"dup #{self.dup.pk} row 422: sheet cell '9193607897'", text)
        self.assertIn('SHEET CELL CUT', text)
        self.assertIn('Checked 3 imported row(s): 1 mismatch(es), 1 sheet cell(s) already cut', text)

    def test_read_only(self):
        before = (Lead.all_objects.count(), DuplicateLeadRecord.objects.count(), GoogleSheetRowMapping.objects.count())
        _, queries, _ = self.run_audit()
        writes = [q['sql'] for q in queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'ALTER', 'DROP', 'CREATE'))]
        self.assertEqual(writes, [])
        self.assertEqual((Lead.all_objects.count(), DuplicateLeadRecord.objects.count(),
                          GoogleSheetRowMapping.objects.count()), before)

    def test_unknown_sheet(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('sheet_phone_audit', '--sheet', 'nope', stdout=StringIO())
