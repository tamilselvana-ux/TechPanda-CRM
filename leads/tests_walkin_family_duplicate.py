from __future__ import annotations

"""
Walk-in kiosk family-duplicate bug (fix/walkin-family-duplicate).

Live case: Sandhiya's emergency contact 9597435780 was stored as her lead's alternate_phone. Keerthiga M, whose OWN
mobile is 9597435780, then submitted 5 times: each time she was flagged FAMILY_MEMBER_POTENTIAL_DUPLICATE of
Sandhiya, no lead was created and the kiosk showed a token on Sandhiya's lead.

  * emergency / reference numbers go to custom_fields only, never alternate_phone, never used for matching;
  * an own mobile that is only another lead's alternate / emergency number -> a NEW lead + "related to" notes;
  * the same own phone with a different name is still a repeat (unchanged);
  * tokens: unique per branch per day, strictly increasing, never written on another student's lead;
  * the success page is shown only for the student's own lead;
  * recover_family_duplicates: dry run by default, --apply recovers alt-only students, lists the rest;
  * Reception Desk: today's walk-ins ordered by walk-in time, latest first.
"""

import datetime
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from lead_channels.models import Channel
from leads.intake import CentralizedLeadIntakeService
from leads.models import DuplicateLeadRecord, Lead
from leads.models_walkin_token import WalkinTokenCounter
from leads.walkin_tokens import next_token

SANDHIYA_ALT = '9597435780'


class Base(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        Channel.objects.get_or_create(name='Walk-in', defaults={'status': 'Active'})
        self.url = reverse('public_student_enquiry_branch', kwargs={'branch_id': self.branch.id})

    def submit(self, name, phone, **extra):
        data = {'name': name, 'phone': phone, 'branch_id': self.branch.id, **extra}
        return self.client.post(self.url, data)

    def sandhiya(self, days_ago=2):
        lead = Lead.objects.create(name='Sandhiya', phone='9876501234', branch=self.branch, source='Walk-in QR Form',
                                   alternate_phone=SANDHIYA_ALT, is_offline=True, token_number='WI-VEL-001')
        if days_ago:
            Lead.all_objects.filter(pk=lead.pk).update(created_at=timezone.now() - datetime.timedelta(days=days_ago))
            lead.refresh_from_db()
        return lead


class SandhiyaKeerthigaTests(Base):
    def test_keerthiga_gets_her_own_lead_and_token(self):
        sandhiya = self.sandhiya()
        resp = self.submit('Keerthiga M', SANDHIYA_ALT, emergency_contact='9000011111')
        self.assertEqual(resp.status_code, 200, resp.content[:500])
        keerthiga = Lead.objects.get(normalized_phone=SANDHIYA_ALT)
        self.assertNotEqual(keerthiga.pk, sandhiya.pk)
        self.assertEqual(keerthiga.name, 'Keerthiga M')
        self.assertEqual(resp.context['lead'].pk, keerthiga.pk)
        self.assertEqual(resp.context['token_number'], keerthiga.token_number)
        # Sandhiya is untouched: same token, no form data from Keerthiga
        sandhiya.refresh_from_db()
        self.assertEqual(sandhiya.token_number, 'WI-VEL-001')
        self.assertNotEqual((sandhiya.custom_fields or {}).get('emergency_contact_number'), '9000011111')
        self.assertFalse(DuplicateLeadRecord.objects.filter(original_lead=sandhiya,
                                                            action_taken='FAMILY_MEMBER_POTENTIAL_DUPLICATE').exists())
        # related notes on both
        self.assertIn(f'Related to #{sandhiya.pk}', keerthiga.notes)
        self.assertIn(f'Related to #{keerthiga.pk}', sandhiya.notes)

    def test_five_submissions_one_lead_increasing_tokens(self):
        sandhiya = self.sandhiya()
        Lead.all_objects.filter(pk=sandhiya.pk).update(center_visit_date=timezone.now())   # WI-VEL-001 issued today
        tokens = []
        for _ in range(5):
            resp = self.submit('Keerthiga M', SANDHIYA_ALT)
            self.assertEqual(resp.status_code, 200)
            tokens.append(resp.context['token_number'])
        self.assertEqual(Lead.objects.filter(normalized_phone=SANDHIYA_ALT).count(), 1)
        nums = [int(t.rsplit('-', 1)[1]) for t in tokens]
        self.assertEqual(nums, sorted(set(nums)))                     # unique and strictly increasing
        self.assertGreater(nums[0], 1)                                 # continues after WI-VEL-001 issued today

    def test_emergency_contact_never_alternate_phone_nor_matched(self):
        self.submit('Arun', '9840000001', emergency_contact='9840000099')
        arun = Lead.objects.get(normalized_phone='9840000001')
        self.assertEqual(arun.alternate_phone, '')
        self.assertEqual(arun.custom_fields['emergency_contact_number'], '9840000099')
        # Arun's parent walks in with their own mobile = Arun's emergency contact -> separate lead
        resp = self.submit('Murugan', '9840000099')
        self.assertEqual(resp.status_code, 200)
        parent = Lead.objects.get(normalized_phone='9840000099')
        self.assertNotEqual(parent.pk, arun.pk)
        self.assertIn(f'Related to #{arun.pk}', parent.notes)

    def test_reference_numbers_are_own_fields_only(self):
        self.submit('Divya', '9840000002', ref_1_name='Kavi', ref_1_phone='+91 98400 00003')
        divya = Lead.objects.get(normalized_phone='9840000002')
        self.assertEqual(divya.custom_fields['reference_1_phone'], '9840000003')
        self.assertEqual(divya.alternate_phone, '')

    def test_same_own_phone_different_name_stays_a_repeat(self):
        first = self.sandhiya(days_ago=1)
        resp = self.submit('Priya', '9876501234')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['lead'].pk, first.pk)            # unchanged behaviour: same lead
        self.assertEqual(Lead.objects.filter(normalized_phone='9876501234').count(), 1)
        self.assertTrue(DuplicateLeadRecord.objects.filter(
            original_lead=first, action_taken='FAMILY_MEMBER_POTENTIAL_DUPLICATE').exists())

    def test_own_whatsapp_number_matches_own_lead(self):
        old = Lead.objects.create(name='Ravi', phone='9840000004', branch=self.branch, source='Walk-in QR Form')
        resp = self.submit('Ravi', '9840000005', whatsapp_number='9840000004')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['lead'].pk, old.pk)
        self.assertFalse(Lead.objects.filter(normalized_phone='9840000005').exists())

    def test_success_page_only_for_own_lead(self):
        # Email matches another student whose phone is different and whose email is not exactly this one
        # cannot happen through intake, so check the guard directly.
        from leads.views_walkin import _is_students_own_lead
        other = Lead.objects.create(name='Other', phone='9840000006', email='x@example.com', alternate_phone='9840000007')
        self.assertFalse(_is_students_own_lead(other, '9840000007'))
        self.assertTrue(_is_students_own_lead(other, '9840000006'))
        self.assertTrue(_is_students_own_lead(other, '9999999999', email='X@example.com'))
        self.assertFalse(_is_students_own_lead(None, '9840000006'))

    def test_not_own_lead_shows_error_and_changes_nothing(self):
        from unittest import mock
        other = self.sandhiya()
        fake = mock.Mock(lead=other, created=False, action_taken='RETAINED_WITHIN_10_DAYS')
        with mock.patch('leads.intake.CentralizedLeadIntakeService.ingest', return_value=fake):
            resp = self.submit('Keerthiga M', SANDHIYA_ALT)
        self.assertEqual(resp.status_code, 409)
        self.assertContains(resp, 'reception desk', status_code=409)
        other.refresh_from_db()
        self.assertEqual(other.token_number, 'WI-VEL-001')
        self.assertFalse(WalkinTokenCounter.objects.exists())          # no token used


