from __future__ import annotations

from django.db import models
from django.db.models.functions import Now


class WhatsAppWebhookInbox(models.Model):
    """
    Raw WhatsApp webhook deliveries, stored before processing so the webhook can answer Meta at once.
    A background worker (chat.webhook_inbox) processes them in arrival order; the scheduler retries failures.
    """
    PENDING, PROCESSING, DONE, FAILED = 'pending', 'processing', 'done', 'failed'
    STATUS_CHOICES = [(PENDING, 'Pending'), (PROCESSING, 'Processing'), (DONE, 'Done'), (FAILED, 'Failed')]

    payload = models.JSONField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING, db_default=PENDING)
    attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    error = models.TextField(blank=True, default='', db_default='')
    received_at = models.DateTimeField(auto_now_add=True, db_default=Now())
    started_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['status', 'id'], name='chat_whinbox_status_id')]

    def __str__(self):
        return f"webhook #{self.pk} {self.status}"
