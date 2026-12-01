"""
Facebook Lead Ads -> CRM leads (source "Facebook", channel "Facebook").

Branch of a new Facebook lead (needed for the CRM's branch assignment):
  1. a form answer whose question name contains "branch" (e.g. preferred_branch)
  2. a "location" / "city" answer that matches a CRM branch name
  3. the Facebook form name, if it contains a branch name ("Velachery - Data Science")
  4. settings.FB_DEFAULT_BRANCH
  Otherwise the lead is "Pending Assignment", like any CRM lead without a branch.
Course: an answer whose question name contains "course" / "program", else the form name.
"""
import logging
import re

from leads import intake

log = logging.getLogger('crm')

SOURCE = "Facebook"
CHANNEL = "Facebook"

# Lead.phone is varchar(20); Meta forms sometimes send several numbers or free text.
LEAD_PHONE_MAX = 20
# An Indian mobile: optional +91 / 91 / 0 prefix, then 6-9 and 9 more digits (spaces/dashes allowed).
_INDIAN_MOBILE_RE = re.compile(r'(?<!\d)(?:\+?91[\s-]*|0)?([6-9](?:[\s-]?\d){9})(?!\d)')


def clean_meta_phone(raw):
    """
    Returns (phone_for_intake, raw_note).

    - A valid Indian mobile in the value -> its 10 digits; raw_note is the full raw value when it
      held anything beyond that number (several numbers, text), else ''.
    - No Indian mobile but the value fits Lead.phone -> unchanged (foreign numbers keep working).
    - No Indian mobile and too long for Lead.phone -> ('', raw) so the caller can report it
      instead of failing with MySQL 1406.
    """
    raw = str(raw or '').strip()
    m = _INDIAN_MOBILE_RE.search(raw)
    if m:
        mobile = re.sub(r'\D', '', m.group(1))
        extra = re.sub(re.escape(m.group(0)), '', raw, count=1).strip(' ,;/|-')
        return mobile, (raw if extra else '')
    if len(raw) <= LEAD_PHONE_MAX:
        return raw, ''
    return '', raw

def resolve_meta_source_and_channel(fb_lead):
    """
    Distinguishes between Facebook and Instagram lead origins using:
    1. Meta Leadgen API 'platform' field ('fb' vs 'ig')
    2. Ad name / Campaign name / Form name mentioning 'instagram' or 'ig'
    3. Form answers mentioning Instagram handle or placement
    """
    platform_val = (getattr(fb_lead, 'platform', '') or '').strip().lower()
    corpus = f"{fb_lead.campaign_name or ''} {fb_lead.ad_name or ''} {fb_lead.form_name or ''}".lower()
    answers_corpus = ' '.join(str(v).lower() for v in (fb_lead.all_answers or {}).values())
    combined = f"{corpus} {answers_corpus}"

    if platform_val in ['ig', 'instagram'] or 'instagram' in combined or 'insta' in combined:
        return 'Instagram', 'Instagram', 'instagram', 'Instagram Lead Ad — '
    return 'Facebook', 'Facebook', 'facebook', 'Facebook Lead Ad — '



def _answers_with(answers, words):
    for key, value in (answers or {}).items():
        k = str(key).lower()
        if value and any(w in k for w in words):
            yield value


def branch_for(fb_lead):
    if fb_lead.fb_page and fb_lead.fb_page.branch:
        return fb_lead.fb_page.branch
    answers = fb_lead.all_answers or {}
    for value in _answers_with(answers, ("branch",)):
        b = intake.resolve_branch(value)
        if b:
            return b
    for value in _answers_with(answers, ("location", "city", "area")):
        b = intake.resolve_branch(value)
        if b:
            return b
    if fb_lead.city:
        b = intake.resolve_branch(fb_lead.city)
        if b:
            return b
    if fb_lead.form_name:
        b = intake.resolve_branch(fb_lead.form_name)
        if b:
            return b
    return intake.default_branch('FB_DEFAULT_BRANCH')


def product_for(fb_lead):
    for value in _answers_with(fb_lead.all_answers, ("course", "program", "programme")):
        p = intake.resolve_product(value)
        if p:
            return p
    return intake.resolve_product(fb_lead.form_name) if fb_lead.form_name else None


