from __future__ import annotations

"""
Rename lead sources for leads that TeleCRM or a Google Sheet created.

TeleCRM (--only telecrm):
  Leads the TeleCRM import itself created (no channel, created_at within 2 minutes of
  TeleCRM's created_on, source still one the old import assigned) get TeleCRM's own
  "Lead Source": "Call Logs", "Excel import" + file, website captures as Google SEO /
  Google Ads / Website + page. Facebook / WhatsApp captures keep "Facebook" / "Meta Ads" /
  "WhatsApp" and get TeleCRM's label (e.g. "Whatsapp Number: 91...") as source_detail.

Google Sheets (--only sheets):
  Leads a sheet created (source still "Google Sheets") from website rows become
  Google SEO / Google Ads / Website with the form / page text as source_detail. The channel
  comes from the saved sheet_channel, a "Google Ads" channel, or an Ads marker in the form
  text. When the channel was never saved and nothing marks it as Ads, the lead is left
  unchanged and counted, rather than guessed. Repeat enquiries from sheets (duplicate records)
  are fixed from their saved row data.

Sheet channels (--fix-channels, or --only channels):
  Sheet leads whose saved Channel cell (custom_fields sheet_channel) says SEO / Ads / ... but whose
  channel is still the connection default (e.g. "Google Ads" on an SEO row) get the row's channel,
  and the row's source when the source is still one the sheet set (Google SEO / Google Ads / Website ...).
  Leads with a blank Channel cell, or whose source came from another channel first, are left unchanged.

First source stays (every part): a lead's source is only changed when it is blank / generic ("Website",
"Google Sheets", a sheet connection's name) or was set by the sheet / website rule (Google SEO / Google
Ads); a lead that came from Meta Ads, Facebook, Instagram, WhatsApp, Google Call, a TeleCRM label, Walk-in
or Manual first keeps its source (and channel). Repeat enquiries still get the website source / detail.

Leads that came from another source first keep their source. Nothing is deleted or merged.
The matching LeadEnquiry rows get the same source / detail.
Dry run by default (writes nothing); --apply writes.
"""

import time
from collections import Counter

from django.core.management.base import BaseCommand
from django.db import IntegrityError, transaction

from leads.models import DuplicateLeadRecord, GoogleSheetRowMapping, Lead
from leads.models_enquiry import LeadEnquiry, enquiry_source_for
from leads.sources import (
    classify_stored_phone, has_ads_marker, is_website_channel, sheet_channel_value, sheet_connection_names,
    sheet_form_value, sheet_website_source, source_may_be_relabelled,
)
from telecrm_sync.mapper import determine_lead_source_details, ms_to_datetime
from telecrm_sync.models import TeleCRMAction, TeleCRMLead

OLD_IMPORT_SOURCES = {'TeleCRM', 'Manual', 'Phone', 'WhatsApp', 'Facebook', 'Meta Ads'}
# The old TeleCRM import's placeholders: the only TeleCRM-part sources that may be renamed. A lead whose
# source is a real first channel (Manual, WhatsApp, Facebook, Meta Ads ...) keeps it (detail may be added).
IMPORT_PLACEHOLDER_SOURCES = {'TeleCRM', 'Phone'}
FIRST_SOURCE_KEPT = 'first source from another channel (kept)'
SHEET_SOURCE = 'Google Sheets'
CREATED_TOLERANCE_S = 120


class Part:
    def __init__(self, name):
        self.name = name
        self.changes = Counter()     # (old, new) -> leads
        self.details = Counter()     # new -> leads with a detail
        self.examples = {}
        self.skipped = Counter()
        self.to_save = []
        self.enquiries = 0           # enquiries updated (apply) / to update (dry run)

    def change(self, lead, new_source, new_detail, n_examples):
        key = (lead.source, new_source)
        self.changes[key] += 1
        if new_detail:
            self.details[new_source] += 1
        ex = self.examples.setdefault(key, [])
        if len(ex) < n_examples:
            ex.append(f"#{lead.pk} {lead.name[:25]!r} detail={new_detail[:70]!r}")
        lead.source, lead.source_detail = new_source, new_detail
        self.to_save.append(lead)


