from __future__ import annotations

"""family_recovery_check: read-only status of the original_deleted family-duplicate phones."""

from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from branches.models import Branch
from leads.models import DuplicateLeadRecord, Lead

FAMILY = 'FAMILY_MEMBER_POTENTIAL_DUPLICATE'


class FamilyRecoveryCheckTests(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        gone = Lead.objects.create(name='Deleted kept lead', phone='9840700001')
        Lead.all_objects.filter(pk=gone.pk).update(is_deleted=True)
        # phone A: a live lead exists now
        self.live = Lead.objects.create(name='Kavya', phone='9840700002', branch=self.branch)
        self.rec_a = DuplicateLeadRecord.objects.create(original_lead=gone, name='Kavya', phone='9840700002',
                                                        action_taken=FAMILY, branch=self.branch)
        # phone B: nobody
        self.rec_b = DuplicateLeadRecord.objects.create(original_lead=gone, name='Ramesh', phone='9840700003',
                                                        action_taken=FAMILY, branch=self.branch)
        # not in the group: the kept lead is live
        DuplicateLeadRecord.objects.create(original_lead=self.live, name='Other', phone='9840700004',
                                           action_taken=FAMILY)

    def run_cmd(self):
        out = StringIO()
        with CaptureQueriesContext(connection) as ctx:
            call_command('family_recovery_check', stdout=out)
        return out.getvalue(), ctx.captured_queries

    def test_report(self):
        text, _ = self.run_cmd()
        self.assertIn('original_deleted group: 2 record(s), 2 phone(s)', text)
        self.assertIn(f"9840700002: OK - live lead #{self.live.pk} 'Kavya' (Velachery)", text)
        self.assertIn('9840700003: NO live lead', text)
        self.assertIn(f"record {self.rec_b.id}: 'Ramesh' branch=Velachery", text)
        self.assertNotIn('9840700004', text)
        self.assertIn('1 phone(s) have a live lead, 1 have none.', text)

    def test_read_only(self):
        before = (Lead.all_objects.count(), DuplicateLeadRecord.objects.count())
        _, queries = self.run_cmd()
        writes = [q['sql'] for q in queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'ALTER', 'DROP', 'CREATE'))]
        self.assertEqual(writes, [])
        self.assertEqual((Lead.all_objects.count(), DuplicateLeadRecord.objects.count()), before)
