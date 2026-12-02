from __future__ import annotations

"""
Clean up leads that a Google Sheet connection created as duplicates.

  python manage.py cleanup_sheet_duplicates --connection 1 --since 2026-12-01T09:00:00Z            (dry run)
  python manage.py cleanup_sheet_duplicates --connection 1 --since 2026-12-01T09:00:00Z --apply

Candidates: leads created at/after --since that are mapped to the connection or carry the
connection's name as source, not already soft-deleted. For each candidate:

  * duplicate (an older, non-deleted lead has the same number in any stored form) and NO activity
    (no calls, call events, follow-ups, WhatsApp campaign sends, assignment, status change, user notes):
    its LeadEnquiry rows and sheet row mappings move to the original as repeat enquiries (one repeat
    enquiry is created if it had none), then it is soft-deleted (is_deleted=True, deleted_at, reason in
    custom_fields['sheet_duplicate_cleanup']). Never hard-deleted.
  * duplicate WITH activity: listed only, not touched.
  * not a duplicate: ".0" phone normalised; source set by the website rule (Google SEO / Google Ads /
    Website) from the row's channel / form (saved on the lead, or re-read with --refetch) - ONLY when the
    source is blank / generic or was set by the sheet / website; a lead that came from another channel
    first (Meta Ads, Facebook, Instagram, WhatsApp, Google Call, TeleCRM label, Walk-in, Manual) keeps it.
  * the repeat enquiry a merged duplicate leaves on the original carries the website source / detail.

Dry run by default; --apply writes. Idempotent: soft-deleted leads are no longer candidates and every
fix is skipped when already done.
"""

from collections import Counter
from datetime import timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from activities.models import Activity
from leads.duplicates import normalize_phone, phone_match_variants
from leads.models import GoogleSheetConnection, GoogleSheetRowMapping, Lead, LeadStatus
from leads.models_enquiry import LeadEnquiry, enquiry_source_for
from leads.sources import sheet_channel_value, sheet_form_value, sheet_website_source, source_may_be_relabelled

SYSTEM_ACTIONS = {
    'Lead Created', 'Lead Assignment Pending', 'Lead Auto-Assigned',
    'Duplicate Lead Retained (<=10 Days)', 'Lead Re-enquiry (>10 Days)',
}
MARKER = 'sheet_duplicate_cleanup'


