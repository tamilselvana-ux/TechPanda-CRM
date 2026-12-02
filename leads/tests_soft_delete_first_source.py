from __future__ import annotations

"""
fix/soft-delete-and-first-source:
1. Soft-deleted leads (is_deleted=True) are hidden everywhere: Lead.objects / FollowUp.objects hide them,
   lists, search, counts (incl. Count() annotations), exports, duplicates page, follow-up lists, allocation;
   lead detail is 404 for non-admins; Lead.all_objects keeps admin / restore / cleanup working.
2. First source stays: fix_lead_sources and cleanup_sheet_duplicates never change the source (or channel)
   of a lead that came from another channel first; repeat enquiries still get the website source / detail.
"""

import datetime
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from followups.models import FollowUp, FollowUpStatus
from lead_channels.models import Channel
from leads.allocation_rules import retry_candidates
from leads.models import DuplicateLeadRecord, GoogleSheetConnection, GoogleSheetRowMapping, Lead, LeadEnquiry
from leads.sources import source_may_be_relabelled


class SoftDeleteHiddenTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='SD Branch', status='Active')
        self.admin = User.objects.create_user(username='sd_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.tc = User.objects.create_user(username='sd_tc', password='x', role=UserRole.TELECALLER, branch=self.branch)
        self.active = Lead.objects.create(name='Visible Zq Person', phone='9840090001', branch=self.branch,
                                          assigned_telecaller=self.tc, source='Website')
        self.deleted = Lead.objects.create(name='Deleted Zq Person', phone='9840090002', branch=self.branch,
                                           assigned_telecaller=self.tc, source='Google Sheets',
                                           assignment_status='Pending Assignment')
        FollowUp.objects.create(lead=self.active, assigned_user=self.tc, telecaller=self.tc,
                                follow_up_date=timezone.localdate(), status=FollowUpStatus.PENDING)
        FollowUp.objects.create(lead=self.deleted, assigned_user=self.tc, telecaller=self.tc,
                                follow_up_date=timezone.localdate(), status=FollowUpStatus.PENDING)
        DuplicateLeadRecord.objects.create(original_lead=self.deleted, name='dup', phone='9840090002',
                                           source='Google Sheets')
        Lead.objects.filter(pk=self.deleted.pk).update(is_deleted=True, deleted_at=timezone.now(),
                                                      assigned_telecaller=None)

    def test_managers(self):
        self.assertEqual(list(Lead.objects.filter(branch=self.branch)), [self.active])
        self.assertEqual(Lead.all_objects.filter(branch=self.branch).count(), 2)
        self.assertEqual(self.branch.leads.count(), 1)                                  # reverse relation
        self.assertEqual(FollowUp.objects.filter(telecaller=self.tc).count(), 1)
        self.assertEqual(FollowUp.all_objects.filter(telecaller=self.tc).count(), 2)
        fu = FollowUp.all_objects.get(lead_id=self.deleted.pk)
        self.assertEqual(fu.lead.pk, self.deleted.pk)                                   # FK access still works
        self.deleted.refresh_from_db()                                                  # base manager
        self.assertTrue(self.deleted.is_deleted)

    def test_all_leads_list_search_and_export(self):
        self.client.force_login(self.admin)
        names = [l.name for l in self.client.get(reverse('admin_leads_list')).context['page_obj']]
        self.assertIn('Visible Zq Person', names)
        self.assertNotIn('Deleted Zq Person', names)
        resp = self.client.get(reverse('admin_leads_list'), {'search': 'Deleted Zq'})
        self.assertEqual(list(resp.context['page_obj']), [])
        resp = self.client.get(reverse('export_leads_csv'), {'format': 'csv'})
        self.assertEqual(resp.status_code, 200)
        body = b''.join(resp.streaming_content) if resp.streaming else resp.content
        self.assertIn(b'Visible Zq Person', body)
        self.assertNotIn(b'Deleted Zq Person', body)

    def test_counts_badges_and_annotations(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('admin_branches_list'), {'search': 'SD Branch'})
        self.assertEqual([b.lead_count for b in resp.context['page_obj']], [1])
        from django.db.models import Count, Q
        n = Branch.objects.filter(pk=self.branch.pk).annotate(
            c=Count('leads', filter=Q(leads__is_deleted=False))).get().c
        self.assertEqual(n, 1)

    def test_followup_list_hides_deleted_leads(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('admin_followups_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Visible Zq Person')
        self.assertNotContains(resp, 'Deleted Zq Person')

    def test_duplicates_page_and_allocation_hide_deleted(self):
        self.assertFalse(retry_candidates(include_older=True).filter(pk=self.deleted.pk).exists())
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('admin_duplicate_leads'))
        self.assertNotContains(resp, 'Deleted Zq Person')

    def test_lead_detail_404_for_non_admin_admin_sees_warning(self):
        self.client.force_login(self.tc)
        self.assertEqual(self.client.get(reverse('telecaller_lead_detail', args=[self.deleted.pk])).status_code, 404)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('admin_lead_detail', args=[self.deleted.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'This lead is deleted')
        sh = User.objects.create_user(username='sd_sh', password='x', role=UserRole.SALES_HEAD, branch=self.branch)
        self.client.force_login(sh)
        self.assertEqual(self.client.get(reverse('admin_lead_detail', args=[self.deleted.pk])).status_code, 404)

    def test_restore_brings_lead_back(self):
        self.client.force_login(self.admin)
        # (the Deleted Leads page itself has no template on main - reported separately)
        r = self.client.post(reverse('reports_restore_lead', args=[self.deleted.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Lead.objects.filter(pk=self.deleted.pk).exists())

    def test_new_lead_with_deleted_leads_number_is_created_not_hidden(self):
        # the ONLY match is soft-deleted: a new visible lead, the deleted one releases the unique number
        from leads.intake import intake_lead
        res = intake_lead(phone='9840090002', name='Comes Back', source='Website', branch=self.branch)
        lead = res.lead if hasattr(res, 'lead') else res
        self.assertNotEqual(lead.pk, self.deleted.pk)
        self.assertFalse(Lead.all_objects.get(pk=lead.pk).is_deleted)
        self.assertEqual(Lead.objects.filter(phone__endswith='9840090002').count(), 1)
        self.assertIsNone(Lead.all_objects.get(pk=self.deleted.pk).normalized_phone)
        self.assertEqual(Lead.all_objects.get(pk=self.deleted.pk).phone, '9840090002')   # phone kept

    def test_enquiry_merges_into_visible_original_not_deleted_duplicate(self):
        from leads.intake import intake_lead
        original = Lead.objects.create(name='Visible Original', phone='8778951135', branch=self.branch, source='Meta Ads')
        dup = Lead.objects.create(name='Deleted Sheet Dup', phone='9000000099', branch=self.branch, source='Google Sheets')
        # the sheet duplicate as the broken sync stored it, then soft-deleted by cleanup_sheet_duplicates
        Lead.objects.filter(pk=dup.pk).update(phone='8778951135.0', normalized_phone='+87789511350',
                                              is_deleted=True, deleted_at=timezone.now())
        before = Lead.all_objects.count()
        res = intake_lead(phone='8778951135', name='Again', source='Website', branch=self.branch)
        self.assertEqual(res.lead.pk, original.pk)
        self.assertFalse(res.created)
        self.assertEqual(Lead.all_objects.count(), before)                                # no new lead
        d = Lead.all_objects.get(pk=dup.pk)
        self.assertEqual((d.is_deleted, d.normalized_phone), (True, '+87789511350'))      # release path not run
        self.assertEqual(Lead.objects.get(pk=original.pk).source, 'Meta Ads')


class FirstSourceStaysTests(TestCase):
    SINCE = '2026-12-01T09:00:00Z'

    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='FS Branch', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='fs_admin', password='x', role=UserRole.ADMIN)
        self.conn = GoogleSheetConnection.objects.create(
            name='FS main website', spreadsheet_url='https://docs.google.com/spreadsheets/d/fssheet/edit#gid=0',
            spreadsheet_id='fssheet', gid='0', worksheet_name='Sheet1', branch=self.branch, created_by=self.admin)
        self.row = 1

    def sheet_lead(self, name, phone, source, channel=None, cf=None):
        lead = Lead.objects.create(name=name, phone=phone, source=source, branch=self.branch, channel=channel,
                                   custom_fields=cf or {'sheet_channel': 'SEO', 'sheet_form': 'Home enroll'})
        Lead.objects.filter(pk=lead.pk).update(
            created_at=datetime.datetime(2026, 12, 1, 10, 0, tzinfo=datetime.timezone.utc))
        self.row += 1
        GoogleSheetRowMapping.objects.create(connection=self.conn, lead=lead, row_index=self.row,
                                             row_identifier=f'fssheet_0_Sheet1_row_{self.row}')
        return lead

    def test_helper(self):
        for s in ('', 'Website', 'Google Sheets', 'Google SEO', 'Google Ads'):
            self.assertTrue(source_may_be_relabelled(s), s)
        self.assertTrue(source_may_be_relabelled('FS main website', ['FS main website']))
        for s in ('Meta Ads', 'Facebook', 'Instagram', 'WhatsApp', 'Google Call', 'Call Logs', 'Whatsapp Number',
                  'Excel import', 'Walk-in', 'Walk-in QR Form', 'Manual', 'TeleCRM'):
            self.assertFalse(source_may_be_relabelled(s, ['FS main website']), s)

    def test_fix_lead_sources_keeps_first_source(self):
        meta = self.sheet_lead('Fs Meta', '9840091001', 'Meta Ads')
        wa = self.sheet_lead('Fs Wa', '9840091002', 'WhatsApp')
        call = self.sheet_lead('Fs Call', '9840091003', 'Google Call')
        generic = self.sheet_lead('Fs Sheet', '9840091004', 'Google Sheets')
        website = self.sheet_lead('Fs Web', '9840091005', 'Website')
        conn_named = self.sheet_lead('Fs Conn', '9840091006', 'FS main website')
        out = StringIO()
        call_command('fix_lead_sources', '--only', 'sheets', '--apply', stdout=out)
        got = {l.name: l.source for l in Lead.objects.filter(name__startswith='Fs ')}
        self.assertEqual(got['Fs Meta'], 'Meta Ads')
        self.assertEqual(got['Fs Wa'], 'WhatsApp')
        self.assertEqual(got['Fs Call'], 'Google Call')
        self.assertEqual(got['Fs Sheet'], 'Google SEO')
        self.assertEqual(got['Fs Web'], 'Google SEO')
        self.assertEqual(got['Fs Conn'], 'Google SEO')
        self.assertIn('first source from another channel (kept): 3', out.getvalue())
        self.assertEqual(Lead.objects.get(pk=meta.pk).source_detail, '')

    def test_channel_fix_keeps_first_source_and_channel(self):
        meta_ch = Channel.objects.get_or_create(name='Meta', defaults={'status': 'Active'})[0]
        ads = Channel.objects.get_or_create(name='Google Ads', defaults={'status': 'Active'})[0]
        meta = self.sheet_lead('Fc Meta', '9840092001', 'Meta Ads', channel=meta_ch)
        ig = self.sheet_lead('Fc Ig', '9840092002', 'Instagram', channel=meta_ch)
        seo = self.sheet_lead('Fc Seo', '9840092003', 'Google SEO', channel=ads)
        call_command('fix_lead_sources', '--only', 'channels', '--apply', stdout=StringIO())
        self.assertEqual((Lead.objects.get(pk=meta.pk).source, Lead.objects.get(pk=meta.pk).channel_id), ('Meta Ads', meta_ch.pk))
        self.assertEqual((Lead.objects.get(pk=ig.pk).source, Lead.objects.get(pk=ig.pk).channel_id), ('Instagram', meta_ch.pk))
        self.assertEqual(Lead.objects.get(pk=seo.pk).channel.name, 'Google SEO')

    def test_cleanup_keeps_first_source_and_repeat_enquiry_has_website_detail(self):
        # not a duplicate: a Facebook lead mapped to the sheet keeps Facebook; a connection-named one is relabelled
        fb = self.sheet_lead('Cl Fb', '9840093001', 'Facebook')
        named = self.sheet_lead('Cl Named', '9840093002', 'FS main website',
                                cf={'sheet_channel': 'Ads', 'sheet_form': 'Home popup'})
        # duplicate of an older Meta lead: merged, original keeps Meta Ads, repeat enquiry = website + detail
        original = Lead.objects.create(name='Cl Original', phone='9840093003', source='Meta Ads', branch=self.branch)
        # As the bulk import stores it ("+91" form), so the sheet duplicate can exist next to it.
        Lead.objects.filter(pk=original.pk).update(created_at=datetime.datetime(2026, 10, 1, tzinfo=datetime.timezone.utc),
                                                   phone='+919840093003', normalized_phone='+919840093003')
        dup = self.sheet_lead('Cl Dup', '9840093003.0', 'FS main website',
                              cf={'sheet_channel': 'SEO', 'sheet_form': 'Course page enroll'})
        out = StringIO()
        call_command('cleanup_sheet_duplicates', '--connection', str(self.conn.pk), '--since', self.SINCE,
                     '--apply', stdout=out)
        self.assertIn('not a duplicate: first source from another channel (kept): 1', out.getvalue())
        self.assertEqual(Lead.objects.get(pk=fb.pk).source, 'Facebook')
        self.assertEqual(Lead.objects.get(pk=named.pk).source, 'Google Ads')
        self.assertTrue(Lead.all_objects.get(pk=dup.pk).is_deleted)
        self.assertFalse(Lead.objects.filter(pk=dup.pk).exists())                       # hidden now
        self.assertEqual(Lead.objects.get(pk=original.pk).source, 'Meta Ads')
        enq = LeadEnquiry.objects.get(lead=original, provider_event_id=f'sheet_dup_cleanup:{dup.pk}')
        self.assertEqual(enq.source_detail, 'Course page enroll')
        self.assertFalse(enq.is_new_lead)
        from leads.models_enquiry import enquiry_source_for
        self.assertEqual(enq.source, enquiry_source_for('Google SEO'))


class DeletedLeadsPageTests(TestCase):
    """reports/deleted/: admin-only list + Restore (POST); restore endpoint admin/superadmin only."""

    def setUp(self):
        self.admin = User.objects.create_user(username='dl_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.sh = User.objects.create_user(username='dl_sh', password='x', role=UserRole.SALES_HEAD)
        self.tc = User.objects.create_user(username='dl_tc', password='x', role=UserRole.TELECALLER)
        self.lead = Lead.objects.create(name='Gone Zq Lead', phone='9840094001', source='Google Sheets')
        Lead.objects.filter(pk=self.lead.pk).update(
            is_deleted=True, deleted_at=timezone.now(),
            custom_fields={'sheet_duplicate_cleanup': {'reason': 'Duplicate of lead #7 created by Google Sheet connection #1'}})
        Lead.objects.create(name='Alive Zq Lead', phone='9840094002', source='Website')

    def test_admin_sees_list_with_reason_and_restore_button(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('reports_deleted'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Gone Zq Lead')
        self.assertContains(resp, '9840094001')
        self.assertContains(resp, 'Google Sheets')
        self.assertContains(resp, 'Duplicate of lead #7 created by Google Sheet connection #1')
        self.assertContains(resp, f'data-testid="restore-lead-{self.lead.pk}"')
        self.assertContains(resp, 'method="post"')
        self.assertNotContains(resp, 'Alive Zq Lead')

    def test_non_admins_cannot_open_the_page(self):
        for user in (self.sh, self.tc):
            self.client.force_login(user)
            resp = self.client.get(reverse('reports_deleted'))
            self.assertNotEqual(resp.status_code, 200, user.username)
            self.assertNotIn(b'Gone Zq Lead', resp.content)

    def test_restore_admin_only(self):
        url = reverse('reports_restore_lead', args=[self.lead.pk])
        for user in (self.sh, self.tc):
            self.client.force_login(user)
            self.assertEqual(self.client.post(url).status_code, 403, user.username)
            self.assertTrue(Lead.all_objects.get(pk=self.lead.pk).is_deleted)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 405)                          # POST only
        resp = self.client.post(url)                                                     # page form POST
        self.assertRedirects(resp, reverse('reports_deleted'), fetch_redirect_response=False)
        self.assertTrue(Lead.objects.filter(pk=self.lead.pk).exists())

    def test_restore_json_and_superadmin(self):
        sup = User.objects.create_user(username='dl_super', password='x', role=UserRole.SUPERADMIN)
        self.client.force_login(sup)
        resp = self.client.post(reverse('reports_restore_lead', args=[self.lead.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['status'], 'success')

    def test_restore_refused_when_number_now_belongs_to_another_lead(self):
        Lead.all_objects.filter(pk=self.lead.pk).update(normalized_phone=None)           # released by intake
        Lead.objects.create(name='New Owner Zq', phone='9840094001', source='Website')
        self.client.force_login(self.admin)
        resp = self.client.post(reverse('reports_restore_lead', args=[self.lead.pk]), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(resp.status_code, 409)
        self.assertIn('now belongs to another lead', resp.json()['message'])
        self.assertTrue(Lead.all_objects.get(pk=self.lead.pk).is_deleted)
