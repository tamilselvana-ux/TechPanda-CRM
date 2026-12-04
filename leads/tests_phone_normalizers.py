from __future__ import annotations

"""
Spreadsheet ".0" phones: leads.normalizers.normalize_phone_number, leads.intake.phone10 and the walk-in kiosk
normaliser clean "919360969029.0" exactly like leads.duplicates.normalize_phone (same helper), instead of
turning the ".0" into an extra digit (919360969029.0 used to become 3609690290).
"""

from django.test import SimpleTestCase

from leads.duplicates import normalize_phone
from leads.intake import phone10
from leads.normalizers import normalize_phone_number
from leads.views_walkin import normalize_phone_number as kiosk_normalize

CASES = ['919360969029.0', '9360969029.0', '+91 93609 69029', '09360969029',
         '9.360969029E9', '+919360969029.0', '919360969029']
FUNCS = {
    'leads.normalizers.normalize_phone_number': normalize_phone_number,
    'leads.intake.phone10': phone10,
    'leads.views_walkin.normalize_phone_number': kiosk_normalize,
    'leads.duplicates.normalize_phone': normalize_phone,
}


class SpreadsheetPhoneTests(SimpleTestCase):
    def test_all_normalizers_give_the_same_ten_digits(self):
        for raw in CASES:
            for name, fn in FUNCS.items():
                with self.subTest(raw=raw, fn=name):
                    self.assertEqual(fn(raw), '9360969029')

    def test_other_values_unchanged(self):
        self.assertIsNone(normalize_phone_number('12345'))                 # too short: still rejected
        self.assertEqual(normalize_phone_number('+447911123456'), '+447911123456')   # international kept
        self.assertEqual(kiosk_normalize('98400 12345'), '9840012345')
        self.assertEqual(phone10('9840012345.00'), '9840012345')
