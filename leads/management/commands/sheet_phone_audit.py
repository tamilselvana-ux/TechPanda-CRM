from __future__ import annotations

"""
READ-ONLY sheet phone audit (never writes; runs inside a transaction that is always rolled back).

    python manage.py sheet_phone_audit --sheet <spreadsheet_id> [--all]

For every CRM lead (GoogleSheetRowMapping) and DuplicateLeadRecord imported from that spreadsheet (row number
from the row identifier / provider_event_id "..._row_<n>"), the row is re-read from the sheet with the same
fetch the import uses. Printed: rows where the CRM phone differs from the sheet's correct 10 digits (the LAST
10 digits of the full cell value), with lead / record id, row, the raw sheet cell, CRM phone, correct phone, and
whether the correct phone already exists on another lead. A raw cell that is itself '91' + [6-9] + 7 digits is
flagged "SHEET CELL CUT": the value was already cut before the CRM read it (nothing to recover from the sheet).
"""

import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from leads.duplicates import normalize_phone
from leads.models import DuplicateLeadRecord, GoogleSheetConnection, GoogleSheetRowMapping, Lead

ROW_RE = re.compile(r'_row_(\d+)$')
CUT_RE = re.compile(r'^91[6-9]\d{7}$')
PHONE_WORDS = ('phone', 'mobile', 'contact', 'whatsapp')


def _ten(value) -> str:
    """The last 10 digits of a normalised Indian mobile, else ''."""
    norm = normalize_phone(value) if value not in (None, '') else ''
    return norm if re.fullmatch(r'\d{10}', norm or '') else ''


def _phone_column(conn, headers):
    mapping = conn.field_mapping if isinstance(conn.field_mapping, dict) else {}
    col = mapping.get('phone')
    if isinstance(col, str) and col in headers:
        return col
    for h in headers:
        low = str(h).lower()
        if any(w in low for w in PHONE_WORDS) and not any(x in low for x in ('alt', 'alternate', 'second', 'emergency', 'parent')):
            return h
    return None


class Command(BaseCommand):
    help = "READ-ONLY: compare CRM phones imported from a Google Sheet with the sheet's own cells."

    def add_arguments(self, parser):
        parser.add_argument('--sheet', required=True, help="Spreadsheet id (the long id in the sheet URL).")
        parser.add_argument('--all', action='store_true', help="Also list rows that match.")

    def handle(self, *args, **opts):
        with transaction.atomic():
            try:
                self._audit(opts['sheet'].strip(), opts['all'])
            finally:
                transaction.set_rollback(True)          # read-only, even by accident

    def _audit(self, sheet_id, show_all):
        from services.google_sheets_service import fetch_sheet
        w = self.stdout.write
        conns = list(GoogleSheetConnection.objects.filter(spreadsheet_id=sheet_id).order_by('id'))
        if not conns:
            raise CommandError(f"No Google Sheet connection with spreadsheet id {sheet_id}.")

        own_index = {}
        for pk, phone, norm in Lead.objects.values_list('id', 'phone', 'normalized_phone').iterator(chunk_size=2000):
            ten = _ten(norm or phone)
            if ten:
                own_index.setdefault(ten, []).append(pk)

        totals = {'checked': 0, 'mismatch': 0, 'sheet_cut': 0, 'row_missing': 0}
        for conn in conns:
            try:
                headers, rows = fetch_sheet(spreadsheet_id=sheet_id, gid=conn.gid or '0', sheet_name=conn.worksheet_name)
            except Exception as exc:
                w(f"Connection #{conn.pk} ({conn.worksheet_name}): could not read the sheet: {exc}")
                continue
            col = _phone_column(conn, headers or [])
            by_row = {int(r.get('_row_index') or i): r for i, r in enumerate(rows or [], start=2)}
            w(f"\nConnection #{conn.pk} '{conn.name}' tab {conn.worksheet_name!r}: {len(by_row)} sheet rows, "
              f"phone column {col!r}")
            if not col:
                w("  no phone column found - skipped")
                continue

            items = []
            for m in GoogleSheetRowMapping.objects.filter(connection=conn).select_related('lead'):
                if m.lead_id and not m.lead.is_deleted:
                    items.append(('lead', m.lead.pk, m.row_index, _ten(m.lead.normalized_phone or m.lead.phone),
                                  m.lead.phone))
            prefixes = (f"{sheet_id}_{conn.gid or '0'}_{conn.worksheet_name}_row_", f"{sheet_id}_{conn.worksheet_name}_row_")
            for d in DuplicateLeadRecord.objects.filter(provider_event_id__startswith=sheet_id):
                pid = d.provider_event_id or ''
                match = ROW_RE.search(pid)
                if match and pid.startswith(prefixes):
                    items.append(('dup', d.pk, int(match.group(1)), _ten(d.normalized_phone or d.phone), d.phone))

            for kind, pk, row_idx, crm_ten, crm_raw in sorted(items, key=lambda x: (x[2], x[0], x[1])):
                totals['checked'] += 1
                row = by_row.get(row_idx)
                if row is None:
                    totals['row_missing'] += 1
                    w(f"  {kind} #{pk} row {row_idx}: row no longer in the sheet (CRM phone {crm_raw})")
                    continue
                raw_cell = str(row.get(col, '') or '').lstrip("'").strip()
                correct = _ten(raw_cell)
                cut = bool(CUT_RE.match(re.sub(r'\D', '', raw_cell)))
                totals['sheet_cut'] += int(cut)
                ok = bool(correct) and correct == crm_ten
                if ok and not show_all and not cut:      # a cut sheet cell is always listed
                    continue
                if not ok:
                    totals['mismatch'] += 1
                others = [i for i in own_index.get(correct, []) if not (kind == 'lead' and i == pk)] if correct else []
                w(f"  {kind} #{pk} row {row_idx}: sheet cell {raw_cell!r} | CRM {crm_raw or '-'} | correct "
                  f"{correct or '?'}{'' if ok else '  MISMATCH'}"
                  f"{'  SHEET CELL CUT' if cut else ''}"
                  f"{'  correct phone on lead ' + ', '.join('#' + str(i) for i in others) if others else ''}")

        w(f"\nChecked {totals['checked']} imported row(s): {totals['mismatch']} mismatch(es), "
          f"{totals['sheet_cut']} sheet cell(s) already cut ('91' + 8 digits), {totals['row_missing']} row(s) gone.")
        w("Read-only: nothing was changed.")
