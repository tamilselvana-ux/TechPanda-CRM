from __future__ import annotations

"""
Google Call Leads page redesign: KPIs match the DB, branch pills add up to All, group-by-caller counts,
date chips, Google-number dropdown, CSV export, permissions unchanged, flat query count, name clean-up,
call details from CallEvent (duration / answered by / recording).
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
from calls.models import CallDevice, CallEvent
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

    def lead(self, name='Caller', branch=None, **kw):
        self.n += 1
        return Lead.objects.create(name=name, phone=f'98401{self.n:05d}', source='Google Call', branch=branch, **kw)

    def call(self, lead, when=None, number='', branch=None, new=False, pid=None):
        self.n += 1
        return LeadEnquiry.objects.create(lead=lead, source=EnquirySource.GOOGLE_CALL, occurred_at=when or self.now,
                                          google_call_number=number, branch=branch, is_new_lead=new,
                                          provider_event_id=pid or f'gcp-{self.n}')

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
        self.call(b, self.now - datetime.timedelta(days=1), branch=self.vel, new=True)     # Velachery by name
        self.call(c, self.now - datetime.timedelta(days=40), new=True)                     # no branch
        self.a, self.b, self.c = a, b, c

    def test_kpis_match_db(self):
        resp = self.get()
        qs = LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL)
        k = resp.context['kpi']
        self.assertEqual(k['total'], qs.count())
        self.assertEqual(k['unique'], qs.values('lead').distinct().count())
        self.assertEqual((k['new'], k['repeat']), (qs.filter(is_new_lead=True).count(), qs.filter(is_new_lead=False).count()))
        today0 = timezone.make_aware(datetime.datetime.combine(timezone.localdate(), datetime.time.min))
        self.assertEqual(k['today'], qs.filter(occurred_at__gte=today0).count())
        self.assertContains(resp, 'data-testid="kpi-total">5<')
        self.assertContains(resp, 'data-testid="kpi-new-repeat">3 <small>new</small> &middot; 2 <small>repeat</small>')

    def test_pills_add_up_to_all_and_hide_empty(self):
        ctx = self.get().context
        self.assertEqual(sum(p['count'] for p in ctx['pills']) + ctx['no_branch_card']['count'], ctx['total'])
        keys = [p['key'] for p in ctx['pills']]
        self.assertEqual(keys, ['t_nagar', 'velachery'])                          # empty branches hidden
        self.assertTrue(all(p['count'] for p in ctx['pills']))
        resp = self.get(gbranch='t_nagar')
        self.assertEqual(resp.context['kpi']['total'], 3)                           # KPIs follow the branch
        self.assertEqual(resp.context['total'], 5)                                  # pills do not

    def test_group_by_caller_default(self):
        resp = self.get()
        self.assertEqual(resp.context['view_mode'], 'caller')
        rows = resp.context['page'].object_list
        self.assertEqual([r['lead'].pk for r in rows], [self.a.pk, self.b.pk, self.c.pk])   # last call desc
        first = rows[0]
        self.assertEqual(first['calls'], 3)
        self.assertEqual(len(first['call_list']), 3)
        self.assertTrue(first['is_new'])
        self.assertEqual(first['number'], '+91 98846 78282')                       # last call's number
        self.assertEqual(rows[2]['caller'], self.c.phone)                          # junk name -> phone
        self.assertContains(resp, '3 calls')
        self.assertEqual(self.get(view='calls').context['page'].paginator.count, 5)

    def test_date_chips(self):
        self.assertEqual(self.get(range='today').context['kpi']['total'],
                         LeadEnquiry.objects.filter(occurred_at__gte=timezone.make_aware(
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
        resp = self.get(gbranch='t_nagar')
        self.assertContains(resp, 'data-testid="gc-number-select"')
        self.assertContains(resp, '+91 98846 78282 &middot; 2 calls')
        self.assertContains(resp, '+91 89258 75467 &middot; 1 call<')
        resp = self.get(number='9884678282')
        self.assertEqual((resp.context['gbranch'], resp.context['kpi']['total']), ('t_nagar', 2))
        self.assertNotContains(self.get(), 'data-testid="gc-number-select"')       # only with a branch

    def test_new_repeat_and_status_filters(self):
        self.assertEqual(self.get(kind='new').context['kpi']['total'], 3)
        self.assertEqual(self.get(kind='repeat').context['kpi']['total'], 2)
        self.assertEqual(self.get(q='Bala').context['kpi']['total'], 1)
        self.assertEqual(self.get(q=self.a.phone).context['kpi']['total'], 3)

    def test_csv_export_follows_filters(self):
        resp = self.get(gbranch='t_nagar', export='csv')
        self.assertEqual(resp['Content-Type'], 'text/csv; charset=utf-8')
        rows = list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))
        self.assertEqual(rows[0][:3], ['Call time', 'Caller', 'Phone'])
        self.assertEqual(len(rows) - 1, 3)
        self.assertTrue(all(r[3] in ('+91 98846 78282', '+91 89258 75467') for r in rows[1:]))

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
        CallEvent.objects.create(device=device, telecaller=recv, lead=missed, phone=missed.phone,
                                 raw_number=missed.phone, call_type='missed', started_at=self.now - datetime.timedelta(minutes=3))
        self.call(missed, self.now - datetime.timedelta(minutes=2), '+91 98846 78282', self.tn)   # backfilled: nearest
        from drive.models import CallRecording
        rec = CallRecording.objects.create(lead=ld, call_event=ce, file_name='r.m4a')
        resp = self.get()
        rows = {r['lead'].pk: r for r in resp.context['page'].object_list}
        d = rows[ld.pk]['call_list'][0]
        self.assertEqual((d['duration'], d['answered_by'], d['recording_id']), ('2:12', 'Arshiya A', rec.pk))
        self.assertEqual(rows[missed.pk]['call_list'][0]['answered_by'], "Missed (Arshiya A's phone)")
        self.assertContains(resp, reverse('drive_stream_recording', args=[rec.pk]))
        calls_view = self.get(view='calls').context['page'].object_list
        self.assertEqual({e.detail['duration'] for e in calls_view}, {'2:12', '-'})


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
        for view in ('caller', 'calls'):
            resp = self.get(view=view)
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
        for base, view in ((0, 'caller'), (100, 'calls')):
            LeadEnquiry.objects.all().delete()
            Lead.all_objects.all().delete()
            self._callers(1, base)
            one, _ = self._count(view=view)
            self._callers(24, base + 1)
            many, resp = self._count(view=view)
            self.assertEqual(len(resp.context['page'].object_list), 25)
            self.assertEqual(many, one, f"{view}: 1 row {one} queries, 25 rows {many} queries")
