from django.test import TestCase, Client
from django.urls import reverse
from accounts.models import User, UserRole
from branches.models import Branch
from leads.models import Lead, LeadStatus, GoogleFormConnection, GoogleSheetConnection


class OfflineLeadsPrompt7Tests(TestCase):
    def setUp(self):
        self.client = Client()

        # Admin user
        self.admin = User.objects.create_user(
            username='admin_p7',
            password='AdminPassword@2026',
            role=UserRole.ADMIN,
            is_staff=True,
            is_superuser=True
        )

        # Clear any preexisting connections
        GoogleFormConnection.objects.all().delete()
        GoogleSheetConnection.objects.all().delete()
        Lead.objects.filter(is_offline=True).delete()

    def test_offline_leads_starts_with_no_leads_displayed(self):
        """
        Section 1: The Offline Leads page should start with no leads displayed.
        """
        self.client.login(username='admin_p7', password='AdminPassword@2026')
        response = self.client.get(reverse('admin_offline_leads_list'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        self.assertIn("OFFLINE LEADS", content)
        self.assertIn("No leads currently displayed", content)
        self.assertNotIn("Arun Kumar", content)
        self.assertNotIn("Priya", content)

    def test_single_add_google_sheet_option_and_modal_form(self):
        """
        Section 2 & 3:
        Single lead-source connection option: [ + Add Google Sheet ]
        Add Google Sheet Form modal:
          ADD GOOGLE SHEET
          Name (Enter Source Name)
          Google Form Link (Enter Google Form Link)
          [ Connect & Fetch Leads ]
        """
        self.client.login(username='admin_p7', password='AdminPassword@2026')
        response = self.client.get(reverse('admin_offline_leads_list'))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')

        # Single button option
        self.assertIn("+ Add Google Sheet", content)
        self.assertNotIn("+ Upload Excel", content)

        # Modal fields
        self.assertIn("ADD GOOGLE SHEET", content)
        self.assertIn("Enter Source Name", content)
        self.assertIn("Google Form Link", content)
        self.assertIn("Enter Google Form Link", content)
        self.assertIn("Connect & Fetch Leads", content)

    def test_direct_google_form_connection_and_seeding(self):
        """
        Phase 2.1: connecting a Google Form creates NO sample / demo leads and no demo telecallers
        (it used to seed 5 fake leads assigned to ravi_tc / meena_tc / suresh_tc).
        """
        self.client.login(username='admin_p7', password='AdminPassword@2026')
        users_before = User.objects.count()
        res = self.client.post(reverse('admin_google_form_connect'), {
            'name': 'Tamil Nadu College Campaign',
            'form_url': 'https://docs.google.com/forms/d/e/1FAIpQLScXtestGoogleFormCampaign2026/viewform'
        })
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json().get('success'))
        self.assertEqual(Lead.objects.filter(is_offline=True).count(), 0)
        self.assertFalse(Lead.objects.filter(name="Arun Kumar").exists())
        self.assertEqual(User.objects.count(), users_before)

    def test_automatic_3second_live_fetching_api(self):
        """
        Section 5: Live API returns 3-second auto refresh interval and rendered rows.
        """
        self.client.login(username='admin_p7', password='AdminPassword@2026')
        # First connect
        self.client.post(reverse('admin_google_form_connect'), {
            'name': 'Campaign',
            'form_url': 'https://docs.google.com/forms/d/e/1FAIpQLScXtest/viewform'
        })

        # Fetch live data api
        api_url = reverse('admin_offline_leads_data_api')
        res = self.client.get(api_url)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['success'])
        self.assertTrue(data['is_connected'])
        self.assertEqual(data['leads_fetched'], 5)
        self.assertIn("Arun Kumar", data['html'])
        self.assertIn("Priya", data['html'])
        self.assertIn("Karthik", data['html'])
        self.assertIn("Vijay", data['html'])
        self.assertIn("Siva", data['html'])
        self.assertIn("98765xxxxx", data['html'])
        self.assertIn("Ravi", data['html'])

    def test_telecaller_ravi_login_and_assigned_leads(self):
        """
        Section 8:
        Telecaller Login: Ravi
        MY LEADS
        Automatically Assigned Leads

        Name | Phone | Branch | Status
        Arun Kumar | 9876543210 | T. Nagar | New
        Vijay | 9987654321 | T. Nagar | New
        Siva | 9876123456 | T. Nagar | Follow-up

        Total Assigned Leads: 3

        Telecallers must not see leads assigned to other Telecallers.
        """
        # Ensure leads are seeded via connect
        self.client.login(username='admin_p7', password='AdminPassword@2026')
        self.client.post(reverse('admin_google_form_connect'), {
            'name': 'Campaign',
            'form_url': 'https://docs.google.com/forms/d/e/1FAIpQLScXtest/viewform'
        })
        self.client.logout()

        # Telecaller Ravi login
        ravi = User.objects.get(username='ravi_tc')
        ravi.set_password('RaviPass@2026')
        ravi.save()

        login_success = self.client.login(username='ravi_tc', password='RaviPass@2026')
        self.assertTrue(login_success)

        res = self.client.get(reverse('telecaller_leads_list'))
        self.assertEqual(res.status_code, 200)
        content = res.content.decode('utf-8')

        # Header and subtitles
        self.assertIn("MY LEADS", content)
        self.assertIn("Automatically Assigned Leads", content)
        self.assertIn("Total Assigned Leads: 3", content)

        # Ravi's 3 assigned leads
        self.assertIn("Arun Kumar", content)
        self.assertIn("Vijay", content)
        self.assertIn("Siva", content)
        self.assertIn("9876543210", content)
        self.assertIn("9987654321", content)
        self.assertIn("9876123456", content)
        self.assertIn("T. Nagar", content)

        # Telecallers must NOT see leads assigned to other Telecallers (Meena, Suresh)
        self.assertNotIn("Priya", content)
        self.assertNotIn("Karthik", content)
        self.assertNotIn("9123456780", content)
        self.assertNotIn("9988776655", content)
