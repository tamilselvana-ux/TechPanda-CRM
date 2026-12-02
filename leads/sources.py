from __future__ import annotations

"""
Lead source naming for website and TeleCRM leads.

Website form (arrives through TeleCRM as "Lead Source: iTechPanda Website | Page: ... |
Channel: SEO | Form: ..."):
  channel SEO -> "Google SEO", channel Ads -> "Google Ads",
  no channel but an Ads marker in the page/form text ("google / cpc", utm_medium=cpc, gclid=)
  -> "Google Ads", otherwise "Website" (never guessed as SEO).
  The page / form name is kept in Lead.source_detail; "{{...}}" placeholders are dropped.

TeleCRM "Lead Source" labels keep TeleCRM's wording without the variable part:
  "Whatsapp Number: 916374955931" -> ("Whatsapp Number", "916374955931")
  "Excel alllead"                 -> ("Excel import", "alllead")
  "Call Logs"                     -> ("Call Logs", "")
"""

import re
from urllib.parse import urlsplit

SOURCE_MAX = 50          # Lead.source max_length
DETAIL_MAX = 255         # Lead.source_detail max_length

GOOGLE_SEO = 'Google SEO'
GOOGLE_ADS = 'Google Ads'
WEBSITE = 'Website'
EXCEL_IMPORT = 'Excel import'
TELECRM_WEBSITE_LABEL = 'itechpanda website'

_PLACEHOLDER_RE = re.compile(r'\{\{.*?\}\}')
_EMPTY_WORDS = {'undefined', 'null', 'none', 'nan'}
_ADS_MARKERS = ('google / cpc', 'google/cpc', 'utm_medium=cpc', 'gclid=')
_ADS_CHANNELS = {'ads', 'ad', 'google ads', 'google ad', 'paid', 'cpc', 'ppc'}
_SEO_CHANNELS = {'seo', 'google seo', 'organic'}


def clean_text(value) -> str:
    """Drop unfilled {{placeholders}} and 'undefined'/'null' parts, collapse spaces, trim separators."""
    text = _PLACEHOLDER_RE.sub('', str(value or ''))
    text = re.sub(r'\s+', ' ', text).strip()
    # The website sends "undefined" when a page name is missing: "undefined | google / cpc".
    parts = [p.strip() for p in text.split('|')]
    text = ' | '.join(p for p in parts if p.lower() not in _EMPTY_WORDS)
    # "popup | google / cpc / " -> "popup | google / cpc"
    while text and text[-1] in '/|-,;':
        text = text[:-1].rstrip()
    while text and text[0] in '/|-,;':
        text = text[1:].lstrip()
    return text


def _page_label(page: str) -> str:
    """A page name as-is; a URL without its tracking query string."""
    page = clean_text(page)
    if page.lower().startswith(('http://', 'https://')):
        parts = urlsplit(page)
        return f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip('/') or page
    return page


META_ADS = 'Meta Ads'
INSTAGRAM = 'Instagram'
_IG_PAID_RE = re.compile(r'\big\s*/\s*paid\b')
_IG_SOCIAL_RE = re.compile(r'\big\s*/\s*social\b')


def website_source(channel='', page='', form='') -> tuple[str, str]:
    """
    (source, source_detail) for a website form submission.

    The website reports channel "Ads" for every paid click; the utm part of the form text says
    which network: "ig / paid" -> "Meta Ads", "ig / social" -> "Instagram" (Ads or blank channel),
    otherwise "Ads" -> "Google Ads".
    """
    ch = clean_text(channel).lower()
    text = f"{page or ''} {form or ''}".lower()
    if ch not in _SEO_CHANNELS and _IG_PAID_RE.search(text):
        source = META_ADS
    elif ch not in _SEO_CHANNELS and _IG_SOCIAL_RE.search(text):
        source = INSTAGRAM
    elif ch in _ADS_CHANNELS:
        source = GOOGLE_ADS
    elif ch in _SEO_CHANNELS:
        source = GOOGLE_SEO
    elif any(m in text for m in _ADS_MARKERS):
        source = GOOGLE_ADS
    else:
        source = WEBSITE

    parts = []
    for part in (_page_label(page), clean_text(form)):
        if part and part.lower() not in (p.lower() for p in parts):
            parts.append(part)
    return source, ' | '.join(parts)[:DETAIL_MAX]


