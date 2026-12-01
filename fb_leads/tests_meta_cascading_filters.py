from django.test import TestCase, Client
from django.urls import reverse
from accounts.models import User, UserRole
from branches.models import Branch
from fb_leads.models import FacebookLead, FacebookPage, FacebookAccount
from leads.models import Lead, LeadStatus
from lead_channels.models import Channel
from products.models import Product


class MetaCascadingFiltersTests(TestCase):
    def setUp(self):
        self.client = Client()

        # Operational Branches (get_or_create in case migrations pre-populate default branches)
        self.b_anna, _ = Branch.objects.get_or_create(name="Anna Nagar", defaults={"status": "Active"})
        self.b_vela, _ = Branch.objects.get_or_create(name="Velachery", defaults={"status": "Active"})
        self.b_cent, _ = Branch.objects.get_or_create(name="Centralized (All Branches)", defaults={"status": "Active"})

        # Admin User
        self.admin = User.objects.create_user(
            username="admin_test", email="admin@test.com", password="password",
            role=UserRole.ADMIN
        )

        # Counselor / Branch Head locked to Anna Nagar
        self.counselor_anna = User.objects.create_user(
            username="counselor_anna", email="counselor@anna.com", password="password",
            role=UserRole.COUNSELOR, branch=self.b_anna
        )

        # Meta Account & Pages
        self.account = FacebookAccount.objects.create(account_name="Test Account", meta_user_id="U1")
        self.page_anna = FacebookPage.objects.create(account=self.account, page_id="1160848877117619", page_name="Anna Nagar Ads", branch=self.b_anna)
        self.page_vela = FacebookPage.objects.create(account=self.account, page_id="1144622518744288", page_name="Velachery Ads", branch=self.b_vela)

        # Lead Channel & Product
        self.channel, _ = Channel.objects.get_or_create(name="Facebook")
        self.product, _ = Product.objects.get_or_create(name="Data Science", defaults={"price": 1000})

        # 1. Lead with CRM lead branch = Anna Nagar
        crm_lead_anna = Lead.objects.create(
            name="CRM Anna Lead", phone="9999900001", branch=self.b_anna,
            channel=self.channel, product=self.product, status=LeadStatus.NEW
        )
        self.fb1 = FacebookLead.objects.create(
            leadgen_id="META_L1", full_name="User Anna Direct", phone="9999900001",
            form_name="General Course Enquiry", ad_name="Ad Anna Direct", platform="facebook",
            lead=crm_lead_anna, fb_page=self.page_vela, page_id=self.page_vela.page_id
        )

        # 2. Lead with no CRM lead branch, but form keyword = Anna Nagar
        self.fb2 = FacebookLead.objects.create(
            leadgen_id="META_L2", full_name="User Anna Keyword", phone="9999900002",
            form_name="Akhil Anna Nagar | Aug 28", ad_name="Akil Ad Set | 20/08", platform="facebook",
            fb_page=self.page_vela, page_id=self.page_vela.page_id
        )

        # 3. Lead with no CRM branch, no form keyword, but page = Anna Nagar Ads
        self.fb3 = FacebookLead.objects.create(
            leadgen_id="META_L3", full_name="User Anna Page", phone="9999900003",
            form_name="Generic Test Form", ad_name="Generic Ad Anna", platform="instagram",
            fb_page=self.page_anna, page_id=self.page_anna.page_id
        )

        # 4. Lead for Velachery
        self.fb4 = FacebookLead.objects.create(
            leadgen_id="META_L4", full_name="User Velachery", phone="9999900004",
            form_name="Velachery Tech Form", ad_name="Velachery Ad 1", platform="facebook",
            fb_page=self.page_vela, page_id=self.page_vela.page_id
        )

        # 5. Lead with No branch (no crm branch, no keyword, unknown page)
        self.fb5 = FacebookLead.objects.create(
            leadgen_id="META_L5", full_name="User No Branch", phone="9999900005",
            form_name="Generic Unknown Form", ad_name="Generic Unknown Ad", platform="facebook",
            page_id="9999999999"
        )

    def test_branch_name_property_precedence(self):
        # 1. CRM Lead branch overrides page
        self.assertEqual(self.fb1.branch_name, "Anna Nagar")
        # 2. Form keyword overrides page
        self.assertEqual(self.fb2.branch_name, "Anna Nagar")
        # 3. Page fallback
        self.assertEqual(self.fb3.branch_name, "Anna Nagar")
        # 4. Velachery lead
        self.assertEqual(self.fb4.branch_name, "Velachery")
        # 5. No branch
        self.assertEqual(self.fb5.branch_name, "No branch")

    def test_anna_nagar_filter_isolation(self):
        self.client.force_login(self.admin)
        url = reverse("fb_leads:facebook_leads")
        response = self.client.get(url, {"branch": str(self.b_anna.id)})
        self.assertEqual(response.status_code, 200)

        page_leads = response.context["page"].object_list
        # Must include fb1, fb2, fb3 and MUST NOT include fb4 or fb5
        lead_ids = {fb.id for fb in page_leads}
        self.assertIn(self.fb1.id, lead_ids)
        self.assertIn(self.fb2.id, lead_ids)
        self.assertIn(self.fb3.id, lead_ids)
        self.assertNotIn(self.fb4.id, lead_ids)
        self.assertNotIn(self.fb5.id, lead_ids)

        # Every row must have branch_name == "Anna Nagar"
        for fb in page_leads:
            self.assertEqual(fb.branch_name, "Anna Nagar")

    def test_cascading_filter_options_endpoint(self):
        self.client.force_login(self.admin)
        url = reverse("fb_leads:filter_options")

        # When branch is Anna Nagar, cascading options must only return Anna Nagar forms and ads
        response = self.client.get(url, {"branch": str(self.b_anna.id)})
        self.assertEqual(response.status_code, 200)
        data = response.json()

        form_names = [f["name"] for f in data["forms"]]
        self.assertIn("General Course Enquiry", form_names)
        self.assertIn("Akhil Anna Nagar | Aug 28", form_names)
        self.assertIn("Generic Test Form", form_names)
        self.assertNotIn("Velachery Tech Form", form_names)

        ad_names = [a["name"] for a in data["ads"]]
        self.assertIn("Ad Anna Direct", ad_names)
        self.assertIn("Akil Ad Set | 20/08", ad_names)
        self.assertNotIn("Velachery Ad 1", ad_names)

        self.assertEqual(data["total"], 3)

    def test_branch_restricted_user_cannot_access_other_branches(self):
        self.client.force_login(self.counselor_anna)
        url = reverse("fb_leads:facebook_leads")

        # Attempt to access Velachery branch via URL query param
        response = self.client.get(url, {"branch": str(self.b_vela.id)})
        self.assertEqual(response.status_code, 200)

        # Counselor must STILL be restricted to Anna Nagar!
        page_leads = response.context["page"].object_list
        for fb in page_leads:
            self.assertEqual(fb.branch_name, "Anna Nagar")
        lead_ids = {fb.id for fb in page_leads}
        self.assertNotIn(self.fb4.id, lead_ids)

    def test_centralized_excluded_from_branch_options(self):
        self.client.force_login(self.admin)
        url = reverse("fb_leads:filter_options")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()

        branch_names = [b["name"] for b in data["branches"]]
        self.assertNotIn("Centralized (All Branches)", branch_names)
        self.assertIn("Anna Nagar", branch_names)
        self.assertIn("Velachery", branch_names)
        self.assertIn("No branch", branch_names)

    def test_excel_export_respects_branch_filter(self):
        self.client.force_login(self.admin)
        url = reverse("fb_leads:export_facebook_leads")
        response = self.client.get(url, {"branch": str(self.b_anna.id), "format": "csv"})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        self.assertIn("META_L1", content)
        self.assertIn("META_L2", content)
        self.assertIn("META_L3", content)
        self.assertNotIn("META_L4", content)
        self.assertNotIn("META_L5", content)
