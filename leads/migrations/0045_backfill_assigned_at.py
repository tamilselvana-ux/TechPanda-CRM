from __future__ import annotations

from django.db import migrations
from django.db.models import OuterRef, Q, Subquery


def backfill_assigned_at(apps, schema_editor):
    """
    Leads that have an owner but no assigned_at get it from their latest LeadAssignmentHistory row, so
    "newly assigned first" lists sort them by when they were really assigned. Leads without any history row
    are left alone (the lists fall back to created_at). Safe to run again.
    """
    Lead = apps.get_model('leads', 'Lead')
    History = apps.get_model('leads', 'LeadAssignmentHistory')
    latest = (History.objects.filter(lead_id=OuterRef('pk')).order_by('-created_at')
              .values('created_at')[:1])
    missing = Lead._base_manager.filter(assigned_at__isnull=True).filter(
        Q(assigned_telecaller__isnull=False) | Q(assigned_counselor__isnull=False))
    ids = list(missing.filter(assignment_history__isnull=False).values_list('pk', flat=True).distinct())
    for start in range(0, len(ids), 500):
        Lead._base_manager.filter(pk__in=ids[start:start + 500]).update(assigned_at=Subquery(latest))


class Migration(migrations.Migration):

    dependencies = [
        ('leads', '0044_walkin_token_counter'),
    ]

    operations = [
        migrations.RunPython(backfill_assigned_at, migrations.RunPython.noop),
    ]
