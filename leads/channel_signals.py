from __future__ import annotations

"""
Master Setup -> Channels drives the Lead Allocation Setup source tabs. When a channel is deactivated or
deleted its allocation rows are switched off (with an audit row, never deleted); a rename moves the rules
to the new name.
"""

from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from lead_channels.models import Channel


@receiver(pre_save, sender=Channel, dispatch_uid='leads_channel_pre_save_rules')
def _remember_old_channel(sender, instance, raw=False, **kwargs):
    instance._old_name_status = None
    if raw or not instance.pk:
        return
    instance._old_name_status = Channel.objects.filter(pk=instance.pk).values_list('name', 'status').first()


@receiver(post_save, sender=Channel, dispatch_uid='leads_channel_post_save_rules')
def _channel_saved(sender, instance, created=False, raw=False, **kwargs):
    old = getattr(instance, '_old_name_status', None)
    if raw or created or not old:
        return
    from .allocation_rules import deactivate_channel_rules, rename_channel_rules
    old_name, old_status = old
    if old_name != instance.name:
        rename_channel_rules(old_name, instance.name)
    if old_status == Channel.Status.ACTIVE and instance.status != Channel.Status.ACTIVE:
        deactivate_channel_rules(instance.name, channel=instance, reason='deactivated')


@receiver(pre_delete, sender=Channel, dispatch_uid='leads_channel_pre_delete_rules')
def _channel_deleted(sender, instance, **kwargs):
    from .allocation_rules import deactivate_channel_rules
    deactivate_channel_rules(instance.name, channel=instance, reason='deleted')
