from __future__ import annotations

"""Telecaller Lead role (feat/team-lead-role): every CAN works, every CANNOT is 403 (views + APIs), team scope."""

from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallHistory
from drive.models import CallRecording
from followups.models import FollowUp, FollowUpStatus
from leads.models import Lead, LeadAssignmentHistory, LeadSetupConfig, LeadStatus, LeadStatusHistory, TelecallerLeadSetup


class TeamLeadBase(TestCase):
    def setUp(self):
        cache.clear()
        self.central, _ = Branch.objects.get_or_create(name='Centralized (All Branches)')
        self.b1 = Branch.objects.create(name='TL Branch One')
        self.b2 = Branch.objects.create(name='TL Branch Two')
        self.admin = User.objects.create_user(username='tl_admin', password='x', role=UserRole.ADMIN,
                                              is_staff=True, is_superuser=True)
        mk = lambda u, b: User.objects.create_user(username=u, password='x', role=UserRole.TELECALLER, branch=b,
                                                   first_name=u.upper(), is_on_duty=True)
        self.tc1, self.tc2, self.tc3 = mk('tl_tc1', self.b1), mk('tl_tc2', self.b2), mk('tl_tc3', self.b1)
        self.counselor = User.objects.create_user(username='tl_coun', password='x', role=UserRole.COUNSELOR, branch=self.b1)
        self.tl = User.objects.create_user(username='tl_lead', password='x', role=UserRole.TELECALLER_LEAD)
        self.tl.team_telecallers.set([self.tc1, self.tc2])
        now = timezone.now()
        mkl = lambda n, p, **kw: Lead.objects.create(name=n, phone=p, **kw)
        self.l1 = mkl('Team One', '9840800001', branch=self.b1, assigned_telecaller=self.tc1, assigned_at=now - timedelta(hours=1))
        self.l2 = mkl('Team Two', '9840800002', branch=self.b2, assigned_telecaller=self.tc2, assigned_at=now - timedelta(hours=2))
        self.l3 = mkl('Other Team', '9840800003', branch=self.b1, assigned_telecaller=self.tc3, assigned_at=now)
        self.l4 = mkl('Nobody', '9840800004', branch=self.b2)
        self.l5 = mkl('Counselor Owned', '9840800005', branch=self.b1, assigned_counselor=self.counselor)
        self.client.force_login(self.tl)

    def tearDown(self):
        cache.clear()

    def ids_on(self, resp):
        return {ld.pk for ld in resp.context['page_obj'].object_list}


