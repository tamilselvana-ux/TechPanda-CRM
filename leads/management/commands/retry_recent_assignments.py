from __future__ import annotations

"""
Scheduler job (every 10 minutes, scheduler container): run the assignment engine on Pending /
Unassigned leads without an owner, created in the last ALLOCATION_RETRY_DAYS days (default 3).
Never older leads, never soft-deleted leads. Logs one line with the counts per run.

  python manage.py retry_recent_assignments            (writes)
  python manage.py retry_recent_assignments --dry-run  (counts only)
"""

import logging

from django.core.management.base import BaseCommand

from leads.allocation_rules import retry_candidates, retry_days
from leads.assignment import retry_pending_assignments

logger = logging.getLogger('crm')


class Command(BaseCommand):
    help = "Assign Pending/Unassigned leads from the last ALLOCATION_RETRY_DAYS days (default 3)."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Only count the candidates.')

    def handle(self, *args, **opts):
        days = retry_days()
        candidates = retry_candidates(days=days).count()
        if opts['dry_run']:
            msg = f"retry_recent_assignments [dry run]: {candidates} candidate lead(s) from the last {days} day(s)."
        else:
            assigned, pending = retry_pending_assignments(days=days) if candidates else (0, 0)
            msg = (f"retry_recent_assignments: {candidates} candidate(s) from the last {days} day(s), "
                   f"{assigned} assigned, {pending} still pending.")
        logger.info(msg)
        self.stdout.write(msg)
