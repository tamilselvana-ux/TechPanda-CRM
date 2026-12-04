from __future__ import annotations

"""WhatsApp webhook answers at once; the stored delivery is processed afterwards (worker / scheduler)."""

import hashlib
import hmac
import json
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from chat.models_webhook import WhatsAppWebhookInbox
from chat.webhook_inbox import process_pending

SECRET = 'test-webhook-secret'
PAYLOAD = {'entry': [{'changes': [{'field': 'messages', 'value': {
    'messages': [{'from': '919840012345', 'id': 'wamid.1', 'type': 'text', 'text': {'body': 'hi'}}],
    'statuses': [{'id': 'wamid.0', 'status': 'delivered'}]}}]}]}


@override_settings(WHATSAPP_APP_SECRET=SECRET, WHATSAPP_WEBHOOK_ASYNC=True)
class WebhookInboxTests(TestCase):
    def post(self, payload=PAYLOAD):
        body = json.dumps(payload).encode()
        sig = 'sha256=' + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post('/webhook/whatsapp/', data=body, content_type='application/json',
                                HTTP_X_HUB_SIGNATURE_256=sig)

    def test_answers_at_once_and_processes_later(self):
        with mock.patch('chat.whatsapp.webhook.process_incoming_message') as incoming, \
                mock.patch('chat.whatsapp.webhook.process_message_status') as status, \
                mock.patch('chat.webhook_inbox.wake'):
            resp = self.post()
            self.assertEqual(resp.status_code, 200)
            incoming.assert_not_called()                                   # nothing heavy in the request
            row = WhatsAppWebhookInbox.objects.get()
            self.assertEqual(row.status, 'pending')
            self.assertEqual(process_pending(), 1)
        incoming.assert_called_once()
        status.assert_called_once()
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ('done', 1))

    def test_bad_signature_stores_nothing(self):
        resp = self.client.post('/webhook/whatsapp/', data=json.dumps(PAYLOAD), content_type='application/json',
                                HTTP_X_HUB_SIGNATURE_256='sha256=bad')
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(WhatsAppWebhookInbox.objects.exists())

    def test_failure_is_retried_by_the_scheduler_command(self):
        row = WhatsAppWebhookInbox.objects.create(payload=PAYLOAD)
        with mock.patch('chat.webhook_inbox.process_payload', side_effect=RuntimeError('meta down')):
            process_pending()
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ('failed', 1))
        self.assertIn('meta down', row.error)
        with mock.patch('chat.webhook_inbox.process_payload') as ok:
            out = StringIO()
            call_command('process_whatsapp_webhooks', stdout=out)
        ok.assert_called_once()
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ('done', 2))

    def test_arrival_order(self):
        first = WhatsAppWebhookInbox.objects.create(payload={'n': 1})
        second = WhatsAppWebhookInbox.objects.create(payload={'n': 2})
        seen = []
        with mock.patch('chat.webhook_inbox.process_payload', side_effect=lambda p: seen.append(p['n'])):
            process_pending()
        self.assertEqual(seen, [1, 2])
        self.assertEqual(set(WhatsAppWebhookInbox.objects.values_list('status', flat=True)), {'done'})

    @override_settings(WHATSAPP_WEBHOOK_ASYNC=False)
    def test_inline_mode_keeps_old_behaviour(self):
        with mock.patch('chat.whatsapp.webhook.process_incoming_message') as incoming:
            self.assertEqual(self.post().status_code, 200)
        incoming.assert_called_once()
        self.assertFalse(WhatsAppWebhookInbox.objects.exists())
