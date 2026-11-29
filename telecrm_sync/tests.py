from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from accounts.models import UserRole
from activities.models import Activity, Notification
from activities.services import create_notification
from branches.models import Branch
from calls.models import CallHistory, CallOutcome, CallStatus
from chat.models import Conversation, Message
from fb_leads.models import FacebookLead
from leads.models import (
    Lead,
    LeadAssignmentHistory,
    LeadStatus,
    LeadStatusHistory,
)
from products.models import Product
from .client import (
    SharedRateLimiter,
    TeleCRMAuthError,
    TeleCRMClient,
    TeleCRMError,
    TeleCRMRateLimitError,
    TeleCRMServerError,
    get_shared_rate_limiter,
)
from .mapper import (
    determine_lead_source_and_platform,
    ingest_lead_actions,
    ingest_or_merge_lead,
    is_sync_suppressed,
    normalize_telecrm_phone,
    resolve_branch_from_text,
    resolve_crm_status,
    resolve_telecrm_user,
    suppress_sync_side_effects,
    sync_telecrm_lead_payload,
)
from .models import (
    TeleCRMAction,
    TeleCRMLead,
    TeleCRMStatusMap,
    TeleCRMSyncRun,
    TeleCRMUser,
)

User = get_user_model()


class TeleCRMClientTests(TestCase):
    def setUp(self):
        self.client = TeleCRMClient(token="test_sync_token", enterprise_id="ent_123")
        self.client.INITIAL_BACKOFF_SEC = 0.01
        self.client.MAX_BACKOFF_SEC = 0.02

    @patch("requests.Session.request")
    def test_count_leads_success(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"total_count": 91420}'
        mock_resp.json.return_value = {"total_count": 91420}
        mock_request.return_value = mock_resp

        count = self.client.count_leads()
        self.assertEqual(count, 91420)
        mock_request.assert_called_once()
        args, kwargs = mock_request.call_args
        self.assertEqual(kwargs["params"], {"onlyCount": "true"})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test_sync_token")

    @patch("requests.Session.request")
    def test_list_leads_success(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"data": [{"id": "lead_1", "fields": {"name": "Test"}}, {"id": "lead_2"}]}'
        mock_resp.json.return_value = {
            "data": [{"id": "lead_1", "fields": {"name": "Test"}}, {"id": "lead_2"}]
        }
        mock_request.return_value = mock_resp

        leads = self.client.list_leads(skip=10, limit=50)
        self.assertEqual(len(leads), 2)
        self.assertEqual(leads[0]["id"], "lead_1")
        args, kwargs = mock_request.call_args
        self.assertEqual(kwargs["params"], {"skip": 10, "limit": 50})

    @patch("requests.Session.request")
    def test_list_leads_active_between(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"data": [{"id": "lead_active"}], "total_count": 1}'
        mock_resp.json.return_value = {"data": [{"id": "lead_active"}], "total_count": 1}
        mock_request.return_value = mock_resp

        start_dt = datetime(2026, 11, 19, 10, 0, tzinfo=dt_timezone.utc)
        end_dt = datetime(2026, 11, 19, 11, 0, tzinfo=dt_timezone.utc)
        leads, count = self.client.list_leads_active_between(start_dt, end_dt, skip=0, limit=100)

        self.assertEqual(count, 1)
        self.assertEqual(len(leads), 1)
        args, kwargs = mock_request.call_args
        self.assertIn("actions", kwargs["json"])
        self.assertIn("performed_at", kwargs["json"]["actions"])

    @patch("requests.Session.request")
    def test_get_lead_actions(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"data": [{"id": "act_1", "type": "OUTGOING_CALL"}], "total_count": 1}'
        mock_resp.json.return_value = {
            "data": [{"id": "act_1", "type": "OUTGOING_CALL"}],
            "total_count": 1
        }
        mock_request.return_value = mock_resp

        actions, total = self.client.get_lead_actions("lead_123", skip=0, limit=20)
        self.assertEqual(total, 1)
        self.assertEqual(actions[0]["type"], "OUTGOING_CALL")

    @patch("requests.Session.request")
    def test_get_team_members(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"data": [{"uid": "u1", "email": "agent@itechpanda.com"}]}'
        mock_resp.json.return_value = {
            "data": [{"uid": "u1", "email": "agent@itechpanda.com"}]
        }
        mock_request.return_value = mock_resp

        members = self.client.get_team_members()
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["email"], "agent@itechpanda.com")

    @patch("requests.Session.request")
    def test_get_lead_stage_pipeline(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"statuses": [{"id": "1", "label": "Fresh"}]}'
        mock_resp.json.return_value = {"statuses": [{"id": "1", "label": "Fresh"}]}
        mock_request.return_value = mock_resp

        pipeline = self.client.get_lead_stage_pipeline()
        self.assertIn("statuses", pipeline)
        self.assertEqual(pipeline["statuses"][0]["label"], "Fresh")

    @patch("requests.Session.request")
    def test_auth_error_non_retryable(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized - invalid sync token"
        mock_request.return_value = mock_resp

        with self.assertRaises(TeleCRMAuthError):
            self.client.count_leads()
        self.assertEqual(mock_request.call_count, 1)

    @patch("requests.Session.request")
    def test_retry_on_server_error(self, mock_request):
        mock_resp_500 = MagicMock()
        mock_resp_500.status_code = 500
        mock_resp_500.text = "Internal Server Error"

        mock_resp_200 = MagicMock()
        mock_resp_200.status_code = 200
        mock_resp_200.text = '{"total_count": 50}'
        mock_resp_200.json.return_value = {"total_count": 50}

        mock_request.side_effect = [mock_resp_500, mock_resp_200]

        count = self.client.count_leads()
        self.assertEqual(count, 50)
        self.assertEqual(mock_request.call_count, 2)

    def test_shared_rate_limiter_caps_across_workers(self):
        from concurrent.futures import ThreadPoolExecutor

        limiter = get_shared_rate_limiter()
        self.assertLessEqual(limiter.rate_per_sec, 4.0)

        shared = SharedRateLimiter(rate_per_sec=4.0)
        client_a = TeleCRMClient(token="tok", enterprise_id="ent", rate_limiter=shared)
        client_b = TeleCRMClient(token="tok", enterprise_id="ent", rate_limiter=shared)

        sleep_calls = []

        def fake_sleep(sec):
            sleep_calls.append(sec)

        with patch("telecrm_sync.client.time.sleep", side_effect=fake_sleep), \
             patch("telecrm_sync.client.time.monotonic", side_effect=[100.0] * 10):
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [
                    pool.submit(client_a.rate_limiter.acquire if i % 2 == 0 else client_b.rate_limiter.acquire)
                    for i in range(6)
                ]
                for f in futures:
                    f.result()

        stats = shared.get_stats()
        self.assertEqual(stats["total_requests"], 6)
        # First call at t=100.0 (no sleep), subsequent 5 calls spaced by 0.25s: 0.25, 0.50, 0.75, 1.00, 1.25
        self.assertEqual(len(sleep_calls), 5)
        self.assertAlmostEqual(max(sleep_calls), 1.25, places=2)

    @patch("telecrm_sync.client.time.sleep")
    @patch("requests.Session.request")
    def test_429_exponential_backoff_and_logging(self, mock_request, mock_sleep):
        shared = SharedRateLimiter(rate_per_sec=4.0)
        client = TeleCRMClient(token="tok", enterprise_id="ent", rate_limiter=shared)

        resp_429_1 = MagicMock(status_code=429, text="Too Many Requests", headers={})
        resp_429_2 = MagicMock(status_code=429, text="Too Many Requests", headers={})
        resp_200 = MagicMock(status_code=200, text='{"total_count": 7}')
        resp_200.json.return_value = {"total_count": 7}
        mock_request.side_effect = [resp_429_1, resp_429_2, resp_200]

        with self.assertLogs("telecrm_sync.client", level="WARNING") as cm:
            count = client.count_leads()

        self.assertEqual(count, 7)
        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(shared.get_stats()["rate_limit_429_count"], 2)
        self.assertTrue(any("HTTP 429 rate limit hit" in msg and "Exponential backoff" in msg for msg in cm.output))
        # Attempt 1 backoff >= 2.0s, shared penalize sleep, and Attempt 2 backoff >= 4.0s
        backoff_sleeps = [c.args[0] for c in mock_sleep.call_args_list if c.args[0] >= 2.0]
        self.assertGreaterEqual(len(backoff_sleeps), 2)
        self.assertGreaterEqual(backoff_sleeps[0], 2.0)
        self.assertTrue(any(s >= 4.0 for s in backoff_sleeps))

    def test_single_sync_token_shared_by_import_and_sync(self):
        with patch.object(settings, "TELECRM_SYNC_TOKEN", "unified_sync_tok"), \
             patch.object(settings, "TELECRM_TOKEN", ""):
            c1 = TeleCRMClient()
            c2 = TeleCRMClient()
            self.assertEqual(c1.token, "unified_sync_tok")
            self.assertEqual(c2.token, "unified_sync_tok")
            self.assertIs(c1.rate_limiter, c2.rate_limiter)


class TeleCRMMapperHelperTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_tnagar = Branch.objects.get_or_create(name="T. Nagar")[0]
        cls.branch_annanagar = Branch.objects.get_or_create(name="Anna Nagar")[0]
        cls.telecaller = User.objects.create_user(
            username="test_telecaller",
            email="telecaller@itechpanda.com",
            role=UserRole.TELECALLER
        )
        cls.counselor = User.objects.create_user(
            username="test_counselor",
            email="counselor@itechpanda.com",
            role=UserRole.COUNSELOR
        )

    def test_normalize_telecrm_phone(self):
        self.assertEqual(normalize_telecrm_phone("+919876543210"), "9876543210")
        self.assertEqual(normalize_telecrm_phone("919876543210"), "9876543210")
        self.assertEqual(normalize_telecrm_phone("09876543210"), "9876543210")
        self.assertEqual(normalize_telecrm_phone("9876543210"), "9876543210")
        self.assertEqual(normalize_telecrm_phone("+14155552671"), "+14155552671")
        self.assertEqual(normalize_telecrm_phone("", "lead_xyz"), "NoPhone-lead_xyz")
        self.assertEqual(normalize_telecrm_phone("null", "lead_xyz"), "NoPhone-lead_xyz")

    def test_resolve_telecrm_user(self):
        u = resolve_telecrm_user("telecaller@itechpanda.com")
        self.assertEqual(u, self.telecaller)

        TeleCRMUser.objects.create(
            uid="uid_counselor_99",
            email="counselor@itechpanda.com",
            name="Counselor Person",
            crm_user=self.counselor
        )
        u2 = resolve_telecrm_user("uid_counselor_99")
        self.assertEqual(u2, self.counselor)

        self.assertIsNone(resolve_telecrm_user("__telecrm"))

    def test_resolve_crm_status(self):
        self.assertEqual(resolve_crm_status("Fresh"), LeadStatus.NEW)
        self.assertEqual(resolve_crm_status("Interested"), LeadStatus.INTERESTED)
        self.assertEqual(resolve_crm_status("Call not picked_1"), LeadStatus.NO_ANSWER)
        self.assertEqual(resolve_crm_status("RNR"), LeadStatus.NO_ANSWER)
        self.assertEqual(resolve_crm_status("Busy"), LeadStatus.BUSY)
        self.assertEqual(resolve_crm_status("Switched off"), LeadStatus.SWITCHED_OFF)
        self.assertEqual(resolve_crm_status("Converted"), LeadStatus.ENROLLED)
        self.assertEqual(resolve_crm_status("Enrolled"), LeadStatus.ENROLLED)
        self.assertEqual(resolve_crm_status("UnknownStatus"), LeadStatus.NEW)

    def test_determine_lead_source_and_platform(self):
        fb_actions = [
            {
                "id": "act_fb",
                "type": "FACEBOOK",
                "creationTimestamp": 1000,
                "pageName": "Techpanda Anna Nagar",
            },
            {
                "id": "act_call",
                "type": "OUTGOING_CALL",
                "creationTimestamp": 2000,
            }
        ]
        src, plat, inf_branch = determine_lead_source_and_platform(fb_actions)
        self.assertEqual(src, "Facebook")
        self.assertEqual(plat, "facebook")
        self.assertEqual(inf_branch, "Anna Nagar")

        wa_actions = [
            {
                "id": "act_wa",
                "type": "INCOMING_WHATSAPP_MSG",
                "creationTimestamp": 1000,
                "referralMsg": {"sourceUrl": "https://www.instagram.com/p/123"},
            }
        ]
        src, plat, inf_branch = determine_lead_source_and_platform(wa_actions)
        self.assertEqual(src, "Meta Ads")
        self.assertEqual(plat, "instagram")

        src_def, plat_def, _ = determine_lead_source_and_platform([])
        self.assertEqual(src_def, "TeleCRM")
        self.assertEqual(plat_def, "other")


class TeleCRMLeadIngestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_tnagar = Branch.objects.get_or_create(name="T. Nagar")[0]
        cls.branch_annanagar = Branch.objects.get_or_create(name="Anna Nagar")[0]
        cls.telecaller = User.objects.create_user(
            username="tc_agent",
            email="tc@itechpanda.com",
            role=UserRole.TELECALLER
        )
        cls.counselor = User.objects.create_user(
            username="co_agent",
            email="co@itechpanda.com",
            role=UserRole.COUNSELOR
        )

    def test_create_new_lead_with_rating_zero_and_branch_inference(self):
        raw_lead = {
            "id": "tc_lead_new_1",
            "employeeid": "tc@itechpanda.com",
            "status": "Fresh",
            "rating": 0,
            "fields": {
                "name": "Arun Kumar",
                "phone": "+919876500001",
                "email_1": "arun@example.com",
                "courses": "full_stack_development",
                "created_on": 1700000000000,
                "modified_on": 1700000000000,
            }
        }
        actions = [
            {
                "id": "act_fb_1",
                "type": "FACEBOOK",
                "creationTimestamp": 1700000000000,
                "pageName": "Techpanda Anna Nagar",
            }
        ]

        lead, tc_mirror, created = ingest_or_merge_lead(raw_lead, actions)
        self.assertTrue(created)
        self.assertEqual(lead.name, "Arun Kumar")
        self.assertEqual(lead.normalized_phone, "9876500001")
        self.assertEqual(lead.email, "arun@example.com")
        self.assertEqual(lead.status, LeadStatus.NEW)
        # Rating 0 must be empty / None, NOT 1
        self.assertIsNone(lead.rating)
        self.assertEqual(lead.custom_fields.get("telecrm_rating"), 0)
        # Branch must remain None (branch_source='none') when status/preferred/base/assignee are all absent
        self.assertIsNone(lead.branch)
        self.assertEqual(lead.branch_source, "none")
        # Assignee role TELECALLER -> assigned_telecaller set
        self.assertEqual(lead.assigned_telecaller, self.telecaller)
        self.assertIsNone(lead.assigned_counselor)
        self.assertEqual(lead.current_owner_type, "TELECALLER")
        self.assertEqual(lead.assignment_status, "Assigned")

    def test_create_new_lead_with_counselor_assignment(self):
        raw_lead = {
            "id": "tc_lead_counselor_1",
            "employeeid": "co@itechpanda.com",
            "status": "Interested",
            "rating": 4,
            "fields": {
                "name": "Kavitha S",
                "phone": "9876500002",
                "created_on": 1700000000000,
            }
        }
        lead, _, created = ingest_or_merge_lead(raw_lead)
        self.assertTrue(created)
        self.assertEqual(lead.rating, 4)
        self.assertEqual(lead.assigned_counselor, self.counselor)
        self.assertIsNone(lead.assigned_telecaller)
        self.assertEqual(lead.current_owner_type, "COUNSELOR")

    def test_merge_existing_lead_terminal_status_protection(self):
        existing = Lead.objects.create(
            name="Existing Student",
            phone="9876500003",
            normalized_phone="9876500003",
            email="student@example.com",
            status=LeadStatus.ENROLLED,
            branch=self.branch_tnagar
        )

        raw_lead = {
            "id": "tc_lead_merge_1",
            "status": "Lost",
            "fields": {
                "name": "Updated Name",
                "phone": "9876500003",
                "email_1": "",
            }
        }
        lead, _, created = ingest_or_merge_lead(raw_lead)
        self.assertFalse(created)
        self.assertEqual(lead.id, existing.id)
        # Terminal status ENROLLED must NOT be downgraded to Lost
        self.assertEqual(lead.status, LeadStatus.ENROLLED)
        # Existing email must not be overwritten by empty email
        self.assertEqual(lead.email, "student@example.com")

    def test_merge_replaces_placeholder_name(self):
        existing = Lead.objects.create(
            name="Lead 9876500004",
            phone="9876500004",
            normalized_phone="9876500004",
            status=LeadStatus.NEW
        )

        raw_lead = {
            "id": "tc_lead_name_replace",
            "fields": {
                "name": "Real Prospect Name",
                "phone": "9876500004",
            }
        }
        lead, _, created = ingest_or_merge_lead(raw_lead)
        self.assertFalse(created)
        self.assertEqual(lead.name, "Real Prospect Name")


class TeleCRMActionIngestionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.telecaller = User.objects.create_user(
            username="tc_call_agent",
            email="call_agent@itechpanda.com",
            role=UserRole.TELECALLER
        )
        cls.lead = Lead.objects.create(
            name="Call Test Lead",
            phone="9876500005",
            normalized_phone="9876500005",
            status=LeadStatus.NEW
        )
        cls.tc_lead = TeleCRMLead.objects.create(
            telecrm_id="tc_lead_act_test",
            phone="9876500005",
            crm_lead=cls.lead
        )

    def test_call_sync_deduplication(self):
        call_time = datetime(2026, 11, 19, 10, 30, tzinfo=dt_timezone.utc)
        call_time_ms = int(call_time.timestamp() * 1000)

        existing_call = CallHistory.objects.create(
            lead=self.lead,
            caller=self.telecaller,
            call_started_at=call_time,
            duration=45,
            call_status=CallStatus.CONNECTED,
            call_outcome=CallOutcome.INTERESTED,
            notes="Recording from Call Sync Android App",
            recording_url="local_recordings/rec_001.mp3"
        )

        # TeleCRM action arriving with start time 20 seconds later (+20s) and same duration (45s)
        telecrm_call_action = [
            {
                "id": "tc_act_call_duplicate",
                "type": "OUTGOING_CALL",
                "creationTimestamp": call_time_ms + 20000,
                "duration": 45,
                "feedback": "CONNECTED",
                "note": "TeleCRM duplicate call",
                "employeeid": "call_agent@itechpanda.com"
            }
        ]

        mapped_count = ingest_lead_actions(self.lead, self.tc_lead, telecrm_call_action)
        self.assertEqual(mapped_count, 1)

        # Verify only 1 CallHistory record exists in total (no duplicate created!)
        self.assertEqual(CallHistory.objects.filter(lead=self.lead).count(), 1)
        self.assertEqual(CallHistory.objects.first().id, existing_call.id)
        act_rec = TeleCRMAction.objects.get(telecrm_id="tc_act_call_duplicate")
        self.assertEqual(act_rec.crm_object_type, "CallHistory")
        self.assertEqual(act_rec.crm_object_id, str(existing_call.id))

    def test_notes_route_to_activity_only(self):
        note_actions = [
            {
                "id": "tc_act_note_user",
                "type": "USER_NOTE",
                "creationTimestamp": 1700000000000,
                "text": "User manual note content",
                "employeeid": "call_agent@itechpanda.com"
            },
            {
                "id": "tc_act_note_system",
                "type": "SYSTEM_NOTE",
                "creationTimestamp": 1700000005000,
                "text": "System notification content",
                "employeeid": "__telecrm"
            }
        ]

        self.lead.notes = ""
        self.lead.save()

        mapped_count = ingest_lead_actions(self.lead, self.tc_lead, note_actions)
        self.assertEqual(mapped_count, 2)

        self.lead.refresh_from_db()
        self.assertEqual(self.lead.notes, "")

        activities = Activity.objects.filter(object_id=str(self.lead.id))
        self.assertEqual(activities.count(), 2)

        user_act = activities.filter(action="TeleCRM Note").first()
        self.assertIsNotNone(user_act)
        self.assertEqual(user_act.user, self.telecaller)
        self.assertEqual(user_act.description, "User manual note content")

        sys_act = activities.filter(action="TeleCRM System Note").first()
        self.assertIsNotNone(sys_act)
        self.assertIsNone(sys_act.user)
        self.assertEqual(sys_act.description, "System notification content")

    def test_status_change_and_assignment_actions(self):
        actions = [
            {
                "id": "tc_act_status_1",
                "type": "STATUS_CHANGE",
                "creationTimestamp": 1700000010000,
                "fromStatusid": "1",
                "toStatusid": "3",
                "employeeid": "call_agent@itechpanda.com"
            },
            {
                "id": "tc_act_assign_1",
                "type": "LEAD_ASSIGNMENT",
                "creationTimestamp": 1700000015000,
                "assignedto": "call_agent@itechpanda.com"
            }
        ]
        mapped_count = ingest_lead_actions(self.lead, self.tc_lead, actions)
        self.assertEqual(mapped_count, 2)

        status_history = LeadStatusHistory.objects.filter(lead=self.lead)
        self.assertEqual(status_history.count(), 1)
        self.assertEqual(status_history.first().new_status, LeadStatus.INTERESTED)

        assign_history = LeadAssignmentHistory.objects.filter(lead=self.lead)
        self.assertEqual(assign_history.count(), 1)
        self.assertEqual(assign_history.first().to_user, self.telecaller)

    def test_idempotent_reexecution(self):
        actions = [
            {
                "id": "tc_act_idempotent_test",
                "type": "SYSTEM_NOTE",
                "creationTimestamp": 1700000020000,
                "text": "Idempotent note"
            }
        ]
        count1 = ingest_lead_actions(self.lead, self.tc_lead, actions)
        self.assertEqual(count1, 1)

        count2 = ingest_lead_actions(self.lead, self.tc_lead, actions)
        self.assertEqual(count2, 0)
        self.assertEqual(Activity.objects.filter(description="Idempotent note").count(), 1)


class TeleCRMSideEffectSuppressionTests(TestCase):
    def test_side_effect_suppression_prevents_notifications(self):
        user = User.objects.create_user(username="notify_user", email="notify@itechpanda.com")

        # Outside suppression: Notification is created
        self.assertFalse(is_sync_suppressed())
        n1 = create_notification(user, "Normal alert", "Normal body")
        self.assertIsNotNone(n1)
        self.assertEqual(Notification.objects.filter(recipient=user).count(), 1)

        # Inside suppression: Notification is completely suppressed
        with suppress_sync_side_effects():
            self.assertTrue(is_sync_suppressed())
            n2 = create_notification(user, "Suppressed alert", "Suppressed body")
            self.assertIsNone(n2)
            self.assertEqual(Notification.objects.filter(recipient=user).count(), 1)

        # Outside suppression again: Flag reverts to False
        self.assertFalse(is_sync_suppressed())


class TeleCRMImportCommandTests(TestCase):
    def test_missing_token_raises_command_error(self):
        from io import StringIO
        from django.core.management import call_command
        from django.core.management.base import CommandError

        out = StringIO()
        with patch.object(settings, "TELECRM_SYNC_TOKEN", ""), patch.object(settings, "TELECRM_TOKEN", ""):
            with self.assertRaises(CommandError):
                call_command("telecrm_import", stdout=out)

    @patch("telecrm_sync.management.commands.telecrm_import.TeleCRMClient")
    def test_import_command_end_to_end_mocked(self, mock_client_cls):
        from io import StringIO
        from django.core.management import call_command

        mock_client = MagicMock()
        mock_client.token = "mock_sync_token"
        mock_client.enterprise_id = "mock_enterprise"
        mock_client.count_leads.return_value = 2
        mock_client.get_team_members.return_value = [
            {"uid": "uid_agent_1", "email": "agent1@itechpanda.com", "name": "Agent One"}
        ]
        mock_client.get_lead_stage_pipeline.return_value = {
            "statuses": [{"id": "1", "label": "Fresh"}]
        }
        mock_client.list_leads.return_value = [
            {
                "id": "tc_cmd_lead_1",
                "employeeid": "agent1@itechpanda.com",
                "status": "Fresh",
                "rating": 0,
                "fields": {
                    "name": "Command Test Lead 1",
                    "phone": "9876543211",
                    "created_on": 1700000000000,
                }
            },
            {
                "id": "tc_cmd_lead_2",
                "employeeid": "agent1@itechpanda.com",
                "status": "Interested",
                "rating": 5,
                "fields": {
                    "name": "Command Test Lead 2",
                    "phone": "9876543212",
                    "created_on": 1700000010000,
                }
            }
        ]
        mock_client.get_lead_actions.side_effect = [
            ([{"id": "cmd_act_1", "type": "USER_NOTE", "creationTimestamp": 1700000000000, "text": "Note 1"}], 1),
            ([{"id": "cmd_act_2", "type": "USER_NOTE", "creationTimestamp": 1700000010000, "text": "Note 2"}], 1),
        ]
        mock_client_cls.return_value = mock_client

        out = StringIO()
        call_command(
            "telecrm_import",
            "--max", 2,
            "--token", "mock_token",
            "--workers", 1,
            stdout=out
        )

        output = out.getvalue()
        self.assertIn("TeleCRM Import Completed Successfully", output)
        self.assertEqual(Lead.objects.filter(phone__in=["9876543211", "9876543212"]).count(), 2)
        self.assertEqual(TeleCRMLead.objects.count(), 2)
        self.assertEqual(TeleCRMAction.objects.count(), 2)

        sync_run = TeleCRMSyncRun.objects.filter(kind="import").first()
        self.assertIsNotNone(sync_run)
        self.assertEqual(sync_run.status, "COMPLETED")
        self.assertEqual(sync_run.leads_seen, 2)
        self.assertEqual(sync_run.leads_created, 2)


class TeleCRMSyncCommandTests(TestCase):
    def test_disabled_sync_is_noop(self):
        from io import StringIO
        from django.core.management import call_command

        out = StringIO()
        with patch.object(settings, "TELECRM_SYNC_ENABLED", False):
            call_command("telecrm_sync", stdout=out)

        self.assertIn("TELECRM_SYNC_ENABLED is False", out.getvalue())
        self.assertEqual(TeleCRMSyncRun.objects.filter(kind="sync").count(), 0)

    def test_active_lock_prevents_concurrent_runs(self):
        from io import StringIO
        from django.core.management import call_command

        # Create active running task
        TeleCRMSyncRun.objects.create(
            kind="sync",
            status="RUNNING",
            started_at=timezone.now()
        )

        out = StringIO()
        call_command("telecrm_sync", "--force", stdout=out)
        self.assertIn("Another TeleCRM sync task", out.getvalue())
        # No second run was created
        self.assertEqual(TeleCRMSyncRun.objects.filter(kind="sync").count(), 1)

    @patch("telecrm_sync.management.commands.telecrm_sync.TeleCRMClient")
    def test_incremental_sync_end_to_end_mocked(self, mock_client_cls):
        from io import StringIO
        from django.core.management import call_command

        mock_client = MagicMock()
        mock_client.token = "mock_sync_token"
        mock_client.enterprise_id = "mock_enterprise"

        # Discover 1 new lead
        mock_client.list_leads.return_value = [
            {
                "id": "tc_sync_lead_1",
                "employeeid": "agent_sync@itechpanda.com",
                "status": "Fresh",
                "rating": 3,
                "fields": {
                    "name": "Sync Lead One",
                    "phone": "9876543299",
                    "created_on": 1700000000000,
                }
            }
        ]
        # Active in window: none
        mock_client.list_leads_active_between.return_value = ([], 0)

        # 1 new action
        mock_client.get_lead_actions.return_value = (
            [{"id": "sync_act_1", "type": "USER_NOTE", "creationTimestamp": 1700000000000, "text": "Sync note"}],
            1
        )
        mock_client_cls.return_value = mock_client

        out = StringIO()
        call_command("telecrm_sync", "--force", stdout=out)
        output = out.getvalue()

        self.assertIn("COMPLETED", output)
        self.assertEqual(Lead.objects.filter(phone="9876543299").count(), 1)
        self.assertEqual(TeleCRMLead.objects.filter(telecrm_id="tc_sync_lead_1").count(), 1)
        self.assertEqual(TeleCRMAction.objects.filter(telecrm_id="sync_act_1").count(), 1)

        run = TeleCRMSyncRun.objects.filter(kind="sync", status="COMPLETED").first()
        self.assertIsNotNone(run)
        self.assertEqual(run.leads_created, 1)

    @patch("telecrm_sync.management.commands.telecrm_sync.TeleCRMClient")
    def test_sync_exits_cleanly_when_import_holds_lock(self, mock_client_cls):
        from io import StringIO
        from django.core.management import call_command
        from django.test import override_settings
        from .models import SyncLock

        acquired, _ = SyncLock.acquire(holder="import", run_id=999, disable_sync_while_held=True)
        self.assertTrue(acquired)
        try:
            out = StringIO()
            with override_settings(TELECRM_SYNC_ENABLED=True):
                call_command("telecrm_sync", "--force", stdout=out)
            self.assertIn("holds SyncLock", out.getvalue())
            mock_client_cls.assert_not_called()
        finally:
            SyncLock.release(holder="import")

    @patch("telecrm_sync.management.commands.telecrm_import.TeleCRMClient")
    def test_import_holds_lock_and_enables_sync_only_after_finish(self, mock_client_cls):
        from io import StringIO
        from django.core.management import call_command
        from django.test import override_settings
        from .models import SyncLock

        mock_client = MagicMock()
        mock_client.token = "tok"
        mock_client.rate_limiter.get_stats.return_value = {
            "total_requests": 4,
            "rate_limit_429_count": 0,
            "elapsed_sec": 1.0,
            "requests_per_sec": 4.0,
            "requests_per_hour": 14400.0,
            "cap_rps": 4.0,
        }
        mock_client.list_team_members.return_value = []
        mock_client.get_enterprise_statuses.return_value = []
        mock_client.count_leads.return_value = 0

        # While import is mid-run (inside list_leads), SyncLock must be held by import and sync disabled
        observed_during_run = {}

        def fake_list_leads(skip=0, limit=100):
            observed_during_run["held_by_import"] = SyncLock.is_held(holder="import")
            observed_during_run["sync_enabled"] = SyncLock.is_sync_enabled()
            return []

        mock_client.list_leads.side_effect = fake_list_leads
        mock_client_cls.return_value = mock_client

        with override_settings(TELECRM_SYNC_ENABLED=False):
            out = StringIO()
            call_command("telecrm_import", "--skip-history", stdout=out)
            self.assertTrue(observed_during_run.get("held_by_import"))
            self.assertFalse(observed_during_run.get("sync_enabled"))
            self.assertFalse(SyncLock.is_held(holder="import"))
            self.assertTrue(SyncLock.is_sync_enabled())
            self.assertIn("req/hr", out.getvalue())

    def test_rederive_branches_precedence_and_preserves_human_branch(self):
        from io import StringIO
        from django.core.management import call_command

        b_tnagar, _ = Branch.objects.get_or_create(name="T. Nagar")
        b_velachery, _ = Branch.objects.get_or_create(name="Velachery")
        b_porur, _ = Branch.objects.get_or_create(name="Porur")

        tc = User.objects.create_user(
            username="tc_rederive",
            email="tc_rederive@itechpanda.com",
            role=UserRole.TELECALLER,
            branch=b_porur,
        )
        TeleCRMUser.objects.create(
            uid="uid_rederive_1",
            email="tc_rederive@itechpanda.com",
            name="TC Rederive",
            crm_user=tc,
        )

        # 1. Old T. Nagar default (branch_source='none') -> falls back to assignee.branch (Porur)
        l_default = Lead.objects.create(
            name="Old Default",
            phone="9876540001",
            branch=b_tnagar,
            branch_source="none",
        )
        TeleCRMLead.objects.create(
            telecrm_id="tc_rd_1",
            phone="9876540001",
            crm_lead=l_default,
            raw={"employeeid": "tc_rederive@itechpanda.com", "fields": {}},
        )

        # 2. Human-set Velachery (even if branch_source='none') -> must NOT be changed
        l_human = Lead.objects.create(
            name="Human Set",
            phone="9876540002",
            branch=b_velachery,
            branch_source="none",
        )
        TeleCRMLead.objects.create(
            telecrm_id="tc_rd_2",
            phone="9876540002",
            crm_lead=l_human,
            raw={"employeeid": "tc_rederive@itechpanda.com", "fields": {}},
        )

        out = StringIO()
        call_command("telecrm_rederive_branches", stdout=out)
        l_default.refresh_from_db()
        l_human.refresh_from_db()

        self.assertEqual(l_default.branch, b_porur)
        self.assertEqual(l_default.branch_source, "assignee")
        self.assertEqual(l_human.branch, b_velachery)
        self.assertEqual(l_human.branch_source, "none")

    @patch("telecrm_sync.management.commands.telecrm_import.TeleCRMClient")
    def test_resume_failed_run_skips_extracted_leads_and_fetched_history(self, mock_client_cls):
        from io import StringIO
        from django.core.management import call_command

        # Existing FAILED run with skip=2 already extracted and 1 lead already history_fetched=True
        failed_run = TeleCRMSyncRun.objects.create(
            kind="import",
            status="FAILED",
            leads_seen=2,
            cursor={"skip": 2, "history_done": False, "mapping_done": False},
        )
        TeleCRMLead.objects.create(
            telecrm_id="tc_done_1",
            phone="9876541111",
            history_fetched=True,
            raw={"id": "tc_done_1", "fields": {"name": "Done Lead", "phone": "9876541111"}},
        )
        TeleCRMLead.objects.create(
            telecrm_id="tc_pending_2",
            phone="9876542222",
            history_fetched=False,
            raw={"id": "tc_pending_2", "fields": {"name": "Pending Lead", "phone": "9876542222"}},
        )

        mock_client = MagicMock()
        mock_client.token = "tok"
        mock_client.rate_limiter.get_stats.return_value = {
            "total_requests": 3, "rate_limit_429_count": 0, "elapsed_sec": 1.0,
            "requests_per_sec": 3.0, "requests_per_hour": 10800.0, "cap_rps": 4.0,
        }
        mock_client.get_team_members.return_value = []
        mock_client.get_lead_stage_pipeline.return_value = {"statuses": []}
        mock_client.count_leads.return_value = 2
        mock_client.get_lead_actions.return_value = ([], 0)
        mock_client_cls.return_value = mock_client

        out = StringIO()
        call_command("telecrm_import", "--resume", "--noinput", stdout=out)

        failed_run.refresh_from_db()
        self.assertEqual(failed_run.status, "COMPLETED")
        # Must NOT re-download leads when skip >= total_enterprise_leads
        mock_client.list_leads.assert_not_called()
        # Must ONLY fetch history for tc_pending_2, NOT tc_done_1
        mock_client.get_lead_actions.assert_called_once_with("tc_pending_2", skip=0, limit=100)

    def test_dashboard_shows_failed_run_even_when_errors_json_empty(self):
        admin = User.objects.create_user(
            username="admin_dash_err",
            email="admin_dash_err@itechpanda.com",
            password="pw",
            role=UserRole.ADMIN,
        )
        failed = TeleCRMSyncRun.objects.create(kind="import", status="FAILED", errors=[])
        self.client.force_login(admin)
        resp = self.client.get("/admin/telecrm-sync/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Recent Integration Warnings")
        self.assertContains(resp, f"#{failed.id}")

    def test_multiple_invalid_short_phones_do_not_collide_on_normalized_phone(self):
        l1, _, c1 = ingest_or_merge_lead(
            {"id": "tc_inv_91_a", "status": "Fresh", "fields": {"name": "Short A", "phone": "+91"}}
        )
        l2, _, c2 = ingest_or_merge_lead(
            {"id": "tc_inv_91_b", "status": "Fresh", "fields": {"name": "Short B", "phone": "91"}}
        )
        self.assertTrue(c1)
        self.assertTrue(c2)
        self.assertTrue(l1.phone_invalid)
        self.assertTrue(l2.phone_invalid)
        self.assertIsNone(l1.normalized_phone)
        self.assertIsNone(l2.normalized_phone)

    def test_ingest_lead_actions_maps_preexisting_unmapped_actions_and_unknown_caller_fallback(self):
        lead = Lead.objects.create(name="Action Lead", phone="9876543288")
        tc_lead = TeleCRMLead.objects.create(telecrm_id="tc_act_lead_1", phone="9876543288", crm_lead=lead)

        raw_call = {
            "id": "act_pre_call_1",
            "type": "OUTGOING_CALL",
            "creationTimestamp": 1700000000000,
            "duration": 42,
            "feedback": "CONNECTED",
            "employeeid": "unknown_emp_uid_999",
        }
        # Pre-create TeleCRMAction as Step 2 does (mapped_ok=False)
        pre = TeleCRMAction.objects.create(
            telecrm_id="act_pre_call_1",
            lead=tc_lead,
            type="OUTGOING_CALL",
            occurred_at=timezone.now(),
            employee_uid="unknown_emp_uid_999",
            raw=raw_call,
            mapped_ok=False,
        )

        mapped = ingest_lead_actions(lead, tc_lead, [raw_call])
        self.assertEqual(mapped, 1)
        pre.refresh_from_db()
        self.assertTrue(pre.mapped_ok)
        ch = CallHistory.objects.get(telecrm_action_id="act_pre_call_1")
        self.assertEqual(ch.caller.username, "telecrm_system")
        self.assertIn("unknown_emp_uid_999", ch.notes)

    def test_telecrm_remap_actions_dry_run_apply_and_idempotent_rerun(self):
        from io import StringIO
        from django.core.management import call_command
        from followups.models import FollowUp
        from activities.models import Activity
        from chat.models import Message

        lead = Lead.objects.create(name="Remap Lead", phone="9876543277")
        tc_lead = TeleCRMLead.objects.create(telecrm_id="tc_remap_lead_1", phone="9876543277", crm_lead=lead)
        tcu = TeleCRMUser.objects.create(uid="uid_unlinked_1", email="newstaff@itechpanda.com", name="New Staff", crm_user=None)
        TeleCRMUser.objects.create(uid="uid_vendor_1", email="murad.ali@telecrm.in", name="Murad", crm_user=None)

        now_ms = int(timezone.now().timestamp() * 1000)
        TeleCRMAction.objects.create(
            telecrm_id="remap_call_1", lead=tc_lead, type="OUTGOING_CALL", occurred_at=timezone.now(),
            employee_uid="uid_unlinked_1", mapped_ok=False,
            raw={"id": "remap_call_1", "type": "OUTGOING_CALL", "creationTimestamp": now_ms, "duration": 75, "feedback": "CONNECTED", "employeeid": "uid_unlinked_1"},
        )
        TeleCRMAction.objects.create(
            telecrm_id="remap_task_1", lead=tc_lead, type="TASK_CREATION_ACTION", occurred_at=timezone.now(),
            employee_uid="uid_unlinked_1", mapped_ok=False,
            raw={"id": "remap_task_1", "type": "TASK_CREATION_ACTION", "creationTimestamp": now_ms, "taskDeadlineTime": now_ms + 86400000, "taskName": "Follow up", "taskType": "SINGLE_LEAD_CALL_FOLLOWUP", "taskStatus": "1_ACTIVE", "taskAssignee": "uid_unlinked_1"},
        )
        TeleCRMAction.objects.create(
            telecrm_id="remap_note_1", lead=tc_lead, type="USER_NOTE", occurred_at=timezone.now(),
            employee_uid="uid_vendor_1", mapped_ok=False,
            raw={"id": "remap_note_1", "type": "USER_NOTE", "creationTimestamp": now_ms, "text": "Spoke to student", "employeeid": "uid_vendor_1"},
        )
        TeleCRMAction.objects.create(
            telecrm_id="remap_wa_1", lead=tc_lead, type="INCOMING_WHATSAPP_MSG", occurred_at=timezone.now(),
            employee_uid="__telecrm", mapped_ok=False,
            raw={"id": "remap_wa_1", "type": "INCOMING_WHATSAPP_MSG", "creationTimestamp": now_ms, "messageText": "Hi"},
        )
        TeleCRMAction.objects.create(
            telecrm_id="remap_st_1", lead=tc_lead, type="STATUS_CHANGE", occurred_at=timezone.now(),
            employee_uid="uid_unlinked_1", mapped_ok=False,
            raw={"id": "remap_st_1", "type": "STATUS_CHANGE", "creationTimestamp": now_ms, "fromStatusid": "1", "toStatusid": "3"},
        )

        # 1. Dry run creates 0 rows
        out_dry = StringIO()
        call_command("telecrm_remap_actions", "--types", "calls,tasks,notes,whatsapp,status", "--batch", "5000", "--dry-run", stdout=out_dry)
        self.assertEqual(CallHistory.objects.filter(telecrm_action_id="remap_call_1").count(), 0)
        self.assertIn("would_create=1", out_dry.getvalue())

        # 2. Real run creates all 5 and links inactive user + TeleCRM System
        out_real = StringIO()
        call_command("telecrm_remap_actions", "--types", "calls,tasks,notes,whatsapp,status", "--batch", "5000", stdout=out_real)
        tcu.refresh_from_db()
        self.assertIsNotNone(tcu.crm_user)
        self.assertFalse(tcu.crm_user.is_active)
        self.assertEqual(CallHistory.objects.filter(telecrm_action_id="remap_call_1").count(), 1)
        self.assertEqual(FollowUp.objects.filter(lead=lead).count(), 1)
        self.assertEqual(Activity.objects.filter(object_id=str(lead.id), action="TeleCRM Note").count(), 1)
        self.assertEqual(Message.objects.filter(whatsapp_message_id="telecrm_remap_wa_1").count(), 1)
        self.assertEqual(LeadStatusHistory.objects.filter(lead=lead).count(), 1)

        # 3. Re-run is 100% idempotent (0 duplicates)
        out_rerun = StringIO()
        call_command("telecrm_remap_actions", "--types", "calls,tasks,notes,whatsapp,status", "--batch", "5000", stdout=out_rerun)
        self.assertEqual(CallHistory.objects.filter(telecrm_action_id="remap_call_1").count(), 1)
        self.assertEqual(FollowUp.objects.filter(lead=lead).count(), 1)
        self.assertEqual(Message.objects.filter(whatsapp_message_id="telecrm_remap_wa_1").count(), 1)
        self.assertIn("already_mapped=1", out_rerun.getvalue())

    def test_remap_whatsapp_suppresses_side_effects_and_marks_read(self):
        from io import StringIO
        from django.core.management import call_command
        from chat.models import Conversation, Message

        lead = Lead.objects.create(name="WA Lead", phone="9876543266")
        tc_lead = TeleCRMLead.objects.create(telecrm_id="tc_wa_lead_1", phone="9876543266", crm_lead=lead)
        old_dt = timezone.now() - timedelta(days=45)
        old_ms = int(old_dt.timestamp() * 1000)

        TeleCRMAction.objects.create(
            telecrm_id="wa_in_hist_1",
            lead=tc_lead,
            type="INCOMING_WHATSAPP_MSG",
            occurred_at=old_dt,
            employee_uid="__telecrm",
            mapped_ok=False,
            raw={"id": "wa_in_hist_1", "type": "INCOMING_WHATSAPP_MSG", "creationTimestamp": old_ms, "messageText": "Fee details?"},
        )

        with patch("requests.post") as mock_req_post, patch("requests.Session.post") as mock_sess_post:
            out = StringIO()
            call_command("telecrm_remap_actions", "--types", "whatsapp", "--batch", "5000", stdout=out)
            mock_req_post.assert_not_called()
            mock_sess_post.assert_not_called()

        self.assertEqual(Message.objects.filter(sender="agent").count(), 0)
        msg = Message.objects.get(whatsapp_message_id="telecrm_wa_in_hist_1")
        self.assertEqual(msg.status, "read")
        self.assertEqual(int(msg.timestamp.timestamp()), int(old_dt.timestamp()))
        conv = Conversation.objects.get(phone_number="9876543266")
        self.assertEqual(conv.unread_count, 0)
        self.assertEqual(int(conv.last_message_time.timestamp()), int(old_dt.timestamp()))
        self.assertEqual(Notification.objects.count(), 0)

    def test_remap_tasks_completed_and_older_than_30_days_closed(self):
        from io import StringIO
        from django.core.management import call_command
        from followups.models import FollowUp, FollowUpStatus

        lead = Lead.objects.create(name="Task Lead", phone="9876543255")
        tc_lead = TeleCRMLead.objects.create(telecrm_id="tc_task_lead_1", phone="9876543255", crm_lead=lead)
        now = timezone.now()
        now_ms = int(now.timestamp() * 1000)
        old_45d_ms = int((now - timedelta(days=45)).timestamp() * 1000)
        recent_5d_ms = int((now - timedelta(days=5)).timestamp() * 1000)
        future_2d_ms = int((now + timedelta(days=2)).timestamp() * 1000)

        # 1. Recent task with CALL_FOLLOWUP_COMPLETION_ACTION -> Completed
        TeleCRMAction.objects.create(
            telecrm_id="t_act_done", lead=tc_lead, type="TASK_CREATION_ACTION", occurred_at=now, mapped_ok=False,
            raw={"id": "t_act_done", "type": "TASK_CREATION_ACTION", "taskid": "task_done_1", "taskDeadlineTime": future_2d_ms, "taskName": "Done task", "taskStatus": "1_ACTIVE"},
        )
        TeleCRMAction.objects.create(
            telecrm_id="t_comp_done", lead=tc_lead, type="CALL_FOLLOWUP_COMPLETION_ACTION", occurred_at=now, mapped_ok=False,
            raw={"id": "t_comp_done", "type": "CALL_FOLLOWUP_COMPLETION_ACTION", "taskid": "task_done_1"},
        )
        # 2. Task due > 30 days ago (not explicitly completed) -> Completed (history only)
        TeleCRMAction.objects.create(
            telecrm_id="t_act_old", lead=tc_lead, type="TASK_CREATION_ACTION", occurred_at=now, mapped_ok=False,
            raw={"id": "t_act_old", "type": "TASK_CREATION_ACTION", "taskid": "task_old_1", "taskDeadlineTime": old_45d_ms, "taskName": "Old task", "taskStatus": "1_ACTIVE"},
        )
        # 3. Task due 5 days ago (within 30d, uncompleted) -> Overdue
        TeleCRMAction.objects.create(
            telecrm_id="t_act_ovd", lead=tc_lead, type="TASK_CREATION_ACTION", occurred_at=now, mapped_ok=False,
            raw={"id": "t_act_ovd", "type": "TASK_CREATION_ACTION", "taskid": "task_ovd_1", "taskDeadlineTime": recent_5d_ms, "taskName": "Recent overdue", "taskStatus": "1_ACTIVE"},
        )
        # 4. Task due in 2 days -> Pending
        TeleCRMAction.objects.create(
            telecrm_id="t_act_pend", lead=tc_lead, type="TASK_CREATION_ACTION", occurred_at=now, mapped_ok=False,
            raw={"id": "t_act_pend", "type": "TASK_CREATION_ACTION", "taskid": "task_pend_1", "taskDeadlineTime": future_2d_ms, "taskName": "Future pending", "taskStatus": "1_ACTIVE"},
        )

        out = StringIO()
        call_command("telecrm_remap_actions", "--types", "tasks", "--batch", "5000", stdout=out)
        self.assertEqual(FollowUp.objects.filter(lead=lead, status=FollowUpStatus.COMPLETED).count(), 2)
        self.assertEqual(FollowUp.objects.filter(lead=lead, status=FollowUpStatus.OVERDUE).count(), 1)
        self.assertEqual(FollowUp.objects.filter(lead=lead, status=FollowUpStatus.PENDING).count(), 1)
        self.assertIn("FollowUp states", out.getvalue())

    def test_remap_preserves_2026_11_24_timestamps_and_leaderboard_counts_call(self):
        from io import StringIO
        from zoneinfo import ZoneInfo
        from django.core.management import call_command
        from reports.services.metrics import calculate_total_stats, get_period_bounds

        ist = ZoneInfo("Asia/Kolkata")
        dt_nov24 = datetime(2026, 11, 24, 14, 30, 0, tzinfo=ist)
        ms_nov24 = int(dt_nov24.timestamp() * 1000)

        admin = User.objects.create_user(
            username="admin_lb_24", email="admin_lb_24@itechpanda.com", password="pw", role=UserRole.ADMIN
        )
        caller = User.objects.create_user(
            username="caller_lb_24", email="caller_lb_24@itechpanda.com", password="pw", role=UserRole.TELECALLER
        )
        TeleCRMUser.objects.create(uid="uid_lb_24", email="caller_lb_24@itechpanda.com", name="Caller 24", crm_user=caller)
        lead = Lead.objects.create(name="Nov 24 Lead", phone="9876543244")
        tc_lead = TeleCRMLead.objects.create(telecrm_id="tc_nov24_1", phone="9876543244", crm_lead=lead)

        TeleCRMAction.objects.create(
            telecrm_id="call_nov24_1",
            lead=tc_lead,
            type="OUTGOING_CALL",
            occurred_at=dt_nov24,
            employee_uid="uid_lb_24",
            mapped_ok=False,
            raw={"id": "call_nov24_1", "type": "OUTGOING_CALL", "creationTimestamp": ms_nov24, "duration": 95, "feedback": "CONNECTED", "employeeid": "uid_lb_24"},
        )

        out = StringIO()
        call_command("telecrm_remap_actions", "--types", "calls", "--batch", "5000", stdout=out)

        ch = CallHistory.objects.get(telecrm_action_id="call_nov24_1")
        self.assertEqual(ch.call_started_at.astimezone(ist).date().isoformat(), "2026-11-24")
        self.assertEqual(ch.created_at.astimezone(ist).date().isoformat(), "2026-11-24")

        bounds = get_period_bounds(period_type="day", date_str="2026-11-24")
        stats = calculate_total_stats(admin, bounds["start_dt"], bounds["end_dt"])
        self.assertGreaterEqual(stats["calls"], 1)

    @patch("telecrm_sync.management.commands.telecrm_sync.TeleCRMClient")
    def test_sync_skips_while_remap_holds_synclock(self, mock_client_cls):
        from io import StringIO
        from django.core.management import call_command
        from django.test import override_settings
        from .models import SyncLock

        acquired, _ = SyncLock.acquire(holder="remap", ttl_hours=6)
        self.assertTrue(acquired)
        try:
            out = StringIO()
            with override_settings(TELECRM_SYNC_ENABLED=True):
                call_command("telecrm_sync", "--force", stdout=out)
            self.assertIn("holds SyncLock", out.getvalue())
            mock_client_cls.assert_not_called()
        finally:
            SyncLock.release(holder="remap")


class TeleCRMPhase5UITests(TestCase):
    """
    Tests for Phase 5 UI Integration:
    - Admin sync dashboard accessibility and metrics rendering
    - Immediate sync trigger endpoint
    - Status mapping & User mapping update endpoints
    - Lead detail view TeleCRM timeline context integration
    - Lead list filtering by source=TeleCRM
    """

    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin_ui_test",
            email="admin_ui@itechpanda.com",
            password="testpassword123",
            role=UserRole.ADMIN,
        )
        self.telecaller = User.objects.create_user(
            username="telecaller_ui_test",
            email="tc_ui@itechpanda.com",
            password="testpassword123",
            role=UserRole.TELECALLER,
        )
        self.branch, _ = Branch.objects.get_or_create(name="T. Nagar")
        self.lead = Lead.objects.create(
            name="UI Test Lead",
            phone="9876543201",
            source="TeleCRM",
            branch=self.branch,
            status=LeadStatus.NEW,
        )
        self.tc_lead = TeleCRMLead.objects.create(
            telecrm_id="tc_lead_ui_999",
            crm_lead=self.lead,
            phone="9876543201",
            raw={"status": "Fresh"},
            history_fetched=True,
        )
        self.tc_act = TeleCRMAction.objects.create(
            telecrm_id="tc_act_ui_888",
            lead=self.tc_lead,
            type="CALL",
            occurred_at=timezone.now(),
            employee_uid="agent_ui@itechpanda.com",
            raw={"duration": "45s", "notes": "Interested in Python Full Stack"},
            crm_object_type="CallHistory",
            crm_object_id="123",
            mapped_ok=True,
        )

    def test_admin_sync_dashboard_access(self):
        from django.urls import reverse

        # Anonymous -> redirected
        resp = self.client.get(reverse("admin_telecrm_sync_dashboard"))
        self.assertEqual(resp.status_code, 302)

        # Telecaller -> forbidden or redirected
        self.client.force_login(self.telecaller)
        resp = self.client.get(reverse("admin_telecrm_sync_dashboard"))
        self.assertIn(resp.status_code, [302, 403])

        # Admin -> 200 OK
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("admin_telecrm_sync_dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "TeleCRM Integration")

    @patch("telecrm_sync.views.call_command")
    def test_admin_run_sync_now_post(self, mock_call_command):
        from django.urls import reverse

        self.client.force_login(self.admin)
        resp = self.client.post(reverse("admin_telecrm_run_sync_now"))
        self.assertEqual(resp.status_code, 302)
        mock_call_command.assert_called_once()
        self.assertEqual(mock_call_command.call_args[0][0], "telecrm_sync")
        self.assertTrue(mock_call_command.call_args[1].get("force"))

    def test_update_status_map_endpoint(self):
        from django.urls import reverse

        status_obj = TeleCRMStatusMap.objects.create(
            telecrm_status_name="Prospect",
            crm_status=LeadStatus.NEW,
        )
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("admin_telecrm_update_status_map"),
            {"mapping_id": status_obj.id, "crm_status": LeadStatus.INTERESTED},
        )
        self.assertEqual(resp.status_code, 302)
        status_obj.refresh_from_db()
        self.assertEqual(status_obj.crm_status, LeadStatus.INTERESTED)

    def test_update_user_map_endpoint(self):
        from django.urls import reverse

        tc_user = TeleCRMUser.objects.create(
            uid="uid_new_123",
            email="new_agent@itechpanda.com",
            name="New Agent",
        )
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("admin_telecrm_update_user_map"),
            {"mapping_id": tc_user.id, "crm_user_id": self.telecaller.id},
        )
        self.assertEqual(resp.status_code, 302)
        tc_user.refresh_from_db()
        self.assertEqual(tc_user.crm_user, self.telecaller)

    def test_lead_detail_context_includes_telecrm(self):
        from leads.detail_service import build_lead_detail_context

        ctx = build_lead_detail_context(self.lead, user=self.admin)
        self.assertIsNotNone(ctx.get("telecrm_mirror"))
        self.assertEqual(ctx["telecrm_mirror"].telecrm_id, "tc_lead_ui_999")
        self.assertEqual(len(ctx["telecrm_actions"]), 1)
        self.assertEqual(ctx["telecrm_actions"][0].telecrm_id, "tc_act_ui_888")

    def test_lead_list_source_filtering(self):
        from django.urls import reverse

        Lead.objects.create(
            name="Walkin Lead",
            phone="9876543202",
            source="Walk-in",
            branch=self.branch,
            status=LeadStatus.NEW,
        )
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("admin_leads_list") + "?source=TeleCRM")
        self.assertEqual(resp.status_code, 200)
        leads = resp.context["page_obj"]
        self.assertTrue(any(l.phone == "9876543201" for l in leads))
        self.assertFalse(any(l.phone == "9876543202" for l in leads))



