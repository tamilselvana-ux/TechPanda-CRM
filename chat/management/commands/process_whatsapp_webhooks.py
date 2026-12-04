from __future__ import annotations

"""
Process stored WhatsApp webhook deliveries (chat.WhatsAppWebhookInbox): pending ones, ones stuck in 'processing'
for 10+ minutes, and failed ones (up to 5 attempts). Safe to run from the scheduler loop next to the web
server's own worker thread (rows are claimed with SELECT ... FOR UPDATE SKIP LOCKED).
"""

from django.core.management.base import BaseCommand

from chat.webhook_inbox import process_pending


class Command(BaseCommand):
    help = "Process pending / failed WhatsApp webhook deliveries."

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=2000)

    def handle(self, *args, **opts):
        n = process_pending(limit=opts['limit'], retry_failed=True)
        self.stdout.write(f"Processed {n} WhatsApp webhook delivery/deliveries.")
