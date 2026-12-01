from django.db import models
from django.conf import settings


class FacebookAccount(models.Model):
    """
    Authorized Facebook User / Business connection.
    Supports multiple connected accounts simultaneously without overwriting.
    """
    account_name = models.CharField(max_length=255)
    meta_user_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    access_token = models.TextField(help_text="Encrypted or secure user/system access token")
    token_expires_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=50, default='CONNECTED', db_index=True)
    connected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='facebook_accounts'
    )
    last_verified_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default='')
    app_id = models.CharField(max_length=64, blank=True, default='', help_text="Meta App ID for this Facebook account (optional)")
    app_secret = models.CharField(max_length=128, blank=True, default='', help_text="Meta App Secret for this Facebook account (optional)")
    verify_token = models.CharField(max_length=128, blank=True, default='', help_text="Webhook Verify Token for this Facebook account (optional)")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.account_name} ({self.meta_user_id or 'No ID'}) [{self.status}]"


class FacebookPage(models.Model):
    """
    Facebook Page connection associated with an authorized FacebookAccount.
    Allows independent synchronization, webhook routing, branch assignment, and disconnection.
    """
    account = models.ForeignKey(
        FacebookAccount,
        on_delete=models.CASCADE,
        related_name='pages'
    )
    page_id = models.CharField(max_length=64, db_index=True)
    page_name = models.CharField(max_length=255)
    branch = models.ForeignKey(
        'branches.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='facebook_pages',
        help_text="Default CRM branch for incoming leads from this Facebook Page"
    )
    page_access_token = models.TextField(help_text="Page-level access token")
    SYNC_INTERVAL_CHOICES = [
        (1, '1 Minute'),
        (3, '3 Minutes (Recommended)'),
        (5, '5 Minutes'),
        (10, '10 Minutes'),
        (15, '15 Minutes'),
        (30, '30 Minutes'),
        (60, '1 Hour'),
    ]

    webhook_subscribed = models.BooleanField(default=False)
    auto_sync_enabled = models.BooleanField(
        default=True,
        help_text="Automatically synchronize leads periodically from Facebook"
    )
    sync_interval_minutes = models.PositiveIntegerField(
        default=3,
        choices=SYNC_INTERVAL_CHOICES,
        help_text="Auto-sync interval in minutes"
    )
    sync_cutoff_date = models.DateField(
        null=True,
        blank=True,
        help_text="Historical cutoff date. Leads created before this date will never be synced."
    )
    next_sync_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Next scheduled auto-sync timestamp"
    )
    status = models.CharField(max_length=50, default='CONNECTED', db_index=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_sync_status = models.CharField(max_length=50, default='Idle')
    last_error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['page_name']
        unique_together = ('account', 'page_id')

    def __str__(self):
        branch_name = self.branch.name if self.branch else 'No Branch'
        return f"{self.page_name} (ID: {self.page_id}) [{branch_name}]"


class FacebookLead(models.Model):
    """One lead that came from a Facebook Lead Ad form."""

    leadgen_id = models.CharField(max_length=64, unique=True)  # Facebook's lead ID (prevents duplicates)
    full_name = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    email = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=120, blank=True)

    page_id = models.CharField(max_length=64, blank=True)
    form_id = models.CharField(max_length=64, blank=True)
    form_name = models.CharField(max_length=255, blank=True)
    ad_id = models.CharField(max_length=64, blank=True)
    ad_name = models.CharField(max_length=255, blank=True)
    campaign_name = models.CharField(max_length=255, blank=True)
    platform = models.CharField(
        max_length=20,
        choices=[('facebook', 'Facebook'), ('instagram', 'Instagram'), ('unknown', 'Unknown')],
        default='unknown',
        blank=True,
        db_index=True,
        help_text='Origin platform from Meta API (facebook, instagram, unknown)',
    )

    all_answers = models.JSONField(default=dict, blank=True)  # every question/answer from the form
    created_on_facebook = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    # Connections
    fb_page = models.ForeignKey(
        FacebookPage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leads',
        help_text="Source Facebook Page connection"
    )
    account = models.ForeignKey(
        FacebookAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='leads',
        help_text="Parent Facebook Account"
    )

    # CRM link: every Facebook lead becomes (or updates) a CRM Lead with source "Facebook"
    lead = models.ForeignKey(
        "leads.Lead", on_delete=models.SET_NULL, null=True, blank=True, related_name="facebook_entries",
        help_text="CRM lead created or updated from this Facebook lead",
    )
    crm_result = models.CharField(
        max_length=20, blank=True, default="",
        help_text="new = created a CRM lead · existing = added to an existing lead · error = see crm_error",
    )
    crm_error = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-created_on_facebook", "-received_at"]

    @property
    def branch_name(self):
        """
        Resolution order:
        1. CRM lead branch (if present and not Centralized)
        2. FORM NAME keyword (Anna Nagar, Velachery, T. Nagar, Tambaram, Porur, Sholinganallur, Coimbatore)
        3. FacebookPage branch (or Page ID mapping, e.g. Anna Nagar Ads 1160848877117619)
        4. Empty string (No branch)
        """
        # 1. CRM Lead Branch
        if self.lead and self.lead.branch and 'centralized' not in self.lead.branch.name.lower():
            return self.lead.branch.name

        # 2. Form Name Keywords
        fn = (self.form_name or "").lower()
        if 'anna nagar' in fn or 'annanagar' in fn:
            return 'Anna Nagar'
        if 'velachery' in fn:
            return 'Velachery'
        if 't nagar' in fn or 't. nagar' in fn or 't.nagar' in fn or 'tnagar' in fn:
            return 'T. Nagar'
        if 'tambaram' in fn:
            return 'Tambaram'
        if 'porur' in fn:
            return 'Porur'
        if 'sholinganallur' in fn or 'omr' in fn:
            return 'Sholinganallur'
        if 'coimbatore' in fn or 'cbe' in fn or 'covai' in fn:
            return 'Coimbatore'

        # 3. Facebook Page Branch
        if self.fb_page and self.fb_page.branch and 'centralized' not in self.fb_page.branch.name.lower():
            return self.fb_page.branch.name
        if self.page_id == '1160848877117619':
            return 'Anna Nagar'
        if self.page_id == '1144622518744288':
            return 'Velachery'
        if self.page_id == '1193365737194548':
            return 'Sholinganallur'

        return "No branch"

    def __str__(self):
        return f"{self.full_name or 'Lead'} ({self.phone or self.email})"
