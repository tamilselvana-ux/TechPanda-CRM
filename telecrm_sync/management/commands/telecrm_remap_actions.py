from __future__ import annotations

import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from activities.models import Activity
from calls.models import CallHistory, CallOutcome, CallStatus
from chat.models import Conversation, Message
from followups.models import FollowUp, FollowUpStatus
from leads.models import LeadStatus, LeadStatusHistory
from telecrm_sync.mapper import (
    VENDOR_SUPPORT_EMAILS,
    get_or_create_inactive_telecrm_user,
    get_or_create_telecrm_system_user,
    ms_to_datetime,
    resolve_crm_status,
    suppress_sync_side_effects,
)
from telecrm_sync.models import SyncLock, TeleCRMAction, TeleCRMUser


@contextmanager
def _preserve_auto_timestamps(*model_classes):
    """
    Temporarily disables auto_now / auto_now_add on the given models so bulk_create
    inserts the original TeleCRM timestamps instead of now().
    """
    saved = []
    for cls in model_classes:
        for field in cls._meta.concrete_fields:
            if getattr(field, "auto_now_add", False) or getattr(field, "auto_now", False):
                saved.append((field, field.auto_now_add, field.auto_now))
                field.auto_now_add = False
                field.auto_now = False
    try:
        yield
    finally:
        for field, orig_add, orig_now in saved:
            field.auto_now_add = orig_add
            field.auto_now = orig_now

User = get_user_model()

TYPE_GROUPS = {
    "calls": ("OUTGOING_CALL", "INCOMING_CALL", "MISSED_CALL"),
    "tasks": ("TASK_CREATION_ACTION",),
    "notes": ("USER_NOTE", "SYSTEM_NOTE"),
    "whatsapp": ("INCOMING_WHATSAPP_MSG", "OUTGOING_WHATSAPP_MSG"),
    "status": ("STATUS_CHANGE",),
}