class IntakeMatchingTests(Base):
    """Alternate-only match: a NEW lead only for a form submission with a different name."""

    def test_form_with_different_name_creates_new_lead(self):
        for source in ('Website', 'Google Sheets', 'Facebook'):
            with self.subTest(source=source):
                Lead.all_objects.filter(normalized_phone=SANDHIYA_ALT).delete()
                Lead.all_objects.filter(phone='9876501234').delete()
                sandhiya = self.sandhiya()
                res = CentralizedLeadIntakeService.ingest(phone=SANDHIYA_ALT, name='Keerthiga M', source=source,
                                                          branch=self.branch)
                self.assertTrue(res.created)
                self.assertNotEqual(res.lead.pk, sandhiya.pk)
                self.assertEqual([lead.pk for lead in res.related_leads], [sandhiya.pk])

    def test_calls_attach_to_the_student(self):
        sandhiya = self.sandhiya()
        for source in ('Google Call', 'Missed Call'):
            res = CentralizedLeadIntakeService.ingest(phone=SANDHIYA_ALT, name='Keerthiga M', source=source,
                                                      branch=self.branch)
            self.assertFalse(res.created)
            self.assertEqual(res.lead.pk, sandhiya.pk)
        self.assertFalse(Lead.objects.filter(normalized_phone=SANDHIYA_ALT).exists())

    def test_no_name_or_same_name_attaches_to_the_student(self):
        sandhiya = self.sandhiya()
        for name in ('', 'Sandhiya'):
            res = CentralizedLeadIntakeService.ingest(phone=SANDHIYA_ALT, name=name, source='Website',
                                                      branch=self.branch)
            self.assertFalse(res.created)
            self.assertEqual(res.lead.pk, sandhiya.pk)

    def test_kiosk_same_name_on_own_alternate_number_is_own_lead(self):
        sandhiya = self.sandhiya()
        resp = self.submit('Sandhiya', SANDHIYA_ALT)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['lead'].pk, sandhiya.pk)


