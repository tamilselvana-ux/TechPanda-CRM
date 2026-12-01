from __future__ import annotations

"""
Backfill LeadEnquiry rows for history recorded before the enquiry log existed.

  a) one is_new_lead=True enquiry per Lead (occurred_at = lead.created_at)
  b) one repeat enquiry per DuplicateLeadRecord (incoming / re-enquiry duplicates only)
  c) one google_call enquiry per Call Sync CallEvent not already covered by a) or b)

Dry run by default; --apply writes. Idempotent: running it again adds nothing.
Memory stays flat: keyset batches (id > last ORDER BY id LIMIT --batch) of values_list rows,
because PyMySQL buffers a whole result set client-side even with .iterator().
"""

import time
from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models.fields.json import KeyTextTransform

from calls.models import CallEvent
from leads.constants import get_google_call_numbers_for_branch
from leads.models import DuplicateLeadRecord, Lead
from leads.models_enquiry import EnquirySource, LeadEnquiry, enquiry_source_for

ENQUIRY_DUP_TYPES = ('INCOMING_DUPLICATE', 'REENQUIRY_DUPLICATE')


def _keyset(qs, fields, batch):
    """Yield lists of value tuples (first field must be the pk) in id order, `batch` at a time."""
    last = 0
    while True:
        rows = list(qs.filter(pk__gt=last).order_by('pk').values_list(*fields)[:batch])
        if not rows:
            return
        yield rows
        last = rows[-1][0]