def _summary(fb_lead):
    parts = []
    if fb_lead.form_name:
        parts.append(f"Form: {fb_lead.form_name}")
    if fb_lead.ad_name:
        parts.append(f"Ad: {fb_lead.ad_name}")
    if fb_lead.campaign_name:
        parts.append(f"Campaign: {fb_lead.campaign_name}")
    skip = {"full_name", "first_name", "last_name", "phone_number", "phone", "email", "email_address"}
    answers = [f"{str(k).replace('_', ' ').title()}: {v}" for k, v in (fb_lead.all_answers or {}).items()
               if v and str(k).lower() not in skip]
    if answers:
        parts.append("Answers — " + "; ".join(answers))
    return " · ".join(parts)


def push_to_crm(fb_lead):
    """Create / update the CRM lead for a saved FacebookLead. Never raises; result saved on fb_lead."""
    if fb_lead.lead_id:
        return fb_lead.lead
    try:
        raw_phone = (fb_lead.phone or "").strip()
        # Handle cases where lead omitted phone number or provided test tool dummy data
        if not raw_phone or "<test lead:" in raw_phone.lower():
            log.info("Facebook lead %s has no valid phone number (%r); skipping CRM contact intake.", fb_lead.leadgen_id, raw_phone)
            fb_lead.crm_result = "skipped_no_phone"
            fb_lead.crm_error = f"Lead omitted phone number or submitted test dummy data ({raw_phone or 'empty'}); skipped CRM lead creation."
            fb_lead.save(update_fields=["crm_result", "crm_error"])
            return None

        # Build comprehensive payload with all form answers + ad/campaign/form context
        payload = dict(fb_lead.all_answers or {})
        if fb_lead.city and 'city' not in payload:
            payload['city'] = fb_lead.city
        if fb_lead.campaign_name:
            payload['campaign_name'] = fb_lead.campaign_name
        if fb_lead.ad_name:
            payload['ad_name'] = fb_lead.ad_name
        if fb_lead.form_name:
            payload['form_name'] = fb_lead.form_name

        src_name, chan_name, plat_code, prefix = resolve_meta_source_and_channel(fb_lead)

        phone, raw_phone_note = clean_meta_phone(raw_phone)
        if not phone:
            raise ValueError(
                f"No valid 10-digit Indian mobile in phone value and it is longer than "
                f"{LEAD_PHONE_MAX} characters: {raw_phone[:200]!r}"
            )
        note = prefix + (_summary(fb_lead) or "new form submission")
        if raw_phone_note:
            note += f" · Phone as submitted: {raw_phone_note}"
            payload.setdefault('raw_phone', raw_phone_note)

        lead, created = intake.intake_lead(
            phone=phone,
            source=src_name,
            channel_name=chan_name,
            platform=plat_code,
            name=fb_lead.full_name,
            email=fb_lead.email,
            branch=branch_for(fb_lead),
            product=product_for(fb_lead),
            note=note,
            provider_event_id=fb_lead.leadgen_id,
            # When the person submitted the form (Meta's created_time is stored as
            # created_on_facebook); the 10-day duplicate rule compares against this, not push time.
            incoming_timestamp=fb_lead.created_on_facebook,
            data_payload=payload,
            facebook_lead=fb_lead,
            enquiry_occurred_at=fb_lead.created_on_facebook or fb_lead.received_at,
        )

        from leads.qualification import autofill_lead_qualification
        autofill_lead_qualification(lead, payload, source=src_name)

    except Exception as exc:  # bad / missing phone, DB problems: keep the Facebook record, show the error
        log.warning("Facebook lead %s not added to CRM: %s", fb_lead.leadgen_id, exc)
        fb_lead.crm_result = "error"
        fb_lead.crm_error = str(exc)[:255]
        fb_lead.save(update_fields=["crm_result", "crm_error"])
        return None
    fb_lead.lead = lead
    fb_lead.crm_result = "new" if created else "existing"
    fb_lead.crm_error = ""
    fb_lead.save(update_fields=["lead", "crm_result", "crm_error"])
    return lead
