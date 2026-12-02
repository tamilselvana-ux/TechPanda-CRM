from __future__ import annotations

"""
Re-resolve existing Google Call enquiries with Master Setup -> Google Call Numbers.

  python manage.py reclassify_google_calls            (dry run: counts + examples, writes nothing)
  python manage.py reclassify_google_calls --apply

For every LeadEnquiry(source='google_call'): the receiving number the app (v1.3+) reported (enquiry payload,
else its CallEvent) -> active GoogleCallNumber; without one, find its CallEvent (provider id, else the lead's
call within 15 minutes) and resolve device + SIM -> active GoogleCallNumber.
  * resolved: google_call_number and branch are set from the number (a hidden one comes back);
  * not resolvable: marked not-Google - google_call_number cleared and payload['not_google_call'] set with
    the reason. Hidden from Google Call Leads, never deleted (re-running after mapping more phones brings
    them back).
Also prints, per phone + SIM, how many calls it has and which number the old code stored, to help map
phones on the Google Call Numbers page.
"""

from collections import Counter, defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from calls.google_numbers import match_call_events, resolve_google_number, resolve_receiving_number
from calls.models import GoogleCallNumber
from leads.models_enquiry import EnquirySource, LeadEnquiry

MARK = 'not_google_call'
BATCH = 500


class Command(BaseCommand):
    help = "Re-resolve Google Call enquiries with the Google Call Numbers table (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes (default: dry run).')
        parser.add_argument('--examples', type=int, default=3)

    def handle(self, *args, **opts):
        apply = opts['apply']
        if not GoogleCallNumber.objects.filter(is_active=True).exists():
            raise CommandError("No active Google Call Numbers: add them in Master Setup first.")
        mapped = GoogleCallNumber.objects.filter(is_active=True, device__isnull=False).count()
        reported = LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL,
                                              payload__has_key='receiving_number').exclude(payload__receiving_number='').exists()
        if apply and not mapped and not reported:
            raise CommandError("No active Google number has a phone (Call Sync device) yet: every call would be "
                               "hidden. Assign phones in Master Setup -> Google Call Numbers first.")
        self.stdout.write(self.style.NOTICE(
            f"[{'APPLY' if apply else 'DRY RUN - nothing written'}] reclassify_google_calls "
            f"(active numbers with a phone: {mapped})"))

        counts, examples = Counter(), defaultdict(list)
        phones = defaultdict(Counter)          # (device, user, sim) -> {old stored number: calls}
        resolved_cache = {}
        ids = list(LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL).order_by('id').values_list('id', flat=True))
        for i in range(0, len(ids), BATCH):
            enquiries = list(LeadEnquiry.objects.filter(id__in=ids[i:i + BATCH]).select_related('branch'))
            events, _ = match_call_events(enquiries)
            to_save = []
            for e in enquiries:
                counts['google call enquiries'] += 1
                payload = dict(e.payload) if isinstance(e.payload, dict) else {}
                ce = events.get(e.pk)
                # App v1.3+ reported the receiving number: it decides (device / SIM mapping ignored).
                received = str(payload.get('receiving_number') or (ce.receiving_number if ce else '') or '')
                if received:
                    if received not in resolved_cache:
                        resolved_cache[received] = resolve_receiving_number(received)
                    gnum = resolved_cache[received]
                    counts['by receiving number (app v1.3+)'] += 1
                    reason = f"receiving number {received} is not an active Google number"
                elif ce is None:
                    reason = 'no matching phone call (CallEvent)'
                    gnum = None
                else:
                    key = (ce.device_id, ce.sim_account_id or '')
                    phones[(ce.device_id, ce.device.user.username if ce.device_id else '-', ce.sim_account_id or '')][
                        e.google_call_number or '(none)'] += 1
                    if key not in resolved_cache:
                        resolved_cache[key] = resolve_google_number(ce.device, ce.sim_account_id)
                    gnum = resolved_cache[key]
                    reason = f"phone #{ce.device_id} SIM {ce.sim_account_id or '-'} has no active Google number"
                if gnum is not None:
                    new = (gnum.formatted, gnum.branch_id)
                    if (e.google_call_number, e.branch_id) == new and MARK not in payload:
                        counts['already correct'] += 1
                        continue
                    label = 'restored (was hidden)' if MARK in payload else 'number / branch set from the number'
                    counts[label] += 1
                    self._example(examples, label, opts, f"#{e.pk} lead {e.lead_id}: {e.google_call_number or '-'} / "
                                                         f"{e.branch.name if e.branch_id else '-'} -> {gnum.formatted} / {gnum.branch.name}")
                    payload.pop(MARK, None)
                    e.google_call_number, e.branch_id, e.payload = gnum.formatted, gnum.branch_id, payload
                    to_save.append(e)
                else:
                    if MARK in payload and not e.google_call_number:
                        counts['already hidden (not Google)'] += 1
                        continue
                    counts['hidden (not Google)'] += 1
                    self._example(examples, 'hidden (not Google)', opts,
                                  f"#{e.pk} lead {e.lead_id}: {e.google_call_number or '-'} - {reason}")
                    payload[MARK] = {'reason': reason, 'old_google_call_number': e.google_call_number}
                    e.google_call_number, e.payload = '', payload
                    to_save.append(e)
            if apply and to_save:
                with transaction.atomic():
                    LeadEnquiry.objects.bulk_update(to_save, ['google_call_number', 'branch', 'payload'], batch_size=200)

        self.stdout.write("\ncounts:")
        for k, v in counts.items():
            self.stdout.write(f"  {k}: {v}")
            for ex in examples.get(k, []):
                self.stdout.write(f"      e.g. {ex}")
        self.stdout.write("\ncalls per phone + SIM (old stored number -> calls), to map phones on the Google Call Numbers page:")
        for (dev, user, sim), stored in sorted(phones.items(), key=lambda kv: (kv[0][0] or 0, kv[0][2])):
            nums = GoogleCallNumber.objects.filter(device_id=dev, is_active=True)
            mapped_to = ', '.join(n.formatted + (f" (SIM {n.sim_account_id})" if n.sim_account_id else '') for n in nums) or 'NOT MAPPED'
            self.stdout.write(f"  phone #{dev} {user} SIM {sim or '-'}: {sum(stored.values())} calls "
                              f"{dict(stored)} | mapped: {mapped_to}")

    @staticmethod
    def _example(examples, key, opts, text):
        if len(examples[key]) < opts['examples']:
            examples[key].append(text)
