from __future__ import annotations

"""
WhatsApp webhook: answer Meta fast, process afterwards.

  enqueue(payload)   - stores the verified payload (one INSERT) and wakes the worker after commit.
  process_pending()  - processes stored deliveries in arrival order. Each row is claimed with
                       SELECT ... FOR UPDATE SKIP LOCKED, so several server processes never handle the same one.
  start_worker()     - one daemon thread per server process that runs process_pending() when woken.

settings.WHATSAPP_WEBHOOK_ASYNC = False processes inline (the old behaviour; used by the test suite).
Failed rows are retried by `manage.py process_whatsapp_webhooks` (scheduler loop) up to MAX_ATTEMPTS times;
rows stuck in 'processing' (process killed) are picked up again after STUCK_AFTER.
"""

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

log = logging.getLogger('crm')

MAX_ATTEMPTS = 5
STUCK_AFTER = timedelta(minutes=10)
_wake = threading.Event()
_worker_lock = threading.Lock()
_worker = None


def process_payload(payload) -> None:
    """The processing the webhook view used to do inline (messages + delivery statuses)."""
    from chat.whatsapp.webhook import process_incoming_message, process_message_status
    changes = [payload] if ('field' in payload and 'value' in payload) else [
        c for entry in payload.get('entry', []) for c in entry.get('changes', [])]
    for change in changes:
        value = change.get('value', {})
        if change.get('field', '') != 'messages':
            continue
        if 'messages' in value:
            try:
                process_incoming_message(value)
            except Exception as exc:
                log.error("Error processing incoming message: %s", exc, exc_info=True)
        for status_item in value.get('statuses', []) if 'statuses' in value else []:
            try:
                process_message_status(status_item)
            except Exception as exc:
                log.error("Error processing message status: %s", exc, exc_info=True)


def enqueue(payload) -> None:
    if not getattr(settings, 'WHATSAPP_WEBHOOK_ASYNC', True):
        process_payload(payload)
        return
    from chat.models_webhook import WhatsAppWebhookInbox
    WhatsAppWebhookInbox.objects.create(payload=payload)
    transaction.on_commit(wake)


def _claim(retry_failed=False):
    """Next row to process (locked, marked processing), or None."""
    from django.db.models import Q
    from chat.models_webhook import WhatsAppWebhookInbox as Inbox
    now = timezone.now()
    q = Q(status=Inbox.PENDING) | Q(status=Inbox.PROCESSING, started_at__lt=now - STUCK_AFTER)
    if retry_failed:
        q |= Q(status=Inbox.FAILED, attempts__lt=MAX_ATTEMPTS)
    with transaction.atomic():
        row = Inbox.objects.select_for_update(skip_locked=True).filter(q).order_by('id').first()
        if row is None:
            return None
        Inbox.objects.filter(pk=row.pk).update(status=Inbox.PROCESSING, started_at=now, attempts=row.attempts + 1)
        return row


def process_pending(limit=500, retry_failed=False) -> int:
    from chat.models_webhook import WhatsAppWebhookInbox as Inbox
    done = 0
    for _ in range(limit):
        row = _claim(retry_failed=retry_failed)
        if row is None:
            break
        try:
            process_payload(row.payload)
            Inbox.objects.filter(pk=row.pk).update(status=Inbox.DONE, processed_at=timezone.now(), error='')
        except Exception as exc:
            log.exception("WhatsApp webhook #%s failed", row.pk)
            Inbox.objects.filter(pk=row.pk).update(status=Inbox.FAILED, error=str(exc)[:2000])
        done += 1
    return done


def _run():
    while True:
        _wake.wait(timeout=30)          # also a periodic sweep in case a wake-up was missed
        _wake.clear()
        try:
            close_old_connections()
            process_pending()
        except Exception:
            log.exception("WhatsApp webhook worker error")
        finally:
            close_old_connections()


def start_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name='whatsapp-webhook-worker', daemon=True)
            _worker.start()


def wake() -> None:
    start_worker()
    _wake.set()
