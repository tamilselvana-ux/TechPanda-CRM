from __future__ import annotations

"""
All Leads date + source filters match the enquiry log (feat/enquiry-filter): a lead is listed when ONE enquiry
is inside the date range AND of the source; once per lead; "First enquiry only" keeps the old behaviour.
"""

import csv
import io
from datetime import datetime
from importlib import import_module

from django.apps import apps as django_apps
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from leads.intake import intake_lead
from leads.models import Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry


def at(day, hour=11):
    return timezone.make_aware(datetime(2026, 12, day, hour, 0))


class EnquiryFilterTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='ef_admin', password='x', role=UserRole.ADMIN,
                                              is_staff=True, is_superuser=True)
        self.client.force_login(self.admin)
        # Facebook 01/12 (first source), WhatsApp 02/12, Google Sheet 03/12
        self.lead = Lead.objects.create(name='Meena', phone='9840600001', source='Facebook')
        Lead.all_objects.filter(pk=self.lead.pk).update(created_at=at(1))
        LeadEnquiry.objects.create(lead=self.lead, source=EnquirySource.META, source_label='Facebook', occurred_at=at(1))
        LeadEnquiry.objects.create(lead=self.lead, source=EnquirySource.OTHER, source_label='WhatsApp', occurred_at=at(2))
        LeadEnquiry.objects.create(lead=self.lead, source=EnquirySource.GOOGLE_SHEET, source_label='Google Sheets',
                                   occurred_at=at(3, 9))
        LeadEnquiry.objects.create(lead=self.lead, source=EnquirySource.GOOGLE_SHEET, source_label='Google Sheets',
                                   occurred_at=at(3, 15))                 # 2 matching enquiries the same day
        self.other = Lead.objects.create(name='Other', phone='9840600002', source='Instagram')
        LeadEnquiry.objects.create(lead=self.other, source=EnquirySource.META, source_label='Instagram',
                                   occurred_at=at(2))

    def ids(self, **params):
        resp = self.client.get(reverse('admin_leads_list'), {'view': 'all', **params})
        self.assertEqual(resp.status_code, 200)
        return resp, [l.pk for l in resp.context['page_obj'].object_list]

    def test_each_enquiry_pair_finds_the_lead(self):
        for day, source in (('2026-12-01', 'Facebook'), ('2026-12-02', 'WhatsApp'), ('2026-12-03', 'Google Sheets')):
            with self.subTest(day=day, source=source):
                _, ids = self.ids(date_from=day, date_to=day, source=source)
                self.assertEqual(ids, [self.lead.pk])

    def test_date_and_source_must_be_the_same_enquiry(self):
        _, ids = self.ids(date_from='2026-12-02', date_to='2026-12-02', source='Facebook')
        self.assertNotIn(self.lead.pk, ids)

    def test_lead_once_and_counts_distinct(self):
        resp, ids = self.ids(date_from='2026-12-01', date_to='2026-12-03')
        self.assertEqual(sorted(ids), sorted([self.lead.pk, self.other.pk]))
        self.assertEqual(resp.context['page_obj'].paginator.count, 2)
        count = self.client.get(reverse('api_filter_lead_count'),
                                {'date_from': '2026-12-01', 'date_to': '2026-12-03'}).json()['count']
        self.assertEqual(count, 2)
        count = self.client.get(reverse('api_filter_lead_count'),
                                {'date_from': '2026-12-02', 'date_to': '2026-12-02', 'source': 'WhatsApp'}).json()['count']
        self.assertEqual(count, 1)

    def test_columns_and_first_source_unchanged(self):
        resp, _ = self.ids(date_from='2026-12-03', date_to='2026-12-03', source='Google Sheets')
        row = resp.context['page_obj'].object_list[0]
        self.assertEqual(row.enquiry_info['label'], 'Google Sheets')
        self.assertEqual(timezone.localtime(row.enquiry_info['at']).hour, 15)     # the LATEST matching one
        self.assertEqual(row.enquiry_info['times'], 4)
        self.assertContains(resp, f'data-testid="times-enquired-{self.lead.pk}">4<')
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.source, 'Facebook')

    def test_first_enquiry_only_is_the_old_behaviour(self):
        _, ids = self.ids(date_from='2026-12-02', date_to='2026-12-02', source='WhatsApp', match='first')
        self.assertNotIn(self.lead.pk, ids)
        _, ids = self.ids(date_from='2026-12-01', date_to='2026-12-01', source='Facebook', match='first')
        self.assertEqual(ids, [self.lead.pk])

    def test_csv_export_uses_the_same_filter(self):
        resp = self.client.get(reverse('export_leads_csv'), {'format': 'csv', 'date_from': '2026-12-02',
                                                              'date_to': '2026-12-02', 'source': 'WhatsApp'})
        rows = list(csv.reader(io.StringIO(resp.content.decode('utf-8'))))
        self.assertEqual(rows[0][-3:], ['Matched Enquiry', 'Matched Enquiry At', 'Times Enquired'])
        self.assertEqual([r[0] for r in rows[1:]], [str(self.lead.pk)])
        self.assertEqual((rows[1][-3], rows[1][-1]), ('WhatsApp', '4'))

    def test_intake_records_the_source_label(self):
        res = intake_lead(phone='9840600009', name='Ravi', source='WhatsApp')
        self.assertEqual(LeadEnquiry.objects.get(lead=res.lead).source_label, 'WhatsApp')

    def test_migration_fills_labels(self):
        meta = LeadEnquiry.objects.create(lead=self.other, source=EnquirySource.META, occurred_at=at(4))
        wa_lead = Lead.objects.create(name='Wa', phone='9840600003', source='WhatsApp')
        wa = LeadEnquiry.objects.create(lead=wa_lead, source=EnquirySource.OTHER, occurred_at=at(4))
        kept = LeadEnquiry.objects.create(lead=wa_lead, source=EnquirySource.OTHER, occurred_at=at(5),
                                          payload={'intake_source': 'Walk-in QR Form'})
        LeadEnquiry.objects.filter(pk__in=[meta.pk, wa.pk, kept.pk]).update(source_label='')
        import_module('leads.migrations.0047_enquiry_source_label').fill_source_label(django_apps, None)
        meta.refresh_from_db(); wa.refresh_from_db(); kept.refresh_from_db()
        self.assertEqual((meta.source_label, wa.source_label, kept.source_label),
                         ('Instagram', 'WhatsApp', 'Walk-in QR Form'))


