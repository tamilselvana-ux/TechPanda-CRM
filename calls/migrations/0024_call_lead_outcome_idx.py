from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('calls', '0023_dashboard_telecaller_idx'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='callhistory',
            index=models.Index(fields=['lead', 'call_outcome', 'call_status'], name='call_lead_outcome_idx'),
        ),
    ]
