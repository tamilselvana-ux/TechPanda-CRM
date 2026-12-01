from __future__ import annotations

"""
fix/lead-sources-master:
1. A Google Sheet row's own Channel column wins over the connection's default channel (SEO -> Google SEO,
   Ads -> Google Ads, Instagram utm rules as before); the default only for a blank row. fix_lead_sources
   --fix-channels corrects existing sheet leads (dry run by default).
2. Google SEO / Google Ads / Google Call are sources of their own (normaliser, filters, lead form, reports).
3. Lead Allocation Setup source tabs = active channels of Master Setup -> Channels; a deactivated or deleted
   channel disappears and its rows are switched off with an audit row (never deleted).
"""

from io import StringIO

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from accounts.models import User, UserRole
from branches.models import Branch
from lead_channels.models import Channel
from leads.allocation_rules import CENTRAL_BRANCH_NAME
from leads.assignment import assign_new_lead
from leads.models import (
    GoogleSheetConnection, Lead, LeadAllocationConfigAudit, TelecallerLeadSetup, normalize_lead_source,
)
from leads.sources import sheet_row_source_channel, sheet_website_source

AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


def ch(name):
    return Channel.objects.get_or_create(name=name, defaults={'status': 'Active'})[0]


class RowChannelRuleTests(SimpleTestCase):
    def rule(self, cell, form='', default='Google Ads', other=''):
        return sheet_row_source_channel(row_channel=cell, other_channel=other,
                                        website=sheet_website_source(cell, form, 'Website leads'),
                                        default_channel_name=default)

    def test_row_channel_wins_over_default(self):
        self.assertEqual(self.rule('SEO', 'Home enroll')[::2], ('Google SEO', 'Google SEO'))
        self.assertEqual(self.rule('Ads', 'Home popup')[::2], ('Google Ads', 'Google Ads'))
        self.assertEqual(self.rule('seo', '', default='Google Sheets')[::2], ('Google SEO', 'Google SEO'))

    def test_instagram_rules_as_before(self):
        self.assertEqual(self.rule('Ads', 'popup | ig / paid / spring')[::2], ('Meta Ads', 'Meta Ads'))
        self.assertEqual(self.rule('', 'bio link | ig / social')[::2], ('Instagram', 'Instagram'))

    def test_blank_row_uses_connection_default(self):
        src, _d, channel, how = self.rule('', 'Course Page modal', default='Google Ads')
        self.assertEqual((src, channel, how), ('Google Ads', 'Google Ads', 'default'))
        src, _d, channel, how = self.rule('', 'Course Page modal', default='Google Sheets')
        self.assertEqual((src, channel, how), ('Website', 'Google Sheets', 'default'))

    def test_non_website_sheet_keeps_old_lookup(self):
        out = sheet_row_source_channel(row_channel='', other_channel='Facebook', website=None,
                                       default_channel_name='Google Sheets')
        self.assertEqual(out, ('Google Sheets', '', 'Facebook', 'lookup'))
        self.assertEqual(sheet_row_source_channel(website=None, default_channel_name='Walk-in')[2:], ('Walk-in', 'default'))


