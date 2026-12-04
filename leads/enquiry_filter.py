from __future__ import annotations

"""
All Leads date + source filters against the enquiry log (LeadEnquiry).

match = 'any' (default): a lead is listed when ONE of its enquiries is inside the date range AND of the chosen
source (the same enquiry row: id IN the lead ids of enquiries matching both), so a lead first seen on Facebook who sent a WhatsApp enquiry on 02/12
is found by "WhatsApp + 02/12". The lead appears once (IN, no join) and counts are distinct leads.
A lead without any enquiry row (data gap) falls back to its own created_at + first source.
match = 'first': the old behaviour - the lead's own created_at and first source.
The lead's main source (Lead.source = first source) is never changed.
"""

from datetime import datetime, time

from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

MATCH_ANY, MATCH_FIRST = 'any', 'first'


def match_mode(value) -> str:
    return MATCH_FIRST if str(value or '').strip().lower() == MATCH_FIRST else MATCH_ANY


def date_bounds(date_from, date_to):
    """'YYYY-MM-DD' strings -> (aware start of day | None, aware end of day | None); bad values ignored."""
    def parse(value):
        try:
            return datetime.strptime(str(value).strip(), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return None
    d_from, d_to = parse(date_from), parse(date_to)
    start = timezone.make_aware(datetime.combine(d_from, time.min)) if d_from else None
    end = timezone.make_aware(datetime.combine(d_to, time.max)) if d_to else None
    return start, end


def lead_source_q(value) -> Q:
    """First-source filter on the lead itself (unchanged behaviour; channel only for leads without a source)."""
    return Q(source__icontains=value) | (Q(source='') & Q(channel__name__icontains=value))


def matching_labels(source) -> list:
    """Enquiry labels containing the chosen source ("Meta" -> Meta, Meta Ads). Read from the label index, so the
    enquiry filter below can match exact labels (index range scans) instead of LIKE '%..%' on every row."""
    from .models_enquiry import LeadEnquiry
    return list(LeadEnquiry.objects.filter(source_label__icontains=source).order_by()
                .values_list('source_label', flat=True).distinct())


def enquiry_q(start=None, end=None, source='') -> Q:
    q = Q()
    if start:
        q &= Q(occurred_at__gte=start)
    if end:
        q &= Q(occurred_at__lte=end)
    if source:
        q &= Q(source_label__in=matching_labels(source))
    return q


NO_ENQUIRY_CACHE_KEY = 'leads:any_lead_without_enquiry'


def any_lead_without_enquiry() -> bool:
    """Whether some live lead has no enquiry row (cached 10 minutes; normally False - every intake logs one)."""
    from django.core.cache import cache
    from .models import Lead
    from .models_enquiry import LeadEnquiry
    found = cache.get(NO_ENQUIRY_CACHE_KEY)
    if found is None:
        found = Lead.objects.filter(~Exists(LeadEnquiry.objects.filter(lead_id=OuterRef('pk')))).exists()
        cache.set(NO_ENQUIRY_CACHE_KEY, found, 600)
    return found


def filter_leads(qs, date_from='', date_to='', source='', mode=MATCH_ANY):
    """Apply the date + source filters to a Lead queryset."""
    from .models_enquiry import LeadEnquiry
    start, end = date_bounds(date_from, date_to)
    source = str(source or '').strip()
    if mode == MATCH_FIRST:
        if source:
            qs = qs.filter(lead_source_q(source))
        if start:
            qs = qs.filter(created_at__gte=start)
        if end:
            qs = qs.filter(created_at__lte=end)
        return qs
    if not (start or end or source):
        return qs
    # id IN (lead ids of the matching enquiries): one index range scan, then the lead primary key.
    matched = Q(id__in=LeadEnquiry.objects.filter(enquiry_q(start, end, source)).values('lead_id'))
    if not any_lead_without_enquiry():
        return qs.filter(matched)
    # A lead with no enquiry row at all (data gap) is matched on its own created_at + first source instead.
    own = Q()
    if source:
        own &= lead_source_q(source)
    if start:
        own &= Q(created_at__gte=start)
    if end:
        own &= Q(created_at__lte=end)
    no_enquiries = ~Exists(LeadEnquiry.objects.filter(lead_id=OuterRef('pk')))
    return qs.filter(matched | (Q(no_enquiries) & own))


def enquiry_info(leads, date_from='', date_to='', source='', mode=MATCH_ANY) -> dict:
    """
    {lead_id: {'label', 'at', 'times'}} for the leads shown: the latest enquiry matching the filters (any
    enquiry when no date / source filter, or in 'first' mode) and how many enquiries the lead has.
    Two queries for the whole page.
    """
    from .models_enquiry import LeadEnquiry
    ids = [l.pk for l in leads]
    if not ids:
        return {}
    times = dict(LeadEnquiry.objects.filter(lead_id__in=ids).order_by().values('lead_id')
                 .annotate(n=Count('id')).values_list('lead_id', 'n'))
    start, end = date_bounds(date_from, date_to)
    q = enquiry_q(start, end, str(source or '').strip()) if mode == MATCH_ANY else Q()
    info = {pk: {'label': '', 'at': None, 'times': times.get(pk, 0)} for pk in ids}
    seen = set()
    for lead_id, label, code, at in (LeadEnquiry.objects.filter(lead_id__in=ids).filter(q)
                                     .order_by('lead_id', '-occurred_at', '-id')
                                     .values_list('lead_id', 'source_label', 'source', 'occurred_at')):
        if lead_id in seen:
            continue
        seen.add(lead_id)
        info[lead_id].update(label=label or code, at=at)
    return info
