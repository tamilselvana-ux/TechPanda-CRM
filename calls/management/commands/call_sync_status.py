from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db.models import Count, Max
from django.utils import timezone

from calls.models import CallDevice
from leads.constants import GOOGLE_CALL_BRANCH_NUMBERS, get_google_call_display_for_branch


class Command(BaseCommand):
    help = "Show every Call Sync device: user, branch, Google numbers it covers, last seen / last sync."

    def handle(self, *args, **opts):
        now = timezone.now()
        devices = (CallDevice.objects.select_related('user__branch')
                   .annotate(n_calls=Count('calls'), last_call=Max('calls__started_at')))

        def ago(dt):
            if not dt:
                return 'never'
            d = now - dt
            return f"{timezone.localtime(dt):%d %b %H:%M} ({d.days}d {d.seconds // 3600}h ago)"

        covered = set()
        self.stdout.write(f"{devices.count()} Call Sync device(s)\n")
        for d in devices:
            u = d.user
            branch = u.branch.name if u.branch_id else '(no branch)'
            nums = get_google_call_display_for_branch(u.branch) if u.branch_id else ''
            if nums:
                covered.update(n.strip() for n in nums.split('/'))
            self.stdout.write(
                f"- {u.get_full_name() or u.username} [{u.role}] branch={branch} active={u.is_active}\n"
                f"    numbers:   {nums or '(branch has no Google Call number)'}\n"
                f"    google_sim={d.google_sim or '(Google calls OFF)'!s}  app={d.app_version or '-'}\n"
                f"    last seen: {ago(d.last_seen_at)}   last call sync: {ago(d.last_call_sync_at)}\n"
                f"    calls synced: {d.n_calls}   last call: {ago(d.last_call)}"
            )

        self.stdout.write("\nNumbers with NO device on that branch:")
        missing = [
            f"  {b['branch_name']}: {n}"
            for b in GOOGLE_CALL_BRANCH_NUMBERS.values() for n in b['numbers'] if n not in covered
        ]
        self.stdout.write("\n".join(missing) if missing else "  (none)")