class SheetSyncChannelTests(TestCase):
    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name='TN Master', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='lsm_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        # prod connection #1: default channel "Google Ads"
        self.conn = GoogleSheetConnection.objects.create(
            name='Website Leads', spreadsheet_url='https://docs.google.com/spreadsheets/d/lsmSheet/edit#gid=0',
            spreadsheet_id='lsmSheet', gid='0', worksheet_name='Sheet1', branch=self.branch,
            channel=ch('Google Ads'), created_by=self.admin)
        self.headers = ['Name', 'Email', 'Mobile', 'Timestamp', 'Source', 'Channel']

    def row(self, idx, name, phone, form, channel):
        return {'_row_index': idx, 'Name': name, 'Email': '', 'Mobile': phone, 'Timestamp': '',
                'Source': form, 'Channel': channel}

    def test_seo_row_gets_google_seo_source_and_channel(self):
        from services.google_sheets_sync_service import sync_connection
        res = sync_connection(self.conn, triggered_by=self.admin, headers=self.headers, rows=[
            self.row(2, 'Seo Row', '9840081001', 'Home enroll', 'SEO'),
            self.row(3, 'Ads Row', '9840081002', 'Home popup', 'Ads'),
            self.row(4, 'Blank Row', '9840081003', 'Course Page modal', ''),
            self.row(5, 'Ig Row', '9840081004', 'popup | ig / social', ''),
        ])
        self.assertTrue(res.get('success'), res)
        got = {l.name: (l.source, l.channel.name if l.channel else None)
               for l in Lead.objects.filter(phone__startswith='98400810')}
        self.assertEqual(got['Seo Row'], ('Google SEO', 'Google SEO'))      # was channel "Google Ads"
        self.assertEqual(got['Ads Row'], ('Google Ads', 'Google Ads'))
        self.assertEqual(got['Blank Row'], ('Google Ads', 'Google Ads'))    # blank row -> connection default
        self.assertEqual(got['Ig Row'], ('Instagram', 'Instagram'))
        self.assertEqual(Lead.objects.get(name='Seo Row').custom_fields.get('sheet_channel'), 'SEO')

    def test_fix_lead_sources_fix_channels_dry_run_then_apply(self):
        ads = ch('Google Ads')
        bad = Lead.objects.create(name='Old Seo Lead', phone='9840081011', source='Google SEO', channel=ads,
                                  custom_fields={'sheet_channel': 'SEO', 'sheet_form': 'Home enroll'})
        sheet = Lead.objects.create(name='Old Sheet Lead', phone='9840081012', source='Google Sheets', channel=ads,
                                    custom_fields={'sheet_channel': 'SEO'})
        manual = Lead.objects.create(name='Hand Edited', phone='9840081013', source='Referral', channel=ads,
                                     custom_fields={'sheet_channel': 'SEO'})
        blank = Lead.objects.create(name='Blank Cell', phone='9840081014', source='Google Ads', channel=ads,
                                    custom_fields={'sheet_channel': ''})
        ok = Lead.objects.create(name='Already Ok', phone='9840081015', source='Google Ads', channel=ads,
                                 custom_fields={'sheet_channel': 'Ads'})

        out = StringIO()
        call_command('fix_lead_sources', '--only', 'channels', stdout=out)
        text = out.getvalue()
        self.assertIn('DRY RUN', text)
        self.assertIn("'Google SEO / Google Ads' -> 'Google SEO / Google SEO'", text)
        self.assertIn("'Google Sheets / Google Ads' -> 'Google SEO / Google SEO'", text)
        self.assertIn('e.g. #%d' % bad.pk, text)
        self.assertEqual(Lead.objects.get(pk=bad.pk).channel_id, ads.pk)          # dry run wrote nothing

        call_command('fix_lead_sources', '--only', 'channels', '--apply', stdout=StringIO())
        seo = Channel.objects.get(name='Google SEO')
        self.assertEqual((Lead.objects.get(pk=bad.pk).source, Lead.objects.get(pk=bad.pk).channel_id), ('Google SEO', seo.pk))
        self.assertEqual((Lead.objects.get(pk=sheet.pk).source, Lead.objects.get(pk=sheet.pk).channel_id), ('Google SEO', seo.pk))
        self.assertEqual((Lead.objects.get(pk=manual.pk).source, Lead.objects.get(pk=manual.pk).channel_id), ('Referral', ads.pk))
        self.assertEqual(Lead.objects.get(pk=blank.pk).channel_id, ads.pk)
        self.assertEqual(Lead.objects.get(pk=ok.pk).channel_id, ads.pk)

    def test_fix_channels_flag_with_default_parts(self):
        out = StringIO()
        call_command('fix_lead_sources', '--only', 'none', '--fix-channels', stdout=out)
        self.assertIn('channel from the row Channel cell', out.getvalue())


class GoogleSourcesTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='lsm_src_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.client.force_login(self.admin)

    def test_google_channels_exist_and_normaliser_keeps_them(self):
        for name in ('Google SEO', 'Google Ads', 'Google Call'):
            self.assertTrue(Channel.objects.filter(name=name, status='Active').exists(), name)
        self.assertEqual(normalize_lead_source('Google SEO'), 'Google SEO')
        self.assertEqual(normalize_lead_source('seo'), 'Google SEO')
        self.assertEqual(normalize_lead_source('Google Ads'), 'Google Ads')
        self.assertEqual(normalize_lead_source('Google Call'), 'Google Call')
        self.assertEqual(normalize_lead_source('Website'), 'Website')

    def test_all_leads_source_filter_lists_google_sources(self):
        resp = self.client.get(reverse('admin_leads_list'))
        self.assertEqual(resp.status_code, 200)
        for name in ('Google SEO', 'Google Ads', 'Google Call'):
            self.assertIn(name, resp.context['available_sources'])
        Lead.objects.create(name='Seo Person Zq', phone='9840081021', source='Google SEO')
        Lead.objects.create(name='Ads Person Zq', phone='9840081022', source='Google Ads')
        resp = self.client.get(reverse('admin_leads_list'), {'source': 'Google SEO'})
        names = [l.name for l in resp.context['page_obj']]
        self.assertIn('Seo Person Zq', names)
        self.assertNotIn('Ads Person Zq', names)

    def test_manager_list_source_dropdown_and_filter(self):
        branch = Branch.objects.create(name='LSM Mgr Branch', status='Active')
        sh = User.objects.create_user(username='lsm_sh', password='x', role=UserRole.SALES_HEAD, branch=branch)
        from branches.models import SalesHeadBranchAccess
        SalesHeadBranchAccess.objects.create(sales_head=sh, branch=branch)
        Lead.objects.create(name='Mgr Seo Zq', phone='9840081031', source='Google SEO', branch=branch)
        Lead.objects.create(name='Mgr Call Zq', phone='9840081032', source='Google Call', branch=branch)
        self.client.force_login(sh)
        resp = self.client.get(reverse('manager_leads_list'), {'source': 'Google SEO'})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '<option value="Google Call"')
        names = [l.name for l in resp.context['page_obj']]
        self.assertIn('Mgr Seo Zq', names)
        self.assertNotIn('Mgr Call Zq', names)

    def test_lead_form_sets_source_from_channel(self):
        from leads.forms import TelecallerLeadCreateForm
        form = TelecallerLeadCreateForm(data={'name': 'Form Seo', 'phone': '9840081041', 'email': 'f@example.com',
                                              'channel': ch('Google SEO').pk, 'category': ''})
        self.assertTrue(form.is_valid(), form.errors)
        lead = form.save()
        self.assertEqual((lead.source, lead.channel.name), ('Google SEO', 'Google SEO'))

    def test_reports_classify_by_source_first(self):
        from reports.services.legacy import map_lead_to_canonical_channel, resolve_canonical_channel_q
        self.assertEqual(map_lead_to_canonical_channel('Google Ads', 'Google SEO'), 'Website (Google SEO)')
        self.assertEqual(map_lead_to_canonical_channel('Google Ads', 'Google Call'), 'Google Calls')
        self.assertEqual(map_lead_to_canonical_channel('Google Ads', 'Google Ads'), 'Website (Google Ad)')
        ads = ch('Google Ads')
        seo_lead = Lead.objects.create(name='Rep Seo', phone='9840081051', source='Google SEO', channel=ads)
        self.assertFalse(Lead.objects.filter(resolve_canonical_channel_q('Website (Google Ad)'), pk=seo_lead.pk).exists())
        self.assertTrue(Lead.objects.filter(resolve_canonical_channel_q('Website (Google SEO)'), pk=seo_lead.pk).exists())


