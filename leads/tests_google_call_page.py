from __future__ import annotations

"""
Google Call Leads page: ONE ROW PER CALL (no grouping, no lead IDs), caller name opens the Lead 360 drawer,
KPIs match the DB, branch pills add up to All, date chips, Google-number dropdown, CSV export (same columns,
no lead ID), permissions unchanged, flat query count, name clean-up, call details from CallEvent
(call type / duration / answered by / recording). Only calls on an ACTIVE GoogleCallNumber are listed and
the branch comes from the number (no "No branch" pill).
"""

import csv
import datetime
import io

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from calls.models import CallDevice, CallEvent, GoogleCallNumber
from leads.models import Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry
from leads.views_google_call import clean_caller_name

URL = 'google_call_leads'


class GoogleCallPageBase(TestCase):
    def setUp(self):
        self.tn, _ = Branch.objects.get_or_create(name='T. Nagar', defaults={'status': 'Active'})
        self.vel, _ = Branch.objects.get_or_create(name='Velachery', defaults={'status': 'Active'})
        self.admin = User.objects.create_user(username='gcp_admin', password='x', role=UserRole.ADMIN)
        self.now = timezone.now()
        self.n = 0
        GoogleCallNumber.objects.all().delete()                                     # seeded by migration 0019
        self.num_tn1 = GoogleCallNumber.objects.create(number='9884678282', branch=self.tn, label='TN primary')
        self.num_tn2 = GoogleCallNumber.objects.create(number='8925875467', branch=self.tn)
        self.num_vel = GoogleCallNumber.objects.create(number='9884678383', branch=self.vel)

    def lead(self, name='Caller', branch=None, **kw):
        self.n += 1
        return Lead.objects.create(name=name, phone=f'98401{self.n:05d}', source='Google Call', branch=branch, **kw)

    def call(self, lead, when=None, number='', branch=None, new=False, pid=None):
        # Calls as Call Sync v1.3+ sends them (receiving_number = the Google number): the page lists only these
        # verified calls by default (feat/lead-routing-rules).
        self.n += 1
        digits = ''.join(ch for ch in number if ch.isdigit())[-10:]
        return LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=when or self.now,
                                          google_call_number=number, branch=branch, is_new_lead=new,
                                          provider_event_id=pid or f'gcp-{self.n}',
                                          payload={'receiving_number': digits})

    def get(self, **params):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse(URL), params)
        self.assertEqual(resp.status_code, 200)
        return resp


