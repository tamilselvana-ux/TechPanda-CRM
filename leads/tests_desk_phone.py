from __future__ import annotations

"""
Phone truncation at the reception desk: the walk-in form's phone box had maxlength="10", so a pasted /
autofilled "919360969029" became "9193609690" ('91' + the first 8 digits of the real number 9360969029).
The desk now keeps the LAST 10 digits (browser and server) and refuses anything that is not a mobile number.
"""

import json

from django.test import TestCase
from django.urls import reverse

from accounts.models import User, UserRole
from branches.models import Branch
from lead_channels.models import Channel
from leads.models import Lead


class DeskPhoneTests(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        Channel.objects.get_or_create(name='Walk-in', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='dp_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.client.force_login(self.admin)

    def create(self, phone, name='Desk Student'):
        return self.client.post(reverse('admin_walkin_create'), data=json.dumps({
            'name': name, 'phone': phone, 'branch_id': self.branch.pk, 'force_create': True}),
            content_type='application/json')

    def test_long_forms_keep_the_last_ten_digits(self):
        for i, raw in enumerate(['919360969029', '+91 93609 69029', '0091 9360969029', '09360969029']):
            with self.subTest(raw=raw):
                Lead.all_objects.filter(phone__contains='936096').delete()
                resp = self.create(raw, name=f'Student {i}')
                self.assertEqual(resp.status_code, 200, resp.content[:300])
                lead = Lead.objects.get(normalized_phone='9360969029')
                self.assertEqual(lead.phone, '9360969029')
                self.assertFalse(Lead.objects.filter(normalized_phone='9193609690').exists())

    def test_invalid_number_is_refused(self):
        for raw in ('12345', '1234567890'):
            resp = self.create(raw)
            self.assertEqual(resp.status_code, 400)
            self.assertIn('valid 10-digit mobile', resp.json()['error'])

    def test_form_no_longer_cuts_to_ten_characters(self):
        resp = self.client.get(reverse('admin_walkin_desk'))
        html = resp.content.decode()
        self.assertNotIn('maxlength="10" pattern="[0-9]{10}"', html)
        self.assertIn('function lastTenDigits', html)
        self.assertIn("phone: lastTenDigits(formData.get('phone'))", html)
