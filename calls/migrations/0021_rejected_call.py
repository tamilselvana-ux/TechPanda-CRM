from __future__ import annotations

import django.db.models.deletion
import django.db.models.functions.datetime
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('calls', '0020_receiving_number'),
    ]

    operations = [
        migrations.CreateModel(
            name='RejectedCall',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('raw_number', models.CharField(blank=True, db_default='', default='', max_length=64)),
                ('call_type', models.CharField(blank=True, db_default='', default='', max_length=20)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('reason_code', models.CharField(choices=[('bad_number', 'Not a valid phone number'), ('bad_call_type', 'Unknown call type'), ('bad_data', 'Missing or invalid call data'), ('before_cutoff', 'Before the sync cutoff date')], db_index=True, max_length=20)),
                ('reason', models.CharField(blank=True, db_default='', default='', max_length=255)),
                ('payload', models.JSONField(blank=True, null=True)),
                ('times_seen', models.PositiveIntegerField(db_default=1, default=1)),
                ('first_seen_at', models.DateTimeField(db_default=django.db.models.functions.datetime.Now(), default=django.utils.timezone.now)),
                ('last_seen_at', models.DateTimeField(db_default=django.db.models.functions.datetime.Now(), db_index=True, default=django.utils.timezone.now)),
                ('device', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='rejected_calls', to='calls.calldevice')),
            ],
            options={
                'ordering': ['-last_seen_at'],
                'indexes': [models.Index(fields=['device', 'raw_number'], name='calls_rejected_dev_num')],
            },
        ),
    ]