class TokenTests(Base):
    def test_tokens_per_branch_per_day(self):
        other, _ = Branch.objects.get_or_create(name='Tambaram', defaults={'status': 'Active'})
        self.assertEqual([next_token(self.branch) for _ in range(3)], ['WI-VEL-001', 'WI-VEL-002', 'WI-VEL-003'])
        self.assertEqual(next_token(other), 'WI-TAM-001')
        tomorrow = timezone.now() + datetime.timedelta(days=1)
        self.assertEqual(next_token(self.branch, tomorrow), 'WI-VEL-001')

    def test_first_token_continues_after_tokens_already_issued_today(self):
        Lead.objects.create(name='Earlier', phone='9840000008', branch=self.branch, token_number='WI-VEL-007',
                            center_visit_date=timezone.now())
        self.assertEqual(next_token(self.branch), 'WI-VEL-008')


class RecoverCommandTests(Base):
    def make_family_record(self, kept, name, phone, when, payload=None):
        rec = DuplicateLeadRecord.objects.create(
            original_lead=kept, name=name, phone=phone, normalized_phone=phone, branch=self.branch,
            action_taken='FAMILY_MEMBER_POTENTIAL_DUPLICATE', source='Walk-in QR Form',
            data_payload=payload or {'dob': '2003-01-01', 'emergency_contact_number': '9000022222',
                                     'submitted_at': when.isoformat()})
        DuplicateLeadRecord.objects.filter(pk=rec.pk).update(submitted_at=when)   # auto_now_add on create
        rec.refresh_from_db()
        return rec

    def test_dry_run_changes_nothing_then_apply_recovers_keerthiga(self):
        sandhiya = self.sandhiya()
        t1 = timezone.now() - datetime.timedelta(days=2)
        t5 = timezone.now() - datetime.timedelta(days=1)
        self.make_family_record(sandhiya, 'Keerthiga', SANDHIYA_ALT, t1, {'dob': 'old'})
        latest = self.make_family_record(sandhiya, 'Keerthiga M', SANDHIYA_ALT, t5,
                                         {'dob': '2004-05-06', 'city': 'Chennai', 'submitted_at': t5.isoformat()})
        same = self.make_family_record(sandhiya, 'Sandhiya Twin', '9876501234', t5)        # same own phone
        out = StringIO()
        call_command('recover_family_duplicates', stdout=out)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertIn('would create', out.getvalue())
        self.assertFalse(Lead.objects.filter(normalized_phone=SANDHIYA_ALT).exists())

        out = StringIO()
        call_command('recover_family_duplicates', '--apply', stdout=out)
        keerthiga = Lead.objects.get(normalized_phone=SANDHIYA_ALT)
        self.assertEqual(keerthiga.name, 'Keerthiga M')                     # latest record
        self.assertEqual(keerthiga.custom_fields['dob'], '2004-05-06')
        self.assertEqual(keerthiga.custom_fields['city'], 'Chennai')
        self.assertEqual(keerthiga.source, 'Walk-in QR Form')
        self.assertEqual(keerthiga.branch, self.branch)
        self.assertEqual(abs((keerthiga.created_at - t5).total_seconds()) < 1, True)
        sandhiya.refresh_from_db()
        self.assertEqual(sandhiya.alternate_phone, '')
        self.assertEqual(sandhiya.custom_fields['emergency_contact_number'], SANDHIYA_ALT)
        self.assertIn(f'Related to #{keerthiga.pk}', sandhiya.notes)
        # same own phone group untouched
        same.refresh_from_db()
        self.assertEqual(same.action_taken, 'FAMILY_MEMBER_POTENTIAL_DUPLICATE')
        self.assertEqual(Lead.objects.filter(normalized_phone='9876501234').count(), 1)
        self.assertEqual(latest.pk, DuplicateLeadRecord.objects.get(pk=latest.pk).pk)

        # second run: own lead exists now -> skipped, no second lead
        out = StringIO()
        call_command('recover_family_duplicates', '--apply', stdout=out)
        self.assertIn('SKIP - own lead', out.getvalue())
        self.assertEqual(Lead.objects.filter(normalized_phone=SANDHIYA_ALT).count(), 1)

    def test_review_groups_are_listed_not_changed(self):
        kept = Lead.objects.create(name='Gone', phone='9840000010', branch=self.branch)
        rec_deleted = self.make_family_record(kept, 'Orphan', '9840000011', timezone.now())
        Lead.all_objects.filter(pk=kept.pk).update(is_deleted=True)
        other_lead = Lead.objects.create(name='Unrelated', phone='9840000012', branch=self.branch)
        rec_other = self.make_family_record(other_lead, 'Stranger', '9840000013', timezone.now())
        out = StringIO()
        call_command('recover_family_duplicates', '--apply', stdout=out)
        text = out.getvalue()
        self.assertIn(f'record {rec_deleted.id}: Orphan 9840000011', text)
        self.assertIn(f'record {rec_other.id}: Stranger 9840000013', text)
        self.assertFalse(Lead.objects.filter(normalized_phone__in=['9840000011', '9840000013']).exists())


