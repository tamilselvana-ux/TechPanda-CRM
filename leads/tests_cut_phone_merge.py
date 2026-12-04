from __future__ import annotations

"""merge_cut_phone_copies: dry run by default; --apply merges '91'+8-digit copies into the full-number lead."""

import datetime
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts.models import User, UserRole
from activities.models import Activity
from calls.models import CallHistory
from followups.models import FollowUp
from leads.models import DuplicateLeadRecord, Lead, LeadAssignmentHistory
from leads.models_enquiry import EnquirySource, LeadEnquiry
from telecrm_sync.models import TeleCRMLead


def ago(days):
    return timezone.now() - datetime.timedelta(days=days)


class CutPhoneMergeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='cp_owner', password='x', role=UserRole.TELECALLER)
        self.other = User.objects.create_user(username='cp_other', password='x', role=UserRole.TELECALLER)
        self.full = Lead.objects.create(name='Prathap', phone='7092357923', source='Meta', status='Interested',
                                        assigned_telecaller=self.owner)
        Lead.all_objects.filter(pk=self.full.pk).update(created_at=ago(2))
        self.cut = Lead.objects.create(name='Prathap Suresh', phone='9170923579', source='TeleCRM',
                                       assigned_telecaller=self.other, notes='Asked for Python batch')
        Lead.all_objects.filter(pk=self.cut.pk).update(created_at=ago(5))       # the copy was seen first
        self.cut.refresh_from_db()
        self.full.refresh_from_db()
        LeadEnquiry.objects.create(lead=self.cut, source=EnquirySource.WEBSITE, occurred_at=ago(5), is_new_lead=True)
        CallHistory.objects.create(lead=self.cut, caller=self.other, notes='called')
        FollowUp.objects.create(lead=self.cut, telecaller=self.other, follow_up_date=timezone.localdate())
        LeadAssignmentHistory.objects.create(lead=self.cut, to_user=self.other, reason='TeleCRM import')
        Activity.objects.create(user=self.other, action='Lead Created', object_type='Lead', object_id=self.cut.pk)
        DuplicateLeadRecord.objects.create(original_lead=self.cut, name='x', phone='9170923579')
        self.mirror = TeleCRMLead.objects.create(telecrm_id='tc-1', phone='9170923579', crm_lead=self.cut)
        # ambiguous: two leads own a full number starting with 99400026
        self.amb = Lead.objects.create(name='Ezhil', phone='9199400026')
        Lead.objects.create(name='A', phone='9940002688')
        Lead.objects.create(name='B', phone='9940002611')
        # alternate-only
        self.alt_only = Lead.objects.create(name='Alt', phone='9188112233')
        Lead.objects.create(name='Parent', phone='9000000001', alternate_phone='8811223344')

    def run_cmd(self, *args):
        out = StringIO()
        call_command('merge_cut_phone_copies', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        text = self.run_cmd()
        self.assertIn('DRY RUN: 1 cut copy/copies to merge, 2 for a human', text)
        self.assertIn(f"#{self.cut.pk} 9170923579", text)
        self.assertIn('enquiries 1, calls 1', text)
        self.assertIn(f"#{self.amb.pk} 9199400026 'Ezhil': full number on 2 leads", text)
        self.assertIn(f"#{self.alt_only.pk} 9188112233 'Alt': full number only as an alternate phone", text)
        self.assertFalse(Lead.all_objects.get(pk=self.cut.pk).is_deleted)
        self.assertEqual(LeadEnquiry.objects.filter(lead=self.cut).count(), 1)

    def test_apply_moves_history_keeps_owner_status_and_soft_deletes(self):
        self.run_cmd('--apply')
        cut = Lead.all_objects.get(pk=self.cut.pk)
        full = Lead.objects.get(pk=self.full.pk)
        self.assertTrue(cut.is_deleted)
        self.assertIn(f'merged cut-phone copy #{cut.pk}', cut.notes)
        self.assertEqual(cut.custom_fields['merged_cut_phone_copy']['into'], full.pk)
        # history moved
        self.assertEqual(LeadEnquiry.objects.filter(lead=full).count(), 1)
        self.assertFalse(LeadEnquiry.objects.get(lead=full).is_new_lead)
        for model in (CallHistory, FollowUp, LeadAssignmentHistory):
            self.assertEqual(model.objects.filter(lead=cut).count(), 0)
            self.assertEqual(model.objects.filter(lead=full).count(), 1)
        self.assertEqual(Activity.objects.filter(object_type='Lead', object_id=full.pk).count(), 1)
        self.assertEqual(DuplicateLeadRecord.objects.get(phone='9170923579').original_lead, full)
        # full lead: owner + status kept, first seen = the copy's earlier date, notes carried over
        self.assertEqual((full.assigned_telecaller, full.status), (self.owner, 'Interested'))
        self.assertEqual(full.custom_fields['first_seen_at'][:10], timezone.localtime(ago(5)).date().isoformat())
        self.assertIn(f'merged cut-phone copy #{cut.pk}', full.notes)
        self.assertIn('Asked for Python batch', full.notes)
        # TeleCRM link stays on the copy; review cases untouched
        self.mirror.refresh_from_db()
        self.assertEqual(self.mirror.crm_lead_id, cut.pk)
        self.assertFalse(Lead.all_objects.get(pk=self.amb.pk).is_deleted)
        self.assertFalse(Lead.all_objects.get(pk=self.alt_only.pk).is_deleted)

    def test_apply_is_idempotent_and_copy_without_enquiry_gets_one(self):
        LeadEnquiry.objects.filter(lead=self.cut).delete()
        self.run_cmd('--apply')
        full = Lead.objects.get(pk=self.full.pk)
        enq = LeadEnquiry.objects.get(lead=full)
        self.assertEqual(enq.provider_event_id, f'cut_phone_merge:{self.cut.pk}')
        self.assertIn('0 cut copy/copies to merge', self.run_cmd('--apply'))     # copy is gone now


class CutPhoneNameSafetyTests(TestCase):
    """A cut phone only proves 8 digits: names must match too; pending assignment rows stay with the copy."""

    def run_cmd(self, *args):
        out = StringIO()
        call_command('merge_cut_phone_copies', *args, stdout=out)
        return out.getvalue()

    def test_different_or_missing_names_go_to_human_list(self):
        Lead.objects.create(name='Ramya', phone='9840010203')
        mansoor = Lead.objects.create(name='Mansoor', phone='9198400102')
        Lead.objects.create(name='Kavitha', phone='9841110203')
        unnamed = Lead.objects.create(name='Lead 9198411102', phone='9198411102')
        text = self.run_cmd('--apply')
        self.assertIn("names differ: 'Mansoor' vs 'Ramya'", text)
        self.assertIn("names differ: 'Lead 9198411102' vs 'Kavitha'", text)
        self.assertFalse(Lead.all_objects.get(pk=mansoor.pk).is_deleted)
        self.assertFalse(Lead.all_objects.get(pk=unnamed.pk).is_deleted)

    def test_tagged_names_still_match(self):
        full = Lead.objects.create(name='Malick Basha', phone='9840020304')
        cut = Lead.objects.create(name='Malickbasha /web', phone='9198400203')
        self.run_cmd('--apply')
        self.assertTrue(Lead.all_objects.get(pk=cut.pk).is_deleted)
        self.assertIn(f'merged cut-phone copy #{cut.pk}', Lead.objects.get(pk=full.pk).notes)

    def test_pending_assignment_rows_stay_with_the_copy(self):
        tc = User.objects.create_user(username='cp_tc2', password='x', role=UserRole.TELECALLER)
        full = Lead.objects.create(name='Sangeetha R', phone='9840030405')
        cut = Lead.objects.create(name='Sangeetha / glead', phone='9198400304')
        real = LeadAssignmentHistory.objects.create(lead=cut, to_user=tc, reason='assigned')
        pending = LeadAssignmentHistory.objects.create(lead=cut, to_user=None, reason='retry: pending assignment')
        self.run_cmd('--apply')
        real.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(real.lead_id, full.pk)
        self.assertEqual(pending.lead_id, cut.pk)