class Command(BaseCommand):
    help = "Re-maps already-saved TeleCRMAction rows into CRM tables in batches without TeleCRM API calls."

    def add_arguments(self, parser):
        parser.add_argument(
            "--types",
            type=str,
            default="calls,tasks,notes,whatsapp,status",
            help="Comma-separated types to remap: calls,tasks,notes,whatsapp,status (or all)",
        )
        parser.add_argument(
            "--batch",
            type=int,
            default=5000,
            help="Batch size for keyset pagination and bulk_create (default: 5000)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report exact counts without writing to the database",
        )
        parser.add_argument(
            "--yes",
            "--noinput",
            action="store_true",
            dest="noinput",
            help="Run non-interactively (default)",
        )

    def _parse_types(self, raw_types: str) -> List[str]:
        tokens = [t.strip().lower() for t in (raw_types or "").split(",") if t.strip()]
        if not tokens or "all" in tokens:
            return list(TYPE_GROUPS.keys())
        valid = []
        for t in tokens:
            if t in TYPE_GROUPS and t not in valid:
                valid.append(t)
        return valid or list(TYPE_GROUPS.keys())

    def _build_user_cache(self, dry_run: bool) -> Tuple[Dict[str, Any], Any, Dict[str, int]]:
        """
        Links any unlinked TeleCRMUser rows (unless dry_run) and builds an in-memory
        lookup dict by uid, lowercase email, and lowercase username.
        """
        stats = {"total_tc_users": 0, "linked_existing": 0, "created_inactive": 0, "vendor_system": 0}
        sys_user = User.objects.filter(username="telecrm_system").first()
        if not sys_user and not dry_run:
            sys_user = get_or_create_telecrm_system_user()

        existing_by_email: Dict[str, Any] = {}
        existing_by_username: Dict[str, Any] = {}
        for u in User.objects.all():
            if u.email:
                existing_by_email[u.email.strip().lower()] = u
            if u.username:
                existing_by_username[u.username.strip().lower()] = u

        user_cache: Dict[str, Any] = {}
        user_cache.update(existing_by_email)
        user_cache.update(existing_by_username)

        tc_users = list(TeleCRMUser.objects.select_related("crm_user").all())
        stats["total_tc_users"] = len(tc_users)

        for tcu in tc_users:
            crm_u = tcu.crm_user
            email_low = (tcu.email or "").strip().lower()
            if crm_u is None and email_low:
                if email_low in VENDOR_SUPPORT_EMAILS or "telecrm.in" in email_low:
                    stats["vendor_system"] += 1
                    crm_u = sys_user
                elif email_low in existing_by_email:
                    stats["linked_existing"] += 1
                    crm_u = existing_by_email[email_low]
                else:
                    stats["created_inactive"] += 1
                    if not dry_run:
                        crm_u = get_or_create_inactive_telecrm_user(email=email_low, name=tcu.name)
                        if crm_u and crm_u.email:
                            existing_by_email[crm_u.email.lower()] = crm_u
                if crm_u is not None and not dry_run:
                    tcu.crm_user = crm_u
                    tcu.save(update_fields=["crm_user"])

            if crm_u is not None:
                if tcu.uid:
                    user_cache[tcu.uid] = crm_u
                if email_low:
                    user_cache[email_low] = crm_u

        # Infer Firebase UID -> email mapping from action/lead co-occurrence
        # (TeleCRM /team/members returns email, while TeleCRMAction.employeeid is a 28-char Firebase UID)
        co: Dict[str, Counter] = defaultdict(Counter)
        sample_qs = (
            TeleCRMAction.objects
            .filter(type__in=("OUTGOING_CALL", "INCOMING_CALL", "USER_NOTE", "TASK_CREATION_ACTION"))
            .exclude(employee_uid="")
            .exclude(employee_uid__startswith="__")
            .values_list("employee_uid", "lead__raw")[:100000]
        )
        for emp_uid, lead_raw in sample_qs:
            if not emp_uid or "@" in emp_uid or emp_uid in user_cache:
                continue
            if isinstance(lead_raw, dict):
                lead_emp = str(lead_raw.get("employeeid") or "").strip().lower()
                if "@" in lead_emp:
                    co[emp_uid][lead_emp] += 1

        inferred_pairs: List[Tuple[int, str, str]] = []
        for fb_uid, cnts in co.items():
            best_email, best_cnt = cnts.most_common(1)[0]
            inferred_pairs.append((best_cnt, fb_uid, best_email))
        inferred_pairs.sort(reverse=True)

        assigned_emails: Set[str] = set()
        fb_linked = 0
        for best_cnt, fb_uid, best_email in inferred_pairs:
            # Prefer 1-to-1 email assignment; fall back to best_email if all alternatives are taken
            chosen_email = best_email
            if chosen_email in assigned_emails:
                for cand_email, _ in co[fb_uid].most_common():
                    if cand_email not in assigned_emails:
                        chosen_email = cand_email
                        break
            assigned_emails.add(chosen_email)

            crm_u = user_cache.get(chosen_email)
            if crm_u is None and not dry_run:
                crm_u = get_or_create_inactive_telecrm_user(email=chosen_email)
                if crm_u:
                    user_cache[chosen_email] = crm_u
            if crm_u is not None:
                user_cache[fb_uid] = crm_u
                fb_linked += 1
                if not dry_run:
                    TeleCRMUser.objects.get_or_create(
                        uid=fb_uid,
                        defaults={"email": chosen_email, "name": crm_u.get_full_name() or chosen_email, "crm_user": crm_u},
                    )
            elif dry_run and chosen_email:
                # In dry_run, track that this fb_uid has a known email target (not unknown fallback)
                user_cache[fb_uid] = existing_by_email.get(chosen_email) or sys_user or True
                fb_linked += 1

        stats["fb_uid_linked"] = fb_linked
        return user_cache, sys_user, stats

    def _resolve_actor(self, emp_uid: str, user_cache: Dict[str, Any]) -> Any:
        raw_id = str(emp_uid or "").strip()
        if not raw_id or raw_id.lower() in ("__telecrm", "telecrm", "__facebook", "null", "none"):
            return None
        return user_cache.get(raw_id) or user_cache.get(raw_id.lower())

    def handle(self, *args, **options):
        selected_groups = self._parse_types(options.get("types"))
        batch_size = max(100, int(options.get("batch") or 5000))
        dry_run = bool(options.get("dry_run"))

        action_types: List[str] = []
        type_to_group: Dict[str, str] = {}
        for g in selected_groups:
            for at in TYPE_GROUPS[g]:
                action_types.append(at)
                type_to_group[at] = g

        t0 = time.time()
        mode = "DRY RUN" if dry_run else "APPLY"
        self.stdout.write(f"=== telecrm_remap_actions [{mode}] | types={','.join(selected_groups)} | batch={batch_size} ===")

        with suppress_sync_side_effects():
            if not dry_run:
                acquired, current_lock = SyncLock.acquire(holder="remap", ttl_hours=6)
                if not acquired:
                    raise CommandError(
                        f"Cannot start telecrm_remap_actions: SyncLock is currently held by {current_lock.holder} "
                        f"(run_id={current_lock.run_id})."
                    )
            try:
                self._run_remap(selected_groups, action_types, type_to_group, batch_size, dry_run, t0, mode)
            finally:
                if not dry_run:
                    SyncLock.release(holder="remap")

    def _run_remap(
        self,
        selected_groups: List[str],
        action_types: List[str],
        type_to_group: Dict[str, str],
        batch_size: int,
        dry_run: bool,
        t0: float,
        mode: str,
    ) -> None:
        user_cache, sys_user, user_stats = self._build_user_cache(dry_run=dry_run)
        self.stdout.write(
            f"Users: total_tc={user_stats['total_tc_users']} | linked_existing={user_stats['linked_existing']} "
            f"| created_inactive={user_stats['created_inactive']} | vendor_system={user_stats['vendor_system']} "
            f"| fb_uid_linked={user_stats.get('fb_uid_linked', 0)}"
        )

        # Preload completed task IDs from CALL_FOLLOWUP_COMPLETION_ACTION
        completed_task_ids: Set[str] = set()
        if "tasks" in selected_groups:
            for raw_comp in TeleCRMAction.objects.filter(type="CALL_FOLLOWUP_COMPLETION_ACTION").values_list("raw", flat=True).iterator(chunk_size=5000):
                if isinstance(raw_comp, dict):
                    tid = str(raw_comp.get("taskid") or raw_comp.get("taskId") or "").strip()
                    if tid:
                        completed_task_ids.add(tid)
            self.stdout.write(f"Preloaded completed task IDs (CALL_FOLLOWUP_COMPLETION_ACTION): {len(completed_task_ids):,}")

        # Report total counts in TeleCRMAction per group
        counts: Dict[str, Dict[str, int]] = {
            g: {"total": 0, "created": 0, "already_mapped": 0, "deduped": 0, "no_crm_lead": 0, "fallback_caller": 0}
            for g in selected_groups
        }
        task_state_counts: Counter = Counter()
        today_d = timezone.localdate()
        cutoff_30d = today_d - timedelta(days=30)

        base_qs = TeleCRMAction.objects.filter(type__in=action_types).order_by("id")
        total_rows = base_qs.count()
        self.stdout.write(f"Total matching TeleCRMAction rows: {total_rows:,}")

        last_id = 0
        processed = 0

        while True:
            batch = list(
                base_qs.filter(id__gt=last_id)
                .select_related("lead", "lead__crm_lead")[:batch_size]
            )
            if not batch:
                break
            last_id = batch[-1].id
            processed += len(batch)

            # Batch-level preloads for idempotency
            batch_call_aids = [a.telecrm_id for a in batch if type_to_group.get(a.type) == "calls"]
            existing_call_aids: Set[str] = set()
            if batch_call_aids:
                existing_call_aids = set(
                    CallHistory.objects.filter(telecrm_action_id__in=batch_call_aids).values_list("telecrm_action_id", flat=True)
                )

            batch_call_lead_ids = {
                a.lead.crm_lead_id for a in batch
                if type_to_group.get(a.type) == "calls" and a.lead_id and a.lead.crm_lead_id and a.telecrm_id not in existing_call_aids
            }
            call_sync_by_lead: Dict[int, List[Tuple[float, int]]] = defaultdict(list)
            if batch_call_lead_ids:
                for lid, dt_val, dur_val in CallHistory.objects.filter(
                    lead_id__in=batch_call_lead_ids, telecrm_action_id__isnull=True
                ).values_list("lead_id", "call_started_at", "duration"):
                    if dt_val:
                        call_sync_by_lead[lid].append((dt_val.timestamp(), int(dur_val or 0)))

            batch_wa_ids = [f"telecrm_{a.telecrm_id}" for a in batch if type_to_group.get(a.type) == "whatsapp"]
            existing_wa_ids: Set[str] = set()
            if batch_wa_ids:
                existing_wa_ids = set(
                    Message.objects.filter(whatsapp_message_id__in=batch_wa_ids).values_list("whatsapp_message_id", flat=True)
                )

            # Preload/create Conversations for whatsapp in this batch
            conv_by_phone: Dict[str, Conversation] = {}
            if "whatsapp" in selected_groups:
                wa_phones: Dict[str, Tuple[str, str, Any]] = {}
                for a in batch:
                    if type_to_group.get(a.type) != "whatsapp":
                        continue
                    crm_lead = a.lead.crm_lead if a.lead_id else None
                    if not crm_lead:
                        continue
                    p = (crm_lead.normalized_phone or crm_lead.phone or "").strip()
                    if p and p not in wa_phones:
                        raw = a.raw if isinstance(a.raw, dict) else {}
                        wa_phones[p] = (crm_lead.name or f"Lead {p}", str(raw.get("messageText") or "")[:255], a.occurred_at)
                if wa_phones:
                    for c in Conversation.objects.filter(phone_number__in=list(wa_phones.keys())):
                        conv_by_phone[c.phone_number] = c
                    missing_phones = [p for p in wa_phones if p not in conv_by_phone]
                    if missing_phones and not dry_run:
                        with _preserve_auto_timestamps(Conversation):
                            Conversation.objects.bulk_create(
                                [
                                    Conversation(
                                        phone_number=p,
                                        customer_name=wa_phones[p][0],
                                        last_message=wa_phones[p][1],
                                        last_message_time=wa_phones[p][2],
                                        unread_count=0,
                                        created_at=wa_phones[p][2],
                                        updated_at=wa_phones[p][2],
                                    )
                                    for p in missing_phones
                                ],
                                ignore_conflicts=True,
                            )
                        for c in Conversation.objects.filter(phone_number__in=missing_phones):
                            conv_by_phone[c.phone_number] = c

            # Preload existing FollowUps for tasks in this batch to prevent duplicates
            existing_task_keys: Set[Tuple[int, Any, str]] = set()
            if "tasks" in selected_groups:
                task_lead_ids = {
                    a.lead.crm_lead_id for a in batch
                    if type_to_group.get(a.type) == "tasks" and a.lead_id and a.lead.crm_lead_id and not (a.mapped_ok and a.crm_object_type == "FollowUp")
                }
                if task_lead_ids:
                    for lid, fdate, fnotes in FollowUp.objects.filter(lead_id__in=task_lead_ids).values_list("lead_id", "follow_up_date", "notes"):
                        existing_task_keys.add((lid, fdate, (fnotes or "")[:120]))

            calls_to_create: List[CallHistory] = []
            tasks_to_create: List[FollowUp] = []
            notes_to_create: List[Activity] = []
            msgs_to_create: List[Message] = []
            statuses_to_create: List[LeadStatusHistory] = []
            status_created_dts: List[Any] = []

            mark_ids_by_obj_type: Dict[str, List[int]] = defaultdict(list)
            seen_call_aids_in_batch: Set[str] = set()
            seen_wa_ids_in_batch: Set[str] = set()

            for a in batch:
                grp = type_to_group.get(a.type)
                if not grp:
                    continue
                counts[grp]["total"] += 1

                crm_lead = a.lead.crm_lead if a.lead_id else None
                if not crm_lead:
                    counts[grp]["no_crm_lead"] += 1
                    continue

                raw = a.raw if isinstance(a.raw, dict) else {}
                occurred_dt = a.occurred_at or ms_to_datetime(raw.get("creationTimestamp")) or timezone.now()
                emp_uid = str(a.employee_uid or raw.get("employeeid") or "").strip()
                actor_user = self._resolve_actor(emp_uid, user_cache)

                if grp == "calls":
                    aid = a.telecrm_id
                    if aid in existing_call_aids or aid in seen_call_aids_in_batch:
                        counts["calls"]["already_mapped"] += 1
                        if not a.mapped_ok:
                            mark_ids_by_obj_type["CallHistory"].append(a.id)
                        continue
                    seen_call_aids_in_batch.add(aid)

                    duration_sec = int(raw.get("duration") or 0)
                    ts = occurred_dt.timestamp()
                    matched_cs = any(
                        abs(cs_ts - ts) <= 60 and abs(cs_dur - duration_sec) <= 5
                        for cs_ts, cs_dur in call_sync_by_lead.get(crm_lead.id, ())
                    )
                    if matched_cs:
                        counts["calls"]["deduped"] += 1
                        mark_ids_by_obj_type["CallHistory"].append(a.id)
                        continue

                    feedback = str(raw.get("feedback") or "").upper()
                    note_str = str(raw.get("note") or "")
                    c_status = CallStatus.COMPLETED
                    if a.type == "MISSED_CALL" or feedback in ("NO_ANSWER", "MISSED", "NA"):
                        c_status = CallStatus.NO_ANSWER
                    elif feedback == "CONNECTED" or duration_sec > 0:
                        c_status = CallStatus.CONNECTED
                    elif feedback == "BUSY":
                        c_status = CallStatus.BUSY

                    c_outcome = CallOutcome.FOLLOW_UP_REQUIRED
                    low_fb = feedback.lower()
                    low_note = note_str.lower()
                    if a.type == "MISSED_CALL" or "rnr" in low_note or "rnr" in low_fb or "no answer" in low_fb or low_fb == "na":
                        c_outcome = CallOutcome.RNR
                    elif "busy" in low_fb or "busy" in low_note:
                        c_outcome = CallOutcome.BUSY
                    elif duration_sec >= 60 and c_status == CallStatus.CONNECTED:
                        c_outcome = CallOutcome.INTERESTED

                    rec_path = ""
                    rec_obj = raw.get("callRecording")
                    if isinstance(rec_obj, dict):
                        rec_path = str(rec_obj.get("filePath") or rec_obj.get("url") or "")
                    elif isinstance(rec_obj, str):
                        rec_path = rec_obj

                    call_actor = actor_user or sys_user
                    final_notes = note_str or feedback
                    if actor_user is None:
                        counts["calls"]["fallback_caller"] += 1
                        if emp_uid:
                            tag = f"[TeleCRM Employee: {emp_uid}]"
                            final_notes = f"{final_notes} {tag}".strip() if final_notes else tag

                    calls_to_create.append(
                        CallHistory(
                            lead_id=crm_lead.id,
                            caller=call_actor,
                            telecaller=call_actor,
                            call_started_at=occurred_dt,
                            duration=duration_sec,
                            call_status=c_status,
                            call_outcome=c_outcome,
                            notes=final_notes,
                            recording_url="",
                            telecrm_recording_path=rec_path[:500],
                            telecrm_action_id=aid,
                            created_at=occurred_dt,
                            updated_at=occurred_dt,
                        )
                    )
                    counts["calls"]["created"] += 1
                    mark_ids_by_obj_type["CallHistory"].append(a.id)

                elif grp == "tasks":
                    if a.mapped_ok and a.crm_object_type == "FollowUp":
                        counts["tasks"]["already_mapped"] += 1
                        continue
                    deadline_dt = ms_to_datetime(raw.get("taskDeadlineTime")) or occurred_dt
                    local_dl = timezone.localtime(deadline_dt) if timezone.is_aware(deadline_dt) else deadline_dt
                    fu_date = local_dl.date()
                    fu_time = local_dl.time().replace(microsecond=0)
                    assignee_uid = str(raw.get("taskAssignee") or emp_uid or "").strip()
                    fu_user = self._resolve_actor(assignee_uid, user_cache) or actor_user
                    t_id = str(raw.get("taskid") or a.telecrm_id).strip()
                    t_status = str(raw.get("taskStatus") or "").upper()
                    if t_id in completed_task_ids or "COMPLETE" in t_status or "DONE" in t_status:
                        fu_status = FollowUpStatus.COMPLETED
                    elif "CANCEL" in t_status:
                        fu_status = FollowUpStatus.CANCELLED
                    elif fu_date < cutoff_30d:
                        # Older than 30 days: historical closed record only
                        fu_status = FollowUpStatus.COMPLETED
                    elif fu_date < today_d:
                        fu_status = FollowUpStatus.OVERDUE
                    else:
                        fu_status = FollowUpStatus.PENDING

                    t_name = str(raw.get("taskName") or "").strip()
                    t_type = str(raw.get("taskType") or "").strip()
                    fu_notes = f"[TeleCRM Task {t_id}] {t_name} ({t_type})".strip()
                    key = (crm_lead.id, fu_date, fu_notes[:120])
                    if key in existing_task_keys:
                        counts["tasks"]["deduped"] += 1
                        mark_ids_by_obj_type["FollowUp"].append(a.id)
                        continue
                    existing_task_keys.add(key)

                    task_state_counts[fu_status] += 1
                    tasks_to_create.append(
                        FollowUp(
                            lead_id=crm_lead.id,
                            assigned_user=fu_user,
                            telecaller=fu_user,
                            follow_up_date=fu_date,
                            follow_up_time=fu_time,
                            status=fu_status,
                            notes=fu_notes,
                            created_at=occurred_dt,
                            updated_at=occurred_dt,
                        )
                    )
                    counts["tasks"]["created"] += 1
                    mark_ids_by_obj_type["FollowUp"].append(a.id)

                elif grp == "notes":
                    if a.mapped_ok and a.crm_object_type == "Activity":
                        counts["notes"]["already_mapped"] += 1
                        continue
                    text_val = str(raw.get("text") or "").strip()
                    is_system = a.type == "SYSTEM_NOTE" or emp_uid in ("__telecrm", "telecrm", "__facebook")
                    action_title = "TeleCRM System Note" if is_system else "TeleCRM Note"
                    notes_to_create.append(
                        Activity(
                            user=None if is_system else actor_user,
                            action=action_title,
                            object_type="Lead",
                            object_id=str(crm_lead.id),
                            description=text_val,
                            timestamp=occurred_dt,
                        )
                    )
                    counts["notes"]["created"] += 1
                    mark_ids_by_obj_type["Activity"].append(a.id)

                elif grp == "whatsapp":
                    msg_id_tag = f"telecrm_{a.telecrm_id}"
                    if msg_id_tag in existing_wa_ids or msg_id_tag in seen_wa_ids_in_batch:
                        counts["whatsapp"]["already_mapped"] += 1
                        if not a.mapped_ok:
                            mark_ids_by_obj_type["Message"].append(a.id)
                        continue
                    seen_wa_ids_in_batch.add(msg_id_tag)

                    phone_to_use = (crm_lead.normalized_phone or crm_lead.phone or "").strip()
                    conv = conv_by_phone.get(phone_to_use)
                    if not conv and not dry_run:
                        counts["whatsapp"]["deduped"] += 1
                        continue

                    msg_text = str(raw.get("messageText") or "").strip()
                    media_url = str(raw.get("url") or "").strip()
                    msg_type = "document" if media_url else "text"
                    if media_url:
                        if not msg_text:
                            msg_text = media_url
                        elif media_url not in msg_text:
                            msg_text = f"{msg_text} ({media_url})"
                    sender_type = "customer" if a.type == "INCOMING_WHATSAPP_MSG" else "agent"

                    msgs_to_create.append(
                        Message(
                            conversation_id=conv.id if conv else 0,
                            sender=sender_type,
                            message_type=msg_type,
                            message_text=msg_text,
                            media_file=None,
                            whatsapp_message_id=msg_id_tag,
                            status="read",
                            timestamp=occurred_dt,
                            created_at=occurred_dt,
                        )
                    )
                    counts["whatsapp"]["created"] += 1
                    mark_ids_by_obj_type["Message"].append(a.id)

                elif grp == "status":
                    if a.mapped_ok and a.crm_object_type == "LeadStatusHistory":
                        counts["status"]["already_mapped"] += 1
                        continue
                    from_id = raw.get("fromStatusid")
                    to_id = raw.get("toStatusid")
                    old_st = resolve_crm_status("", from_id) if from_id else ""
                    new_st = resolve_crm_status("", to_id) if to_id else LeadStatus.NEW
                    statuses_to_create.append(
                        LeadStatusHistory(
                            lead_id=crm_lead.id,
                            old_status=old_st,
                            new_status=new_st,
                            changed_by=actor_user,
                            remarks="[TeleCRM] Status changed in TeleCRM",
                            created_at=occurred_dt,
                        )
                    )
                    counts["status"]["created"] += 1
                    mark_ids_by_obj_type["LeadStatusHistory"].append(a.id)

            if not dry_run:
                with _preserve_auto_timestamps(CallHistory, FollowUp, Activity, Message, LeadStatusHistory):
                    if calls_to_create:
                        CallHistory.objects.bulk_create(calls_to_create, batch_size=1000, ignore_conflicts=True)
                    if tasks_to_create:
                        FollowUp.objects.bulk_create(tasks_to_create, batch_size=1000, ignore_conflicts=True)
                    if notes_to_create:
                        Activity.objects.bulk_create(notes_to_create, batch_size=1000, ignore_conflicts=True)
                    if msgs_to_create:
                        Message.objects.bulk_create(msgs_to_create, batch_size=1000, ignore_conflicts=True)
                    if statuses_to_create:
                        LeadStatusHistory.objects.bulk_create(statuses_to_create, batch_size=1000)

                for obj_type, ids in mark_ids_by_obj_type.items():
                    if ids:
                        TeleCRMAction.objects.filter(id__in=ids).update(
                            mapped_ok=True,
                            crm_object_type=obj_type,
                            error="",
                        )

            pct = (processed / total_rows * 100.0) if total_rows else 100.0
            self.stdout.write(
                f"  Progress: {processed:,}/{total_rows:,} ({pct:.1f}%) | "
                f"calls+={counts['calls']['created'] if 'calls' in counts else 0:,} "
                f"tasks+={counts['tasks']['created'] if 'tasks' in counts else 0:,} "
                f"notes+={counts['notes']['created'] if 'notes' in counts else 0:,} "
                f"wa+={counts['whatsapp']['created'] if 'whatsapp' in counts else 0:,} "
                f"status+={counts['status']['created'] if 'status' in counts else 0:,}"
            )

        elapsed = time.time() - t0
        self.stdout.write("\n=== telecrm_remap_actions Summary ===")
        self.stdout.write(f"Elapsed: {elapsed:.2f}s | Mode: {mode}")
        for g in selected_groups:
            c = counts[g]
            action_word = "would_create" if dry_run else "created"
            self.stdout.write(
                f"  {g:10s}: total={c['total']:,} | {action_word}={c['created']:,} | "
                f"already_mapped={c['already_mapped']:,} | deduped={c['deduped']:,} | "
                f"no_crm_lead={c['no_crm_lead']:,} | fallback_caller={c['fallback_caller']:,}"
            )
        if "tasks" in selected_groups and task_state_counts:
            self.stdout.write(f"  FollowUp states ({'would_create' if dry_run else 'created'}): {dict(task_state_counts)}")