def parse_note_fields(text) -> dict:
    """'Lead Source: X | Page: Y | Channel: Z' -> {'lead source': 'X', 'page': 'Y', 'channel': 'Z'}.

    Segments without a 'Label:' prefix are appended to the previous field, so a form value
    like 'popup | google / cpc' survives being split on '|'.
    """
    fields, last = {}, None
    for seg in str(text or '').split('|'):
        m = re.match(r'\s*([A-Za-z][A-Za-z _/()-]{0,40}?)\s*:\s*(.*)$', seg, re.S)
        if m and m.group(1).strip().lower() not in ('http', 'https'):
            last = m.group(1).strip().lower()
            fields[last] = m.group(2).strip()
        elif last is not None and seg.strip():
            fields[last] = f"{fields[last]} | {seg.strip()}"
    return fields


def telecrm_label_source(label: str) -> tuple[str, str]:
    """TeleCRM 'Lead Source' label -> (source, detail) with the variable part moved to detail."""
    label = clean_text(label)
    if not label:
        return '', ''
    m = re.match(r'^excel\b\s*(.*)$', label, re.I)
    if m:
        return EXCEL_IMPORT, m.group(1).strip()[:DETAIL_MAX]
    m = re.match(r'^([^:]{1,40}):\s*(.+)$', label)
    if m:
        return m.group(1).strip()[:SOURCE_MAX], m.group(2).strip()[:DETAIL_MAX]
    return label[:SOURCE_MAX], ''


def telecrm_note_source(text) -> tuple[str, str] | None:
    """(source, detail) from a TeleCRM capture note with 'Lead Source: ...', else None."""
    fields = parse_note_fields(text)
    label = fields.get('lead source')
    if not label:
        return None
    if clean_text(label).lower() == TELECRM_WEBSITE_LABEL:
        return website_source(fields.get('channel', ''), fields.get('page', ''), fields.get('form', ''))
    return telecrm_label_source(label)


# ------------------------------------------------------------------ Google Sheet website rows

# Sheet columns that hold the website form / page name (compared after normalising case,
# spaces, '_' and '-'). The channel column is read by the sync as before ('Channel', 'Source'...).
SHEET_FORM_HEADERS = (
    'form/page', 'form / page', 'form page', 'page/form', 'form', 'page', 'form name', 'page name',
    'landing page', 'website form', 'web form',
)


def _norm_header(h) -> str:
    return re.sub(r'[\s_\-]+', ' ', str(h or '').strip().lower())


def sheet_form_value(row: dict) -> str:
    """
    The form / page cell of a sheet row ('' if none). The website sheet calls this column
    "Source" next to a "Channel" column; "Source" is only read as form / page when the row
    also has a "Channel" header, so other sheets' "Source" columns are not mistaken for it.
    """
    if not isinstance(row, dict):
        return ''
    norm = {_norm_header(k): v for k, v in row.items() if k is not None}
    for header in SHEET_FORM_HEADERS:
        v = norm.get(_norm_header(header))
        if v is not None and str(v).strip():
            return str(v).strip()
    if 'channel' in norm and norm.get('source') is not None:
        return str(norm.get('source')).strip()
    return ''


def sheet_channel_value(row: dict, fallback: str = '') -> str:
    """The row's "Channel" cell when the sheet has a Channel column (even if blank), else fallback."""
    if isinstance(row, dict):
        for k, v in row.items():
            if k is not None and _norm_header(k) == 'channel':
                return str(v or '').strip()
    return str(fallback or '').strip()


GOOGLE_CALL = 'Google Call'
SHEET_SOURCE = 'Google Sheets'
# Sources with their own Channel (Master Setup -> Channels) and their own allocation tab.
GOOGLE_SOURCES = (GOOGLE_SEO, GOOGLE_ADS, GOOGLE_CALL)
# Channel names tried, in order, for a source whose channel is named differently.
_SOURCE_CHANNEL_NAMES = {META_ADS: (META_ADS, 'Meta', 'Facebook')}
# Sources whose channel is created when missing (a website row must never fall back to another channel).
_CREATE_CHANNEL_FOR = set(GOOGLE_SOURCES) | {WEBSITE, INSTAGRAM}


def sheet_row_source_channel(row_channel='', other_channel='', website=None, default_channel_name=''):
    """
    (source, source_detail, channel name, how) for a Google Sheet row. The row's own Channel column
    wins; the connection's default channel is used only when the row says nothing.

    row_channel   the sheet's "Channel" cell (website sheets)
    other_channel any other channel-like cell ("Lead Source" / "Source" / "Platform"), for other sheets
    website       sheet_website_source(...) result, or None for a non-website row
    how           'row'     channel = the source's channel (SEO -> Google SEO, Ads -> Google Ads, ig rules)
                  'lookup'  channel = the Channel named like other_channel (as before), else the default
                  'default' channel = the connection default
    """
    ch = clean_text(row_channel)
    default = clean_text(default_channel_name)
    if website:
        source, detail = website
        # The row itself says what it is: a Channel value, or an Ads / Instagram marker in the form text.
        if ch or source != WEBSITE:
            return source, detail, source, 'row'
        # Blank row on a Google SEO / Google Ads connection: the connection's channel names the source too.
        if default in GOOGLE_SOURCES:
            return default, detail, default, 'default'
        return source, detail, default, 'default'
    other = clean_text(other_channel) or ch
    if other:
        return SHEET_SOURCE, '', other, 'lookup'
    return SHEET_SOURCE, '', default, 'default'