class SetupTabsFromChannelsTests(TestCase):
    def setUp(self):
        self.central, _ = Branch.objects.get_or_create(name=CENTRAL_BRANCH_NAME, defaults={'status': 'Active'})
        self.branch = Branch.objects.create(name='LSM Tab Branch', status='Active')
        self.admin = User.objects.create_user(username='lsm_tab_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.a = User.objects.create_user(username='lsm_a', password='x', role=UserRole.TELECALLER)
        self.b = User.objects.create_user(username='lsm_b', password='x', role=UserRole.TELECALLER)
        self.client.force_login(self.admin)

    def page(self, **params):
        return self.client.get(reverse('admin_lead_setup'), {'branch_id': self.central.pk, **params})

    def tab_labels(self, resp):
        return [t['label'] for t in resp.context['selected_branch_data']['source_tabs']]

    def save(self, source, pcts, branch=None, **extra):
        branch = branch or self.central
        data = {'action': 'save_branch_allocation', 'branch_id': branch.pk, 'source': source,
                'active_telecallers': [u.pk for u in pcts]}
        data.update({f'percentage_{u.pk}': p for u, p in pcts.items()})
        data.update(extra)
        return self.client.post(reverse('admin_lead_setup'), data, **AJAX)

    def test_tabs_are_all_sources_then_active_channels(self):
        ch('Referral Partners')
        Channel.objects.create(name='Old Inactive Channel', status='Inactive')
        labels = self.tab_labels(self.page())
        self.assertEqual(labels[0], 'All sources')
        expected = list(Channel.objects.filter(status='Active').order_by('name').values_list('name', flat=True))
        self.assertEqual(labels[1:], expected)
        for name in ('Google SEO', 'Google Ads', 'Google Call', 'Referral Partners'):
            self.assertIn(name, labels)
        self.assertNotIn('Old Inactive Channel', labels)

    def test_save_refuses_unknown_or_inactive_channel(self):
        Channel.objects.create(name='Gone Channel', status='Inactive')
        r = self.save('Gone Channel', {self.a: 100})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(TelecallerLeadSetup.objects.filter(source='Gone Channel').exists())
        self.assertEqual(self.save('Google SEO', {self.a: 100}).status_code, 200)

    def test_google_seo_rule_takes_seo_leads(self):
        self.assertEqual(self.save('', {self.a: 100}).status_code, 200)
        self.assertEqual(self.save('Google SEO', {self.b: 100}).status_code, 200)
        seo = Lead.objects.create(name='Eng Seo', phone='9840081061', source='Google SEO', branch=self.branch)
        web = Lead.objects.create(name='Eng Web', phone='9840081062', source='Website', branch=self.branch)
        self.assertTrue(assign_new_lead(seo))
        self.assertTrue(assign_new_lead(web))
        self.assertEqual(Lead.objects.get(pk=seo.pk).assigned_telecaller, self.b)
        self.assertEqual(Lead.objects.get(pk=web.pk).assigned_telecaller, self.a)

    def _rows(self, source):
        return TelecallerLeadSetup.objects.filter(source=source)

    def test_deactivated_channel_disappears_and_rows_switched_off_with_audit(self):
        promo = ch('Promo Calls')
        self.assertEqual(self.save('Promo Calls', {self.a: 50, self.b: 50}).status_code, 200)
        TelecallerLeadSetup.objects.create(telecaller=self.a, branch=self.branch, source='Promo Calls', assignment_percentage=100)
        audits = LeadAllocationConfigAudit.objects.count()
        promo.status = 'Inactive'
        promo.save()
        self.assertEqual(self._rows('Promo Calls').count(), 3)                    # never deleted
        self.assertFalse(self._rows('Promo Calls').filter(is_active=True).exists())
        self.assertEqual(LeadAllocationConfigAudit.objects.count(), audits + 2)    # one per (branch, source) group
        self.assertIn("Channel 'Promo Calls' deactivated", LeadAllocationConfigAudit.objects.latest('id').notes)
        self.assertNotIn('Promo Calls', self.tab_labels(self.page()))
        # a lead with that source now falls to the general rule / Pending, never to the old rule
        self.save('', {self.b: 100})
        lead = Lead.objects.create(name='Promo Lead', phone='9840081071', source='Promo Calls', branch=self.branch)
        self.assertTrue(assign_new_lead(lead))
        self.assertEqual(Lead.objects.get(pk=lead.pk).assigned_telecaller, self.b)

    def test_deleted_channel_rows_switched_off_not_deleted(self):
        promo = ch('Promo Delete')
        self.assertEqual(self.save('Promo Delete', {self.a: 100}).status_code, 200)
        fk_row = TelecallerLeadSetup.objects.create(telecaller=self.b, branch=self.branch, source='Promo Delete',
                                                    channel=promo, assignment_percentage=100)
        r = self.client.post(reverse('admin_channel_delete', args=[promo.pk]))
        self.assertIn(r.status_code, (302, 200))
        self.assertFalse(Channel.objects.filter(pk=promo.pk).exists())
        rows = self._rows('Promo Delete')
        self.assertEqual(rows.count(), 2)
        self.assertFalse(rows.filter(is_active=True).exists())
        self.assertIsNone(TelecallerLeadSetup.objects.get(pk=fk_row.pk).channel_id)
        self.assertTrue(LeadAllocationConfigAudit.objects.filter(notes__contains="Channel 'Promo Delete' deleted").exists())

    def test_renamed_channel_rules_follow(self):
        promo = ch('Promo Rename')
        self.assertEqual(self.save('Promo Rename', {self.a: 100}).status_code, 200)
        promo.name = 'Promo Renamed'
        promo.save()
        self.assertTrue(self._rows('Promo Renamed').filter(is_active=True).exists())
        self.assertFalse(self._rows('Promo Rename').exists())
        self.assertIn('Promo Renamed', self.tab_labels(self.page()))


class NoChannelReseedTests(TestCase):
    """(a) The Offline Leads page lists channels read-only; migration 0042 is the only seeding."""

    def test_offline_leads_page_does_not_recreate_deleted_or_deactivated_channels(self):
        admin = User.objects.create_user(username='lsm_off_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        self.client.force_login(admin)
        Channel.objects.filter(name__in=['Google SEO', 'Referral', 'Phone']).delete()
        Channel.objects.update_or_create(name='Google Call', defaults={'status': 'Inactive'})
        before = set(Channel.objects.values_list('name', 'status'))
        resp = self.client.get(reverse('admin_offline_leads'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(set(Channel.objects.values_list('name', 'status')), before)
        listed = [c.name for c in resp.context['channels']]
        for name in ('Google SEO', 'Referral', 'Phone', 'Google Call'):
            self.assertNotIn(name, listed)


class EditModalKeepsTelecallerBranchlessTests(TestCase):
    """(b) Saving a rule in the Edit modal never gives the telecaller a branch."""

    def test_save_assignment_keeps_telecaller_branchless(self):
        branch = Branch.objects.create(name='LSM Modal Branch', status='Active')
        admin = User.objects.create_user(username='lsm_modal_admin', password='x', role=UserRole.ADMIN, is_staff=True)
        tc = User.objects.create_user(username='lsm_modal_tc', password='x', role=UserRole.TELECALLER)
        self.client.force_login(admin)
        r = self.client.post(reverse('admin_lead_setup'), {
            'action': 'save_assignment', 'branch_id': branch.pk, 'telecaller_id': tc.pk,
            'sources': ['__all__'], 'assignment_percentage': '100', 'is_active': '1'}, **AJAX)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(TelecallerLeadSetup.objects.filter(telecaller=tc, branch=branch, source='', is_active=True).exists())
        tc.refresh_from_db()
        self.assertIsNone(tc.branch_id)