class Command(BaseCommand):
    help = ("Set TeleCRM- and Google-Sheet-created leads' source to the real source (TeleCRM's Lead Source; "
            "website rows -> Google SEO / Google Ads / Website) with source_detail. Dry run unless --apply.")

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes (default is a dry run).')
        parser.add_argument('--dry-run', action='store_true', help='Only print old -> new counts (the default).')
        parser.add_argument('--only', default='telecrm,sheets', help='Parts to run: telecrm,sheets (default both).')
        parser.add_argument('--batch', type=int, default=200, help='Leads per batch (default 200).')
        parser.add_argument('--examples', type=int, default=3, help='Example leads per change (default 3).')
        parser.add_argument('--fix-channels', action='store_true',
                            help="Also correct the channel (and sheet-set source) of existing sheet leads from "
                                 "their saved Channel cell (dry run unless --apply).")
        parser.add_argument('--refetch', action='store_true',
                            help='Re-read each connected sheet (read-only) to get the channel / form of existing rows.')

    def handle(self, *args, **opts):
        self.dry = opts['dry_run'] or not opts['apply']
        self.connection_names = sheet_connection_names()
        self.batch = max(20, opts['batch'])
        self.n_examples = opts['examples']
        self.refetch = opts['refetch']
        parts = {p.strip() for p in opts['only'].split(',') if p.strip()}
        mode = 'DRY RUN - nothing written' if self.dry else 'APPLIED'
        self.stdout.write(self.style.NOTICE(f"[{mode}] fix_lead_sources parts={sorted(parts)}"))
        if 'telecrm' in parts:
            self._report(self._timed(self._telecrm), 'TeleCRM leads')
        if opts['fix_channels'] or 'channels' in parts:
            self._report(self._timed(self._sheet_channels), 'Google Sheet leads: channel from the row Channel cell')
        if 'sheets' in parts:
            t0 = time.monotonic()
            for sp in self._sheets():
                sp.elapsed = time.monotonic() - t0
                self._report(sp, f"Google Sheet leads: {sp.name}")

    def _timed(self, fn):
        t0 = time.monotonic()
        part = fn()
        part.elapsed = time.monotonic() - t0
        return part

    # ------------------------------------------------------------------ TeleCRM
    def _telecrm(self) -> Part:
        part = Part('telecrm')
        last = 0
        while True:
            mirrors = list(TeleCRMLead.objects.filter(pk__gt=last, crm_lead__isnull=False).order_by('pk')
                           .values_list('pk', 'crm_lead_id', 'raw__fields__created_on')[:self.batch])
            if not mirrors:
                break
            last = mirrors[-1][0]
            leads = {l.pk: l for l in Lead.objects.filter(pk__in=[m[1] for m in mirrors])
                     .only('id', 'source', 'source_detail', 'channel_id', 'created_at', 'name')}
            actions = {}
            for tc_id, raw in (TeleCRMAction.objects.filter(lead_id__in=[m[0] for m in mirrors])
                               .order_by('lead_id', 'occurred_at', 'id').values_list('lead_id', 'raw')):
                actions.setdefault(tc_id, []).append(raw if isinstance(raw, dict) else {})

            for tc_id, lead_id, created_on in mirrors:
                lead = leads.get(lead_id)
                part.skipped['TeleCRM leads scanned'] += 1
                if lead is None:
                    part.skipped['lead missing'] += 1
                    continue
                created_dt = ms_to_datetime(created_on)
                if lead.channel_id or created_dt is None or \
                        abs((lead.created_at - created_dt).total_seconds()) > CREATED_TOLERANCE_S:
                    part.skipped['not created by the TeleCRM import (kept)'] += 1
                    continue
                if lead.source not in OLD_IMPORT_SOURCES:
                    part.skipped['source edited since import (kept)'] += 1
                    continue
                new_source, _p, _b, new_detail = determine_lead_source_details(actions.get(tc_id))
                if not new_source or (new_source, new_detail) == (lead.source, lead.source_detail):
                    part.skipped['already correct'] += 1
                    continue
                if new_source != lead.source and lead.source not in IMPORT_PLACEHOLDER_SOURCES                         and not source_may_be_relabelled(lead.source, self.connection_names):
                    part.skipped[FIRST_SOURCE_KEPT] += 1
                    continue
                part.change(lead, new_source, new_detail, self.n_examples)
            self._flush(part)
        return part

    # ------------------------------------------------------------------ sheet channels
    def _sheet_channels(self) -> Part:
        from lead_channels.models import Channel
        from leads.sources import channel_for_source, lookup_channel, sheet_row_source_channel
        part = Part('sheet channels')
        part.header = 'old source / channel -> new source / channel: leads'
        names = dict(Channel.objects.values_list('id', 'name'))
        resolved = {}
        last = 0
        while True:
            leads = list(Lead.objects.filter(pk__gt=last, custom_fields__has_key='sheet_channel').order_by('pk')
                         .only('id', 'name', 'source', 'source_detail', 'channel_id', 'custom_fields')[:self.batch])
            if not leads:
                break
            last = leads[-1].pk
            for lead in leads:
                part.skipped['sheet leads scanned'] += 1
                cf = lead.custom_fields if isinstance(lead.custom_fields, dict) else {}
                cell = str(cf.get('sheet_channel') or '').strip()
                if not cell:
                    part.skipped['blank Channel cell (connection default kept)'] += 1
                    continue
                # First source stays: source AND channel are only fixed when the sheet / website set the
                # source (or it is blank / generic); a Meta / WhatsApp / Google Call ... lead is left alone.
                if not source_may_be_relabelled(lead.source, self.connection_names):
                    part.skipped[FIRST_SOURCE_KEPT] += 1
                    continue
                website = sheet_website_source(cell, str(cf.get('sheet_form') or ''), '')
                src, detail, ch_name, how = sheet_row_source_channel(row_channel=cell, website=website)
                key = (how, src, ch_name)
                if key not in resolved:
                    # A dry run never creates a channel; the report says which one --apply would add.
                    resolved[key] = (channel_for_source(src, create=not self.dry) if how == 'row'
                                     else lookup_channel(ch_name))
                channel = resolved[key]
                new_source = src if how == 'row' else lead.source
                if channel is None and how != 'row':
                    part.skipped['no channel named like the Channel cell (kept)'] += 1
                    continue
                if channel is not None and channel.pk == lead.channel_id and new_source == lead.source:
                    part.skipped['already correct'] += 1
                    continue
                new_channel = channel.name if channel else f"{src} (new channel, created on --apply)"
                old_new = (f"{lead.source} / {names.get(lead.channel_id, '-')}", f"{new_source} / {new_channel}")
                part.changes[old_new] += 1
                ex = part.examples.setdefault(old_new, [])
                if len(ex) < self.n_examples:
                    ex.append(f"#{lead.pk} {lead.name[:25]!r} Channel cell={cell!r}")
                lead._source_changed = new_source != lead.source
                lead.source = new_source
                if not lead.source_detail and detail:
                    lead.source_detail = detail
                if channel is not None:
                    lead.channel_id = channel.pk
                part.to_save.append(lead)
            self._flush_channels(part)
        return part

    def _flush_channels(self, part: Part):
        if self.dry or not part.to_save:
            part.to_save = []
            return
        with transaction.atomic():
            # bulk_update: no save() signals, updated_at untouched, nothing else changes.
            Lead.objects.bulk_update(part.to_save, ['source', 'source_detail', 'channel'], batch_size=500)
            for lead in part.to_save:
                if not getattr(lead, '_source_changed', False):
                    continue
                try:
                    with transaction.atomic():
                        part.enquiries += LeadEnquiry.objects.filter(lead_id=lead.pk, is_new_lead=True).update(
                            source=enquiry_source_for(lead.source), source_detail=lead.source_detail)
                except IntegrityError:
                    part.skipped['new-lead enquiry kept (event already logged under new source)'] += 1
        part.to_save = []

    # ------------------------------------------------------------------ Google Sheets
    def _sheets(self):
        """One Part per connected sheet (reported separately)."""
        from leads.models import GoogleSheetConnection

        parts = []
        conns = list(GoogleSheetConnection.objects.order_by('id'))
        if not conns:
            empty = Part('no connected sheets')
            empty.skipped['connected sheets'] = 0
            empty.skipped['sheet row mappings'] = GoogleSheetRowMapping.objects.count()
            parts.append(empty)
        for conn in conns:
            parts.append(self._sheet(conn))
        repeats = Part('repeat sheet enquiries')
        self._sheet_repeat_enquiries(repeats)
        if repeats.skipped:
            parts.append(repeats)
        return parts

    def _sheet(self, conn) -> Part:
        part = Part(f"sheet #{conn.id} {conn.name!r} / tab {conn.worksheet_name!r}")
        part.headers, part.header_origin = [], 'saved data (mapped columns such as channel were not saved)'
        part.phone = Counter()
        part.phone_examples = []
        part.float_fixed = {}            # lead id -> corrected 10-digit number (report only)
        live = {}
        if self.refetch:
            try:
                from leads.google_sheets_service import fetch_sheet_data
                headers, rows = fetch_sheet_data(conn.spreadsheet_id, conn.worksheet_name)
                part.headers, part.header_origin = list(headers or []), 'live sheet (read-only fetch)'
                live = {int(r.get('_row_index')): r for r in (rows or []) if r.get('_row_index')}
            except Exception as exc:  # report, never fail the whole run
                part.skipped[f'live fetch failed: {str(exc)[:80]}'] += 1

        row_of = {}
        for lead_id, row_index in (GoogleSheetRowMapping.objects.filter(connection=conn).exclude(lead=None)
                                   .values_list('lead_id', 'row_index')):
            row_of.setdefault(lead_id, row_index)
        part.skipped['leads mapped to this sheet'] = len(row_of)
        saved_headers = set()
        sheet_name = f"{conn.name} {conn.worksheet_name}"
        ids = sorted(row_of)
        for i in range(0, len(ids), self.batch):
            chunk = ids[i:i + self.batch]
            for lead in (Lead.objects.filter(pk__in=chunk).select_related('channel')
                         .only('id', 'name', 'phone', 'source', 'source_detail', 'custom_fields', 'channel__name')):
                kind, fixed = classify_stored_phone(lead.phone)
                part.phone[kind] += 1
                if kind == 'float_artifact':
                    part.float_fixed[lead.pk] = fixed
                if kind != 'india' and len(part.phone_examples) < 5:
                    part.phone_examples.append(f"#{lead.pk} {lead.name[:20]!r} {lead.phone!r} -> {kind}"
                                               + (f" (would be {fixed})" if kind == 'float_artifact' else ''))
                if not source_may_be_relabelled(lead.source, self.connection_names):
                    part.skipped[FIRST_SOURCE_KEPT] += 1
                    continue
                cf = lead.custom_fields if isinstance(lead.custom_fields, dict) else {}
                answers = cf.get('all_answers') if isinstance(cf.get('all_answers'), dict) else {}
                saved_headers.update(answers)
                row = live.get(row_of[lead.pk]) or {}
                form = str(cf.get('sheet_form') or sheet_form_value(row) or sheet_form_value(answers) or '')
                channel = str(cf.get('sheet_channel') or '')
                channel_known = bool(channel)
                if not channel_known and row:
                    channel = sheet_channel_value(row)
                    channel_known = True          # the live row is the truth, even when blank
                if not channel and lead.channel and 'google ad' in lead.channel.name.lower():
                    channel, channel_known = 'Ads', True
                if not channel:
                    part.skipped['rows with no channel' + (' (blank in sheet)' if channel_known else ' (never saved)')] += 1
                website = sheet_website_source(channel, form, sheet_name)
                if website is None:
                    part.skipped['not a website sheet row (kept)'] += 1
                    continue
                if not channel_known and not has_ads_marker(form):
                    part.skipped['website row, channel never saved (kept, not guessed; use --refetch)'] += 1
                    continue
                new_source, new_detail = website
                if (new_source, new_detail) == (lead.source, lead.source_detail):
                    part.skipped['already correct'] += 1
                    continue
                part.change(lead, new_source, new_detail, self.n_examples)
            self._flush(part)
        if not part.headers:
            part.headers = sorted(saved_headers)
        part.float_dupes, part.float_dupe_examples = self._float_duplicates(part.float_fixed)
        return part

    @staticmethod
    def _float_duplicates(fixed_by_lead):
        """How many corrected numbers already belong to another lead (would become duplicates)."""
        from django.db.models import Q
        if not fixed_by_lead:
            return 0, []
        numbers = set(fixed_by_lead.values())
        owners = {}
        nums = sorted(numbers)
        for i in range(0, len(nums), 500):
            chunk = nums[i:i + 500]
            q = Q(normalized_phone__in=chunk) | Q(phone__in=chunk) | Q(alternate_phone__in=chunk)
            for pk, ph, nph, alt in Lead.objects.filter(q).values_list('id', 'phone', 'normalized_phone', 'alternate_phone'):
                for v in (ph, nph, alt):
                    if v in numbers:
                        owners.setdefault(v, set()).add(pk)
        dupes, examples = 0, []
        for lead_id, num in fixed_by_lead.items():
            others = owners.get(num, set()) - {lead_id}
            if others:
                dupes += 1
                if len(examples) < 5:
                    examples.append(f"#{lead_id} -> {num} already on lead(s) {sorted(others)[:3]}")
        return dupes, examples

    def _sheet_repeat_enquiries(self, part: Part):
        """Repeat enquiries from sheets: the duplicate record keeps the whole row."""
        rows = (LeadEnquiry.objects.filter(duplicate_record__source=SHEET_SOURCE)
                .values_list('id', 'source', 'source_detail', 'duplicate_record__data_payload'))
        for enq_id, src, detail, payload in rows:
            payload = payload if isinstance(payload, dict) else {}
            channel = str(payload.get('sheet_channel') or payload.get('Channel') or payload.get('channel') or '')
            form = str(payload.get('sheet_form') or sheet_form_value(payload) or '')
            website = sheet_website_source(channel, form)
            if website is None or (not is_website_channel(channel) and not has_ads_marker(form)):
                continue
            new_src, new_detail = enquiry_source_for(website[0]), website[1]
            if (new_src, new_detail) == (src, detail):
                continue
            part.skipped['repeat sheet enquiries to relabel'] += 1
            if not self.dry:
                try:
                    with transaction.atomic():
                        part.enquiries += LeadEnquiry.objects.filter(pk=enq_id).update(
                            source=new_src, source_detail=new_detail)
                except IntegrityError:
                    part.skipped['repeat enquiry kept (event already logged under new source)'] += 1

    # ------------------------------------------------------------------ common
    def _flush(self, part: Part):
        if self.dry or not part.to_save:
            part.to_save = []
            return
        with transaction.atomic():
            # bulk_update: no save() signals, updated_at untouched, nothing else changes.
            Lead.objects.bulk_update(part.to_save, ['source', 'source_detail'], batch_size=500)
            for lead in part.to_save:
                try:
                    with transaction.atomic():
                        part.enquiries += LeadEnquiry.objects.filter(lead_id=lead.pk, is_new_lead=True).update(
                            source=enquiry_source_for(lead.source), source_detail=lead.source_detail)
                except IntegrityError:
                    part.skipped['new-lead enquiry kept (event already logged under new source)'] += 1
        part.to_save = []

    def _report(self, part: Part, title):
        total = sum(part.changes.values())
        verb = 'would change' if self.dry else 'changed'
        self.stdout.write(self.style.NOTICE(f"\n== {title}: {total} leads {verb} ({part.elapsed:.1f}s)"))
        if part.changes:
            self.stdout.write(getattr(part, 'header', "old source -> new source: leads"))
            for (old, new), n in sorted(part.changes.items(), key=lambda kv: (-kv[1], kv[0])):
                same = '  (source unchanged, detail added)' if old == new else ''
                self.stdout.write(f"  {old!r:15} -> {new!r:18} {n:6}  ({part.details.get(new, 0) if old != new else n} with detail){same}")
                for e in part.examples.get((old, new), []):
                    self.stdout.write(f"        e.g. {e}")
        self.stdout.write("not changed / other:")
        for k, v in part.skipped.items():
            self.stdout.write(f"  {k}: {v}")
        if not self.dry:
            self.stdout.write(f"  enquiries updated: {part.enquiries}")
        if hasattr(part, 'header_origin'):
            self.stdout.write(f"headers ({part.header_origin}): {part.headers}")
        if getattr(part, 'phone', None):
            non91 = part.phone.get('float_artifact', 0) + part.phone.get('foreign', 0)
            self.stdout.write(f"phone check (report only, nothing changed): {non91} with a non-+91 country code "
                              f"[{part.phone.get('float_artifact', 0)} look like a sheet number cell '<10 digits>.0', "
                              f"{part.phone.get('foreign', 0)} other foreign], {part.phone.get('india', 0)} Indian, "
                              f"{part.phone.get('other', 0)} other")
            for e in part.phone_examples:
                self.stdout.write(f"    e.g. {e}")
            if part.phone.get('float_artifact'):
                self.stdout.write(f"  corrected number already on another lead (would become a duplicate): "
                                  f"{part.float_dupes} of {part.phone.get('float_artifact', 0)}")
                for e in part.float_dupe_examples:
                    self.stdout.write(f"    e.g. {e}")
