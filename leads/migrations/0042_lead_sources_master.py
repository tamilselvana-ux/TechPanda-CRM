from __future__ import annotations

# Google SEO / Google Ads / Google Call are proper lead sources with their own Channel (Master Setup ->
# Channels), so they get their own allocation tab. Deleting a channel no longer deletes allocation rows.

import django.db.models.deletion
from django.db import migrations, models

GOOGLE_CHANNELS = ('Google SEO', 'Google Ads', 'Google Call')


def add_google_channels(apps, schema_editor):
    Channel = apps.get_model('channels', 'Channel')
    for name in GOOGLE_CHANNELS:
        if not Channel.objects.filter(name__iexact=name).exists():
            Channel.objects.create(name=name, status='Active')


class Migration(migrations.Migration):

    dependencies = [
        ('channels', '0003_alter_leadconnection_connection_type'),
        ('leads', '0041_sheet_sync_phone_mismatches'),
    ]

    operations = [
        migrations.AlterField(
            model_name='telecallerleadsetup',
            name='channel',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='telecaller_lead_setups', to='channels.channel'),
        ),
        migrations.RunPython(add_google_channels, migrations.RunPython.noop),
    ]
