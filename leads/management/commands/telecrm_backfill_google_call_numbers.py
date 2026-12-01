from __future__ import annotations

import logging
from collections import defaultdict
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from leads.models import Lead
from leads.constants import (
    GOOGLE_CALL_BRANCH_NUMBERS,
    get_google_call_numbers_for_branch,
    get_google_call_info_by_number,
    format_google_call_number,
    clean_google_phone_digits,
)
from calls.models import CallDevice, CallEvent

log = logging.getLogger('crm')


class Command(BaseCommand):
    help = ("DEPRECATED: use backfill_lead_enquiries (Google Call Leads now lists LeadEnquiry rows). "
            "Backfill google_call_number for existing Google Call leads using CallEvents and branch mappings")

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Simulate backfill without modifying database records',
        )
        parser.add_argument(
            '--batch',
            type=int,
            default=500,
            help='Batch size for bulk updates (default: 500)',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=0,
            help='Maximum number of records to process (0 = all)',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        batch_size = options['batch']
        limit = options['limit']

        self.stdout.write(self.style.NOTICE(
            f"Starting Google Call numbers backfill (dry_run={dry_run}, batch_size={batch_size})..."
        ))

        # Query all leads that qualify as Google Call leads but don't yet have google_call_number populated
        target_qs = Lead.objects.filter(
            Q(google_call_number='') | Q(google_call_number__isnull=True)
        ).filter(
            Q(source__iexact='Google Call') |
            Q(platform__iexact='google') |
            Q(channel__name__icontains='Google Call') |
            Q(custom_fields__provider_event_id__startswith='gcall_') |
            Q(call_events__isnull=False)
        ).distinct().select_related('branch', 'channel').prefetch_related('call_events__device__user__branch')

        if limit > 0:
            target_qs = target_qs[:limit]

        total_candidates = target_qs.count()
        self.stdout.write(f"Found {total_candidates} candidate Google Call leads to inspect.")

        updated_count = 0
        skipped_count = 0
        breakdown_by_branch = defaultdict(int)
        breakdown_by_number = defaultdict(int)

        to_update = []

        for lead in target_qs.iterator(chunk_size=batch_size):
            resolved_number = ''

            # 1. Inspect linked CallEvents
            events = list(lead.call_events.all())
            if events:
                first_event = events[0]
                device_user = getattr(getattr(first_event, 'device', None), 'user', None)
                event_branch = getattr(device_user, 'branch', None) or lead.branch
                sim_id = getattr(first_event, 'sim_account_id', '')
                if event_branch:
                    resolved_number = get_google_call_numbers_for_branch(event_branch, sim_account_id=sim_id)

            # 2. Inspect custom_fields for provider_event_id containing device_id
            if not resolved_number:
                cf = lead.custom_fields or {}
                if isinstance(cf, dict):
                    # Check explicit keys first
                    for k in ('google_call_number', 'destination_number', 'raw_number', 'sim_number'):
                        val = str(cf.get(k) or '').strip()
                        if val and get_google_call_info_by_number(val):
                            resolved_number = format_google_call_number(val)
                            break

                    if not resolved_number:
                        peid = str(cf.get('provider_event_id') or '').strip()
                        if peid.startswith('gcall_'):
                            parts = peid.split('_')
                            if len(parts) >= 2 and parts[1].isdigit():
                                dev_id = int(parts[1])
                                dev = CallDevice.objects.filter(pk=dev_id).select_related('user__branch').first()
                                if dev and dev.user and dev.user.branch:
                                    resolved_number = get_google_call_numbers_for_branch(dev.user.branch)

                    # Check preferred/base branch in custom fields
                    if not resolved_number:
                        pref_branch = cf.get('telecrm_preferred_branch') or cf.get('telecrm_base_branch')
                        if pref_branch:
                            resolved_number = get_google_call_numbers_for_branch(pref_branch)

            # 3. Fallback to lead.branch
            if not resolved_number and lead.branch:
                resolved_number = get_google_call_numbers_for_branch(lead.branch)

            if resolved_number:
                lead.google_call_number = resolved_number
                to_update.append(lead)
                updated_count += 1
                b_name = getattr(lead.branch, 'name', 'Unknown')
                breakdown_by_branch[b_name] += 1
                breakdown_by_number[resolved_number] += 1
            else:
                skipped_count += 1

            if len(to_update) >= batch_size:
                if not dry_run:
                    Lead.objects.bulk_update(to_update, ['google_call_number'])
                to_update = []

        if to_update and not dry_run:
            Lead.objects.bulk_update(to_update, ['google_call_number'])

        action_label = "Would update" if dry_run else "Successfully updated"
        self.stdout.write(self.style.SUCCESS(
            f"\nBackfill Complete: {action_label} {updated_count} leads ({skipped_count} skipped/unresolved)."
        ))

        self.stdout.write("\nBreakdown by Branch:")
        for b, count in sorted(breakdown_by_branch.items()):
            self.stdout.write(f"  {b}: {count} leads")

        self.stdout.write("\nBreakdown by Google Call Number:")
        for num, count in sorted(breakdown_by_number.items()):
            self.stdout.write(f"  {num}: {count} leads")
