import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone

from activities.utils import log_activity
from services.env_meta_sync import get_candidate_verify_tokens, get_candidate_webhook_secrets

from .crm import push_to_crm
from .facebook import fetch_and_save_lead, subscribe_page, sync_all_leads
from .models import FacebookLead

log = logging.getLogger("crm")


def _can_manage(user):
    return user.is_authenticated and (
        user.is_admin_user or
        user.is_sales_head_user or
        getattr(user, 'is_marketing_user', False) or
        getattr(user, 'role', '') == 'MARKETING'
    )


@csrf_exempt
def webhook(request):
    """
    Facebook calls this URL (also mounted at the CRM's old /api/webhooks/meta/leads/).
    GET = verification handshake, POST = new lead (only its id; full details are fetched from Graph API).
    Supports multiple Meta developer accounts, secrets, and verify tokens configured via .env and DB.
    """
    if request.method == "GET":
        q = request.GET
        mode = q.get("hub.mode") or q.get("hub_mode")
        received = (q.get("hub.verify_token") or q.get("hub_verify_token") or "").strip()
        challenge = q.get("hub.challenge") or q.get("hub_challenge") or ""

        candidate_tokens = get_candidate_verify_tokens(provider="facebook")
        # Include WhatsApp candidate tokens to allow cross-platform webhook handshakes
        candidate_tokens.update(get_candidate_verify_tokens(provider="whatsapp"))

        if mode == "subscribe" and received and any(hmac.compare_digest(received, tok) for tok in candidate_tokens if tok):
            log.info("Facebook webhook verified against candidate verify token")
            return HttpResponse(challenge)
        log.warning("Facebook webhook verification failed (checked %d candidate tokens)", len(candidate_tokens))
        return HttpResponse("Verification failed", status=403)

    if request.method != "POST":
        return HttpResponse(status=405)

    # Only accept messages really signed by Facebook with any registered developer App Secret.
    candidate_secrets = get_candidate_webhook_secrets(provider="facebook")
    # Include WhatsApp candidate secrets to support unified Meta Apps
    candidate_secrets.update(get_candidate_webhook_secrets(provider="whatsapp"))

    if not candidate_secrets:
        log.error("Facebook webhook rejected: no candidate App Secrets configured")
        return HttpResponse("Not configured", status=403)

    signature = request.headers.get("X-Hub-Signature-256", "")
    if not signature:
        log.warning("Facebook webhook rejected: missing signature header")
        return HttpResponse("Missing signature", status=403)

    matched = False
    for secret in candidate_secrets:
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), request.body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(signature, expected):
            matched = True
            break

    if not matched:
        log.warning("Facebook webhook rejected: bad signature (checked %d candidate secrets)", len(candidate_secrets))
        return HttpResponse("Bad signature", status=403)

    try:
        payload = json.loads(request.body)
    except ValueError:
        return HttpResponse("Bad JSON", status=400)

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") != "leadgen":
                continue
            value = change.get("value", {})
            try:
                fetch_and_save_lead(value["leadgen_id"], page_id=value.get("page_id", ""))
            except Exception as exc:  # log it but still answer 200 so Facebook doesn't keep retrying
                log.exception("Could not save Facebook lead %s: %s", value.get("leadgen_id"), exc)
    return HttpResponse("OK")


def _get_user_branch_restriction(user):
    """
    Returns (forced_branch_id, forced_branch_name, allowed_boolean).
    Unrestricted roles (Admin, Superadmin, Sales Head, Marketing) return (None, None, True).
    Branch-restricted roles (Branch Head, Counselor, Branch Admin) return (user.branch_id or -1, user.branch.name, True).
    All other unauthenticated or unauthorized roles return (None, None, False).
    """
    if not user or not user.is_authenticated:
        return None, None, False
    if (
        user.is_superuser or
        getattr(user, 'is_admin_user', False) or
        getattr(user, 'is_sales_head_user', False) or
        getattr(user, 'is_marketing_user', False) or
        getattr(user, 'role', '') in ('SUPERADMIN', 'ADMIN', 'SALES_HEAD', 'MARKETING')
    ):
        return None, None, True
    role = getattr(user, 'role', '')
    if (
        role in ('BRANCH_HEAD', 'COUNSELOR', 'BRANCH_ADMIN') or
        getattr(user, 'is_branch_head_user', False) is True or
        getattr(user, 'is_counselor_user', False) is True or
        getattr(user, 'is_branch_admin_user', False) is True
    ):
        b_id = getattr(user, 'branch_id', None)
        b_name = user.branch.name if getattr(user, 'branch', None) else None
        return (b_id if b_id is not None else -1), b_name, True
    return None, None, False


