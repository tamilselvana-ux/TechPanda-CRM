from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db.models import Count, Max
from django.utils import timezone

from calls.models import CallDevice, RejectedCall, RejectedCallReason
from leads.constants import GOOGLE_CALL_BRANCH_NUMBERS, get_google_call_display_for_branch


class Command(BaseCommand):
    help = ("Show every Call Sync device: user, branch, Google numbers it covers, last seen / last sync, "
            "and the calls the CRM refused (count + reasons).")

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=7, help="Refused calls: also count the last N days (default 7).")

    def handle(self, *args, **opts):
        now = timezone.now()
        devices = (CallDevice.objects.select_related('user__branch')
                   .annotate(n_calls=Count('calls'), last_call=Max('calls__started_at')))

        def ago(dt):
            if not dt:
                return 'never'
            d = now - dt
            return f"{timezone.localtime(dt):%d %b %H:%M} ({d.days}d {d.seconds // 3600}h ago)"

        since = now - timezone.timedelta(days=opts['days'])
        reason_label = dict(RejectedCallReason.choices)

        def masked(num):
            digits = ''.join(ch for ch in num if ch.isdigit())
            return f"...{digits[-4:]}" if len(digits) >= 4 else (num or '(no number)')

        def refused_lines(device):
            rows = RejectedCall.objects.filter(device=device)
            total = rows.count()
            if not total:
                return ["    refused calls: none"]
            recent = rows.filter(last_seen_at__gte=since).count()
            by_reason = rows.values('reason_code').annotate(n=Count('id')).order_by('-n')
            reasons = ", ".join(f"{reason_label.get(r['reason_code'], r['reason_code'])}: {r['n']}" for r in by_reason)
            out = [f"    refused calls: {total} (last {opts['days']} days: {recent}) - {reasons}"]
            for r in rows.order_by('-last_seen_at')[:3]:
                when = f"{timezone.localtime(r.started_at):%d %b %H:%M}" if r.started_at else 'unknown time'
                reason = r.reason.replace(r.raw_number, masked(r.raw_number)) if r.raw_number else r.reason
                out.append(f"      {masked(r.raw_number)} at {when}: {reason} (sent {r.times_seen}x)")
            return out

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
            self.stdout.write("\n".join(refused_lines(d)))

        self.stdout.write("\nNumbers with NO device on that branch:")
        missing = [
            f"  {b['branch_name']}: {n}"
            for b in GOOGLE_CALL_BRANCH_NUMBERS.values() for n in b['numbers'] if n not in covered
        ]
        self.stdout.write("\n".join(missing) if missing else "  (none)")
        self._by_google_number(now)

    def _by_google_number(self, now):
        """
        Read-only. Per active Google number: verified calls (receiving_number = the number) today / 7 days, the
        last call and the phones that sent them; per branch: unverified Google calls (no receiving_number, number
        guessed from the phone / SIM) today / 7 days.
        """
        from datetime import datetime, time, timedelta
        from django.db.models import Q
        from calls.models import CallEvent, GoogleCallNumber
        from leads.models_enquiry import EnquirySource, LeadEnquiry
        w = self.stdout.write
        today = timezone.make_aware(datetime.combine(timezone.localdate(), time.min))
        week = today - timedelta(days=6)

        w("\nBy Google number (verified: the app reported the number the call rang on):")
        numbers = list(GoogleCallNumber.objects.filter(is_active=True).select_related('branch')
                       .order_by('branch__name', 'number'))
        if not numbers:
            w("  (no active Google numbers)")
        for n in numbers:
            agg = CallEvent.objects.filter(receiving_number=n.number).aggregate(
                today=Count('id', filter=Q(started_at__gte=today)),
                week=Count('id', filter=Q(started_at__gte=week)), last=Max('started_at'))
            label = f"  {n.formatted} ({n.branch.name if n.branch_id else 'no branch'})"
            if not agg['week']:
                w(f"{label}: NO CALLS in 7 days (last call: {self._when(agg['last'])})")
                continue
            senders = [f"{d.user.get_full_name() or d.user.username} (app {d.app_version or '-'})"
                       for d in CallDevice.objects.filter(calls__receiving_number=n.number,
                                                          calls__started_at__gte=week)
                       .select_related('user').distinct()]
            w(f"{label}: today {agg['today']}, 7 days {agg['week']}, last call {self._when(agg['last'])}; "
              f"sent by {', '.join(senders) or '-'}")

        w("\nUnverified Google calls by branch (no receiving_number: number guessed from the phone / SIM):")
        rows = list(LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL, occurred_at__gte=week)
                    .filter(~Q(payload__has_key='receiving_number') | Q(payload__receiving_number=''))
                    .values('branch__name')
                    .annotate(today=Count('id', filter=Q(occurred_at__gte=today)), week=Count('id'))
                    .order_by('branch__name'))
        if not rows:
            w("  (none in 7 days)")
        for r in rows:
            w(f"  {r['branch__name'] or 'no branch'}: today {r['today']}, 7 days {r['week']}")

    @staticmethod
    def _when(dt):
        return timezone.localtime(dt).strftime('%d %b %H:%M') if dt else 'never'
