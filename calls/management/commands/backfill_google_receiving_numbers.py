from __future__ import annotations

"""
Backfill receiving_number on OLD (unverified) Google calls, learned from VERIFIED ones. Dry run by default.

  python manage.py backfill_google_receiving_numbers [--apply]

1. Learn: from verified calls (Call Sync v1.3+ sent receiving_number = an active Google number), which Google
   number each phone + SIM (CallDevice + sim_account_id) takes.
2. Fix: unverified calls (no receiving_number) from a phone + SIM that maps to exactly ONE Google number get
   that number on the CallEvent; their Google Call enquiry gets the number's branch, the formatted Google
   number and payload receiving_number (so the Google Call Leads page counts it as verified), marked
   receiving_number_source = "learned".
   Never guesses: a phone + SIM seen with 2+ numbers, a call without a SIM id, or a phone + SIM never seen on a
   verified call is listed and left alone.
Dry run prints, per Google number, how many old calls would be fixed, and the phone + SIM pairs it can't map.
"""

from collections import Counter, defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from calls.models import CallEvent, GoogleCallNumber

LEARNED = 'learned from verified calls on the same phone + SIM (backfill_google_receiving_numbers)'


def _enquiry_id(ce) -> str:
    return f"gcall_{ce.device_id}_{ce.raw_number}_{ce.started_at.isoformat()}"


class Command(BaseCommand):
    help = "Learn phone + SIM -> Google number from verified calls and backfill old unverified calls (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help="Write the receiving numbers (default: dry run).")

    def handle(self, *args, **opts):
        apply = opts['apply']
        w = self.stdout.write
        numbers = {n.number: n for n in GoogleCallNumber.objects.filter(is_active=True).select_related('branch')}

        # 1. learn phone + SIM -> Google number(s) from verified calls
        learned = defaultdict(Counter)
        for dev_id, sim, num in (CallEvent.objects.exclude(receiving_number__in=['', '?'])
                                 .values_list('device_id', 'sim_account_id', 'receiving_number')):
            if num in numbers and sim:
                learned[(dev_id, sim)][num] += 1

        # 2. plan the unverified calls
        per_number = Counter()
        per_number_enq = Counter()
        unmapped = defaultdict(lambda: {'calls': 0, 'reason': ''})
        plan = []
        unverified = (CallEvent.objects.filter(receiving_number='').select_related('device__user')
                      .order_by('device_id', 'sim_account_id', 'started_at'))
        from leads.models_enquiry import EnquirySource, LeadEnquiry
        for ce in unverified:
            key = (ce.device_id, ce.sim_account_id)
            seen = learned.get(key)
            if not ce.sim_account_id:
                reason = 'no SIM id on the call'
            elif not seen:
                reason = 'no verified call from this phone + SIM yet'
            elif len(seen) > 1:
                reason = 'seen with ' + ', '.join(numbers[n].formatted for n in sorted(seen)) + ' - not guessing'
            else:
                num = next(iter(seen))
                enq = LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL,
                                                 provider_event_id=_enquiry_id(ce)).first()
                plan.append((ce, num, enq))
                per_number[num] += 1
                per_number_enq[num] += int(enq is not None)
                continue
            user = ce.device.user
            label = (f"phone #{ce.device_id} {user.get_full_name() or user.username} "
                     f"(app {ce.device.app_version or '-'}) SIM {ce.sim_account_id or '-'}")
            unmapped[label]['calls'] += 1
            unmapped[label]['reason'] = reason

        w(f"{'APPLY' if apply else 'DRY RUN'}: learned {len(learned)} phone + SIM pair(s) from verified calls.\n")
        w("Old (unverified) calls that would get a Google number:" if not apply else "Old calls fixed:")
        if not per_number:
            w("  (none)")
        for num in sorted(per_number, key=lambda n: (numbers[n].branch.name if numbers[n].branch_id else '', n)):
            n = numbers[num]
            w(f"  {n.formatted} ({n.branch.name if n.branch_id else 'no branch'}): {per_number[num]} call(s), "
              f"{per_number_enq[num]} with a Google Call enquiry")

        w("\nPhone + SIM pairs it can't map (left alone):")
        if not unmapped:
            w("  (none)")
        for label, info in sorted(unmapped.items()):
            w(f"  {label}: {info['calls']} call(s) - {info['reason']}")

        if apply:
            with transaction.atomic():
                for ce, num, enq in plan:
                    n = numbers[num]
                    CallEvent.objects.filter(pk=ce.pk, receiving_number='').update(receiving_number=num)
                    if enq is not None:
                        payload = dict(enq.payload) if isinstance(enq.payload, dict) else {}
                        payload['receiving_number'] = num
                        payload['receiving_number_source'] = LEARNED
                        enq.payload = payload
                        enq.branch = n.branch
                        enq.google_call_number = n.formatted
                        enq.save(update_fields=['payload', 'branch', 'google_call_number'])
            w(f"\nFixed {len(plan)} call(s).")
        else:
            w(f"\nWould fix {len(plan)} call(s). Dry run: nothing changed. Run with --apply to write.")