class LeadWithoutEnquiryTests(TestCase):
    def test_lead_without_enquiries_uses_its_own_date_and_source(self):
        from django.core.cache import cache
        from leads.enquiry_filter import NO_ENQUIRY_CACHE_KEY
        cache.delete(NO_ENQUIRY_CACHE_KEY)
        admin = User.objects.create_user(username='ef_admin3', password='x', role=UserRole.ADMIN,
                                         is_staff=True, is_superuser=True)
        self.client.force_login(admin)
        bare = Lead.objects.create(name='Bare', phone='9840600010', source='Google SEO')
        Lead.all_objects.filter(pk=bare.pk).update(created_at=at(2))
        LeadEnquiry.objects.filter(lead=bare).delete()
        resp = self.client.get(reverse('admin_leads_list'),
                               {'view': 'all', 'date_from': '2026-12-02', 'date_to': '2026-12-02', 'source': 'Google SEO'})
        self.assertIn(bare.pk, [l.pk for l in resp.context['page_obj'].object_list])
        resp = self.client.get(reverse('admin_leads_list'),
                               {'view': 'all', 'date_from': '2026-12-02', 'date_to': '2026-12-02', 'source': 'Facebook'})
        self.assertNotIn(bare.pk, [l.pk for l in resp.context['page_obj'].object_list])
