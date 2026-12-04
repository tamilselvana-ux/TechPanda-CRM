from __future__ import annotations

"""
Recover students whose walk-in / intake enquiry was wrongly kept as a FAMILY_MEMBER_POTENTIAL_DUPLICATE of
ANOTHER student, because their own mobile was only that student's alternate_phone (old walk-in forms stored
the emergency contact there). Dry run by default; --apply to change data.

Groups (by the record's phone, compared with the kept lead):
  same_own_phone  the kept lead's OWN mobile is this phone (same person / family on one number): never touched.
  alt_only        the phone is only the kept lead's alternate_phone (or emergency contact, once moved):
                    - no visible lead has it as its own mobile -> --apply creates ONE lead per phone from the
                      LATEST record (name, email, branch, original source, all form fields in custom_fields,
                      created at its submitted time), and moves the number out of the kept lead's
                      alternate_phone into custom_fields['emergency_contact'] / ['emergency_contact_number'];
                    - an own lead already exists -> listed only.
  original_deleted the kept lead is missing or deleted: listed only, for review.
  other           anything else: listed only, for review.
"""

import re
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from leads.intake import OTHER_PERSON_NUMBER_KEYS, CentralizedLeadIntakeService, add_note, own_phone_q, phone10
from leads.models import DuplicateLeadRecord, Lead, LeadCategory, LeadStatus
from products.models import Product

FAMILY = 'FAMILY_MEMBER_POTENTIAL_DUPLICATE'
CUT_PHONE_RE = re.compile(r'^91[6-9]\d{7}$')


def _record_phone(rec) -> str:
    p = phone10(rec.normalized_phone or '') or phone10(rec.phone or '')
    # Broken spreadsheet form "+<10-digit mobile>0" (e.g. +63854778530 for 6385477853) -> the 10 digits.
    m = re.fullmatch(r"\+([6-9]\d{9})0", p or '')
    return m.group(1) if m else p


def _submitted_at(rec):
    if rec.submitted_at:
        return rec.submitted_at
    raw = (rec.data_payload or {}).get('submitted_at') if isinstance(rec.data_payload, dict) else None
    dt = parse_datetime(raw) if isinstance(raw, str) else None
    if dt and timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def classify(rec) -> str:
    orig = Lead.all_objects.filter(pk=rec.original_lead_id).first() if rec.original_lead_id else None
    if orig is None or orig.is_deleted:
        return 'original_deleted'
    p = _record_phone(rec)
    if p and Lead.all_objects.filter(pk=orig.pk).filter(own_phone_q(p)).exists():
        return 'same_own_phone'
    # alternate_phone, or (after a previous --apply moved it) an emergency / parent / reference number
    cf = orig.custom_fields if isinstance(orig.custom_fields, dict) else {}
    other_numbers = {phone10(orig.alternate_phone or '')} | {phone10(str(cf.get(k) or '')) for k in OTHER_PERSON_NUMBER_KEYS}
    if p and p in other_numbers:
        return 'alt_only'
    return 'other'


def _product_from_payload(payload):
    for key in ('course_track', 'interested_course', 'course'):
        val = payload.get(key)
        names = val if isinstance(val, list) else [val]
        for name in names:
            if isinstance(name, str) and name.strip():
                for part in name.split(','):
                    prod = Product.objects.filter(name__icontains=part.strip()).first()
                    if prod:
                        return prod
    return None


