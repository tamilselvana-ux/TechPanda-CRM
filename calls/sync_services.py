"""
CRM Call Sync (Android app) -> CRM leads, follow-ups and call recordings.

    device_for_user()           the app's login user -> CallDevice (auto-created)
    ingest_calls()              Google Ads number calls from the phone's call log
    save_recording()            an uploaded call recording (replaces the Google Drive folder sync)
    mark_called_back()          clear "needs callback" for a lead (+ complete its follow-up)
    leads_with_pending_callback()   role-scoped "missed calls to call back" list

Rules (carried over from TeleCRM_Integrated, mapped onto CRM models):
- One lead per phone number: matched on the last 10 digits of phone OR alternate_phone.
- First source wins: an existing lead keeps its source, status, branch and telecaller.
- Never steal a lead: only an UNASSIGNED lead gets assigned.
- A Google call that creates a lead assigns it to the telecaller whose phone took the call
  (fallback: the branch percentage engine, leads.assignment.assign_new_lead).
- Missed / rejected / 0-second Google call -> needs callback + a Pending FollowUp due in
  CALLBACK_WITHIN_MINUTES (not for closed leads; an earlier pending follow-up wins).
- Recordings never create leads (personal calls stay out of the CRM).
- An answered outgoing recording, or a completed CRM call, clears a pending callback.
"""
import logging
import mimetypes
import os
import re
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.module_loading import import_string

from accounts.models import User, UserRole
from activities.utils import log_activity
from followups.models import FollowUp, FollowUpStatus
from leads.duplicates import normalize_phone
from leads.models import Lead, LeadAssignmentHistory, LeadOwnerType, LeadStatus, TelecallerLeadSetup

from . import conf
from .models import CallDevice, CallEvent, CallEventType, CallHistory, RejectedCallReason

log = logging.getLogger('crm')

APP = "Call Sync"

# Leads in these statuses don't get missed-call follow-ups.
CLOSED_STATUSES = (
    LeadStatus.CONVERTED, LeadStatus.JOINED, LeadStatus.LOST,
    LeadStatus.NOT_INTERESTED, LeadStatus.NOT_JOINED, LeadStatus.HISTORICAL,
)


# ------------------------------------------------------------------ helpers

def fmt_duration(seconds):
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


