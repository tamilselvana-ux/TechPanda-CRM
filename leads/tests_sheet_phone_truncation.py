from __future__ import annotations

"""
Sheet phone truncation (fix/sheet-phone-truncation): a Meta Ads lead sheet imported 9193609690 for 9360969029
('91' + the first 8 digits). The live sheet import must keep the LAST 10 digits of the FULL cell value, whatever
form the cell arrives in (number, text, float, scientific notation, +91 / p:+91 prefixes, the formula-safety
apostrophe added by sanitize_cell_value).
"""

from django.test import TestCase

from leads.models import GoogleSheetConnection, Lead
from services.google_sheets_parser import sanitize_cell_value
from services.google_sheets_sync_service import sync_connection

VARIANTS = [
    919360969029,                 # number cell (XLSX export / UNFORMATTED_VALUE)
    '919360969029',               # text cell
    919360969029.0,               # float cell
    '919360969029.0',             # float as text
    '9.19360969029E11',           # scientific notation, full precision
    9.19360969029e11,             # scientific float
    '+919360969029',
    'p:+919360969029',            # Meta lead-form export
    '+91 93609 69029',
    '+91-9360969029',
]


class SheetPhoneTruncationTests(TestCase):
    def setUp(self):
        GoogleSheetConnection.objects.all().delete()
        self.conn = GoogleSheetConnection.objects.create(
            name='Meta Ads leads', spreadsheet_url='https://docs.google.com/spreadsheets/d/1Sp7tuwOBsJGAH61ESCyuPQuARXGVZL4H8zrOAY6Smxc/edit',
            spreadsheet_id='1Sp7tuwOBsJGAH61ESCyuPQuARXGVZL4H8zrOAY6Smxc', worksheet_name='Sheet1', is_active=True)

    def import_row(self, cell, idx):
        headers = ['full_name', 'phone_number']
        rows = [{'_row_index': idx, 'full_name': f'Student {idx}', 'phone_number': sanitize_cell_value(cell)}]
        return sync_connection(self.conn, headers=headers, rows=rows)

    def test_every_cell_form_keeps_the_last_ten_digits(self):
        for i, cell in enumerate(VARIANTS, start=2):
            with self.subTest(cell=cell):
                Lead.all_objects.filter(name__startswith='Student').delete()
                res = self.import_row(cell, i)
                self.assertEqual(res['created'] + res['updated'], 1, res)
                lead = Lead.objects.get(name=f'Student {i}')
                self.assertEqual(lead.normalized_phone, '9360969029', f"{cell!r} -> {lead.phone}")
                self.assertFalse(Lead.objects.filter(normalized_phone='9193609690').exists())