BRANCH_KEYWORDS = {
    'Anna Nagar': [Q(form_name__icontains='anna nagar') | Q(form_name__icontains='annanagar')],
    'Velachery': [Q(form_name__icontains='velachery')],
    'T. Nagar': [Q(form_name__icontains='t nagar') | Q(form_name__icontains='t. nagar') | Q(form_name__icontains='t.nagar') | Q(form_name__icontains='tnagar')],
    'Tambaram': [Q(form_name__icontains='tambaram')],
    'Porur': [Q(form_name__icontains='porur')],
    'Sholinganallur': [Q(form_name__icontains='sholinganallur') | Q(form_name__icontains='omr')],
    'Coimbatore': [Q(form_name__icontains='coimbatore') | Q(form_name__icontains='cbe') | Q(form_name__icontains='covai')],
}
ANY_KEYWORD_Q = Q()
for _ql in BRANCH_KEYWORDS.values():
    for _q in _ql:
        ANY_KEYWORD_Q |= _q

PAGE_FALLBACKS = {
    'Anna Nagar': Q(fb_page__branch__name__iexact='Anna Nagar') | Q(page_id='1160848877117619'),
    'Velachery': Q(fb_page__branch__name__iexact='Velachery') | Q(page_id='1144622518744288'),
    'Sholinganallur': Q(fb_page__branch__name__iexact='Sholinganallur') | Q(page_id='1193365737194548'),
    'Tambaram': Q(fb_page__branch__name__iexact='Tambaram'),
    'Porur': Q(fb_page__branch__name__iexact='Porur'),
    'T. Nagar': Q(fb_page__branch__name__iexact='T. Nagar'),
    'Coimbatore': Q(fb_page__branch__name__iexact='Coimbatore'),
}
NO_LEAD_BRANCH_Q = Q(lead__branch__isnull=True) | Q(lead__branch__name__icontains='centralized')


def build_branch_q(branch_name):
    """
    Resolution order:
    1. CRM lead branch (if present and not Centralized)
    2. FORM NAME keyword (Anna Nagar, Velachery, T. Nagar, Tambaram, Porur, Sholinganallur, Coimbatore)
    3. FacebookPage branch (or Page ID mapping)
    4. No branch
    """
    if not branch_name or branch_name.lower() in ('none', 'no_branch', 'no branch', '-1'):
        return (
            NO_LEAD_BRANCH_Q &
            ~ANY_KEYWORD_Q &
            Q(fb_page__branch__isnull=True) &
            ~Q(page_id__in=['1160848877117619', '1144622518744288', '1193365737194548'])
        )
    crm_branch_q = Q(lead__branch__name__iexact=branch_name) & ~Q(lead__branch__name__icontains='centralized')
    kw_q = Q()
    for q in BRANCH_KEYWORDS.get(branch_name, []):
        kw_q |= q
    page_q = PAGE_FALLBACKS.get(branch_name, Q(fb_page__branch__name__iexact=branch_name))
    return crm_branch_q | (NO_LEAD_BRANCH_Q & (kw_q | (~ANY_KEYWORD_Q & page_q)))


def get_meta_leads_qs(params, exclude_field=None, forced_branch_id=None, forced_branch_name=None):
    from django.db.models import Q
    from branches.models import Branch

    q = (params.get("q") or "").strip()
    platform = (params.get("platform") or "").strip().lower()
    selected_form = (params.get("form") or "").strip()
    selected_ad = (params.get("ad") or "").strip()
    crm_filter = (params.get("crm") or "").strip()
    date_from = (params.get("date_from") or "").strip()
    date_to = (params.get("date_to") or "").strip()
    status_filter = (params.get("status") or "").strip()

    # Resolve target branch name
    target_branch_name = None
    if forced_branch_name:
        target_branch_name = forced_branch_name
    elif forced_branch_id is not None:
        b = Branch.objects.filter(id=forced_branch_id).first()
        target_branch_name = b.name if b else None
    else:
        raw_branch = (params.get("branch") or "").strip()
        if raw_branch in ('none', 'no_branch', 'no branch', '-1'):
            target_branch_name = "No branch"
        elif raw_branch.isdigit():
            b = Branch.objects.filter(id=int(raw_branch)).first()
            target_branch_name = b.name if b else None
        elif raw_branch:
            target_branch_name = raw_branch

    # Every user Lead.owner_summary can show, so owner names don't cost one query per row.
    leads = FacebookLead.objects.select_related(
        "lead", "lead__assigned_telecaller", "lead__assigned_counselor", "lead__assigned_branch_head",
        "lead__assigned_sales_head", "lead__branch", "fb_page", "fb_page__branch"
    )

    # Branch filter
    if target_branch_name and exclude_field != "branch":
        leads = leads.filter(build_branch_q(target_branch_name))
    elif (forced_branch_name or forced_branch_id is not None) and exclude_field == "branch":
        bname = forced_branch_name or (Branch.objects.filter(id=forced_branch_id).values_list("name", flat=True).first() if forced_branch_id else None)
        if bname:
            leads = leads.filter(build_branch_q(bname))

    # Platform filter
    if platform and exclude_field != "platform":
        leads = leads.filter(platform=platform)

    # Form filter
    if selected_form and exclude_field != "form":
        leads = leads.filter(Q(form_name=selected_form) | Q(form_id=selected_form))

    # Ad filter
    if selected_ad and exclude_field != "ad":
        leads = leads.filter(Q(ad_name=selected_ad) | Q(ad_id=selected_ad))

    # Status filter
    if status_filter and exclude_field != "status":
        leads = leads.filter(lead__status=status_filter)

    # Date range
    if date_from and exclude_field != "date":
        leads = leads.filter(
            Q(created_on_facebook__date__gte=date_from) |
            (Q(created_on_facebook__isnull=True) & Q(received_at__date__gte=date_from))
        )
    if date_to and exclude_field != "date":
        leads = leads.filter(
            Q(created_on_facebook__date__lte=date_to) |
            (Q(created_on_facebook__isnull=True) & Q(received_at__date__lte=date_to))
        )

    # Search query
    if q:
        search_q = (
            Q(full_name__icontains=q) | Q(phone__icontains=q) | Q(email__icontains=q) |
            Q(form_name__icontains=q) | Q(ad_name__icontains=q) | Q(campaign_name__icontains=q)
        )
        leads = leads.filter(search_q)

    # CRM error filter
    if crm_filter == "error":
        leads = leads.filter(crm_result="error")

    return leads


