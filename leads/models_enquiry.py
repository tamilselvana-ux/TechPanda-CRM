from __future__ import annotations

"""
LeadEnquiry: one row per enquiry (form submission, Google call, import row...).

All Leads stays deduplicated (one Lead per phone, 10-day rule in leads/duplicates.py).
Source pages (Google Call Leads, Meta Leads) list enquiries, so a person who first came
from Meta and later called a Google number shows up on both pages, on the right dates.

Every NOT NULL column has a db_default so inserts from code that doesn't know a column
(rolling deploys) never fail with MySQL 1364. The only exception is the required `lead`
foreign key, which is always set by the code that writes enquiries.
"""

from django.db import models
from django.db.models import F, Value
from django.db.models.functions import Now, NullIf


class EnquirySource(models.TextChoices):
    META = 'meta', 'Meta (Facebook / Instagram)'
    GOOGLE_CALL = 'google_call', 'Google Call'
    TELECRM = 'telecrm', 'TeleCRM'
    WEBSITE = 'website', 'Website'
    GOOGLE_FORM = 'google_form', 'Google Form'
    GOOGLE_SHEET = 'google_sheet', 'Google Sheet'
    MANUAL = 'manual', 'Manual'
    IMPORT = 'import', 'Import'
    OTHER = 'other', 'Other'


def enquiry_source_for(source='', channel_name='', platform='') -> str:
    """Map the free-text Lead.source / channel / platform to an EnquirySource value."""
    s = str(source or '').strip().lower()
    c = str(channel_name or '').strip().lower()
    p = str(platform or '').strip().lower()

    def match(text):
        if not text:
            return None
        if 'google call' in text:
            return EnquirySource.GOOGLE_CALL
        if 'google seo' in text or 'google ads' in text or 'google ad' == text:
            return EnquirySource.WEBSITE
        if any(k in text for k in ('facebook', 'instagram', 'meta')):
            return EnquirySource.META
        if 'telecrm' in text:
            return EnquirySource.TELECRM
        if 'google form' in text:
            return EnquirySource.GOOGLE_FORM
        if 'google sheet' in text or 'spreadsheet' in text:
            return EnquirySource.GOOGLE_SHEET
        if 'website' in text or text in ('web', 'site'):
            return EnquirySource.WEBSITE
        if 'import' in text or 'excel' in text or 'csv' in text:
            return EnquirySource.IMPORT
        if 'manual' in text:
            return EnquirySource.MANUAL
        return None

    # Source text wins; the channel only decides when the source is unknown.
    found = match(s) or match(c)
    if found:
        return found
    if p in ('facebook', 'instagram'):
        return EnquirySource.META
    return EnquirySource.OTHER


# Label for an enquiry whose own source name is unknown (written by code that only knows the family).
SOURCE_LABELS = {
    EnquirySource.META: 'Meta', EnquirySource.GOOGLE_CALL: 'Google Call', EnquirySource.TELECRM: 'TeleCRM',
    EnquirySource.WEBSITE: 'Website', EnquirySource.GOOGLE_FORM: 'Google Form',
    EnquirySource.GOOGLE_SHEET: 'Google Sheets', EnquirySource.MANUAL: 'Manual', EnquirySource.IMPORT: 'Import',
}


class LeadEnquiry(models.Model):
    lead = models.ForeignKey(
        'leads.Lead', on_delete=models.CASCADE, related_name='enquiries', db_index=True,
    )
    source = models.CharField(
        max_length=20, choices=EnquirySource.choices,
        default=EnquirySource.OTHER, db_default=EnquirySource.OTHER, db_index=True,
    )
    occurred_at = models.DateTimeField(db_default=Now(), db_index=True)
    branch = models.ForeignKey(
        'branches.Branch', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='lead_enquiries',
    )
    google_call_number = models.CharField(max_length=50, blank=True, default='', db_default='', db_index=True)
    source_detail = models.CharField(max_length=255, blank=True, default='', db_default='')
    # The source as people know it ("Facebook", "WhatsApp", "Google Sheets", ...): the All Leads source filter
    # matches enquiries on this. `source` above is the coarse family (meta, other, ...).
    source_label = models.CharField(max_length=100, blank=True, default='', db_default='')
    provider_event_id = models.CharField(max_length=128, blank=True, default='', db_default='', db_index=True)
    is_new_lead = models.BooleanField(default=False, db_default=False)
    duplicate_record = models.ForeignKey(
        'leads.DuplicateLeadRecord', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='enquiries',
    )
    facebook_lead = models.ForeignKey(
        'fb_leads.FacebookLead', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='enquiries',
    )
    call = models.ForeignKey(
        'calls.CallHistory', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='enquiries',
    )
    payload = models.JSONField(default=dict, blank=True, db_default=Value({}, output_field=models.JSONField()))
    created_at = models.DateTimeField(auto_now_add=True, db_default=Now())

    class Meta:
        ordering = ['-occurred_at', '-id']
        constraints = [
            # Re-syncs never duplicate an enquiry. MySQL has no partial unique indexes, so
            # blank ids become NULL in a functional key part (NULLs never collide).
            models.UniqueConstraint(
                F('source'), NullIf(F('provider_event_id'), Value('')),
                name='uniq_lead_enquiry_source_event',
            ),
        ]
        indexes = [
            # All Leads "any enquiry" filter: EXISTS(enquiry of this lead, in the date range, of this source)
            models.Index(fields=['source', 'occurred_at', 'lead'], name='idx_enquiry_src_time_lead'),
            models.Index(fields=['source_label', 'occurred_at', 'lead'], name='idx_enquiry_label_time_lead'),
            models.Index(fields=['lead', 'occurred_at'], name='idx_enquiry_lead_time'),
        ]

    def save(self, *args, **kwargs):
        if not self.source_label:
            self.source_label = SOURCE_LABELS.get(self.source, '')
        super().save(*args, **kwargs)

    def __str__(self):
        kind = 'new' if self.is_new_lead else 'repeat'
        return f"Enquiry #{self.pk} {self.source} ({kind}) for lead #{self.lead_id} at {self.occurred_at:%Y-%m-%d %H:%M}"