def channel_for_source(source, create=True):
    """
    The Channel row for a lead source (Google SEO -> 'Google SEO', Meta Ads -> 'Meta' ...), or None.
    create=False never adds a channel (dry runs).
    """
    from lead_channels.models import Channel
    source = clean_text(source)
    if not source:
        return None
    for name in _SOURCE_CHANNEL_NAMES.get(source, (source,)):
        found = Channel.objects.filter(name__iexact=name).first()
        if found:
            return found
    if create and source in _CREATE_CHANNEL_FOR:
        return Channel.objects.get_or_create(name=source, defaults={'status': 'Active'})[0]
    return None


def lookup_channel(name):
    """Channel for a free-text sheet value: exact name first, then 'contains' (the old lookup)."""
    from lead_channels.models import Channel
    name = clean_text(name)
    if not name:
        return None
    return (Channel.objects.filter(name__iexact=name).first()
            or Channel.objects.filter(name__icontains=name).first())


# ------------------------------------------------------------------ first source stays
# A lead keeps the source of the channel it came from first (Meta Ads, Facebook, Instagram, WhatsApp,
# Google Call, TeleCRM labels, Walk-in, Manual ...). Clean-up / relabel commands may only change a source
# the sheet / website set itself, or a blank / generic one.
_GENERIC_SOURCES = {'', 'website', 'google sheets', 'google sheet'}
_WEBSITE_SET_SOURCES = {GOOGLE_SEO.lower(), GOOGLE_ADS.lower()}


def source_may_be_relabelled(source, connection_names=()) -> bool:
    """True for a blank / generic source ("Website", "Google Sheets", a sheet connection's name) or one the
    sheet / website rule set (Google SEO / Google Ads); False for a first source from another channel."""
    s = clean_text(source).lower()
    if s in _GENERIC_SOURCES or s in _WEBSITE_SET_SOURCES:
        return True
    return s in {clean_text(n).lower() for n in connection_names if clean_text(n)}


def sheet_connection_names() -> list:
    from leads.models import GoogleSheetConnection
    return list(GoogleSheetConnection.objects.values_list('name', flat=True))


def is_website_channel(channel) -> bool:
    return clean_text(channel).lower() in (_ADS_CHANNELS | _SEO_CHANNELS)


def has_ads_marker(text) -> bool:
    low = str(text or '').lower()
    return any(m in low for m in _ADS_MARKERS)


def sheet_website_source(channel='', form='', sheet_name='') -> tuple[str, str] | None:
    """
    (source, detail) for a website lead row from a Google Sheet, or None when the row is not a
    website row (other sheets keep source "Google Sheets").
    A row is a website row when its channel is Ads / SEO, its form/page text has an Ads marker,
    it has a form/page value, or the sheet / connection name mentions "website".
    """
    if not (is_website_channel(channel) or has_ads_marker(form) or clean_text(form)
            or 'website' in str(sheet_name or '').lower()):
        return None
    return website_source(channel=channel, page='', form=form)


# ------------------------------------------------------------------ sheet phone check (report only)

_INDIAN_MOBILE_10 = re.compile(r'^[6-9]\d{9}$')


def classify_stored_phone(phone) -> tuple[str, str]:
    """
    ('india', digits) for a 10-digit / +91 number, ('float_artifact', 10 digits) for a number a
    Google Sheet number cell turned into +<10 digits>0 ("7339123649.0" -> "+73391236490"),
    ('foreign', phone) for any other +country number, ('other', phone) otherwise.
    """
    p = str(phone or '').strip()
    digits = re.sub(r'\D', '', p)
    if _INDIAN_MOBILE_10.match(digits) or (digits.startswith('91') and _INDIAN_MOBILE_10.match(digits[2:])):
        return 'india', digits[-10:]
    if p.startswith('+'):
        if len(digits) == 11 and digits.endswith('0') and _INDIAN_MOBILE_10.match(digits[:10]):
            return 'float_artifact', digits[:10]
        return 'foreign', p
    return 'other', p
