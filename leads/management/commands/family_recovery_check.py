from __future__ import annotations

"""
READ-ONLY check of the "original_deleted" group of recover_family_duplicates (never writes; the run is wrapped in
a transaction that is always rolled back).

For each phone in that group (FAMILY_MEMBER_POTENTIAL_DUPLICATE records whose kept lead is missing or deleted):
  - a live lead owns that phone -> "OK: live lead #id name";
  - none -> the DuplicateLeadRecord id(s), name and branch, so a human can recreate the student.

Usage: python manage.py family_recovery_check
"""

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from leads.intake import own_phone_q
from leads.management.commands.recover_family_duplicates import FAMILY, _record_phone, _submitted_at, classify
from leads.models import DuplicateLeadRecord, Lead


class Command(BaseCommand):
    help = "READ-ONLY: for each phone in recover_family_duplicates' original_deleted group, is there a live lead?"

    def handle(self, *args, **opts):
        with transaction.atomic():
            try:
                self._check()
            finally:
                transaction.set_rollback(True)          # read-only, even by accident

    def _check(self):
        w = self.stdout.write
        by_phone = defaultdict(list)
        for rec in DuplicateLeadRecord.objects.filter(action_taken=FAMILY).select_related('branch').order_by('id'):
            if classify(rec) == 'original_deleted':
                by_phone[_record_phone(rec)].append(rec)

        w(f"original_deleted group: {sum(len(v) for v in by_phone.values())} record(s), {len(by_phone)} phone(s)\n")
        missing = 0
        for phone, recs in sorted(by_phone.items()):
            live = Lead.objects.filter(own_phone_q(phone)).order_by('id').first() if phone else None
            if live:
                w(f"  {phone}: OK - live lead #{live.pk} {live.name!r} "
                  f"({live.branch.name if live.branch_id else 'no branch'})")
                continue
            missing += 1
            w(f"  {phone or '(no phone)'}: NO live lead")
            for rec in recs:
                when = _submitted_at(rec)
                branch = rec.branch.name if rec.branch_id else (rec.branch_name or '-')
                w(f"      record {rec.id}: {rec.name!r} branch={branch} "
                  f"submitted={timezone.localtime(when).strftime('%Y-%m-%d %H:%M') if when else '-'}")
        w(f"\n{len(by_phone) - missing} phone(s) have a live lead, {missing} have none.")
        w("Read-only: nothing was changed.")
