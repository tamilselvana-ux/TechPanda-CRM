from __future__ import annotations

from django.db import models
from django.db.models.functions import Now
from django.conf import settings
from django.utils import timezone

class CallStatus(models.TextChoices):
    QUEUED = 'Queued', 'Queued'
    DIALING = 'Dialing', 'Dialing'
    RINGING = 'Ringing', 'Ringing'
    IN_PROGRESS = 'In Progress', 'In Progress'
    INITIATED = 'Initiated', 'Initiated'
    CONNECTED = 'Connected', 'Connected'
    COMPLETED = 'Completed', 'Completed'
    FAILED = 'Failed', 'Failed'
    NO_ANSWER = 'No Answer', 'No Answer'
    BUSY = 'Busy', 'Busy'
    MISSED = 'Missed', 'Missed'
    CANCELLED = 'Cancelled', 'Cancelled'

class CallOutcome(models.TextChoices):
    INTERESTED = 'Interested', 'Interested'
    NOT_INTERESTED = 'Not Interested', 'Not Interested'
    FOLLOW_UP_REQUIRED = 'Follow-up Required', 'Follow-up Required'
    CALLBACK_REQUESTED = 'Callback Requested', 'Callback Requested'
    CONVERTED = 'Converted', 'Converted'
    NO_ANSWER = 'No Answer', 'No Answer'
    BUSY = 'Busy', 'Busy'
    RNR = 'RNR', 'RNR (Ring No Response)'

class CallHistory(models.Model):
    lead = models.ForeignKey(
        'leads.Lead',
        on_delete=models.CASCADE,
        related_name='calls'
    )
    caller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='conducted_calls'
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='manager_calls'
    )
    telecaller = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='telecaller_calls'
    )
    call_started_at = models.DateTimeField(default=timezone.now)
    dialed_at = models.DateTimeField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    call_ended_at = models.DateTimeField(null=True, blank=True)
    duration = models.IntegerField(default=0, help_text="Duration in seconds")
    call_status = models.CharField(
        max_length=30,
        choices=CallStatus.choices,
        default=CallStatus.QUEUED
    )
    call_outcome = models.CharField(
        max_length=30,
        choices=CallOutcome.choices,
        default=CallOutcome.FOLLOW_UP_REQUIRED
    )
    notes = models.TextField(blank=True, default='')
    notes_completed = models.BooleanField(
        default=True,
        db_index=True,
        help_text="True if call notes have been submitted and call record is finalized"
    )
    recording_url = models.CharField(max_length=500, blank=True, default='')
    telecrm_recording_path = models.CharField(max_length=500, blank=True, default='', help_text="Original TeleCRM callRecording filePath backup (no local audio)")
    telecrm_action_id = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="Unique TeleCRM action ID for idempotent import/remap deduplication"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Call histories'
        indexes = [
            models.Index(fields=['caller', 'call_started_at'], name='call_caller_start_idx'),
            models.Index(fields=['lead', 'call_started_at'], name='call_lead_start_idx'),
            # Team lead dashboard: calls / connected / talk time per caller from the index alone
            models.Index(fields=['caller', 'call_started_at', 'duration'], name='call_caller_start_dur_idx'),
            # Sales head / branch head dashboards: a team's calls today, completed calls, newest calls
            models.Index(fields=['telecaller', 'call_started_at'], name='call_tc_start_idx'),
            models.Index(fields=['telecaller', 'call_status'], name='call_tc_status_idx'),
            models.Index(fields=['telecaller', 'created_at'], name='call_tc_created_idx'),
            # Branch head RNR card: "lead has an RNR call" answered from the index alone
            models.Index(fields=['lead', 'call_outcome', 'call_status'], name='call_lead_outcome_idx'),
        ]

    def __str__(self):
        caller_name = self.caller.username if self.caller else 'Unknown'
        lead_name = self.lead.name if self.lead else 'Unknown Lead'
        return f"Call with {lead_name} by {caller_name} ({self.duration}s)"


    @property
    def formatted_duration(self):
        minutes, seconds = divmod(self.duration, 60)
        hours, minutes = divmod(minutes, 60)
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"


# =====================================================================
# CRM CALL SYNC (Android app) — Google Ads calls
# =====================================================================