class Command(BaseCommand):
    help = "Recover students lost as FAMILY_MEMBER duplicates of another student's alternate phone (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help="Create the leads and move the numbers (default: dry run).")
        parser.add_argument('--records', default='',
                            help="Comma list of DuplicateLeadRecord ids from the 'other' group: create one New lead per "
                                 "distinct phone (normal allocation). Refuses cut phones and phones with a live lead.")

    def handle(self, *args, **opts):
        apply = opts['apply']
        if opts.get('records'):
            ids = [int(x) for x in str(opts['records']).split(',') if x.strip().isdigit()]
            return self._recover_other_records(ids, apply)
        records = list(DuplicateLeadRecord.objects.filter(action_taken=FAMILY).order_by('id'))
        groups = defaultdict(list)
        for rec in records:
            groups[classify(rec)].append(rec)

        w = self.stdout.write
        w(f"{'APPLY' if apply else 'DRY RUN'}: {len(records)} {FAMILY} record(s)")
        for key in ('same_own_phone', 'alt_only', 'original_deleted', 'other'):
            phones = {_record_phone(r) for r in groups[key]}
            w(f"  {key}: {len(groups[key])} record(s), {len(phones)} phone(s)")
        w("  same_own_phone is never changed.\n")

        # ---------------------------------------------------------- alt_only: recover one lead per phone
        by_phone = defaultdict(list)
        for rec in groups['alt_only']:
            by_phone[_record_phone(rec)].append(rec)
        created = 0
        w("alt_only - phone matched only another lead's alternate_phone:")
        if not by_phone:
            w("  (none)")
        for phone, recs in sorted(by_phone.items()):
            latest = max(recs, key=lambda r: (_submitted_at(r) or timezone.now().replace(year=2000), r.id))
            own = Lead.objects.filter(own_phone_q(phone)).order_by('id').first()
            kept = Lead.all_objects.get(pk=latest.original_lead_id)
            ids = ', '.join(str(r.id) for r in recs)
            if own:
                w(f"  {phone} {latest.name}: SKIP - own lead #{own.pk} {own.name} already exists (records {ids})")
                continue
            w(f"  {phone} {latest.name}: {'CREATE' if apply else 'would create'} lead from record {latest.id} "
              f"(records {ids}); move {phone} out of #{kept.pk} {kept.name}'s alternate_phone")
            if apply:
                lead = self._recover(phone, latest, recs, kept)
                created += 1
                w(f"    -> created lead #{lead.pk}")

        # ---------------------------------------------------------- review lists
        for key, title in (('original_deleted', "original lead missing / deleted"), ('other', "other")):
            w(f"\n{key} - {title} (not changed, for review):")
            if not groups[key]:
                w("  (none)")
            for rec in groups[key]:
                orig = Lead.all_objects.filter(pk=rec.original_lead_id).first() if rec.original_lead_id else None
                orig_txt = (f"#{orig.pk} {orig.name} own={orig.phone} alt={orig.alternate_phone or '-'}"
                            f"{' [deleted]' if orig.is_deleted else ''}") if orig else '(no original lead)'
                w(f"  record {rec.id}: {rec.name} {rec.phone} | kept {orig_txt} | {rec.duplicate_reason[:120]}")

        w(f"\n{'Created' if apply else 'Would create'} {created if apply else sum(1 for p in by_phone if not Lead.objects.filter(own_phone_q(p)).exists())} lead(s).")
        if not apply:
            w("Dry run: nothing changed. Run with --apply to create the leads.")

    # ------------------------------------------------------------------ --records (the "other" group)
    def _recover_other_records(self, ids, apply):
        """
        One New lead per distinct phone of the given 'other'-group records (latest record's data), allocated by
        the normal engine (assign_new_lead). Refused: records not in the 'other' group, a cut '91'+8-digit phone,
        a phone a live lead already owns, a record without a usable phone.
        """
        w = self.stdout.write
        w(f"{'APPLY' if apply else 'DRY RUN'}: --records {', '.join(map(str, ids)) or '(none)'}")
        found = {r.pk: r for r in DuplicateLeadRecord.objects.filter(pk__in=ids, action_taken=FAMILY)}
        by_phone = defaultdict(list)
        for rid in ids:
            rec = found.get(rid)
            if rec is None:
                w(f"  record {rid}: REFUSED - not a {FAMILY} record")
                continue
            group = classify(rec)
            if group != 'other':
                w(f"  record {rid}: REFUSED - in the '{group}' group, not 'other'")
                continue
            phone = _record_phone(rec)
            if not re.fullmatch(r'[6-9]\d{9}', phone or ''):
                w(f"  record {rid}: REFUSED - no usable 10-digit mobile ({rec.phone!r})")
                continue
            if CUT_PHONE_RE.match(phone):
                w(f"  record {rid}: REFUSED - {phone} looks like a cut phone ('91' + 8 digits)")
                continue
            by_phone[phone].append(rec)

        created = 0
        for phone, recs in sorted(by_phone.items()):
            latest = max(recs, key=lambda r: (_submitted_at(r) or timezone.now().replace(year=2000), r.id))
            ids_txt = ', '.join(str(r.id) for r in recs)
            live = Lead.objects.filter(own_phone_q(phone)).order_by('id').first()
            if live:
                w(f"  {phone} {latest.name!r}: REFUSED - live lead #{live.pk} {live.name!r} has this phone (records {ids_txt})")
                continue
            w(f"  {phone} {latest.name!r}: {'CREATE' if apply else 'would create'} a New lead from record {latest.id} "
              f"(records {ids_txt}), branch {latest.branch.name if latest.branch_id else '-'}")
            if apply:
                lead = self._create_from_other_record(phone, latest, recs)
                created += 1
                owner = lead.assigned_telecaller or lead.assigned_counselor
                w(f"    -> lead #{lead.pk}, owner {owner.username if owner else 'pending assignment'}")
        w(f"\n{'Created' if apply else 'Would create'} {created if apply else len([p for p in by_phone if not Lead.objects.filter(own_phone_q(p)).exists()])} lead(s)."
          + ('' if apply else " Dry run: nothing changed. Run with --apply to create them."))

    @transaction.atomic
    def _create_from_other_record(self, phone, latest, recs):
        from leads.assignment import assign_new_lead
        payload = dict(latest.data_payload) if isinstance(latest.data_payload, dict) else {}
        when = _submitted_at(latest) or timezone.now()
        source = latest.source or 'Walk-in QR Form'
        # No email to intake: these records were wrongly matched to another person (often by a shared email).
        res = CentralizedLeadIntakeService.ingest(
            phone=phone, source=source, name=latest.name, branch=latest.branch,
            product=_product_from_payload(payload),
            note=f"Recovered from family-duplicate record(s) {', '.join(str(r.id) for r in recs)} ('other' group).",
            data_payload=payload, incoming_timestamp=when, provider_event_id=f"family-recovery-other-{latest.id}",
        )
        lead = res.lead
        if not res.created:
            raise CommandError(f"Intake matched existing lead #{lead.pk} for {phone}; nothing created.")
        cf = dict(lead.custom_fields or {})
        cf.update(payload)
        Lead.all_objects.filter(pk=lead.pk).update(status=LeadStatus.NEW, email=latest.email or lead.email,
                                                   custom_fields=cf)
        lead.refresh_from_db()
        if not (lead.assigned_telecaller_id or lead.assigned_counselor_id):
            assign_new_lead(lead, branch=lead.branch, source=source)
            lead.refresh_from_db()
        return lead

    @transaction.atomic
    def _recover(self, phone, latest, recs, kept):
        payload = dict(latest.data_payload) if isinstance(latest.data_payload, dict) else {}
        when = _submitted_at(latest) or timezone.now()
        branch = latest.branch or kept.branch
        source = latest.source or 'Walk-in QR Form'
        is_walkin = 'walk' in source.lower()

        # 1. The kept lead: the number is that student's emergency contact, not their alternate phone.
        kept = Lead.all_objects.select_for_update().get(pk=kept.pk)
        if phone10(kept.alternate_phone or '') == phone:
            cf = dict(kept.custom_fields or {})
            cf.setdefault('emergency_contact', kept.alternate_phone)
            cf.setdefault('emergency_contact_number', phone)
            kept.custom_fields = cf
            kept.alternate_phone = ''
            kept.save(update_fields=['custom_fields', 'alternate_phone', 'updated_at'])

        # 2. The lost student's own lead (central intake: no own-phone match -> a new lead, "related" notes).
        res = CentralizedLeadIntakeService.ingest(
            phone=phone, source=source, channel_name='Walk-in' if is_walkin else '',
            name=latest.name, email=latest.email, branch=branch, product=_product_from_payload(payload),
            note=f"Recovered from duplicate record(s) {', '.join(str(r.id) for r in recs)} (wrongly kept as a "
                 f"family member of #{kept.pk}).",
            data_payload=payload, incoming_timestamp=when,
            provider_event_id=f"family-recovery-{latest.id}",
        )
        lead = res.lead
        cf = dict(lead.custom_fields or {})
        cf.update(payload)
        updates = {'custom_fields': cf, 'created_at': when}
        if is_walkin:
            updates.update(is_offline=True, category=LeadCategory.TRAINING, status=LeadStatus.VISITED,
                           center_visit_date=when)
        Lead.all_objects.filter(pk=lead.pk).update(**updates)
        if not res.related_leads:
            add_note(kept, f"Related to #{lead.pk} {lead.name}: their own mobile ({phone}) was stored as this "
                           f"lead's alternate phone; moved to emergency contact.")
            add_note(lead, f"Related to #{kept.pk} {kept.name}: this mobile is that lead's emergency contact.")
        lead.refresh_from_db()
        return lead
