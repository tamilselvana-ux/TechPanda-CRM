from __future__ import annotations

"""
Walk-in kiosk tokens: WI-<first 3 letters of branch>-<NNN>, unique per branch per day and strictly increasing.

Numbers come from WalkinTokenCounter under SELECT ... FOR UPDATE, so two students submitting at the same
moment never get the same token. The first token of a day continues after the highest token already stored
on that branch's leads today (tokens issued before this counter existed), so numbers never go back.
"""

import re
from datetime import datetime, time

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Lead
from .models_walkin_token import WalkinTokenCounter


def branch_code(branch) -> str:
    return branch.name[:3].upper() if branch and branch.name else 'HQ'


def _scope(branch) -> str:
    return str(branch.pk) if branch else '0'


def _highest_issued_today(branch, day) -> int:
    """Highest NNN of WI-<code>-NNN tokens already on this branch's leads today (before the counter)."""
    prefix = f"WI-{branch_code(branch)}-"
    start = timezone.make_aware(datetime.combine(day, time.min))
    qs = Lead.all_objects.filter(token_number__startswith=prefix, center_visit_date__gte=start)
    qs = qs.filter(branch=branch) if branch else qs.filter(branch__isnull=True)
    best = 0
    for tok in qs.values_list('token_number', flat=True):
        m = re.fullmatch(rf"{re.escape(prefix)}(\d+)", tok or '')
        if m:
            best = max(best, int(m.group(1)))
    return best


def next_token(branch, now=None) -> str:
    """Reserves and returns the next token for this branch today. Call inside the submission's transaction."""
    now = now or timezone.now()
    day = timezone.localtime(now).date()
    scope = _scope(branch)
    with transaction.atomic():
        counter = WalkinTokenCounter.objects.select_for_update().filter(scope=scope, day=day).first()
        if counter is None:
            try:
                with transaction.atomic():
                    counter = WalkinTokenCounter.objects.create(
                        scope=scope, day=day, last_number=_highest_issued_today(branch, day))
            except IntegrityError:          # another submission created today's row first
                pass
            counter = WalkinTokenCounter.objects.select_for_update().get(scope=scope, day=day)
        counter.last_number += 1
        counter.save(update_fields=['last_number', 'updated_at'])
        return f"WI-{branch_code(branch)}-{counter.last_number:03d}"


def preview_token(branch, now=None) -> str:
    """What the next token will probably be (shown on the form; not reserved)."""
    now = now or timezone.now()
    day = timezone.localtime(now).date()
    counter = WalkinTokenCounter.objects.filter(scope=_scope(branch), day=day).first()
    last = counter.last_number if counter else _highest_issued_today(branch, day)
    return f"WI-{branch_code(branch)}-{last + 1:03d}"