class ReceptionDeskOrderTests(Base):
    def test_todays_walkins_latest_first_including_returning_students(self):
        admin = User.objects.create_user(username='wf_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        now = timezone.now()
        old_student = Lead.objects.create(name='Returning', phone='9840000020', branch=self.branch,
                                          source='Walk-in', is_offline=True,
                                          center_visit_date=now - datetime.timedelta(minutes=5))
        Lead.all_objects.filter(pk=old_student.pk).update(created_at=now - datetime.timedelta(days=30))
        first = Lead.objects.create(name='Early', phone='9840000021', branch=self.branch, source='Walk-in',
                                    is_offline=True, center_visit_date=now - datetime.timedelta(minutes=50))
        latest = Lead.objects.create(name='Latest', phone='9840000022', branch=self.branch, source='Walk-in',
                                     is_offline=True, center_visit_date=now - datetime.timedelta(minutes=1))
        Lead.objects.filter(pk=first.pk).update(updated_at=now)              # updated_at no longer decides order
        self.client.force_login(admin)
        resp = self.client.get(reverse('receptionist_dashboard'), {'period': 'today', 'branch': self.branch.pk})
        names = [lead.name for lead in resp.context['page_obj'].object_list]
        self.assertEqual(names[:3], ['Latest', 'Returning', 'Early'])


class RecoverOtherRecordsTests(Base):
    """recover_family_duplicates --records: the 'other' group, one New lead per phone, normal allocation."""

    def other_record(self, kept, name, phone):
        return DuplicateLeadRecord.objects.create(
            original_lead=kept, name=name, phone=phone, normalized_phone=phone, branch=self.branch,
            email='shared@example.com', action_taken='FAMILY_MEMBER_POTENTIAL_DUPLICATE', source='Website',
            data_payload={'city': 'Chennai'})

    def run_cmd(self, *args):
        out = StringIO()
        call_command('recover_family_duplicates', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_then_apply_creates_new_assigned_leads(self):
        kept = Lead.objects.create(name='Parent account', phone='9840800001', email='shared@example.com',
                                   branch=self.branch)
        r1 = self.other_record(kept, 'Nila', '9840800002')
        r2 = self.other_record(kept, 'Nila S', '9840800002')          # same phone: one lead
        text = self.run_cmd('--records', f'{r1.pk},{r2.pk}')
        self.assertIn('would create a New lead from record', text)
        self.assertFalse(Lead.objects.filter(normalized_phone='9840800002').exists())
        with mock.patch('leads.assignment.assign_new_lead', return_value=True) as engine:
            text = self.run_cmd('--records', f'{r1.pk},{r2.pk}', '--apply')
        lead = Lead.objects.get(normalized_phone='9840800002')
        self.assertEqual(Lead.objects.filter(normalized_phone='9840800002').count(), 1)
        self.assertEqual((lead.name, lead.status, lead.custom_fields.get('city')), ('Nila S', 'New', 'Chennai'))
        self.assertNotEqual(lead.pk, kept.pk)
        self.assertTrue(engine.called)

    def test_refusals(self):
        kept = Lead.objects.create(name='Kept', phone='9840800011', branch=self.branch)
        live = Lead.objects.create(name='Live', phone='9840800012')
        r_live = self.other_record(kept, 'Has lead', '9840800012')
        r_cut = self.other_record(kept, 'Cut', '9193609690')
        r_same = DuplicateLeadRecord.objects.create(original_lead=kept, name='Twin', phone='9840800011',
                                                    action_taken='FAMILY_MEMBER_POTENTIAL_DUPLICATE')
        text = self.run_cmd('--records', f'{r_live.pk},{r_cut.pk},{r_same.pk},999999', '--apply')
        self.assertIn(f"REFUSED - live lead #{live.pk}", text)
        self.assertIn("looks like a cut phone", text)
        self.assertIn(f"record {r_same.pk}: REFUSED - in the 'same_own_phone' group", text)
        self.assertIn("record 999999: REFUSED - not a FAMILY_MEMBER_POTENTIAL_DUPLICATE record", text)
        self.assertFalse(Lead.objects.filter(normalized_phone='9193609690').exists())