class KpiPillsGroupingTests(GoogleCallPageBase):
    def setUp(self):
        super().setUp()
        a = self.lead('Asha', self.tn)
        b = self.lead('Bala', self.vel)
        c = self.lead('GOOGLE/')                              # junk name, no branch
        self.call(a, self.now, '+91 98846 78282', self.tn, new=True)
        self.call(a, self.now - datetime.timedelta(hours=2), '+91 98846 78282', self.tn)
        self.call(a, self.now - datetime.timedelta(days=3), '+91 89258 75467', self.tn)
        self.call(b, self.now - datetime.timedelta(days=1), '+91 98846 78383', self.vel, new=True)
        self.call(c, self.now - datetime.timedelta(days=40), '9884678383', new=True)       # 10-digit form, no branch
        # Not Google calls: no number, a number not in the list, an inactive number.
        x = self.lead('Not Google')
        self.call(x, self.now, '', self.tn, new=True)
        self.call(x, self.now, '+91 99999 00000', self.tn)
        GoogleCallNumber.objects.create(number='9000011111', branch=self.vel, is_active=False)
        self.call(x, self.now, '+91 90000 11111', self.vel)
        self.a, self.b, self.c, self.x = a, b, c, x

    def google_qs(self):
        return LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL).exclude(lead=self.x)

    def test_kpis_match_db(self):
        resp = self.get()
        qs = self.google_qs()
        k = resp.context['kpi']
        self.assertEqual(k['total'], qs.count())
        self.assertEqual(k['unique'], qs.values('lead').distinct().count())
        self.assertEqual((k['new'], k['repeat']), (qs.filter(is_new_lead=True).count(), qs.filter(is_new_lead=False).count()))
        today0 = timezone.make_aware(datetime.datetime.combine(timezone.localdate(), datetime.time.min))
        self.assertEqual(k['today'], qs.filter(occurred_at__gte=today0).count())
        self.assertContains(resp, 'data-testid="kpi-total">5<')
        self.assertContains(resp, 'data-testid="kpi-new-repeat">3 <small>new</small> &middot; 2 <small>repeat</small>')

    def test_pills_add_up_to_all_and_hide_empty(self):
        resp = self.get()
        ctx = resp.context
        self.assertEqual(sum(p['count'] for p in ctx['pills']), ctx['total'])
        keys = [p['key'] for p in ctx['pills']]
        self.assertEqual(keys, [str(self.tn.pk), str(self.vel.pk)])              # branches of the numbers
        self.assertTrue(all(p['count'] for p in ctx['pills']))
        self.assertNotIn('no_branch_card', ctx)
        self.assertNotContains(resp, 'No branch')
        self.assertNotContains(resp, 'data-testid="pill-none"')
        resp = self.get(gbranch=str(self.tn.pk))
        self.assertEqual(resp.context['kpi']['total'], 3)                           # KPIs follow the branch
        self.assertEqual(resp.context['total'], 5)                                  # pills do not

    def test_one_row_per_call_latest_first_no_grouping(self):
        resp = self.get()
        rows = list(resp.context['page'].object_list)
        self.assertEqual(len(rows), 5)                                              # every call, no grouping
        self.assertEqual([e.lead_id for e in rows], [self.a.pk, self.a.pk, self.b.pk, self.a.pk, self.c.pk])
        times = [e.occurred_at for e in rows]
        self.assertEqual(times, sorted(times, reverse=True))
        self.assertEqual(rows[-1].caller_display, self.c.phone)                    # junk name -> phone
        self.assertNotContains(resp, 'Group by caller')
        self.assertNotContains(resp, 'All calls')
        self.assertNotIn('view_mode', resp.context)
        self.assertEqual(self.get(view='caller').context['page'].paginator.count, 5)   # old param ignored

    def test_only_active_numbers_and_branch_from_number(self):
        resp = self.get()
        self.assertNotIn(self.x.pk, [e.lead_id for e in resp.context['page'].object_list])
        branches = {e.lead_id: e.number_branch for e in resp.context['page'].object_list}
        self.assertEqual(branches[self.c.pk], 'Velachery')                         # enquiry had no branch
        moved = self.lead('Moved')
        self.call(moved, self.now, '+91 98846 78282', self.vel)                      # enquiry says Velachery...
        rows = {e.lead_id: e.number_branch for e in self.get().context['page'].object_list}
        self.assertEqual(rows[moved.pk], 'T. Nagar')                               # ...the number says T. Nagar
        self.num_tn2.is_active = False
        self.num_tn2.save()
        self.assertEqual(self.get().context['kpi']['total'], 5)                    # 89258 call now hidden

    def test_no_lead_column_or_ids(self):
        html = self.get().content.decode()
        self.assertNotIn('<th>Lead</th>', html)
        for ld in (self.a, self.b, self.c):
            self.assertNotIn(f'#{ld.pk}<', html)
            self.assertNotIn(f'>#{ld.pk}', html)
        for th in ('Call time', 'Caller', 'Branch', 'Google number', 'Call type', 'Duration', 'Answered by',
                   'Recording', 'Enquiry', 'Status'):
            self.assertIn(f'<th>{th}</th>', html)
        self.assertIn('<th class="gc-owner">Owner</th>', html)
        self.assertIn('class="gc-owner-name"', html)                               # owner name on one line

    def test_caller_name_opens_lead_360(self):
        resp = self.get()
        detail = reverse('admin_lead_detail', args=[self.a.pk])
        self.assertContains(resp, f'href="{detail}" class="gc-caller" data-open-360="{self.a.pk}"')
        self.assertContains(resp, 'id="student360Drawer"')                         # drawer is on the page
        self.assertContains(resp, f'data-copy="{self.a.phone}"')                    # phone keeps Copy

    def test_date_chips(self):
        self.assertEqual(self.get(range='today').context['kpi']['total'],
                         self.google_qs().filter(occurred_at__gte=timezone.make_aware(
                             datetime.datetime.combine(timezone.localdate(), datetime.time.min))).count())
        self.assertEqual(self.get(range='7d').context['kpi']['total'], 4)
        self.assertEqual(self.get(range='30d').context['kpi']['total'], 4)
        y = self.get(range='yesterday').context
        self.assertEqual(y['active_range'], 'yesterday')
        d = timezone.localtime(self.now - datetime.timedelta(days=40)).date().isoformat()
        c = self.get(date_from=d, date_to=d).context
        self.assertEqual((c['active_range'], c['kpi']['total']), ('custom', 1))
        empty = self.get(range='today', q='nobody-matches-this')
        self.assertContains(empty, 'No calls for this filter')

    def test_number_dropdown(self):
        resp = self.get(gbranch=str(self.tn.pk))
        self.assertContains(resp, 'data-testid="gc-number-select"')
        self.assertContains(resp, '+91 98846 78282 &middot; 2 calls')
        self.assertContains(resp, '+91 89258 75467 &middot; 1 call<')
        resp = self.get(number='9884678282')
        self.assertEqual((resp.context['gbranch'], resp.context['kpi']['total']), (str(self.tn.pk), 2))
        self.assertNotContains(self.get(), 'data-testid="gc-number-select"')       # only with a branch

    def test_new_repeat_and_status_filters(self):
        self.assertEqual(self.get(kind='new').context['kpi']['total'], 3)
        self.assertEqual(self.get(kind='repeat').context['kpi']['total'], 2)
        self.assertEqual(self.get(q='Bala').context['kpi']['total'], 1)
        self.assertEqual(self.get(q=self.a.phone).context['kpi']['total'], 3)

    def test_csv_export_follows_filters(self):
        resp = self.get(gbranch=str(self.tn.pk), export='csv')
        self.assertEqual(resp['Content-Type'], 'text/csv; charset=utf-8')
        rows = list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))
        self.assertEqual(rows[0], ['Call time', 'Caller', 'Phone', 'Branch', 'Google number', 'Call type', 'Duration',
                                   'Answered by', 'Recording', 'New/Repeat', 'Attempts', 'Verified', 'Owner',
                                   'Owner role', 'Lead status'])
        self.assertEqual(len(rows) - 1, 3)                                          # one row per call
        self.assertTrue(all(r[4] in ('+91 98846 78282', '+91 89258 75467') for r in rows[1:]))
        self.assertNotIn('Lead ID', rows[0])
        self.assertEqual({r[3] for r in rows[1:]}, {'T. Nagar'})                   # branch from the number
        self.assertFalse(any(str(self.a.pk) == c for r in rows[1:] for c in r))

    def test_soft_deleted_lead_calls_hidden(self):
        Lead.objects.filter(pk=self.b.pk).update(is_deleted=True)
        self.assertEqual(self.get().context['kpi']['total'], 4)


