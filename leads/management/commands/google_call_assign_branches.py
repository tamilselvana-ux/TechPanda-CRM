from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction

from leads.constants import format_google_call_number, resolve_branch_for_google_number
from leads.models import Lead


class Command(BaseCommand):
    help = (
        "Set lead.branch from the branch Google Call number for leads that have a "
        "google_call_number but no branch (branch_source='google_number'). Fills blanks only; "
        "does not touch assignment."
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report only, change nothing.')
        parser.add_argument('--verbose-list', action='store_true', help='Print every lead.')

    def handle(self, *args, **opts):
        dry = opts['dry_run']
        qs = Lead.objects.filter(branch__isnull=True).exclude(google_call_number='').order_by('id')

        cache = {}
        per_branch = Counter()
        unresolved = Counter()
        updates = []
        for lead in qs.iterator(chunk_size=500):
            num = lead.google_call_number
            if num not in cache:
                cache[num] = resolve_branch_for_google_number(num)
            branch = cache[num]
            if branch is None:
                unresolved[format_google_call_number(num)] += 1
                continue
            lead.branch = branch
            lead.branch_source = 'google_number'
            updates.append(lead)
            per_branch[f"{branch.name} ({format_google_call_number(num)})"] += 1
            if opts['verbose_list']:
                self.stdout.write(f"  #{lead.pk} {lead.name[:30]!r}: {num} -> {branch.name}")

        self.stdout.write(self.style.NOTICE(
            f"{'[DRY RUN] Would set' if dry else 'Setting'} branch on {len(updates)} of {qs.count()} "
            f"Google Call leads with no branch"
        ))
        for k, n in per_branch.most_common():
            self.stdout.write(f"  {k}: {n}")
        if unresolved:
            self.stdout.write(self.style.WARNING(f"  No CRM branch found for: {dict(unresolved)}"))

        if dry or not updates:
            return
        with transaction.atomic():
            # bulk_update: no save() signals, no re-assignment, updated_at untouched.
            Lead.objects.bulk_update(updates, ['branch', 'branch_source'], batch_size=500)
        self.stdout.write(self.style.SUCCESS(f"Updated {len(updates)} leads."))
