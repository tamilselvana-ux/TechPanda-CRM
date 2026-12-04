from __future__ import annotations

"""
Merge cut-phone copies into the lead with the full number. DRY RUN by default; --apply writes.

A cut copy is a live lead whose phone is '91' + the first 8 digits of a real mobile (e.g. 9193609690 for
9360969029). When exactly ONE other live lead owns a full number starting with those 8 digits, the copy's
enquiries, calls, follow-ups, notes, activities and assignment history move to that lead (owner and status
unchanged; the earlier created_at is kept as custom_fields['first_seen_at']) and the copy is soft-deleted with
the note "merged cut-phone copy #X". 2+ full-number leads, alternate-only matches and copies with an enrollment
are only listed for a human.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from leads.cut_phone_merge import find_cut_copies, merge_cut_copy, what_moves


class Command(BaseCommand):
    help = "Merge '91'+8-digit cut-phone copies into the full-number lead (dry run by default, --apply to write)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help="Write the merges (default: dry run).")

    def handle(self, *args, **opts):
        apply = opts['apply']
        w = self.stdout.write
        pairs, review = find_cut_copies()
        w(f"{'APPLY' if apply else 'DRY RUN'}: {len(pairs)} cut copy/copies to merge, {len(review)} for a human.\n")

        w(f"{'Cut lead':<34} {'Full lead':<34} What moves")
        for cut, full in pairs:
            all_counts = what_moves(cut)
            counts = {k: v for k, v in all_counts.items() if v}
            moves = ', '.join(f"{k} {v}" for k, v in counts.items())
            if not all_counts['enquiries']:
                moves = 'enquiry 1 (created from the copy)' + (f", {moves}" if moves else '')
            w(f"#{cut.pk} {cut.phone} {cut.name[:18]!r:<20} #{full.pk} {full.normalized_phone or full.phone} "
              f"{full.name[:18]!r:<20} {moves}")
            if apply:
                merge_cut_copy(cut, full)
        if not pairs:
            w("  (none)")

        w("\nFor a human (not changed):")
        for cut, reason, ids in review:
            w(f"  #{cut.pk} {cut.phone} {cut.name[:30]!r}: {reason}: {', '.join('#' + str(i) for i in ids)}")
        if not review:
            w("  (none)")

        w(f"\n{'Merged' if apply else 'Would merge'} {len(pairs)} cut copy/copies."
          + ('' if apply else " Dry run: nothing changed. Run with --apply to merge."))
        w("TeleCRM's link stays on each soft-deleted copy, so a TeleCRM sync never changes the full lead's owner or status.")
