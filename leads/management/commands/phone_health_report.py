from __future__ import annotations

"""
READ-ONLY phone health report (never writes; runs inside a transaction that is always rolled back).

  a) '91' + [6-9] look-alikes: live leads whose 10-digit phone looks like '91' + the first 8 digits of a real
     mobile (e.g. 9193609690 for 9360969029). A real mobile can also start with 91, so these are candidates;
     STRONG = another live lead's own / alternate phone starts with the candidate's last 8 digits (the full
     number is known).
  b) live leads whose 10-digit phone does NOT start with 6-9 (likely spreadsheet ".0" victims, e.g.
     919360969029.0 stored as 3609690290), with source and created date.
  c) DuplicateLeadRecord rows (default 13157, 13197): source and provider_event_id.

Usage: python manage.py phone_health_report [--limit 200] [--dup-ids 13157,13197]
"""

import re

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from leads.models import DuplicateLeadRecord, Lead

LOOKALIKE = re.compile(r'^91[6-9]\d{7}$')
TEN = re.compile(r'^\d{10}$')


def _ten(value) -> str:
    digits = re.sub(r'\D', '', str(value or ''))
    return digits if len(digits) == 10 else ''


def _when(dt) -> str:
    return timezone.localtime(dt).strftime('%Y-%m-%d %H:%M') if dt else '-'


class Command(BaseCommand):
    help = "READ-ONLY: phone look-alikes ('91'+8 digits), 10-digit phones not starting 6-9, and duplicate-record sources."

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=200, help="Rows listed per section (counts are always complete).")
        parser.add_argument('--dup-ids', default='13157,13197', help="DuplicateLeadRecord ids for section c (comma list).")

    def handle(self, *args, **opts):
        with transaction.atomic():
            try:
                self._report(opts['limit'], [int(x) for x in str(opts['dup_ids']).split(',') if x.strip().isdigit()])
            finally:
                transaction.set_rollback(True)          # never keep anything, even by accident

    def _report(self, limit, dup_ids):
        w = self.stdout.write
        rows = list(Lead.objects.values_list('id', 'name', 'phone', 'normalized_phone', 'alternate_phone',
                                             'source', 'created_at').iterator(chunk_size=2000))
        w(f"Live leads: {len(rows)}")

        # index: first 8 digits -> {(full 10-digit number, lead id, own|alternate)}
        by_prefix = {}
        for pk, _name, phone, norm, alt, _src, _created in rows:
            own = _ten(norm) or _ten(phone)
            if own:
                by_prefix.setdefault(own[:8], set()).add((own, pk, 'own'))
            alt10 = _ten(alt)
            if alt10:
                by_prefix.setdefault(alt10[:8], set()).add((alt10, pk, 'alternate'))

        # a) look-alikes
        lookalikes = []
        for pk, name, phone, norm, _alt, src, created in rows:
            p = _ten(norm) or _ten(phone)
            if LOOKALIKE.match(p):
                full = sorted(x for x in by_prefix.get(p[2:], set()) if x[1] != pk and x[0] != p)
                lookalikes.append((pk, name, p, src, created, full))
        strong = [x for x in lookalikes if x[5]]
        w(f"\na) '91'+[6-9] look-alikes: {len(lookalikes)}  (STRONG, full number on another lead: {len(strong)})")
        for pk, name, p, src, created, full in (strong + [x for x in lookalikes if not x[5]])[:limit]:
            mark = 'STRONG' if full else '      '
            where = '; '.join(f"{num} on #{lid} ({kind})" for num, lid, kind in full)
            w(f"  {mark} #{pk} {p} {name[:40]!r} source={src or '-'} created={_when(created)}"
              + (f"  full number: {where}" if where else ''))

        # b) 10-digit phones not starting with 6-9
        bad = []
        for pk, name, phone, norm, _alt, src, created in rows:
            p = _ten(norm) or _ten(phone)
            if p and TEN.match(p) and p[0] not in '6789':
                bad.append((pk, name, p, src, created))
        w(f"\nb) 10-digit phones not starting with 6-9 (likely '.0' victims): {len(bad)}")
        for pk, name, p, src, created in bad[:limit]:
            w(f"  #{pk} {p} {name[:40]!r} source={src or '-'} created={_when(created)}")

        # c) duplicate records
        w(f"\nc) DuplicateLeadRecord {', '.join(map(str, dup_ids)) or '(none)'}:")
        found = {d.pk: d for d in DuplicateLeadRecord.objects.filter(pk__in=dup_ids)}
        for rid in dup_ids:
            d = found.get(rid)
            if d is None:
                w(f"  {rid}: not found")
                continue
            w(f"  {rid}: source={d.source or '-'} provider_event_id={d.provider_event_id or '-'} "
              f"phone={d.phone} name={d.name!r} action={d.action_taken or '-'} "
              f"original_lead=#{d.original_lead_id or '-'} submitted={_when(d.submitted_at)}")

        if len(lookalikes) > limit or len(bad) > limit:
            w(f"\n(lists capped at --limit {limit}; counts above are complete)")
        w("\nRead-only: nothing was changed.")
