from django.test import TestCase
from branches.models import Branch
from accounts.models import User, UserRole
from leads.models import Lead, LeadStatus
from lead_channels.models import Channel
from products.models import Product

class CentralizedBranchGuardTest(TestCase):
    def setUp(self):
        self.centralized = Branch.objects.get_or_create(name='Centralized (All Branches)')[0]
        self.velachery = Branch.objects.get_or_create(name='Velachery')[0]
        self.channel = Channel.objects.get_or_create(name='Meta Lead Ads')[0]
        self.product = Product.objects.get_or_create(name='Python')[0]
        self.telecaller = User.objects.create_user(
            username='tc_velachery_test',
            email='tc_vel@test.com',
            role=UserRole.TELECALLER,
            branch=self.velachery
        )

    def test_save_lead_with_centralized_branch_without_telecaller_sets_none(self):
        lead = Lead.objects.create(
            name='Test Centralized Lead 1',
            phone='9876543210',
            branch=self.centralized,
            channel=self.channel,
            product=self.product,
            status=LeadStatus.NEW
        )
        lead.refresh_from_db()
        self.assertIsNone(lead.branch, "Centralized branch should be cleared to None when no telecaller is assigned.")

    def test_save_lead_with_centralized_branch_with_telecaller_inherits_telecaller_branch(self):
        lead = Lead.objects.create(
            name='Test Centralized Lead 2',
            phone='9876543211',
            branch=self.centralized,
            assigned_telecaller=self.telecaller,
            channel=self.channel,
            product=self.product,
            status=LeadStatus.NEW
        )
        lead.refresh_from_db()
        self.assertEqual(lead.branch, self.velachery, "Centralized branch should be converted to assigned telecaller's branch.")
