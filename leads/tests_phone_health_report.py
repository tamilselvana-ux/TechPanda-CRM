from __future__ import annotations

"""phone_health_report: read-only report of look-alike, '.0' and duplicate-record phones."""

from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from leads.models import DuplicateLeadRecord, Lead


class PhoneHealthReportTests(TestCase):
    def setUp(self):
        Lead.objects.create(name='Real', phone='7092357923')
        self.cut = Lead.objects.create(name='Cut', phone='9170923579')          # '91' + first 8 of 7092357923
        Lead.objects.create(name='Real 91 series', phone='9176091006')
        self.dot0 = Lead.objects.create(name='Dot zero', phone='3609690290')
        self.dup = DuplicateLeadRecord.objects.create(name='Dup', phone='9193609690', source='TeleCRM',
                                                      provider_event_id='evt-123')

    def run_report(self):
        out = StringIO()
        with CaptureQueriesContext(connection) as ctx:
            call_command('phone_health_report', '--dup-ids', f'{self.dup.pk},999999', stdout=out)
        return out.getvalue(), ctx.captured_queries

    def test_sections(self):
        text, _ = self.run_report()
        self.assertIn("look-alikes: 2  (STRONG, full number on another lead: 1)", text)
        self.assertIn(f"STRONG #{self.cut.pk} 9170923579", text)
        self.assertIn("full number: 7092357923", text)
        self.assertIn("not starting with 6-9 (likely '.0' victims): 1", text)
        self.assertIn(f"#{self.dot0.pk} 3609690290", text)
        self.assertIn(f"{self.dup.pk}: source=TeleCRM provider_event_id=evt-123", text)
        self.assertIn("999999: not found", text)

    def test_read_only(self):
        before = (Lead.all_objects.count(), DuplicateLeadRecord.objects.count())
        _, queries = self.run_report()
        writes = [q['sql'] for q in queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'ALTER', 'DROP', 'CREATE'))]
        self.assertEqual(writes, [])
        self.assertEqual((Lead.all_objects.count(), DuplicateLeadRecord.objects.count()), before)
