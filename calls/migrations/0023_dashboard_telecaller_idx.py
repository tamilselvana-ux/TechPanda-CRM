from __future__ import annotations

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('calls', '0022_team_lead_dashboard_idx'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddIndex(
            model_name='callhistory',
            index=models.Index(fields=['telecaller', 'call_started_at'], name='call_tc_start_idx'),
        ),
        migrations.AddIndex(
            model_name='callhistory',
            index=models.Index(fields=['telecaller', 'call_status'], name='call_tc_status_idx'),
        ),
        migrations.AddIndex(
            model_name='callhistory',
            index=models.Index(fields=['telecaller', 'created_at'], name='call_tc_created_idx'),
        ),
    ]