def mmss(seconds):
    minutes, secs = divmod(int(seconds or 0), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def display_name(user):
    if user is None:
        return APP
    return user.get_full_name() or user.username


def phone10(raw):
    """CRM phone format: 10 digits for Indian numbers, or E.164 with '+' for international."""
    norm = normalize_phone(raw)
    if not norm or str(norm).startswith('NoPhone-'):
        return ''
    if norm.startswith('+'):
        return norm
    digits = re.sub(r'\D', '', norm)
    if len(digits) < 10:
        return ''
    return digits[-10:] if len(digits) > 10 and digits.startswith('91') else digits


def find_lead_by_phone(number, user=None):
    """Same matching as the Drive recordings: phone or alternate phone, any stored format."""
    from drive.services import find_lead_by_phone as _find
    clean_num = phone10(number)
    if not clean_num:
        return None
    lead = _find(clean_num, user=user)
    if lead is not None:
        return lead

    # 1. High-speed indexed lookup using normalized_phone column
    if clean_num.startswith('+'):
        qs = Lead.objects.filter(
            Q(normalized_phone=clean_num) |
            Q(phone=clean_num) |
            Q(alternate_phone=clean_num)
        ).order_by('-updated_at', '-pk')
    else:
        target_10 = clean_num[-10:] if len(clean_num) >= 10 else clean_num
        qs = Lead.objects.filter(
            Q(normalized_phone=target_10) |
            Q(phone=clean_num) |
            Q(alternate_phone__endswith=target_10)
        ).order_by('-updated_at', '-pk')

    matched = list(qs[:10])
    # Fallback to suffix iteration only if no indexed matches found
    if not matched and not clean_num.startswith('+'):
        tail = clean_num[-4:]
        for cand in Lead.objects.filter(Q(phone__endswith=tail) | Q(alternate_phone__endswith=tail)).order_by('-updated_at', '-pk'):
            if phone10(cand.phone) == clean_num or phone10(cand.alternate_phone) == clean_num:
                matched.append(cand)
    if not matched:
        return None
    if user:
        for c in matched:
            if (getattr(c, 'assigned_telecaller_id', None) == user.pk or
                getattr(c, 'assigned_counselor_id', None) == user.pk or
                getattr(c, 'assigned_sales_head_id', None) == user.pk or
                getattr(c, 'assigned_branch_head_id', None) == user.pk):
                return c
    return matched[0]


def add_lead_note(lead, text, user=None):
    """CRM timeline: prepend a dated line to lead.notes (same format as call notes)."""
    stamp = timezone.localtime().strftime('%Y-%m-%d %H:%M')
    current = Lead.objects.filter(pk=lead.pk).values_list('notes', flat=True).first() or ''
    lead.notes = f"[{stamp}] {text}\n" + current
    Lead.objects.filter(pk=lead.pk).update(notes=lead.notes, updated_at=timezone.now())


def parse_google_numbers_header(value) -> str:
    """'98846 78282, +919884678383' -> '9884678282,9884678383' (valid 10-digit numbers, unique, in order)."""
    from .models import normalize_google_number
    out = []
    for part in str(value or '').split(','):
        n = normalize_google_number(part)
        if n and n not in out:
            out.append(n)
    return ','.join(out)[:255]


def device_for_user(user, app_version="", google_sim=None, google_numbers=None):
    device, _ = CallDevice.objects.get_or_create(user=user)
    fields = ["last_seen_at"]
    device.last_seen_at = timezone.now()
    if google_numbers is not None:          # app v1.3+: the Google numbers of this phone's SIMs
        device.reported_numbers = parse_google_numbers_header(google_numbers)
        device.reported_numbers_at = device.last_seen_at
        fields += ["reported_numbers", "reported_numbers_at"]
    if app_version and device.app_version != app_version[:20]:
        device.app_version = app_version[:20]
        fields.append("app_version")
    if google_sim is not None and device.google_sim != google_sim[:100]:
        device.google_sim = google_sim[:100]
        fields.append("google_sim")
    device.save(update_fields=fields)
    return device


def can_use_app(user):
    if not user or not user.is_active:
        return False
    allowed = conf.get("APP_LOGIN_ROLES")
    if allowed in ("ALL", "__all__", "*"):
        return True
    return user.role in allowed


# ------------------------------------------------------------------ assignment

def assign_to_receiver(lead, receiver):
    """
    Give an UNASSIGNED lead to the telecaller or counselor whose phone took the Google call.
    Falls back to the branch percentage engine when the receiver isn't an active telecaller/counselor.
    Returns True if the lead ended up assigned.
    """
    if lead.assigned_telecaller_id or lead.assigned_counselor_id:
        return False

    if receiver is not None and receiver.is_active:
        if receiver.is_telecaller_user:
            from leads.intake import direct_assign
            if lead.branch_id is None:
                lead.branch = receiver.branch
            return direct_assign(lead, receiver,
                                 reason=f"{conf.get('GOOGLE_CALL_SOURCE')} received on this telecaller's phone")
        elif receiver.is_counselor_user:
            from leads.intake import direct_assign_counselor
            if lead.branch_id is None:
                lead.branch = receiver.branch
            return direct_assign_counselor(lead, receiver,
                                           reason=f"{conf.get('GOOGLE_CALL_SOURCE')} received on this counselor's phone")

    from leads.assignment import assign_new_lead
    branch = lead.branch or getattr(receiver, 'branch', None)
    return assign_new_lead(lead, branch=branch, source=conf.get('GOOGLE_CALL_SOURCE'), triggered_by=receiver)


# ------------------------------------------------------------------ Google-number calls

def _parse_call(item):
    """Validate one call from the phone. Returns a dict or raises ValueError."""
    if not isinstance(item, dict):
        raise ValueError("each call must be an object")
    raw = str(item.get("number") or "").strip()
    phone = phone10(raw)
    if not phone:
        raise ValueError(f"bad number: {raw!r}")
    call_type = item.get("call_type")
    if call_type not in CallEventType.values:
        raise ValueError(f"bad call_type: {call_type!r}")
    ts = int(item["timestamp_ms"])
    return {
        "raw_number": raw[:40],
        "phone": phone,
        "call_type": call_type,
        "started_at": datetime.fromtimestamp(ts / 1000, tz=dt_timezone.utc),
        "duration_sec": max(0, int(item.get("duration_sec") or 0)),
        "sim_account_id": str(item.get("sim_account_id") or "")[:100],
        "contact_name": str(item.get("contact_name") or "").strip()[:150],
        # app v1.3+: the 10-digit Google number of the SIM the call rang on ('' = not sent / old app)
        "receiving_number": _receiving_number(item),
    }


def _call_error_text(exc):
    """'bad number: ...' style text for the app; a missing field (KeyError) names the field."""
    if isinstance(exc, KeyError):
        return f"missing field: {exc.args[0] if exc.args else '?'}"
    return str(exc)[:255]


def _reason_code(exc):
    text = str(exc)
    if isinstance(exc, ValueError) and text.startswith("bad number"):
        return RejectedCallReason.BAD_NUMBER
    if isinstance(exc, ValueError) and text.startswith("bad call_type"):
        return RejectedCallReason.BAD_CALL_TYPE
    return RejectedCallReason.BAD_DATA


def _item_started_at(item):
    try:
        return datetime.fromtimestamp(int(item["timestamp_ms"]) / 1000, tz=dt_timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def record_rejected_call(device, item, reason_code, reason, data=None):
    """
    Saves a call the CRM refused, with the reason. The same call sent again (app retry / "Resend 7 days")
    updates times_seen and last_seen_at instead of adding a row. Never raises: refusing a call must not
    fail the sync request.
    """
    from .models import RejectedCall
    try:
        is_dict = isinstance(item, dict)
        raw = str(item.get("number") or "").strip()[:64] if is_dict else ""
        call_type = str(item.get("call_type") or "")[:20] if is_dict else ""
        started_at = (data or {}).get("started_at") or (_item_started_at(item) if is_dict else None)
        key = dict(device=device, raw_number=raw, started_at=started_at, reason_code=reason_code)
        now = timezone.now()
        updated = RejectedCall.objects.filter(**key).update(times_seen=F("times_seen") + 1, last_seen_at=now,
                                                           reason=reason[:255])
        if not updated:
            payload = {k: item.get(k) for k in ("number", "call_type", "timestamp_ms", "duration_sec",
                                                "sim_account_id", "receiving_number")} if is_dict else {"item": repr(item)[:200]}
            RejectedCall.objects.create(call_type=call_type, reason=reason[:255], payload=payload,
                                        first_seen_at=now, last_seen_at=now, **key)
    except Exception:
        log.exception("Could not save rejected call for device %s", getattr(device, "pk", None))


def _receiving_number(item):
    """Normalised receiving_number; a value that is sent but not a phone number stays non-empty ('?')."""
    from .models import normalize_google_number
    raw = str(item.get("receiving_number") or "").strip()
    if not raw:
        return ""
    return normalize_google_number(raw) or "?"


def _call_note(event, author):
    when = timezone.localtime(event.started_at).strftime("%d %b, %I:%M %p")
    if event.is_answered:
        return f"Google call answered by {author} ({fmt_duration(event.duration_sec)}) at {when}"
    label = "Rejected" if event.call_type == CallEventType.REJECTED else "Missed"
    return f" {label} Google call at {when} — call back"


def _followup_due(fu):
    """Aware datetime a FollowUp is due (time missing = start of that day)."""
    t = fu.follow_up_time or datetime.min.time()
    return timezone.make_aware(datetime.combine(fu.follow_up_date, t))


def _schedule_callback(lead, event):
    """
    Missed call: make sure a Pending FollowUp is due within CALLBACK_WITHIN_MINUTES.
    Closed leads get none. An existing pending follow-up that is due sooner is reused.
    """
    if lead.status in CLOSED_STATUSES:
        return None
    due = event.started_at + timedelta(minutes=conf.get("CALLBACK_WITHIN_MINUTES"))
    local_due = timezone.localtime(due)
    pending = list(FollowUp.objects.filter(lead=lead, status=FollowUpStatus.PENDING))
    sooner = [fu for fu in pending if _followup_due(fu) <= due]
    if sooner:
        followup = min(sooner, key=_followup_due)
    else:
        same_date = next((fu for fu in pending if fu.follow_up_date == local_due.date()), None)
        if same_date:
            followup = same_date
        else:
            owner = lead.assigned_telecaller or event.telecaller
            followup = FollowUp.objects.create(
                lead=lead,
                assigned_user=owner,
                manager=lead.assigned_sales_head,
                telecaller=owner if (owner and owner.is_telecaller_user) else lead.assigned_telecaller,
                follow_up_date=local_due.date(),
                follow_up_time=local_due.time().replace(second=0, microsecond=0),
                status=FollowUpStatus.PENDING,
                notes=f"Missed Google call at {timezone.localtime(event.started_at):%d %b %Y, %I:%M %p} — call back",
            )
    event.followup = followup
    event.save(update_fields=['followup'])
    return followup


def _notify_missed(lead, event):
    recipient = lead.assigned_telecaller or event.telecaller
    if recipient is None:
        return
    try:
        from activities.services import create_notification
        create_notification(
            recipient=recipient,
            title="Missed Google call — call back",
            message=f"{lead.name} ({lead.phone}) called the Google Ads number at "
                    f"{timezone.localtime(event.started_at):%I:%M %p}. Please call back.",
            notification_type="missed_call",
        )
    except Exception:  # notifications must never fail the sync
        log.exception("Missed-call notification failed for lead %s", lead.pk)


def _google_ads_channel():
    from leads.intake import get_channel
    return get_channel("Google Ads")


def ingest_calls(device, calls):
    """Google Ads number calls from the phone's call log. Returns a summary dict for the app."""
    result = {"created": 0, "duplicates": 0, "new_leads": 0, "skipped_cutoff": 0, "not_google": 0, "errors": []}
    on_missed = conf.get("ON_MISSED_CALL")
    from .google_numbers import phones_mapped, resolve_google_number, resolve_receiving_number
    use_number_table = phones_mapped()   # until a phone is assigned: old receiver-branch behaviour
    on_missed = import_string(on_missed) if on_missed else None
    receiver = device.user
    author = display_name(receiver)
    source = conf.get("GOOGLE_CALL_SOURCE")

    effective_cutoff = device.sync_cutoff_date
    if not effective_cutoff:
        cfg_cutoff = conf.get("SYNC_CUTOFF_DATE")
        if cfg_cutoff:
            effective_cutoff = parse_date(cfg_cutoff) if isinstance(cfg_cutoff, str) else cfg_cutoff

    for i, item in enumerate(calls):
        try:
            data = _parse_call(item)
        except (KeyError, TypeError, ValueError) as e:
            error = _call_error_text(e)
            result["errors"].append({"index": i, "error": error})
            record_rejected_call(device, item, _reason_code(e), error)
            continue

        # Enforce historical cutoff date: skip calls started prior to cutoff
        if effective_cutoff and data.get("started_at"):
            call_dt = data["started_at"]
            if hasattr(call_dt, "date") and call_dt.date() < effective_cutoff:
                result["skipped_cutoff"] += 1
                record_rejected_call(device, item, RejectedCallReason.BEFORE_CUTOFF,
                                     f"call before the sync cutoff date {effective_cutoff:%d %b %Y}", data=data)
                continue

        if CallEvent.objects.filter(device=device, raw_number=data["raw_number"],
                                    started_at=data["started_at"]).exists():
            result["duplicates"] += 1
            continue

        # Which Google number did this ring on?
        #  * app v1.3+ sends receiving_number: that number -> active GoogleCallNumber -> branch (device / SIM
        #    mapping and the receiver's branch are ignored); not an active Google number -> normal call;
        #  * older apps: device + SIM -> GoogleCallNumber -> branch (never the receiver's branch).
        # Unresolved -> a normal call: keep the CallEvent, no Google enquiry, no new lead.
        if data["receiving_number"]:
            gnum = resolve_receiving_number(data["receiving_number"])
            treat_as_google = gnum is not None
            if data["receiving_number"] == "?":
                data["receiving_number"] = ""
        else:
            gnum = resolve_google_number(device, data.get("sim_account_id")) if use_number_table else None
            treat_as_google = not (use_number_table and gnum is None)
        if not treat_as_google:
            try:
                with transaction.atomic():
                    CallEvent.objects.create(
                        device=device, telecaller=receiver, needs_callback=False,
                        lead=Lead.objects.filter(normalized_phone=data["phone"]).first(), **data)
                result["not_google"] += 1
            except IntegrityError:
                result["duplicates"] += 1
            continue

        try:
            with transaction.atomic():
                event = CallEvent(device=device, telecaller=receiver, **data)
                event.needs_callback = not event.is_answered

                from leads.intake import intake_lead
                from leads.constants import get_google_call_numbers_for_branch
                call_event_id = f"gcall_{device.id}_{data['raw_number']}_{data['started_at'].isoformat() if hasattr(data['started_at'], 'isoformat') else data['started_at']}"
                note_text = _call_note(event, author)
                if gnum is not None:
                    g_call_num, call_branch = gnum.formatted, gnum.branch
                else:   # no phone assigned to any Google number yet: old hard-coded fallback
                    g_call_num = get_google_call_numbers_for_branch(receiver.branch, sim_account_id=data.get('sim_account_id'))
                    call_branch = receiver.branch

                intake_res = intake_lead(
                    phone=data["phone"],
                    source=source,
                    channel_name="Google Ads",
                    name=(data["contact_name"] or data["phone"])[:150],
                    branch=call_branch,
                    note=note_text,
                    activity_user=receiver,
                    provider_event_id=call_event_id,
                    incoming_timestamp=data["started_at"],
                    google_call_number=g_call_num,
                    data_payload={
                        "raw_number": data.get("raw_number"),
                        "started_at": str(data.get("started_at")),
                        "google_call_number": g_call_num,
                    },
                    enquiry_source="google_call",
                    # The owner is set by the Google Call rule below (route_google_call), not by intake.
                    run_assignment_engine=False,
                    enquiry_payload={
                        "call_type": data.get("call_type"),
                        "duration_sec": data.get("duration_sec"),
                        "sim_account_id": data.get("sim_account_id"),
                        "device_id": device.id,
                        "receiver_id": receiver.pk,
                        "google_number_id": gnum.pk if gnum is not None else None,
                        "receiving_number": data["receiving_number"],
                    },
                )
                lead = intake_res.lead
                created_lead = intake_res.created

                event.lead = lead
                event.is_new_lead = created_lead
                event.save()

                # Google Call rule: source "Google Call" (previous source kept as original_source) and owner =
                # the Google telecaller - the user of this phone, which took the call on that Google number
                # (missed calls too). Unavailable -> allocation engine; Enrolled leads keep owner + status.
                from leads.routing import route_google_call
                route_google_call(lead, receiver, by=receiver)
                lead.refresh_from_db()
                if event.needs_callback:
                    _schedule_callback(lead, event)
                log_activity(user=receiver, action="Google Call Synced", description=f"{lead.name}: {note_text}",
                             object_type="Lead", object_id=lead.pk)

        except IntegrityError:
            result["duplicates"] += 1  # same call arrived twice at the same moment
            continue

        result["created"] += 1
        result["new_leads"] += int(created_lead)

        if event.needs_callback:
            _notify_missed(lead, event)
            if on_missed:
                try:
                    on_missed(event)
                except Exception:  # never fail the sync because of a hook
                    log.exception("ON_MISSED_CALL hook failed for call %s", event.pk)

    device.last_call_sync_at = timezone.now()
    device.save(update_fields=["last_call_sync_at"])
    return result


def mark_called_back(lead, by=None):
    """Clear pending missed-call callbacks for a lead and complete their follow-ups. Returns count."""
    events = list(lead.call_events.filter(needs_callback=True))
    if not events:
        return 0
    by_name = display_name(by) if not isinstance(by, str) else by
    followup_ids = [e.followup_id for e in events if e.followup_id]
    CallEvent.objects.filter(pk__in=[e.pk for e in events]).update(
        needs_callback=False, called_back_at=timezone.now(), called_back_by=str(by_name)[:150])
    if followup_ids:
        FollowUp.objects.filter(pk__in=followup_ids, status=FollowUpStatus.PENDING).update(
            status=FollowUpStatus.COMPLETED, updated_at=timezone.now())
    return len(events)


def leads_with_pending_callback(user):
    """Role-scoped leads that have a missed Google call waiting for a call back."""
    from accounts.permissions import get_accessible_branch_ids
    qs = Lead.objects.filter(call_events__needs_callback=True).distinct()
    if not user.is_authenticated:
        return qs.none()
    if user.is_admin_user:
        return qs
    if user.role == UserRole.TELECALLER_LEAD:
        from accounts.team_lead import lead_scope_q
        return qs.filter(lead_scope_q(user))
    if user.role == UserRole.SALES_HEAD:
        return qs.filter(branch_id__in=get_accessible_branch_ids(user))
    if user.role == UserRole.COUNSELOR:
        return qs.filter(Q(branch_id=user.branch_id) | Q(assigned_counselor=user) | Q(assigned_telecaller__counselor=user))
    if user.role in (UserRole.BRANCH_HEAD, UserRole.BRANCH_ADMIN, UserRole.RECEPTIONIST, UserRole.ACCOUNTANT):
        return qs.filter(branch_id=user.branch_id) if user.branch_id else qs
    if user.is_telecaller_user:
        return qs.filter(assigned_telecaller=user)
    return qs.none()


# ------------------------------------------------------------------ recordings

class RecordingRejected(ValueError):
    """Bad file: the app skips it instead of retrying forever (HTTP 400)."""


def match_call_for_recording(phone, recorded_at, tolerance_sec=None):
    """The Google call a recording belongs to (same number, close in time)."""
    if not phone or recorded_at is None:
        return None
    tolerance = timedelta(seconds=tolerance_sec or conf.get("MATCH_WINDOW_SECONDS"))
    candidates = CallEvent.objects.filter(
        phone__endswith=phone[-10:],
        started_at__gte=recorded_at - tolerance,
        started_at__lte=recorded_at + tolerance,
    )
    return min(candidates, key=lambda e: abs(e.started_at - recorded_at), default=None)


def find_call_history_for_recording(user, phone, recorded_at, tolerance_sec=None):
    """
    Finds the CallHistory row matching an uploaded recording for a user and remote phone.
    Searches calls conducted or telecalled by this user around recorded_at where the lead's
    phone or alternate_phone matches the recording's phone.
    """
    if not user or not phone:
        return None
    phone = phone10(phone)
    if not phone:
        return None

    tolerance = timedelta(seconds=tolerance_sec or conf.get("MATCH_WINDOW_SECONDS"))
    qs = CallHistory.objects.filter(Q(caller=user) | Q(telecaller=user)).select_related('lead')
    if recorded_at:
        qs = qs.filter(
            call_started_at__gte=recorded_at - tolerance,
            call_started_at__lte=recorded_at + tolerance,
        )
    else:
        qs = qs.order_by('-call_started_at')[:20]

    candidates = []
    for ch in qs:
        if not ch.lead:
            continue
        if phone10(ch.lead.phone) == phone or phone10(ch.lead.alternate_phone) == phone:
            candidates.append(ch)

    if not candidates:
        return None

    if recorded_at:
        return min(candidates, key=lambda c: abs(c.call_started_at - recorded_at))
    return candidates[0]


def match_call_history(lead, user, recorded_at, tolerance_sec=None):
    """The CRM call (Call button -> notes) this recording belongs to: same lead, closest start time."""
    if lead is None:
        return None
    qs = CallHistory.objects.filter(lead=lead)
    if recorded_at is None:
        mine = qs.filter(Q(caller=user) | Q(telecaller=user)).order_by('-call_started_at').first()
        return mine
    tolerance = timedelta(seconds=tolerance_sec or conf.get("MATCH_WINDOW_SECONDS"))
    candidates = list(qs.filter(call_started_at__gte=recorded_at - tolerance,
                                call_started_at__lte=recorded_at + tolerance))
    if not candidates:
        return None
    # Prefer this telecaller's own call, then the closest in time.
    return min(candidates, key=lambda c: (c.caller_id != user.pk and c.telecaller_id != user.pk,
                                          abs(c.call_started_at - recorded_at)))


def _parse_started_at(value):
    if not value:
        return None
    dt = parse_datetime(str(value).strip())
    if dt is None:
        return None
    return dt if timezone.is_aware(dt) else timezone.make_aware(dt, dt_timezone.utc)


def save_recording(device, upload, data):
    """
    data = the app's form fields: device_file_id, phone_number, direction,
    duration_seconds, call_started_at. Returns (drive.CallRecording, created).
    """
    from drive.models import CallRecording

    if upload is None:
        raise RecordingRejected("audio_file is required")
    ext = os.path.splitext(upload.name)[1].lower().lstrip(".")
    if ext not in conf.get("ALLOWED_AUDIO_EXTENSIONS"):
        raise RecordingRejected(f"unsupported file type: .{ext or '?'}")
    max_mb = conf.get("MAX_RECORDING_MB")
    if upload.size > max_mb * 1024 * 1024:
        raise RecordingRejected(f"file larger than {max_mb} MB")

    device_file_id = str(data.get("device_file_id") or "").strip()[:64]
    if not device_file_id:
        raise RecordingRejected("device_file_id is required")
    existing = CallRecording.objects.filter(device=device, device_file_id=device_file_id).first()
    if existing:
        return existing, False

    raw_number = str(data.get("phone_number") or "").strip()[:30]
    phone = phone10(raw_number)
    direction = str(data.get("direction") or "unknown").lower()
    if direction not in dict(CallRecording.DIRECTION_CHOICES):
        direction = "unknown"
    try:
        duration = max(0, int(float(data.get("duration_seconds") or 0)))
    except (TypeError, ValueError):
        duration = 0
    started_at = _parse_started_at(data.get("call_started_at"))
    user = device.user

    # Recordings never create leads: personal calls stay out of the CRM.
    # 1. First priority: match CallHistory directly for this telecaller + remote phone around started_at
    call_history = find_call_history_for_recording(user, phone, started_at) if phone else None
    lead = call_history.lead if call_history else None

    # 2. Next priority: match Google Ads incoming CallEvent if applicable
    event = match_call_for_recording(phone, started_at) if (phone and lead is None) else None
    if lead is None and event is not None:
        lead = event.lead

    # 3. Next priority: search lead database by phone, prioritizing leads assigned to this telecaller
    if lead is None and phone:
        lead = find_lead_by_phone(phone, user=user)

    # 4. If call_history was not found initially, but lead is now known, attempt lead-scoped match
    if call_history is None and lead is not None:
        call_history = match_call_history(lead, user, started_at)

    if lead is not None:
        match_status, reason = 'MATCHED', ''
    elif phone:
        match_status, reason = 'UNMATCHED', f'No matching CRM lead found (phone: {phone})'
    else:
        match_status, reason = 'UNMATCHED', 'Mobile number could not be identified'

    file_name = os.path.basename(upload.name)[:255]
    mime = (getattr(upload, 'content_type', '') or '').lower()
    if not mime.startswith('audio/') and not mime.startswith('video/'):
        mime = mimetypes.guess_type(file_name)[0] or 'audio/mpeg'

    try:
        with transaction.atomic():
            rec = CallRecording(
                source=CallRecording.SOURCE_APP,
                device=device,
                device_file_id=device_file_id,
                telecaller=user,
                lead=lead,
                call_history=call_history,
                call_event=event,
                drive_file_id=None,
                file_name=file_name,
                mobile_number=raw_number,
                normalized_mobile_number=phone,
                mime_type=mime[:50],
                duration=mmss(duration),
                duration_seconds=duration,
                file_size=upload.size,
                direction=direction,
                archive_status='ARCHIVED',
                match_status=match_status,
                unmatched_reason=reason,
                recording_date=started_at or timezone.now(),
            )
            rec.audio_file.save(file_name, upload, save=False)
            rec.save()
    except IntegrityError:  # same file uploaded twice at the same moment
        if rec.audio_file:
            rec.audio_file.delete(save=False)
        return CallRecording.objects.get(device=device, device_file_id=device_file_id), False

    device.last_recording_at = timezone.now()
    device.save(update_fields=["last_recording_at"])

    # Link recording stream URL and sync duration to CallHistory
    if call_history is not None:
        ch_updates = {}
        if duration > 0 and not call_history.duration:
            ch_updates['duration'] = duration
        if not call_history.recording_url:
            from django.urls import reverse
            ch_updates['recording_url'] = reverse('drive_stream_recording', args=[rec.pk])
        if ch_updates:
            ch_updates['updated_at'] = timezone.now()
            CallHistory.objects.filter(pk=call_history.pk).update(**ch_updates)

    if lead is not None:
        author = display_name(user)
        label = f"{direction.title()} call recording" if direction != 'unknown' else "Call recording"
        add_lead_note(lead, f" {label} by {author} ({fmt_duration(duration)})")
        log_activity(user=user, action="Call Recording Synced",
                     description=f"{label} ({fmt_duration(duration)}) for lead '{lead.name}' uploaded from {APP}.",
                     object_type="CallRecording", object_id=rec.pk)
        # An answered outgoing call to this number clears any pending missed-call callback.
        if direction == "outgoing" and duration > 0:
            if mark_called_back(lead, by=user):
                add_lead_note(lead, f"Missed Google call returned by {author}")
    return rec, True