class PermissionTests(GoogleCallPageBase):
    def test_permissions_unchanged(self):
        for role in (UserRole.SALES_HEAD, UserRole.MARKETING):
            u = User.objects.create_user(username=f'gcp_{role}', password='x', role=role)
            self.client.force_login(u)
            self.assertEqual(self.client.get(reverse(URL)).status_code, 200, role)
        for role in (UserRole.TELECALLER, UserRole.COUNSELOR):
            u = User.objects.create_user(username=f'gcp_{role}', password='x', role=role)
            self.client.force_login(u)
            self.assertEqual(self.client.get(reverse(URL)).status_code, 403, role)
        self.client.logout()
        self.assertEqual(self.client.get(reverse(URL)).status_code, 302)


class CallDetailTests(GoogleCallPageBase):
    def test_call_details_from_call_event(self):
        recv = User.objects.create_user(username='gcp_recv', password='x', role=UserRole.COUNSELOR,
                                        first_name='Arshiya', last_name='A', branch=self.tn)
        device = CallDevice.objects.create(user=recv, google_sim='all')
        ld = self.lead('Divya', self.tn)
        started = self.now.replace(microsecond=377000)
        ce = CallEvent.objects.create(device=device, telecaller=recv, lead=ld, phone=ld.phone, raw_number='+91' + ld.phone,
                                      call_type='incoming', started_at=started, duration_sec=132)
        pid = f"gcall_{device.id}_+91{ld.phone}_{started.isoformat()}"
        self.call(ld, self.now, '+91 98846 78282', self.tn, new=True, pid=pid)
        missed = self.lead('Ezhil', self.tn)
        CallEvent.objects.create(device=device, telecaller=recv, lead=missed, phone=missed.phone, duration_sec=25,
                                 raw_number=missed.phone, call_type='missed', started_at=self.now - datetime.timedelta(minutes=3))
        self.call(missed, self.now - datetime.timedelta(minutes=2), '+91 98846 78282', self.tn)   # backfilled: nearest
        from drive.models import CallRecording
        rec = CallRecording.objects.create(lead=ld, call_event=ce, file_name='r.m4a')
        resp = self.get()
        rows = {e.lead_id: e.detail for e in resp.context['page'].object_list}
        d = rows[ld.pk]
        self.assertEqual((d['call_type'], d['duration'], d['answered_by'], d['recording_id']),
                         ('Incoming', '2:12', 'Arshiya A', rec.pk))
        m = rows[missed.pk]                                                         # backfilled: nearest CallEvent
        # Android stores the RING time on a missed call: never shown as talk time.
        self.assertEqual((m['call_type'], m['duration'], m['answered_by'], m['rang_on'], m['ring_seconds']),
                         ('Missed', '-', '-', 'Arshiya A', 25))
        self.assertContains(resp, '(rang 25s)')
        self.assertContains(resp, reverse('drive_stream_recording', args=[rec.pk]))
        self.assertContains(resp, 'gc-badge incoming">Incoming<')
        self.assertContains(resp, 'gc-badge missed"')
        csv_rows = list(csv.reader(io.StringIO(self.get(export='csv').content.decode('utf-8-sig'))))
        by_phone = {r[2]: r for r in csv_rows[1:]}
        self.assertEqual(by_phone[ld.phone][5:9], ['Incoming', '2:12', 'Arshiya A', 'Yes'])


