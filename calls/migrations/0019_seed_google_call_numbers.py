from __future__ import annotations

# Seed GoogleCallNumber from the hard-coded leads.constants.GOOGLE_CALL_BRANCH_NUMBERS.
# A number is created only when its branch exists (matched by name / alias, like
# resolve_branch_for_google_number). Device and SIM are NOT guessed: the old data attributed calls by
# the receiver's branch, so an admin assigns each number's phone + SIM in Master Setup ->
# Google Call Numbers. Reverse: nothing (numbers added in the UI are kept).

from django.db import migrations


def seed(apps, schema_editor):
    from leads.constants import GOOGLE_CALL_BRANCH_NUMBERS
    Branch = apps.get_model('branches', 'Branch')
    GoogleCallNumber = apps.get_model('calls', 'GoogleCallNumber')
    branches = list(Branch.objects.order_by('id'))

    def find_branch(bdata):
        names = [bdata['branch_name'].lower()] + [a.lower() for a in bdata['aliases']]
        for b in branches:
            if b.name.strip().lower() in names:
                return b
        for b in branches:
            low = b.name.strip().lower()
            if 'centralized' not in low and any(n in low for n in names if len(n) > 3):
                return b
        return None

    for bdata in GOOGLE_CALL_BRANCH_NUMBERS.values():
        branch = find_branch(bdata)
        if branch is None:
            continue
        for i, clean in enumerate(bdata['clean_numbers']):
            if not GoogleCallNumber.objects.filter(number=clean).exists():
                GoogleCallNumber.objects.create(
                    number=clean, branch=branch, is_active=True,
                    label=f"{bdata['branch_name']} {'primary' if i == 0 else 'secondary'}",
                )


class Migration(migrations.Migration):

    dependencies = [
        ('calls', '0018_google_call_numbers'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
