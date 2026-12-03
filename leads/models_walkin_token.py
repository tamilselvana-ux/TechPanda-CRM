from __future__ import annotations

from django.db import models


class WalkinTokenCounter(models.Model):
    """
    Last walk-in kiosk token issued per branch per day (WI-<BRANCH>-<NNN>). Tokens come only from here,
    under a row lock, so they are unique and strictly increasing per branch per day, even when several
    students submit at the same moment. scope = branch id ('0' = no branch).
    """
    scope = models.CharField(max_length=20)
    day = models.DateField()
    last_number = models.PositiveIntegerField(default=0, db_default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['scope', 'day'], name='uniq_walkin_token_scope_day')]

    def __str__(self):
        return f"{self.scope} {self.day}: {self.last_number}"
