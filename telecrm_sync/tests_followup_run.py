from __future__ import annotations

"""
TeleCRM sync: _sync_followup_for_lead survives 2+ follow-ups on the same date (uses the latest,
logs a warning), and one bad lead never fails the whole sync run.
"""

import datetime
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from followups.models import FollowUp, FollowUpStatus
from leads.models import Lead


class TeleCRMFollowUpAndRunTests(TestCase):
    def test_two_followups_same_date_do_not_crash(self):
        from telecrm_sync.mapper import _sync_followup_for_lead
        lead = Lead.objects.create(name="TC", phone="9840077788", source="TeleCRM")
        day = timezone.now() + datetime.timedelta(days=2)
        for _ in range(2):
            FollowUp.objects.create(lead=lead, follow_up_date=timezone.localtime(day).date(), status=FollowUpStatus.PENDING)
        with self.assertLogs("telecrm_sync.mapper", level="WARNING"):
            result = _sync_followup_for_lead(lead, day, None, None, None)
        self.assertEqual(result, "pending")
        self.assertEqual(FollowUp.objects.filter(lead=lead).count(), 2)

    def test_one_bad_lead_does_not_fail_the_run(self):
        from telecrm_sync.management.commands.telecrm_sync import Command
        from telecrm_sync.models import TeleCRMLead, TeleCRMSyncRun
        good = Lead.objects.create(name="Good", phone="9840088899", source="TeleCRM")
        tc_good = TeleCRMLead.objects.create(telecrm_id="good", phone="9840088899", crm_lead=good, raw={})
        run = TeleCRMSyncRun.objects.create(kind="sync")

        def fake_ingest(raw_lead, actions, user_cache):
            if raw_lead["id"] == "bad":
                raise FollowUp.MultipleObjectsReturned("get() returned more than one FollowUp -- it returned 2!")
            return good, tc_good, False

        with mock.patch("telecrm_sync.management.commands.telecrm_sync.ingest_or_merge_lead", side_effect=fake_ingest):
            Command()._map_sync_batch(run, ["bad", "good"], {"bad": {"id": "bad"}, "good": {"id": "good"}}, {})
        self.assertEqual(run.leads_merged, 1)
        self.assertEqual(len(run.errors), 1)
        self.assertEqual(run.errors[0]["telecrm_id"], "bad")
        self.assertIn("MultipleObjectsReturned", run.errors[0]["error"])