class TeamLeadCanTests(TeamLeadBase):
    def test_login_lands_on_team_dashboard(self):
        self.client.logout()
        resp = self.client.post(reverse('login'), {'username': 'tl_lead', 'password': 'x'}, follow=True)
        self.assertEqual(resp.resolver_match.url_name, 'team_lead_dashboard')
        self.assertContains(resp, 'data-testid="tl-sidebar"')

    def test_sees_team_and_unassigned_leads_only(self):
        resp = self.client.get(reverse('team_lead_leads'))
        self.assertEqual(self.ids_on(resp), {self.l1.pk, self.l2.pk, self.l4.pk})
        self.assertEqual(self.client.get(reverse('team_lead_leads'), {'tc': self.tc3.pk}).status_code, 403)
        for lead, code in ((self.l1, 200), (self.l2, 200), (self.l4, 200), (self.l3, 403), (self.l5, 403)):
            with self.subTest(lead=lead.name):
                self.assertEqual(self.client.get(reverse('team_lead_lead_detail', args=[lead.pk])).status_code, code)

    def test_empty_team_means_all_telecallers(self):
        self.tl.team_telecallers.clear()
        resp = self.client.get(reverse('team_lead_leads'))
        self.assertEqual(self.ids_on(resp), {self.l1.pk, self.l2.pk, self.l3.pk, self.l4.pk})

    def test_dashboard_metrics_and_drilldown(self):
        CallHistory.objects.create(lead=self.l2, caller=self.tc2, telecaller=self.tc2, duration=95,
                                   call_status='Completed', call_started_at=self.l2.assigned_at + timedelta(minutes=5))
        CallHistory.objects.create(lead=self.l2, caller=self.tc2, telecaller=self.tc2, duration=0,
                                   call_status='No Answer', call_started_at=timezone.now())
        today = timezone.localdate()
        FollowUp.objects.create(lead=self.l1, telecaller=self.tc1, follow_up_date=today, status=FollowUpStatus.PENDING)
        FollowUp.objects.create(lead=self.l1, telecaller=self.tc1, follow_up_date=today - timedelta(days=2),
                                status=FollowUpStatus.PENDING)
        LeadStatusHistory.objects.create(lead=self.l1, old_status='New', new_status=LeadStatus.INTERESTED)
        resp = self.client.get(reverse('team_lead_dashboard'))
        rows = {r['id']: r for r in resp.context['rows']}
        self.assertEqual(set(rows), {self.tc1.pk, self.tc2.pk})                    # tc3 is not in the team
        self.assertEqual((rows[self.tc1.pk]['assigned'], rows[self.tc1.pk]['not_called']), (1, 1))
        self.assertEqual((rows[self.tc2.pk]['assigned'], rows[self.tc2.pk]['not_called']), (1, 0))
        self.assertEqual((rows[self.tc2.pk]['calls'], rows[self.tc2.pk]['connected'], rows[self.tc2.pk]['talk']), (2, 1, 95))
        self.assertEqual((rows[self.tc1.pk]['due'], rows[self.tc1.pk]['overdue'], rows[self.tc1.pk]['interested']), (1, 1, 1))
        for metric, expected in (('not_called', {self.l1.pk}), ('interested', {self.l1.pk}), ('overdue', {self.l1.pk})):
            with self.subTest(metric=metric):
                r = self.client.get(reverse('team_lead_leads'), {'tc': self.tc1.pk, 'metric': metric,
                                                                 'from': today.isoformat(), 'to': today.isoformat()})
                self.assertEqual(self.ids_on(r), expected)
        r = self.client.get(reverse('team_lead_calls'), {'tc': self.tc2.pk, 'connected': '1'})
        self.assertEqual(r.context['page_obj'].paginator.count, 1)

    def test_status_note_followups(self):
        url = reverse('team_lead_lead_action', args=[self.l1.pk])
        self.client.post(url, {'action': 'status', 'status': LeadStatus.INTERESTED})
        self.l1.refresh_from_db()
        self.assertEqual(self.l1.status, LeadStatus.INTERESTED)
        self.assertTrue(LeadStatusHistory.objects.filter(lead=self.l1, new_status=LeadStatus.INTERESTED,
                                                         changed_by=self.tl).exists())
        self.client.post(url, {'action': 'note', 'note': 'Asked for fees'})
        self.l1.refresh_from_db()
        self.assertIn('Asked for fees', self.l1.notes)
        self.client.post(url, {'action': 'followup_add', 'follow_up_date': timezone.localdate().isoformat()})
        fu = FollowUp.objects.get(lead=self.l1)
        self.assertEqual((fu.telecaller, fu.status), (self.tc1, FollowUpStatus.PENDING))
        self.client.post(url, {'action': 'followup_done', 'followup_id': fu.pk})
        fu.refresh_from_db()
        self.assertEqual(fu.status, FollowUpStatus.COMPLETED)
        # Enrolled stays a counselor action
        self.assertEqual(self.client.post(url, {'action': 'status', 'status': LeadStatus.ENROLLED}).status_code, 403)
        # other team's lead
        self.assertEqual(self.client.post(reverse('team_lead_lead_action', args=[self.l3.pk]),
                                          {'action': 'note', 'note': 'x'}).status_code, 403)

    def test_bulk_reassign_writes_history(self):
        url = reverse('team_lead_reassign')
        resp = self.client.post(url, {'lead_ids': [self.l1.pk, self.l4.pk], 'telecaller_id': self.tc2.pk, 'reason': ''})
        self.assertEqual(resp.status_code, 302)
        self.l1.refresh_from_db()
        self.assertEqual(self.l1.assigned_telecaller, self.tc1)                     # no reason -> nothing moved
        self.client.post(url, {'lead_ids': [self.l1.pk, self.l4.pk], 'telecaller_id': self.tc2.pk,
                               'reason': 'tc1 on leave'})
        for ld in (self.l1, self.l4):
            ld.refresh_from_db()
            self.assertEqual((ld.assigned_telecaller, ld.assignment_status), (self.tc2, 'Assigned'))
            h = LeadAssignmentHistory.objects.filter(lead=ld).latest('created_at')
            self.assertEqual((h.to_user, h.reason, h.assigned_by, h.to_role), (self.tc2, 'tc1 on leave', self.tl, 'TELECALLER'))
        self.assertEqual(LeadAssignmentHistory.objects.get(lead=self.l1, reason='tc1 on leave').from_user, self.tc1)
        # to a telecaller outside the team / a lead outside the team
        self.assertEqual(self.client.post(url, {'lead_ids': [self.l2.pk], 'telecaller_id': self.tc3.pk,
                                                'reason': 'x'}).status_code, 302)
        self.l2.refresh_from_db()
        self.assertEqual(self.l2.assigned_telecaller, self.tc2)
        r = self.client.post(url, {'lead_ids': [self.l3.pk], 'telecaller_id': self.tc1.pk, 'reason': 'x'},
                             HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 403)
        self.l3.refresh_from_db()
        self.assertEqual(self.l3.assigned_telecaller, self.tc3)

    def test_duty_toggle_team_only(self):
        self.client.post(reverse('team_lead_duty_toggle', args=[self.tc1.pk]))
        self.tc1.refresh_from_db()
        self.assertFalse(self.tc1.is_on_duty)
        self.assertEqual(self.client.post(reverse('team_lead_duty_toggle', args=[self.tc3.pk])).status_code, 403)

    def test_allocation_setup_centralized_team_rows_only(self):
        LeadSetupConfig.objects.create()
        resp = self.client.get(reverse('admin_lead_setup'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([b.name for b in resp.context['branches']], ['Centralized (All Branches)'])
        url = reverse('admin_lead_setup')
        ok = self.client.post(url, {'action': 'save_branch_allocation', 'branch_id': self.central.pk, 'source': '',
                                    'active_telecallers': [self.tc1.pk, self.tc2.pk],
                                    f'percentage_{self.tc1.pk}': 60, f'percentage_{self.tc2.pk}': 40},
                              HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(TelecallerLeadSetup.objects.filter(branch=self.central, is_active=True).count(), 2)
        bad = self.client.post(url, {'action': 'save_branch_allocation', 'branch_id': self.central.pk, 'source': '',
                                     'active_telecallers': [self.tc1.pk, self.tc3.pk],
                                     f'percentage_{self.tc1.pk}': 50, f'percentage_{self.tc3.pk}': 50,
                                     'confirm_redistribute': '1'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(bad.status_code, 403)
        other = self.client.post(url, {'action': 'save_branch_allocation', 'branch_id': self.b1.pk, 'source': '',
                                       'active_telecallers': [self.tc1.pk], f'percentage_{self.tc1.pk}': 100},
                                 HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(other.status_code, 403)                                   # only the Centralized branch

    def test_calls_recordings_google_missed(self):
        for name in ('team_lead_calls', 'call_recordings_list', 'google_call_leads', 'missed_calls_list'):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        self.assertEqual(self.client.get(reverse('google_call_leads'), {'export': 'csv'}).status_code, 403)
        mine = CallRecording.objects.create(lead=self.l1, telecaller=self.tc1, file_name='a.m4a')
        other = CallRecording.objects.create(lead=self.l3, telecaller=self.tc3, file_name='b.m4a')
        self.assertNotEqual(self.client.get(reverse('drive_stream_recording', args=[mine.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('drive_stream_recording', args=[other.pk])).status_code, 403)
        page = self.client.get(reverse('call_recordings_list'))
        shown = {r.pk for r in page.context['page_obj'].object_list} if 'page_obj' in page.context else None
        if shown is not None:
            self.assertIn(mine.pk, shown)
            self.assertNotIn(other.pk, shown)


class TeamLeadCannotTests(TeamLeadBase):
    GET_403 = [
        ('admin_dashboard', []), ('admin_leads_list', []), ('admin_users_list', []), ('admin_user_create', []),
        ('create_user', []), ('admin_telecallers_list', []), ('admin_counselors_list', []),
        ('admin_managers_list', []), ('manager_dashboard', []), ('counselor_dashboard', []),
        ('telecaller_dashboard', []), ('admin_branches_list', []), ('admin_channels_list', []),
        ('google_call_numbers', []), ('fb_leads:fb_accounts', []), ('export_leads_csv', []),
        ('accountant_payment_verification', []), ('admin_enrolled_students', []),
        ('admin_duplicate_leads_export', []), ('fb_leads:export_facebook_leads', []),
        ('admin_calls_list', []), ('manager_leads_list', []), ('counselor_leads_list', []),
        ('admin_lead_detail', 'l1'), ('manager_lead_detail', 'l1'), ('admin_lead_edit', 'l1'),
        ('reports_export_action', []), ('admin_followups_list', []),
    ]
    POST_403 = [
        ('admin_lead_delete', 'l1'), ('api_bulk_action', []), ('api_bulk_assign_leads', []),
        ('api_update_lead_field', 'l1'), ('api_bulk_edit_execute', []), ('admin_user_delete', 'tc1'),
        ('admin_user_toggle_status', 'tc1'),
    ]

    def _url(self, name, arg):
        args = [] if arg == [] else [getattr(self, arg).pk]
        return reverse(name, args=args)

    def test_forbidden_pages_and_apis_are_403(self):
        for name, arg in self.GET_403:
            with self.subTest(get=name):
                self.assertEqual(self.client.get(self._url(name, arg)).status_code, 403)
        for name, arg in self.POST_403:
            with self.subTest(post=name):
                self.assertEqual(self.client.post(self._url(name, arg)).status_code, 403)
        self.assertTrue(Lead.objects.filter(pk=self.l1.pk).exists())

    def test_api_403_is_json(self):
        resp = self.client.post(reverse('api_bulk_action'), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual((resp.status_code, resp.json()['success']), (403, False))

    def test_sidebar_shows_only_allowed_pages(self):
        html = self.client.get(reverse('team_lead_dashboard')).content.decode()
        for name in ('team_lead_dashboard', 'team_lead_leads', 'team_lead_calls', 'call_recordings_list',
                     'google_call_leads', 'missed_calls_list', 'admin_lead_setup'):
            self.assertIn(f'href="{reverse(name)}"', html)
        for name in ('admin_users_list', 'admin_leads_list', 'export_leads_csv', 'google_call_numbers',
                     'accountant_payment_verification', 'admin_counselors_list', 'manager_dashboard'):
            self.assertNotIn(f'href="{reverse(name)}"', html)

    def test_other_roles_cannot_open_team_lead_pages(self):
        self.client.force_login(self.tc1)
        self.assertEqual(self.client.get(reverse('team_lead_dashboard')).status_code, 403)


class TeamLeadUserFormTests(TestCase):
    def test_admin_creates_team_lead_with_team(self):
        admin = User.objects.create_user(username='f_admin', password='x', role=UserRole.ADMIN, is_staff=True,
                                         is_superuser=True)
        tc = User.objects.create_user(username='f_tc', password='x', role=UserRole.TELECALLER)
        self.client.force_login(admin)
        resp = self.client.get(reverse('admin_user_create'))
        self.assertContains(resp, 'TELECALLER_LEAD')
        self.assertContains(resp, 'data-testid="group-team"')
        self.client.post(reverse('admin_user_create'), {
            'first_name': 'Team', 'last_name': 'Lead', 'email': 'tl@example.com', 'phone': '', 'role': 'TELECALLER_LEAD',
            'team_telecallers': [tc.pk], 'is_active': 'on'})
        tl = User.objects.get(email='tl@example.com')
        self.assertEqual((tl.role, list(tl.team_telecallers.all())), ('TELECALLER_LEAD', [tc]))