class Command(BaseCommand):
    help = (
        "Backfill LeadEnquiry from existing Leads, DuplicateLeadRecords and Call Sync calls. "
        "Dry run unless --apply. Idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write enquiries (default is a dry run).')
        parser.add_argument('--dry-run', action='store_true', default=True,
                            help='Report only (the default; kept for clarity).')
        parser.add_argument('--batch', type=int, default=2000, help='Rows per batch (default 2000).')
        parser.add_argument('--only', default='leads,duplicates,calls',
                            help='Comma list of parts to run: leads,duplicates,calls (default all).')

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        self.apply = opts['apply']
        self.batch = max(100, opts['batch'])
        parts = {p.strip() for p in opts['only'].split(',') if p.strip()}
        self.planned = set()          # (source, provider_event_id) planned this run (exact dry-run counts)
        self.planned_new = set()      # lead ids given a new-lead enquiry this run
        self.by_source = Counter()    # enquiries added / would add, per source
        mode = 'APPLY' if self.apply else 'DRY RUN'
        self.stdout.write(self.style.NOTICE(f"[{mode}] backfill_lead_enquiries batch={self.batch} parts={sorted(parts)}"))

        t0 = time.monotonic()
        self.call_info = self._timed('call map (Google number per Call Sync event)', self._load_call_map)
        if 'leads' in parts:
            self._timed('a) leads (new-lead enquiries)', self._leads)
        if 'duplicates' in parts:
            self._timed('b) duplicate records (repeat enquiries)', self._duplicates)
        if 'calls' in parts:
            self._timed('c) Call Sync calls (google_call)', self._calls)

        verb = 'Added' if self.apply else 'Would add'
        self.stdout.write(self.style.SUCCESS(f"\n{verb} {sum(self.by_source.values())} enquiries in {time.monotonic() - t0:.1f}s"))
        for src, n in self.by_source.most_common():
            self.stdout.write(f"  {src:13} {n}")

    def _timed(self, label, fn):
        start = time.monotonic()
        result = fn()
        stats = result[1] if isinstance(result, tuple) else result
        self.stdout.write(f"\n{label}: {time.monotonic() - start:.1f}s")
        for k, v in stats.items():
            self.stdout.write(f"  {k}: {v}")
        return result[0] if isinstance(result, tuple) else result

    @staticmethod
    def _call_event_id(device_id, raw, started_at):
        # Same id ingest_calls() gives intake_lead() (lead.custom_fields / DuplicateLeadRecord).
        return f"gcall_{device_id}_{raw}_{started_at.isoformat()}"[:128]

    def _load_call_map(self):
        """event id -> (google number, branch id) for every Call Sync call (one small tuple per call)."""
        info, stats = {}, Counter()
        fields = ('id', 'device_id', 'raw_number', 'started_at', 'sim_account_id',
                  'device__user__branch_id', 'device__user__branch__name')
        for rows in _keyset(CallEvent.objects.all(), fields, self.batch):
            for _cid, device_id, raw, started_at, sim, branch_id, branch_name in rows:
                num = get_google_call_numbers_for_branch(branch_name, sim_account_id=sim)[:50] if branch_name else ''
                info[self._call_event_id(device_id, raw, started_at)] = (num, branch_id)
                stats['calls mapped' if num else 'calls without a branch number'] += 1
        return info, stats

    def _fill_from_call(self, obj):
        """Fill a google_call enquiry's blank number / branch from its Call Sync event."""
        if obj.source != EnquirySource.GOOGLE_CALL or not obj.provider_event_id:
            return
        num, branch_id = self.call_info.get(obj.provider_event_id, ('', None))
        if num and not obj.google_call_number:
            obj.google_call_number = num
        if branch_id and not obj.branch_id:
            obj.branch_id = branch_id

    def _keep(self, source, event_id):
        """False if this (source, event id) is already taken in this run."""
        if not event_id:
            return True
        key = (source, event_id)
        if key in self.planned:
            return False
        self.planned.add(key)
        return True

    def _existing_events(self, source, event_ids):
        ids = [e for e in event_ids if e]
        if not ids:
            return set()
        return set(LeadEnquiry.objects.filter(source=source, provider_event_id__in=ids)
                   .values_list('provider_event_id', flat=True))

    def _write(self, objs):
        for o in objs:
            self.by_source[o.source] += 1
        if self.apply and objs:
            with transaction.atomic():
                LeadEnquiry.objects.bulk_create(objs, batch_size=self.batch, ignore_conflicts=True)

    # ------------------------------------------------------------------ a) leads
    def _leads(self):
        stats = Counter()
        qs = Lead.objects.annotate(evt=KeyTextTransform('provider_event_id', 'custom_fields'))
        fields = ('id', 'source', 'channel__name', 'platform', 'created_at', 'branch_id', 'google_call_number', 'evt')
        for rows in _keyset(qs, fields, self.batch):
            ids = [r[0] for r in rows]
            have = set(LeadEnquiry.objects.filter(lead_id__in=ids, is_new_lead=True).values_list('lead_id', flat=True))
            objs = []
            by_src_events = {}
            for lid, source, channel, platform, created_at, branch_id, gcn, evt in rows:
                stats['leads scanned'] += 1
                if lid in have:
                    stats['already have a new-lead enquiry'] += 1
                    continue
                src = enquiry_source_for(source, channel, platform)
                evt = str(evt or '').strip()[:128]
                by_src_events.setdefault(src, []).append(evt)
                objs.append(LeadEnquiry(
                    lead_id=lid, source=src, occurred_at=created_at, branch_id=branch_id,
                    google_call_number=(gcn or '')[:50], provider_event_id=evt, is_new_lead=True,
                    payload={'backfill': 'lead', 'lead_source': source or '', 'channel': channel or ''},
                ))
            taken = {(s, e) for s, evts in by_src_events.items() for e in self._existing_events(s, evts)}
            keep = []
            for o in objs:
                if (o.source, o.provider_event_id) in taken or not self._keep(o.source, o.provider_event_id):
                    stats['event already logged'] += 1
                    continue
                self._fill_from_call(o)
                keep.append(o)
                self.planned_new.add(o.lead_id)
            stats['to add'] += len(keep)
            self._write(keep)
        return stats

    # ------------------------------------------------------------------ b) duplicate records
    def _duplicates(self):
        stats = Counter()
        qs = (DuplicateLeadRecord.objects.filter(record_type__in=ENQUIRY_DUP_TYPES)
              .annotate(gcn=KeyTextTransform('google_call_number', 'data_payload')))
        stats['non-enquiry records skipped (merge archive / promoted)'] = (
            DuplicateLeadRecord.objects.exclude(record_type__in=ENQUIRY_DUP_TYPES).count())
        fields = ('id', 'original_lead_id', 'normalized_phone', 'source', 'submitted_at', 'branch_id',
                  'provider_event_id', 'action_taken', 'gcn')
        for rows in _keyset(qs, fields, self.batch):
            ids = [r[0] for r in rows]
            have = set(LeadEnquiry.objects.filter(duplicate_record_id__in=ids).values_list('duplicate_record_id', flat=True))
            # Orphaned records (original lead deleted / merged): find the lead by phone.
            phones = {r[2] for r in rows if not r[1] and r[2]}
            by_phone = {}
            if phones:
                for ph, lid in Lead.objects.filter(normalized_phone__in=phones).order_by('id').values_list('normalized_phone', 'id'):
                    by_phone.setdefault(ph, lid)
            objs, by_src_events = [], {}
            for did, lead_id, phone, source, submitted_at, branch_id, evt, action, gcn in rows:
                stats['records scanned'] += 1
                if did in have:
                    stats['already logged'] += 1
                    continue
                if not lead_id:
                    lead_id = by_phone.get(phone)
                    if not lead_id:
                        stats['no lead (original deleted, phone not found) - skipped'] += 1
                        continue
                    stats['orphan matched to lead by phone'] += 1
                src = enquiry_source_for(source)
                evt = str(evt or '').strip()[:128]
                by_src_events.setdefault(src, []).append(evt)
                objs.append(LeadEnquiry(
                    lead_id=lead_id, source=src, occurred_at=submitted_at, branch_id=branch_id,
                    google_call_number=str(gcn or '')[:50], provider_event_id=evt, is_new_lead=False,
                    duplicate_record_id=did,
                    payload={'backfill': 'duplicate_record', 'action_taken': action or '', 'dup_source': source or ''},
                ))
            taken = {(s, e) for s, evts in by_src_events.items() for e in self._existing_events(s, evts)}
            keep = []
            for o in objs:
                if (o.source, o.provider_event_id) in taken or not self._keep(o.source, o.provider_event_id):
                    stats['event already logged'] += 1
                    continue
                self._fill_from_call(o)
                keep.append(o)
            stats['to add'] += len(keep)
            self._write(keep)
        return stats

    # ------------------------------------------------------------------ c) Call Sync calls
    def _calls(self):
        stats = Counter()
        src = EnquirySource.GOOGLE_CALL
        qs = CallEvent.objects.exclude(lead=None)
        fields = ('id', 'lead_id', 'device_id', 'raw_number', 'started_at', 'is_new_lead', 'sim_account_id',
                  'call_type', 'duration_sec', 'device__user__branch_id', 'device__user__branch__name')
        for rows in _keyset(qs, fields, self.batch):
            built = []
            for (cid, lead_id, device_id, raw, started_at, is_new, sim, call_type, dur,
                 branch_id, branch_name) in rows:
                stats['calls scanned'] += 1
                # Same id ingest_calls() gives intake_lead(), so calls already logged (live, or by
                # a/b above from lead.custom_fields / DuplicateLeadRecord) are recognised.
                evt = self._call_event_id(device_id, raw, started_at)
                built.append((evt, LeadEnquiry(
                    lead_id=lead_id, source=src, occurred_at=started_at, branch_id=branch_id,
                    google_call_number=get_google_call_numbers_for_branch(branch_name, sim_account_id=sim)[:50] if branch_name else '',
                    provider_event_id=evt, is_new_lead=bool(is_new),
                    payload={'backfill': 'call_event', 'call_event_id': cid, 'call_type': call_type,
                             'duration_sec': dur, 'device_id': device_id},
                )))
            taken = self._existing_events(src, [e for e, _ in built])
            lead_ids = {o.lead_id for _, o in built}
            has_new = set(LeadEnquiry.objects.filter(lead_id__in=lead_ids, is_new_lead=True)
                          .values_list('lead_id', flat=True)) | (self.planned_new & lead_ids)
            keep = []
            for evt, o in built:
                if evt in taken or not self._keep(src, evt):
                    stats['already covered'] += 1
                    continue
                if o.is_new_lead and o.lead_id in has_new:
                    o.is_new_lead = False  # the lead already has its one new-lead enquiry
                    stats['creating call kept as repeat (lead already has new-lead enquiry)'] += 1
                if o.is_new_lead:
                    has_new.add(o.lead_id)
                    self.planned_new.add(o.lead_id)
                keep.append(o)
            stats['to add'] += len(keep)
            self._write(keep)
            self._fill_existing_numbers([e for e, _ in built], stats)
        return stats

    def _fill_existing_numbers(self, event_ids, stats):
        """Existing google_call enquiries with a blank number: fill it from the Call Sync event."""
        blank = (LeadEnquiry.objects.filter(source=EnquirySource.GOOGLE_CALL, provider_event_id__in=event_ids,
                                            google_call_number='')
                 .values_list('id', 'provider_event_id'))
        for pk, evt in blank:
            num = self.call_info.get(evt, ('', None))[0]
            if not num:
                continue
            stats['existing enquiries: Google number filled'] += 1
            if self.apply:
                LeadEnquiry.objects.filter(pk=pk, google_call_number='').update(google_call_number=num)
