from __future__ import annotations

"""
Telecaller / counselor lead lists (My Leads, dashboards, queues): newly assigned leads first.
Sorted by assigned_at (falling back to created_at for a lead never stamped), latest first; Lead.is_newly_assigned
drives the "New" badge (assigned in the last NEW_ASSIGNMENT_HOURS). Admin / All Leads keep their own order.
"""

from django.db.models import F, Q
from django.db.models.functions import Coalesce

NEW_ASSIGNMENT_HOURS = 24


def newest_assigned_first(qs):
    return qs.annotate(_assigned_sort=Coalesce('assigned_at', 'created_at')).order_by(
        F('_assigned_sort').desc(nulls_last=True), '-id')


def assigned_between(start, end):
    """Leads assigned in [start, end]; a lead never stamped with assigned_at counts by created_at."""
    return Q(assigned_at__range=(start, end)) | Q(assigned_at__isnull=True, created_at__range=(start, end))
