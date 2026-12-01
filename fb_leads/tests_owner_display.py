from __future__ import annotations

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, UserRole
from branches.models import Branch
from fb_leads.models import FacebookLead
from leads.models import Lead, LeadOwnerType


class MetaLeadsOwnerDisplayTests(TestCase):
    """Meta Leads page + live-update API show Lead.owner_summary, without N+1 queries."""

    def setUp(self):
        self.branch, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.admin = User.objects.create_user(username="meta_owner_admin", password="x", role=UserRole.ADMIN)
        self.client.force_login(self.admin)

    def _fb_rows(self, n, start=0):
        """n Meta leads whose CRM leads are owned by n different branch heads / sales heads."""
        for i in range(start, start + n):
            u = User.objects.create_user(username=f"meta_owner_{i}", password="x", branch=self.branch,
                                         role=UserRole.BRANCH_HEAD if i % 3 == 0 else UserRole.SALES_HEAD,
                                         first_name="Owner", last_name=str(i))
            kw = ({"assigned_branch_head": u, "current_owner_type": LeadOwnerType.BRANCH_HEAD} if i % 3 == 0 else
                  {"assigned_sales_head": u, "current_owner_type": LeadOwnerType.SALES_HEAD} if i % 3 == 1 else
                  {"assigned_sales_head": u, "assignment_status": "Pending Assignment"})
            lead = Lead.objects.create(name=f"Meta {i}", phone=f"98401{11000 + i}", source="Facebook",
                                       branch=self.branch, **kw)
            FacebookLead.objects.create(leadgen_id=f"meta-owner-{i}", full_name=f"Meta {i}", phone=lead.phone,
                                        lead=lead, crm_result="new", created_on_facebook=timezone.now())

    def _count(self, url):
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return len(ctx.captured_queries), resp

    def test_page_and_api_query_count_does_not_grow_with_rows(self):
        page_url = reverse("fb_leads:facebook_leads")
        api_url = reverse("fb_leads:facebook_leads_recent_api")
        self._fb_rows(1)
        page_one, _ = self._count(page_url)
        api_one, _ = self._count(api_url)
        self._fb_rows(24, start=1)
        page_many, page = self._count(page_url)
        api_many, api = self._count(api_url)
        self.assertEqual(page_many, page_one, f"page: 1 row {page_one} queries, 25 rows {page_many} (N+1 on owners)")
        self.assertEqual(api_many, api_one, f"api: 1 row {api_one} queries, 25 rows {api_many} (N+1 on owners)")
        self.assertContains(page, "Owner 24")
        owners = {row["lead"]["assigned_to"] for row in api.json()["leads"]}
        self.assertIn("Owner 24", owners)

    def test_counselor_owned_lead_shows_name_not_assigned(self):
        co = User.objects.create_user(username="meta_co", password="x", role=UserRole.COUNSELOR,
                                      first_name="Arshiya", last_name="Anjum", branch=self.branch)
        lead = Lead.objects.create(name="Priya", phone="9840122001", source="Facebook", branch=self.branch,
                                   assigned_counselor=co, current_owner_type=LeadOwnerType.COUNSELOR,
                                   assignment_status="Assigned")
        FacebookLead.objects.create(leadgen_id="meta-co-1", full_name="Priya", phone=lead.phone, lead=lead,
                                    crm_result="new", created_on_facebook=timezone.now())
        page = self.client.get(reverse("fb_leads:facebook_leads"))
        self.assertContains(page, "Arshiya Anjum (Counselor)")
        self.assertNotContains(page, "· Assigned<")
        row = self.client.get(reverse("fb_leads:facebook_leads_recent_api")).json()["leads"][0]
        self.assertEqual(row["lead"]["assigned_to"], "Arshiya Anjum")
        self.assertEqual(row["lead"]["owner_kind"], "Counselor")