def build_faceted_filter_options(params, forced_branch_id=None, forced_branch_name=None):
    from django.db.models import Count
    from branches.models import Branch
    from leads.models import LeadStatus

    # 1. Platform options
    platform_qs = get_meta_leads_qs(params, exclude_field="platform", forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    platform_rows = platform_qs.values("platform").annotate(count=Count("id")).order_by("-count")
    plat_labels = {"facebook": "Facebook", "instagram": "Instagram"}
    platforms_options = [
        {
            "value": r["platform"],
            "label": plat_labels.get(r["platform"], r["platform"].capitalize() if r["platform"] else "Unknown"),
            "count": r["count"]
        }
        for r in platform_rows
        if r["platform"]
    ]

    # 2. Branch options
    branch_qs = get_meta_leads_qs(params, exclude_field="branch", forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    branch_options = []
    if forced_branch_name:
        cnt = branch_qs.filter(build_branch_q(forced_branch_name)).count()
        b_obj = Branch.objects.filter(name__iexact=forced_branch_name).first()
        branch_options.append({
            "id": str(b_obj.id) if b_obj else forced_branch_name,
            "name": forced_branch_name,
            "count": cnt
        })
    else:
        # Operational active branches strictly excluding Centralized
        operational_branches = Branch.objects.filter(status='Active').exclude(name__icontains='centralized').order_by('name')
        for b in operational_branches:
            cnt = branch_qs.filter(build_branch_q(b.name)).count()
            if cnt > 0:
                branch_options.append({
                    "id": str(b.id),
                    "name": b.name,
                    "count": cnt
                })
        # Append "No branch"
        no_branch_cnt = branch_qs.filter(build_branch_q("No branch")).count()
        if no_branch_cnt > 0:
            branch_options.append({
                "id": "none",
                "name": "No branch",
                "count": no_branch_cnt
            })

    # 3. Form options
    form_qs = get_meta_leads_qs(params, exclude_field="form", forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    form_rows = (
        form_qs.exclude(Q(form_name__isnull=True) | Q(form_name=""))
        .values("form_name")
        .annotate(count=Count("id"))
        .order_by("-count")
    )
    forms_options = [
        {"name": r["form_name"], "count": r["count"]}
        for r in form_rows
        if r["form_name"]
    ]

    # 4. Ad options
    ad_qs = get_meta_leads_qs(params, exclude_field="ad", forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    ad_rows = (
        ad_qs.exclude(Q(ad_name__isnull=True) | Q(ad_name=""))
        .values("ad_name")
        .annotate(count=Count("id"))
        .order_by("-count")
    )
    ads_options = [
        {"name": r["ad_name"], "count": r["count"]}
        for r in ad_rows
        if r["ad_name"]
    ]

    # 5. Status options
    status_qs = get_meta_leads_qs(params, exclude_field="status", forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    status_rows = (
        status_qs.exclude(lead__status__isnull=True)
        .values("lead__status")
        .annotate(count=Count("id"))
        .order_by("-count")
    )
    status_labels = dict(LeadStatus.choices)
    status_options = [
        {
            "value": r["lead__status"],
            "label": status_labels.get(r["lead__status"], r["lead__status"]),
            "count": r["count"]
        }
        for r in status_rows
        if r["lead__status"]
    ]

    # 6. KPI cards
    kpi_params = params.copy()
    if "crm" in kpi_params:
        del kpi_params["crm"]
    kpi_qs = get_meta_leads_qs(kpi_params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    total_kpi = kpi_qs.count()
    error_kpi = kpi_qs.filter(crm_result="error").count()

    return {
        "platforms": platforms_options,
        "all_platforms_count": len(platforms_options),
        "branches": branch_options,
        "all_branches_count": len(branch_options),
        "forms": forms_options,
        "all_forms_count": len(forms_options),
        "ads": ads_options,
        "all_ads_count": len(ads_options),
        "statuses": status_options,
        "all_statuses_count": len(status_options),
        "total": total_kpi,
        "errors": error_kpi,
    }


@login_required
def meta_leads_filter_options(request):
    forced_branch_id, forced_branch_name, allowed = _get_user_branch_restriction(request.user)
    if not allowed:
        return JsonResponse({"error": "Forbidden"}, status=403)
    data = build_faceted_filter_options(request.GET, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)
    return JsonResponse(data)


@login_required
def lead_list(request):
    """All Facebook & Instagram leads with search, cascading filters, branch isolation, and clickable KPIs."""
    from branches.models import Branch
    from leads.models import LeadStatus

    forced_branch_id, forced_branch_name, allowed = _get_user_branch_restriction(request.user)
    if not allowed:
        raise PermissionDenied("You do not have permission to view Meta leads.")

    params = request.GET.copy()
    if forced_branch_name:
        params["branch"] = forced_branch_name
    elif forced_branch_id is not None:
        params["branch"] = str(forced_branch_id)

    q = (params.get("q") or "").strip()
    platform = (params.get("platform") or "").strip().lower()
    selected_form = (params.get("form") or "").strip()
    selected_ad = (params.get("ad") or "").strip()
    crm_filter = (params.get("crm") or "").strip()
    date_from = (params.get("date_from") or "").strip()
    date_to = (params.get("date_to") or "").strip()
    raw_branch = (params.get("branch") or "").strip()
    status_filter = (params.get("status") or "").strip()

    # Normalize branch parameter for template
    selected_branch_id = ""
    selected_branch_name = ""
    if raw_branch in ('none', 'no_branch', 'no branch', '-1'):
        selected_branch_id = "none"
        selected_branch_name = "No branch"
    elif raw_branch.isdigit():
        selected_branch_id = raw_branch
        b_obj = Branch.objects.filter(id=int(raw_branch)).first()
        if b_obj:
            selected_branch_name = b_obj.name
    elif raw_branch:
        b_obj = Branch.objects.filter(name__iexact=raw_branch).first()
        if b_obj:
            selected_branch_id = str(b_obj.id)
            selected_branch_name = b_obj.name
        else:
            selected_branch_name = raw_branch

    faceted_data = build_faceted_filter_options(params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)

    leads = get_meta_leads_qs(params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name).order_by("-created_on_facebook", "-received_at")

    if forced_branch_name:
        branches = Branch.objects.filter(name__iexact=forced_branch_name)
    elif forced_branch_id is not None:
        branches = Branch.objects.filter(id=forced_branch_id)
    else:
        branches = Branch.objects.filter(status='Active').exclude(name__icontains='centralized').order_by('name')

    page = Paginator(leads, 25).get_page(request.GET.get("page"))
    return render(request, "fb_leads/leads.html", {
        "page": page,
        "q": q,
        "platform": platform,
        "selected_form": selected_form,
        "selected_ad": selected_ad,
        "crm_filter": crm_filter,
        "date_from": date_from,
        "date_to": date_to,
        "branch_id": selected_branch_id or raw_branch,
        "branch_name": selected_branch_name,
        "status_filter": status_filter,
        "branches": branches,
        "faceted_data": faceted_data,
        "lead_statuses": LeadStatus.choices,
        "total": faceted_data["total"],
        "errors": faceted_data["errors"],
        "configured": bool(getattr(settings, "FB_PAGE_TOKEN", "") and getattr(settings, "FB_PAGE_ID", "")),
        "lead_url_name": "admin_lead_detail" if request.user.is_admin_user else "manager_lead_detail",
        "is_branch_restricted": forced_branch_id is not None or bool(forced_branch_name),
        "user_branch_id": forced_branch_id,
        "user_branch_name": forced_branch_name or selected_branch_name,
    })


@login_required
def api_recent_leads(request):
    """
    Lightweight JSON endpoint for the Meta Leads page live poll.
    Polls ONLY the local CRM database (never hits external Meta Graph API).
    Returns latest count, error count, and latest 25 leads matching active filters.
    """
    from django.http import JsonResponse
    forced_branch_id, forced_branch_name, allowed = _get_user_branch_restriction(request.user)
    if not allowed:
        return JsonResponse({"error": "Forbidden"}, status=403)

    params = request.GET.copy()
    if forced_branch_name:
        params["branch"] = forced_branch_name
    elif forced_branch_id is not None:
        params["branch"] = str(forced_branch_id)

    leads_qs = get_meta_leads_qs(params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name)

    kpi_params = params.copy()
    if "crm" in kpi_params:
        del kpi_params["crm"]
    total_count = get_meta_leads_qs(kpi_params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name).count()
    error_count = get_meta_leads_qs(kpi_params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name).filter(crm_result="error").count()

    lead_url_name = "admin_lead_detail" if request.user.is_admin_user else "manager_lead_detail"
    from django.urls import reverse

    results = []
    for fb in leads_qs.order_by("-created_on_facebook", "-received_at")[:25]:
        lead_url = ""
        lead_info = None
        if fb.lead:
            try:
                lead_url = reverse(lead_url_name, args=[fb.lead.pk])
            except Exception:
                lead_url = f"/leads/{fb.lead.pk}/"
            
            owner = fb.lead.owner_summary
            lead_info = {
                "id": fb.lead.pk,
                "name": fb.lead.name,
                "url": lead_url,
                "branch": fb.branch_name,
                "assigned_to": owner["name"],
                "owner_kind": owner["kind"],
                "owner_title": owner["title"],
                "status": fb.lead.get_status_display(),
            }

        created_dt = fb.created_on_facebook or fb.received_at
        results.append({
            "id": fb.id,
            "leadgen_id": fb.leadgen_id,
            "platform": fb.platform,
            "full_name": fb.full_name or "—",
            "phone": fb.phone or "—",
            "email": fb.email or "",
            "form_name": fb.form_name or "—",
            "ad_name": fb.ad_name or "",
            "campaign_name": fb.campaign_name or "",
            "created_str": created_dt.strftime("%d %b %Y, %I:%M %p") if created_dt else "—",
            "crm_result": fb.crm_result,
            "crm_error": fb.crm_error,
            "lead": lead_info,
            "all_answers": fb.all_answers or {},
        })

    return JsonResponse({
        "success": True,
        "total": total_count,
        "errors": error_count,
        "leads": results,
    })


@login_required
@require_POST
def sync_leads(request):
    """Button: link the Page for automatic leads, then pull all existing leads (each becomes a CRM lead)."""
    if not _can_manage(request.user):
        raise PermissionDenied("Only Admin and Sales Head can sync Facebook leads.")
    sync_from_date = request.POST.get("sync_from_date", "").strip() or request.GET.get("sync_from_date", "").strip()
    try:
        if subscribe_page():
            messages.success(request, "Page linked: new Facebook leads will now arrive automatically.")
    except Exception as exc:
        messages.error(request, f"{exc}")
    try:
        n = sync_all_leads(since_date=sync_from_date or None)
        date_msg = f" from {sync_from_date}" if sync_from_date else ""
        messages.success(request, f"Sync done. {n} new Facebook lead(s){date_msg} added to the CRM.")
        log_activity(user=request.user, action="Facebook Leads Synced",
                     description=f"Facebook Lead Ads sync{date_msg}: {n} new lead(s).", object_type="FacebookLead",
                     request=request)
    except Exception as exc:
        messages.error(request, f"Sync failed: {exc}")
    # Retry CRM creation for any Facebook lead that failed before (e.g. missing branch setup).
    for fb in FacebookLead.objects.filter(lead__isnull=True)[:500]:
        push_to_crm(fb)
    return redirect("fb_leads:facebook_leads")


@login_required
def fb_accounts(request):
    """View and manage multiple Facebook Accounts and their connected Facebook Pages."""
    if not _can_manage(request.user):
        raise PermissionDenied("Only Admin and Sales Head can manage Facebook connections.")

    from branches.models import Branch
    from .models import FacebookAccount, FacebookPage
    from .scheduler import ensure_scheduler_running

    ensure_scheduler_running()

    accounts = FacebookAccount.objects.prefetch_related("pages", "pages__branch").all()
    branches = Branch.objects.filter(status=Branch.Status.ACTIVE).order_by("name")

    return render(request, "fb_leads/accounts.html", {
        "accounts": accounts,
        "branches": branches,
        "interval_choices": FacebookPage.SYNC_INTERVAL_CHOICES,
        "env_configured": bool(getattr(settings, "FB_PAGE_TOKEN", "") and getattr(settings, "FB_PAGE_ID", "")),
        "app_id": getattr(settings, "FB_APP_ID", ""),
    })


@login_required
@require_POST
def fb_account_connect(request):
    """Add a new Facebook Account and automatically discover its Pages with target branch assignment."""
    if not _can_manage(request.user):
        raise PermissionDenied("Only Admin and Sales Head can connect Facebook accounts.")

    from .models import FacebookAccount
    from .facebook import sync_pages_for_account
    from branches.models import Branch

    account_name = request.POST.get("account_name", "").strip()
    access_token = request.POST.get("access_token", "").strip()
    branch_id = request.POST.get("branch") or request.POST.get("branch_id")
    app_id = request.POST.get("app_id", "").strip()
    app_secret = request.POST.get("app_secret", "").strip()
    verify_token = request.POST.get("verify_token", "").strip()

    if not account_name or not access_token:
        messages.error(request, "Account name and access token are required.")
        return redirect("fb_leads:fb_accounts")

    target_branch = None
    if branch_id:
        target_branch = Branch.objects.filter(id=branch_id).first()

    account = FacebookAccount.objects.create(
        account_name=account_name,
        access_token=access_token,
        app_id=app_id,
        app_secret=app_secret,
        verify_token=verify_token,
        connected_by=request.user,
        status="CONNECTED",
    )

    try:
        pages_count = sync_pages_for_account(account, default_branch=target_branch)
        branch_msg = f" and assigned to {target_branch.name}" if target_branch else ""
        messages.success(request, f"Connected Facebook Account '{account_name}' and imported {pages_count} page(s){branch_msg}.")
        log_activity(
            user=request.user,
            action="Facebook Account Connected",
            description=f"Connected Facebook account '{account_name}' with {pages_count} pages{branch_msg}.",
            object_type="FacebookAccount",
            object_id=account.id,
            request=request
        )
    except Exception as exc:
        messages.warning(request, f"Account saved, but could not retrieve pages immediately: {exc}")

    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_account_disconnect(request, account_id):
    """Disconnect and delete a Facebook Account and its associated Pages."""
    if not _can_manage(request.user):
        raise PermissionDenied("Only Admin and Sales Head can disconnect Facebook accounts.")

    from .models import FacebookAccount
    from .facebook import unsubscribe_page

    try:
        account = FacebookAccount.objects.get(id=account_id)
        # Attempt to unsubscribe all its pages
        for page in account.pages.all():
            try:
                unsubscribe_page(page.page_id)
            except Exception:
                pass
        name = account.account_name
        account.delete()
        messages.success(request, f"Disconnected Facebook Account '{name}'.")
        log_activity(
            user=request.user,
            action="Facebook Account Disconnected",
            description=f"Disconnected Facebook account '{name}'.",
            object_type="FacebookAccount",
            request=request
        )
    except FacebookAccount.DoesNotExist:
        messages.error(request, "Facebook Account not found.")

    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_sync_env_accounts(request):
    """
    One-click synchronization endpoint that parses all WhatsApp lines and
    Facebook pages from .env and provisions them into the database with branch mappings.
    Supports both standard form POST and AJAX requests.
    """
    if not _can_manage(request.user):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Permission denied"}, status=403)
        raise PermissionDenied("Only Admin and Sales Head can synchronize Meta accounts.")

    from services.env_meta_sync import sync_all_env_meta_accounts
    stats = sync_all_env_meta_accounts()
    total_affected = sum(stats.values())
    msg = f"Successfully synchronized {stats['facebook_created'] + stats['facebook_updated']} Facebook page(s) and {stats['whatsapp_created'] + stats['whatsapp_updated']} WhatsApp line(s) from .env in one click."

    log_activity(
        user=request.user,
        action="Meta Accounts 1-Click Sync",
        description=msg,
        object_type="FacebookAccount",
        request=request
    )

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({
            "success": True,
            "message": msg,
            "stats": stats
        })

    messages.success(request, msg)
    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_page_update_branch(request, page_id):
    """Update default CRM branch for a Facebook Page."""
    if not _can_manage(request.user):
        raise PermissionDenied("Only Admin and Sales Head can configure branch routing.")

    from .models import FacebookPage
    from branches.models import Branch

    page = FacebookPage.objects.filter(id=page_id).first()
    if not page:
        messages.error(request, "Facebook Page not found.")
        return redirect("fb_leads:fb_accounts")

    branch_id = request.POST.get("branch_id")
    if branch_id:
        branch = Branch.objects.filter(id=branch_id).first()
        page.branch = branch
    else:
        page.branch = None
    page.save(update_fields=["branch"])

    messages.success(request, f"Updated branch assignment for '{page.page_name}'.")
    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_page_toggle_webhook(request, page_id):
    """Subscribe or unsubscribe a Facebook Page to/from webhooks."""
    if not _can_manage(request.user):
        raise PermissionDenied("Only Admin and Sales Head can configure webhooks.")

    from .models import FacebookPage
    from .facebook import subscribe_page, unsubscribe_page

    page = FacebookPage.objects.filter(id=page_id).first()
    if not page:
        messages.error(request, "Facebook Page not found.")
        return redirect("fb_leads:fb_accounts")

    try:
        if page.webhook_subscribed:
            unsubscribe_page(page.page_id)
            messages.success(request, f"Unsubscribed webhook for '{page.page_name}'.")
        else:
            subscribe_page(page.page_id)
            messages.success(request, f"Subscribed webhook for '{page.page_name}'.")
    except Exception as exc:
        messages.error(request, f"Webhook configuration error: {exc}")

    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_page_update_cutoff_date(request, page_id):
    """Update historical cutoff date for a Facebook Page."""
    if not _can_manage(request.user):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Permission denied"}, status=403)
        raise PermissionDenied("Only Admin and Sales Head can configure cutoff date.")

    from .models import FacebookPage
    from django.utils.dateparse import parse_date

    page = FacebookPage.objects.filter(id=page_id).first()
    if not page:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Facebook Page not found"}, status=404)
        messages.error(request, "Facebook Page not found.")
        return redirect("fb_leads:fb_accounts")

    cutoff_str = request.POST.get("cutoff_date", "").strip()
    if cutoff_str:
        try:
            parsed = parse_date(cutoff_str)
            if not parsed:
                return JsonResponse({"success": False, "error": "Invalid date format. Expected YYYY-MM-DD."}, status=400)
            page.sync_cutoff_date = parsed
        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)}, status=400)
    else:
        page.sync_cutoff_date = None

    page.save(update_fields=["sync_cutoff_date"])

    cutoff_display = page.sync_cutoff_date.strftime("%d %b %Y") if page.sync_cutoff_date else "None (Sync all)"
    msg = f"Updated sync cutoff date to {cutoff_display} for '{page.page_name}'."
    log_activity(
        user=request.user,
        action="Facebook Page Cutoff Date Updated",
        description=msg,
        object_type="FacebookPage",
        object_id=str(page.id),
        request=request
    )

    if request.headers.get("x-requested-with") == "XMLHttpRequest" or request.POST.get("format") == "json":
        return JsonResponse({
            "success": True,
            "message": msg,
            "cutoff_date": str(page.sync_cutoff_date) if page.sync_cutoff_date else "",
            "cutoff_display": cutoff_display,
        })

    messages.success(request, msg)
    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_page_sync(request, page_id):
    """Sync leads specifically for one Facebook Page (supports both HTTP form POST and AJAX)."""
    if not _can_manage(request.user):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Permission denied"}, status=403)
        raise PermissionDenied("Only Admin and Sales Head can sync leads.")

    from .models import FacebookPage
    from .scheduler import trigger_immediate_page_sync

    page = FacebookPage.objects.filter(id=page_id).first()
    if not page:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Facebook Page not found"}, status=404)
        messages.error(request, "Facebook Page not found.")
        return redirect("fb_leads:fb_accounts")

    sync_from_date = request.POST.get("sync_from_date", "").strip() or None
    try:
        n = trigger_immediate_page_sync(page.page_id, since_date=sync_from_date)
        page.refresh_from_db()
        msg = f"Sync complete for '{page.page_name}': {n} new lead(s) imported."
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({
                "success": True,
                "message": msg,
                "new_leads": n,
                "last_sync_at": page.last_sync_at.strftime("%d %b, %H:%M") if page.last_sync_at else "Just now",
                "last_sync_status": page.last_sync_status,
                "next_sync_at": page.next_sync_at.strftime("%H:%M") if page.next_sync_at else "—",
            })
        messages.success(request, msg)
    except Exception as exc:
        err_msg = f"Sync failed for '{page.page_name}': {exc}"
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": err_msg}, status=500)
        messages.error(request, err_msg)

    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_page_toggle_autosync(request, page_id):
    """Enable or disable periodic background auto-sync for a Facebook Page."""
    from datetime import timedelta
    from django.utils import timezone
    from django.http import JsonResponse
    from .models import FacebookPage
    from .scheduler import ensure_scheduler_running

    if not _can_manage(request.user):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Permission denied"}, status=403)
        raise PermissionDenied("Only Admin and Sales Head can toggle auto-sync.")

    ensure_scheduler_running()

    page = FacebookPage.objects.filter(id=page_id).first()
    if not page:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Facebook Page not found"}, status=404)
        messages.error(request, "Facebook Page not found.")
        return redirect("fb_leads:fb_accounts")

    page.auto_sync_enabled = not page.auto_sync_enabled
    if page.auto_sync_enabled:
        interval = page.sync_interval_minutes or 3
        page.next_sync_at = timezone.now() + timedelta(minutes=interval)
        page.last_sync_status = f"Auto-sync enabled (every {interval}m)"
    else:
        page.next_sync_at = None
        page.last_sync_status = "Auto-sync paused"

    page.save(update_fields=["auto_sync_enabled", "next_sync_at", "last_sync_status"])

    status_text = "enabled" if page.auto_sync_enabled else "paused"
    msg = f"Auto-sync {status_text} for '{page.page_name}'."

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({
            "success": True,
            "auto_sync_enabled": page.auto_sync_enabled,
            "sync_interval_minutes": page.sync_interval_minutes,
            "last_sync_status": page.last_sync_status,
            "next_sync_at": page.next_sync_at.strftime("%H:%M") if page.next_sync_at else "Paused",
            "message": msg,
        })

    messages.success(request, msg)
    return redirect("fb_leads:fb_accounts")


@login_required
@require_POST
def fb_page_update_interval(request, page_id):
    """Update auto-sync frequency (minutes) for a Facebook Page."""
    from datetime import timedelta
    from django.utils import timezone
    from django.http import JsonResponse
    from .models import FacebookPage
    from .scheduler import ensure_scheduler_running

    if not _can_manage(request.user):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Permission denied"}, status=403)
        raise PermissionDenied("Only Admin and Sales Head can change auto-sync interval.")

    ensure_scheduler_running()

    page = FacebookPage.objects.filter(id=page_id).first()
    if not page:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": "Facebook Page not found"}, status=404)
        messages.error(request, "Facebook Page not found.")
        return redirect("fb_leads:fb_accounts")

    raw_val = request.POST.get("interval", "3")
    try:
        interval = int(raw_val)
        if interval not in [1, 3, 5, 10, 15, 30, 60]:
            interval = 3
    except (ValueError, TypeError):
        interval = 3

    page.sync_interval_minutes = interval
    if page.auto_sync_enabled:
        page.next_sync_at = timezone.now() + timedelta(minutes=interval)
        page.last_sync_status = f"Interval set to {interval}m"

    page.save(update_fields=["sync_interval_minutes", "next_sync_at", "last_sync_status"])

    msg = f"Updated sync interval to {interval} minute(s) for '{page.page_name}'."
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({
            "success": True,
            "sync_interval_minutes": page.sync_interval_minutes,
            "last_sync_status": page.last_sync_status,
            "next_sync_at": page.next_sync_at.strftime("%H:%M") if page.next_sync_at else "Paused",
            "message": msg,
        })

    messages.success(request, msg)
    return redirect("fb_leads:fb_accounts")


@login_required
def api_autosync_status(request):
    """
    Heartbeat and status endpoint for live dashboard updates.
    Returns status of all connected pages and triggers cycle if any is due.
    """
    from django.http import JsonResponse
    from django.utils import timezone
    from .models import FacebookPage
    from .scheduler import ensure_scheduler_running, run_auto_sync_cycle

    if not _can_manage(request.user):
        return JsonResponse({"success": False, "error": "Forbidden"}, status=403)

    ensure_scheduler_running()
    # Execute a cycle check (handles edge cases where thread was idle)
    try:
        run_auto_sync_cycle()
    except Exception as exc:
        log.warning("Heartbeat sync cycle check warning: %s", exc)

    now = timezone.now()
    pages_data = []
    for p in FacebookPage.objects.filter(status="CONNECTED"):
        seconds_left = None
        if p.auto_sync_enabled and p.next_sync_at:
            delta = (p.next_sync_at - now).total_seconds()
            seconds_left = max(0, int(delta))

        pages_data.append({
            "id": p.id,
            "page_id": p.page_id,
            "page_name": p.page_name,
            "auto_sync_enabled": p.auto_sync_enabled,
            "sync_interval_minutes": p.sync_interval_minutes,
            "last_sync_at": p.last_sync_at.strftime("%d %b, %H:%M") if p.last_sync_at else "Never synced",
            "last_sync_status": p.last_sync_status,
            "last_error": p.last_error,
            "next_sync_at": p.next_sync_at.strftime("%H:%M") if p.next_sync_at else "—",
            "seconds_left": seconds_left,
        })

    return JsonResponse({
        "success": True,
        "pages": pages_data,
        "server_time": now.strftime("%H:%M:%S"),
    })


@login_required
def export_facebook_leads(request):
    """
    Exports filtered Meta (Facebook and Instagram) leads to an Excel (XLSX) or CSV spreadsheet.
    Respects all active cascading filters: platform, date_from, date_to, branch, status, form, ad, crm, q.
    Enforces branch restriction for Branch Head / Counselor.
    """
    forced_branch_id, forced_branch_name, allowed = _get_user_branch_restriction(request.user)
    if not allowed:
        raise PermissionDenied("You do not have permission to export Meta leads.")

    import csv
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from django.http import HttpResponse

    def _sanitize(val):
        if val is None:
            return ""
        s = str(val).strip()
        if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
            return f"'{s}"
        return s

    params = request.GET.copy()
    if forced_branch_name:
        params["branch"] = forced_branch_name
    elif forced_branch_id is not None:
        params["branch"] = str(forced_branch_id)

    export_format = request.GET.get("format", "xlsx").lower()
    leads = get_meta_leads_qs(params, forced_branch_id=forced_branch_id, forced_branch_name=forced_branch_name).order_by("-created_on_facebook", "-received_at")

    headers = [
        'Lead ID', 'Platform', 'Full Name', 'Phone', 'Email', 'Form Name', 'Ad Name',
        'Page', 'Branch', 'CRM Result', 'CRM Lead ID', 'Received At'
    ]

    def _platform_label(plat):
        p = (plat or "").lower()
        if p == "facebook":
            return "Facebook"
        if p == "instagram":
            return "Instagram"
        return "Unknown"

    if export_format == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        filename = f"meta_leads_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        writer = csv.writer(response)
        writer.writerow(headers)
        for fb in leads.iterator(chunk_size=500):
            crm_stat = fb.crm_result or ("In CRM" if fb.lead_id else "Pending")
            writer.writerow([
                fb.leadgen_id,
                _platform_label(fb.platform),
                _sanitize(fb.full_name or ''),
                _sanitize(fb.phone or ''),
                _sanitize(fb.email or ''),
                _sanitize(fb.form_name or ''),
                _sanitize(fb.ad_name or ''),
                _sanitize(fb.fb_page.page_name if fb.fb_page else (fb.page_id or '')),
                _sanitize(fb.branch_name),
                crm_stat,
                fb.lead_id or '',
                (fb.created_on_facebook or fb.received_at).strftime('%Y-%m-%d %H:%M:%S') if (fb.created_on_facebook or fb.received_at) else ''
            ])
        return response
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Meta Leads"
        ws.append(headers)

        header_fill = PatternFill(start_color="1877F2", end_color="1877F2", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        for fb in leads.iterator(chunk_size=500):
            crm_stat = fb.crm_result or ("In CRM" if fb.lead_id else "Pending")
            ws.append([
                fb.leadgen_id,
                _platform_label(fb.platform),
                _sanitize(fb.full_name or ''),
                _sanitize(fb.phone or ''),
                _sanitize(fb.email or ''),
                _sanitize(fb.form_name or ''),
                _sanitize(fb.ad_name or ''),
                _sanitize(fb.fb_page.page_name if fb.fb_page else (fb.page_id or '')),
                _sanitize(fb.branch_name),
                crm_stat,
                fb.lead_id or '',
                (fb.created_on_facebook or fb.received_at).strftime('%Y-%m-%d %H:%M:%S') if (fb.created_on_facebook or fb.received_at) else ''
            ])

        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = col[0].column_letter
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 40)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        filename = f"meta_leads_{timezone.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        wb.save(response)
        return response