class Command(BaseCommand):
    help = "Soft-delete untouched duplicate leads a Google Sheet created; fix .0 phones and sources of the rest."

    def add_arguments(self, parser):
        parser.add_argument('--connection', type=int, required=True, help='GoogleSheetConnection id.')
        parser.add_argument('--since', required=True, help='ISO datetime, e.g. 2026-12-01T09:00:00Z')
        parser.add_argument('--apply', action='store_true', help='Write changes (default: dry run).')
        parser.add_argument('--refetch', action='store_true',
                            help='Re-read the sheet rows (read-only) for channel / form of non-duplicates.')
        parser.add_argument('--examples', type=int, default=10)

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        self.apply = opts['apply']
        since = parse_datetime(opts['since'])
        if since is None:
            raise CommandError(f"--since is not an ISO datetime: {opts['since']!r}")
        if timezone.is_naive(since):
            since = timezone.make_aware(since, dt_timezone.utc)
        conn = GoogleSheetConnection.objects.filter(pk=opts['connection']).first()
        if conn is None:
            raise CommandError(f"GoogleSheetConnection #{opts['connection']} not found")
        self.conn = conn
        self.n_examples = opts['examples']
        self.live_rows = self._fetch_rows() if opts['refetch'] else {}

        mapped_ids = set(GoogleSheetRowMapping.objects.filter(connection=conn).values_list('lead_id', flat=True))
        candidates = list(
            Lead.objects.filter(created_at__gte=since, is_deleted=False)
            .filter(Q(id__in=mapped_ids) | Q(source=conn.name))
            .order_by('id')
        )
        counts, examples = Counter(), {}
        mode = 'APPLY' if self.apply else 'DRY RUN - nothing written'
        self.stdout.write(self.style.NOTICE(
            f"[{mode}] cleanup_sheet_duplicates connection #{conn.id} {conn.name!r} since {since.isoformat()}"))
        counts['candidates'] = len(candidates)

        for lead in candidates:
            original = self._original_for(lead)
            if original is not None:
                activity = self._activity(lead)
                if activity:
                    counts['duplicate WITH activity (listed, not touched)'] += 1
                    self._example(examples, 'duplicate WITH activity (listed, not touched)',
                                  f"#{lead.pk} {lead.name[:22]!r} {lead.phone!r} dup of #{original.pk} - {', '.join(activity)}")
                    continue
                counts['duplicate, no activity -> merged into original + soft-deleted'] += 1
                self._example(examples, 'duplicate, no activity -> merged into original + soft-deleted',
                              f"#{lead.pk} {lead.name[:22]!r} {lead.phone!r} -> original #{original.pk} "
                              f"({original.source}, {original.phone})")
                if self.apply:
                    self._merge_into(lead, original, counts)
                continue

            changes = self._fix_non_duplicate(lead, counts)
            if changes:
                counts['not a duplicate -> fixed'] += 1
                self._example(examples, 'not a duplicate -> fixed', f"#{lead.pk} {lead.name[:22]!r}: {changes}")
            else:
                counts['not a duplicate -> already fine'] += 1

        self.stdout.write("\ncounts:")
        for k, v in counts.items():
            self.stdout.write(f"  {k}: {v}")
        for k, ex in examples.items():
            self.stdout.write(f"\nexamples - {k}:")
            for e in ex:
                self.stdout.write(f"  {e}")

    # ------------------------------------------------------------------
    def _example(self, examples, key, text):
        ex = examples.setdefault(key, [])
        if len(ex) < self.n_examples:
            ex.append(text)

    def _fetch_rows(self):
        from leads.google_sheets_service import fetch_sheet_data
        headers, rows = fetch_sheet_data(self.conn.spreadsheet_id, self.conn.worksheet_name)
        return {int(r['_row_index']): r for r in (rows or []) if r.get('_row_index')}

    @staticmethod
    def _ten(phone):
        norm = normalize_phone(phone) if phone else ''
        digits = ''.join(ch for ch in str(norm or '') if ch.isdigit())
        if norm.startswith('+') and len(digits) == 11 and digits.endswith('0'):
            digits = digits[:10]          # broken "+<10 digits>0"
        return digits[-10:] if len(digits) >= 10 else ''

    def _original_for(self, lead):
        """The oldest other non-deleted lead with this number in any stored form, created before it."""
        ten = self._ten(lead.phone)
        if not ten:
            return None
        variants = phone_match_variants(ten)
        q = (Q(normalized_phone__in=variants) | Q(phone__in=variants) | Q(alternate_phone__in=variants)
             | Q(phone__endswith=ten, phone__regex=r'^(\+?91)?0?[0-9]{10}$'))
        return (Lead.objects.filter(q).exclude(pk=lead.pk).exclude(is_deleted=True)
                .filter(Q(created_at__lt=lead.created_at) | Q(created_at=lead.created_at, pk__lt=lead.pk))
                .order_by('id').first())

    @staticmethod
    def _activity(lead):
        found = []
        if lead.calls.exists():
            found.append('calls')
        if lead.call_events.exists():
            found.append('call events')
        if lead.followups.exists():
            found.append('follow-ups')
        if lead.whatsapp_campaign_entries.exists():
            found.append('WhatsApp')
        if lead.assigned_telecaller_id or lead.assigned_counselor_id or \
                lead.assignment_history.filter(to_user__isnull=False).exists():
            found.append('assigned')
        # A real status change: not the initial history row written when the lead was created.
        if lead.status != LeadStatus.NEW or lead.status_history.exclude(old_status='').exclude(
                old_status__isnull=True).exclude(old_status=F('new_status')).exists():
            found.append('status changed')
        if Activity.objects.filter(object_type='Lead', object_id=str(lead.pk)).exclude(action__in=SYSTEM_ACTIONS).exists():
            found.append('notes / user activity')
        return found

    def _merge_into(self, lead, original, counts):
        now = timezone.now()
        with transaction.atomic():
            moved = 0
            for enq in LeadEnquiry.objects.filter(lead=lead):
                enq.lead = original
                enq.is_new_lead = False
                payload = dict(enq.payload or {})
                payload['moved_from_duplicate_lead'] = lead.pk
                enq.payload = payload
                enq.save(update_fields=['lead', 'is_new_lead', 'payload'])
                moved += 1
            if not moved:
                cf = lead.custom_fields if isinstance(lead.custom_fields, dict) else {}
                # The website row's own source / detail (the original keeps ITS first source).
                website = sheet_website_source(str(cf.get('sheet_channel') or ''), str(cf.get('sheet_form') or ''),
                                               f"{self.conn.name} {self.conn.worksheet_name}")
                enq_source, enq_detail = website if website else (lead.source, lead.source_detail)
                LeadEnquiry.objects.get_or_create(
                    source=enquiry_source_for(enq_source),
                    provider_event_id=f"sheet_dup_cleanup:{lead.pk}",
                    defaults={
                        'lead': original, 'occurred_at': lead.created_at, 'branch_id': lead.branch_id,
                        'source_detail': (enq_detail or lead.source_detail or str(cf.get('sheet_form') or ''))[:255],
                        'is_new_lead': False,
                        'payload': {'moved_from_duplicate_lead': lead.pk, 'connection': self.conn.id},
                    },
                )
                counts['repeat enquiries created on originals'] += 1
            else:
                counts['enquiries moved to originals'] += moved
            counts['sheet row mappings moved'] += GoogleSheetRowMapping.objects.filter(lead=lead).update(lead=original)
            cf = dict(lead.custom_fields) if isinstance(lead.custom_fields, dict) else {}
            cf[MARKER] = {
                'reason': f"Duplicate of lead #{original.pk} created by Google Sheet connection #{self.conn.id}",
                'original_lead': original.pk, 'connection': self.conn.id, 'at': now.isoformat(),
            }
            Lead.objects.filter(pk=lead.pk).update(is_deleted=True, deleted_at=now, custom_fields=cf)

    def _fix_non_duplicate(self, lead, counts):
        updates, changes = {}, []
        norm = normalize_phone(lead.phone) if lead.phone else ''
        if norm and norm != lead.phone and not str(lead.phone).startswith('NoPhone-'):
            updates['phone'] = norm
            updates['normalized_phone'] = norm
            changes.append(f"phone {lead.phone!r} -> {norm!r}")

        cf = lead.custom_fields if isinstance(lead.custom_fields, dict) else {}
        mapping = GoogleSheetRowMapping.objects.filter(connection=self.conn, lead=lead).order_by('id').first()
        row = self.live_rows.get(mapping.row_index) if (mapping and self.live_rows) else None
        if row is not None:
            channel, form, known = sheet_channel_value(row), sheet_form_value(row), True
        else:
            channel, form = str(cf.get('sheet_channel') or ''), str(cf.get('sheet_form') or '')
            known = bool(channel or form)
        if known and not source_may_be_relabelled(lead.source, [self.conn.name]):
            counts['not a duplicate: first source from another channel (kept)'] += 1
        elif known:
            website = sheet_website_source(channel, form, f"{self.conn.name} {self.conn.worksheet_name}")
            new_source, new_detail = website if website else ('Google Sheets', '')
            if (new_source, new_detail) != (lead.source, lead.source_detail):
                updates['source'], updates['source_detail'] = new_source, new_detail
                changes.append(f"source {lead.source!r} -> {new_source!r} ({new_detail!r})")
        elif lead.source == self.conn.name:
            counts['not a duplicate: source left (channel unknown, use --refetch)'] += 1

        if updates and self.apply:
            try:
                with transaction.atomic():
                    Lead.objects.filter(pk=lead.pk).update(**updates)
            except IntegrityError as exc:   # e.g. normalized_phone unique clash: report, keep going
                counts['not a duplicate: update skipped (integrity error)'] += 1
                return f"SKIPPED ({exc})"
        return '; '.join(changes)