class CallDevice(models.Model):
    """One row per CRM login using the CRM Call Sync Android app. Created automatically."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='call_device')
    google_sim = models.CharField(
        max_length=100, blank=True, default='',
        help_text="What the app reports: '' = Google calls off, 'all' = every SIM, else the SIM's account id",
    )
    app_version = models.CharField(max_length=20, blank=True, default='')
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_call_sync_at = models.DateTimeField(null=True, blank=True)
    last_recording_at = models.DateTimeField(null=True, blank=True)
    reported_numbers = models.CharField(
        max_length=255, blank=True, default='', db_default='',
        help_text="Google numbers of this phone's SIMs, from the app's X-Google-Numbers header (comma list)",
    )
    reported_numbers_at = models.DateTimeField(null=True, blank=True)
    sync_cutoff_date = models.DateField(
        null=True,
        blank=True,
        help_text="Historical cutoff date for call logs and recordings",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['user__username']

    def __str__(self):
        return f"{self.user.get_full_name() or self.user.username}'s phone"


class RejectedCallReason(models.TextChoices):
    BAD_NUMBER = 'bad_number', 'Not a valid phone number'
    BAD_CALL_TYPE = 'bad_call_type', 'Unknown call type'
    BAD_DATA = 'bad_data', 'Missing or invalid call data'
    BEFORE_CUTOFF = 'before_cutoff', 'Before the sync cutoff date'


class RejectedCall(models.Model):
    """
    A call the Call Sync app sent that the CRM refused (not saved as a CallEvent), with the reason.
    One row per device + number + start time + reason; sending the same call again (app retry or
    "Resend 7 days") only bumps times_seen / last_seen_at.
    """
    device = models.ForeignKey(CallDevice, on_delete=models.CASCADE, related_name='rejected_calls')
    raw_number = models.CharField(max_length=64, blank=True, default='', db_default='')
    call_type = models.CharField(max_length=20, blank=True, default='', db_default='')
    started_at = models.DateTimeField(null=True, blank=True)
    reason_code = models.CharField(max_length=20, choices=RejectedCallReason.choices, db_index=True)
    reason = models.CharField(max_length=255, blank=True, default='', db_default='')
    payload = models.JSONField(null=True, blank=True)
    times_seen = models.PositiveIntegerField(default=1, db_default=1)
    first_seen_at = models.DateTimeField(default=timezone.now, db_default=Now())
    last_seen_at = models.DateTimeField(default=timezone.now, db_default=Now(), db_index=True)

    class Meta:
        ordering = ['-last_seen_at']
        indexes = [models.Index(fields=['device', 'raw_number'], name='calls_rejected_dev_num')]

    def __str__(self):
        return f"{self.raw_number or '(no number)'} - {self.get_reason_code_display()}"


class RemoteOutgoingCall(models.Model):
    """
    Queue of outgoing call requests initiated from CRM on laptop/desktop.
    Fetched by the companion Android app to prompt/trigger dialing directly on the phone.
    """
    device = models.ForeignKey(CallDevice, on_delete=models.CASCADE, related_name='pending_dials')
    lead = models.ForeignKey('leads.Lead', on_delete=models.CASCADE, related_name='remote_dials')
    call_history = models.ForeignKey(CallHistory, on_delete=models.CASCADE, null=True, blank=True, related_name='remote_outgoing_calls')
    phone_number = models.CharField(max_length=40)
    status = models.CharField(max_length=30, choices=CallStatus.choices, default=CallStatus.QUEUED)
    dialed_at = models.DateTimeField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration = models.IntegerField(default=0, help_text="Duration in seconds")
    created_at = models.DateTimeField(auto_now_add=True)
    is_dispatched = models.BooleanField(default=False)
    dispatched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Dial {self.phone_number} for {self.device.user.username}"


class CallEventType(models.TextChoices):
    INCOMING = 'incoming', 'Incoming'
    MISSED = 'missed', 'Missed'
    REJECTED = 'rejected', 'Rejected'


class CallEvent(models.Model):
    """A call to the Google Ads number, read from the telecaller phone's call log."""

    device = models.ForeignKey(CallDevice, on_delete=models.CASCADE, related_name='calls')
    telecaller = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='google_call_events', help_text="Login of the phone that received the call",
    )
    lead = models.ForeignKey(
        'leads.Lead', on_delete=models.SET_NULL, null=True, blank=True, related_name='call_events'
    )
    followup = models.ForeignKey(
        'followups.FollowUp', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='google_call_events', help_text="Call-back follow-up created for a missed call",
    )
    phone = models.CharField(max_length=20, db_index=True, help_text="Normalized 10-digit number")
    raw_number = models.CharField(max_length=40)
    call_type = models.CharField(max_length=10, choices=CallEventType.choices)
    started_at = models.DateTimeField(db_index=True)
    duration_sec = models.PositiveIntegerField(default=0)
    sim_account_id = models.CharField(max_length=100, blank=True, default='')
    contact_name = models.CharField(max_length=150, blank=True, default='')
    receiving_number = models.CharField(
        max_length=10, blank=True, default='', db_default='', db_index=True,
        help_text="10-digit Google number of the SIM the call rang on (app v1.3+); '' = not reported",
    )

    is_new_lead = models.BooleanField(default=False, help_text="This call created the lead.")
    needs_callback = models.BooleanField(default=False, db_index=True)
    called_back_at = models.DateTimeField(null=True, blank=True)
    called_back_by = models.CharField(max_length=150, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-started_at']
        constraints = [
            # The phone may resend the same call (retries); keep only one row.
            models.UniqueConstraint(fields=['device', 'raw_number', 'started_at'], name='uniq_google_call_per_device')
        ]

    def __str__(self):
        return f"{self.phone} {self.call_type} {self.started_at:%d-%b %H:%M}"

    @property
    def is_answered(self):
        return self.call_type == CallEventType.INCOMING and self.duration_sec > 0

    @property
    def formatted_duration(self):
        minutes, seconds = divmod(int(self.duration_sec or 0), 60)
        return f"{minutes:02d}:{seconds:02d}"


def normalize_google_number(raw) -> str:
    """Last 10 digits of a phone number ('+91 98846 78282' -> '9884678282'); '' if fewer than 10."""
    import re
    digits = re.sub(r'\D', '', str(raw or ''))
    return digits[-10:] if len(digits) >= 10 else ''


def format_google_number(number) -> str:
    """'9884678282' -> '+91 98846 78282' (the form stored on enquiries)."""
    n = normalize_google_number(number)
    return f"+91 {n[:5]} {n[5:]}" if n else ''


class GoogleCallNumber(models.Model):
    """
    A Google Ads call-extension number, managed in Master Setup -> Google Call Numbers.
    A call is a Google call only when it rang on one of these numbers: the Call Sync device (the staff
    phone the SIM is in) + its SIM account id resolve to the number, and the number gives the branch.
    """
    number = models.CharField(max_length=10, unique=True, help_text="10 digits, e.g. 9884678282")
    label = models.CharField(max_length=100, blank=True, default='', db_default='')
    branch = models.ForeignKey('branches.Branch', on_delete=models.PROTECT, related_name='google_call_numbers')
    device = models.ForeignKey(
        CallDevice, on_delete=models.SET_NULL, null=True, blank=True, related_name='google_numbers',
        help_text="Staff phone (Call Sync app) this SIM is in",
    )
    sim_account_id = models.CharField(
        max_length=100, null=True, blank=True,
        help_text="SIM account id the Call Sync app reports for this SIM (leave blank if the phone has one Google SIM)",
    )
    is_active = models.BooleanField(default=True, db_default=True)
    created_at = models.DateTimeField(auto_now_add=True, db_default=Now())
    updated_at = models.DateTimeField(auto_now=True, db_default=Now())

    class Meta:
        ordering = ['branch__name', 'number']

    def __str__(self):
        return f"{self.formatted} ({self.branch.name})"

    def save(self, *args, **kwargs):
        self.number = normalize_google_number(self.number) or self.number
        self.sim_account_id = (str(self.sim_account_id).strip() or None) if self.sim_account_id is not None else None
        super().save(*args, **kwargs)

    @property
    def formatted(self) -> str:
        return format_google_number(self.number)