class NameCleanupAndEscapingTests(GoogleCallPageBase):
    def test_clean_caller_name(self):
        self.assertEqual(clean_caller_name('GOOGLE/', '9840100001'), '9840100001')
        self.assertEqual(clean_caller_name('MOHAN/ WEBSITE', '9840100002'), 'MOHAN')
        self.assertEqual(clean_caller_name('', '9840100003'), '9840100003')
        self.assertEqual(clean_caller_name('+91 98401 00004', '9840100004'), '9840100004')
        self.assertEqual(clean_caller_name('Priya S', '9840100005'), 'Priya S')

    def test_user_data_escaped(self):
        ld = self.lead('<img src=x onerror=alert(1)>', self.tn)
        self.call(ld, self.now, '+91 98846 78282', self.tn, new=True)
        resp = self.get()
        self.assertNotContains(resp, '<img src=x onerror=alert(1)>')
        self.assertContains(resp, '&lt;img src=x onerror=alert(1)&gt;')


class QueryCountTests(GoogleCallPageBase):
    def _count(self, **params):
        self.client.force_login(self.admin)
        self.client.get(reverse(URL), params)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse(URL), params)
        return len(ctx.captured_queries), resp

    def _callers(self, n, start):
        for i in range(start, start + n):
            owner = User.objects.create_user(username=f'gcq_{i}', password='x', role=UserRole.TELECALLER,
                                             first_name='Owner', last_name=str(i), branch=self.vel)
            ld = self.lead(f'Q {i}', self.vel, assigned_telecaller=owner)
            self.call(ld, self.now - datetime.timedelta(minutes=i), '+91 98846 78383', self.vel, new=True)
            self.call(ld, self.now - datetime.timedelta(minutes=i, seconds=30), '+91 98846 78383', self.vel)

    def test_query_count_flat_1_vs_25_rows(self):
        self._callers(1, 0)
        one, _ = self._count()
        self._callers(30, 1)                                                        # 62 calls -> a full page
        many, resp = self._count()
        self.assertEqual(len(resp.context['page'].object_list), 25)
        self.assertEqual(many, one, f"1 row {one} queries, 25 rows {many} queries")
