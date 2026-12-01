from __future__ import annotations

import re

"""
Constants and centralized configurations for DigiPanda CRM.
"""

DIGIPANDA_INVOICE_CONFIG = {
    'company_name': 'DigiPanda',
    'company_legal_name': 'DigiPanda Software Training Private Limited',
    'address_lines': [
        '2nd Floor, No 15, Sy No 33,34A,35, Celestial Complex',
        'South Usman Road, T Nagar, Chennai, Tamil Nadu, 600017'
    ],
    'address_single_line': '2nd Floor, No 15, Sy No 33,34A,35, Celestial Complex, South Usman Road, T Nagar, Chennai, Tamil Nadu, 600017',
    'mobile': '9884678282',
    'gstin': '33EECPS1311N1ZJ',
        'email': 'admin@digipandaacademy.com',
    'website': 'www.digipandaacademy.com',
    'default_place_of_supply': 'Tamil Nadu',
    'bank_details': {
        'name': 'DigiPanda Software Training Private Limited',
        'ifsc': 'HDFC0000141',
        'account_number': '50200115357040',
        'bank_name': 'HDFC Bank, CHENNAI - R A PURAM',
    },
    'terms_and_conditions': [
        'Enrollment and Fees: Fees once paid for the training program are non-refundable and non-transferable under any circumstances.',
        'Course Access: Access to course materials, online platforms, and software licenses is granted for the duration of the course only and may not be shared with others.'
    ],
    'signatory_label': 'AUTHORISED SIGNATORY FOR DigiPanda'
}

# Backward compatibility alias
TECHPANDA_INVOICE_CONFIG = DIGIPANDA_INVOICE_CONFIG

# Canonical branch directory from official TechPanda Branches Master
TECHPANDA_BRANCH_ADDRESSES = {
    't_nagar': {
        'name': 'T. Nagar (Main Branch)',
        'aliases': ['t nagar', 't. nagar', 't.nagar', 't-nagar', 'main branch', 'corporate hq', 'central'],
        'address_lines': [
            'Celestial Centre, 2nd Floor, 33 S Usman Road (Near T. Nagar Bus Depot)',
            'T. Nagar, Chennai, Tamil Nadu 600017'
        ],
        'full_address': 'Celestial Centre, 2nd Floor, 33 S Usman Road (Near T. Nagar Bus Depot), T. Nagar, Chennai, Tamil Nadu 600017.',
        'city': 'Chennai',
        'pincode': '600017',
        'phone': '9884678282',
    },
    'velachery': {
        'name': 'Velachery',
        'aliases': ['velachery', 'velachary'],
        'address_lines': [
            'AGS Tower, 3rd Floor, Door No. 35A, Plot No. 74-75, Ganapathy Nagar 1st Street',
            '100 Feet Bypass Road, Velachery, Chennai, Tamil Nadu 600042'
        ],
        'full_address': 'AGS Tower, 3rd Floor, Door No. 35A, Plot No. 74-75, Ganapathy Nagar 1st Street, 100 Feet Bypass Road, Velachery, Chennai, Tamil Nadu 600042.',
        'city': 'Chennai',
        'pincode': '600042',
        'phone': '9884678383',
    },
    'anna_nagar': {
        'name': 'Anna Nagar',
        'aliases': ['anna nagar', 'annanagar', 'anna-nagar'],
        'address_lines': [
            '2nd Floor, 78/6, 3rd Avenue, M Block',
            'Anna Nagar East, Chennai, Tamil Nadu 600102'
        ],
        'full_address': '2nd Floor, 78/6, 3rd Avenue, M Block, Anna Nagar East, Chennai, Tamil Nadu 600102',
        'city': 'Chennai',
        'pincode': '600102',
        'phone': '7449111156',
    },
    'tambaram': {
        'name': 'Tambaram',
        'aliases': ['tambaram', 'kadaperi'],
        'address_lines': [
            '18/514, Naru Nagar Main Road, Kadaperi',
            'GST Road, Tambaram, Chennai, Tamil Nadu 600045'
        ],
        'full_address': '18/514, Naru Nagar Main Road, Kadaperi, GST Road, Tambaram, Chennai, Tamil Nadu 600045',
        'city': 'Chennai',
        'pincode': '600045',
        'phone': '9600051868',
    },
    'coimbatore': {
        'name': 'Coimbatore',
        'aliases': ['coimbatore', 'kovai', 'gandhipuram'],
        'address_lines': [
            '2nd Floor, 511, Dr Nanjappa Rd, behind HP Petrol Station',
            'Gopalapuram, Gandhipuram, Coimbatore, Tamil Nadu 641018'
        ],
        'full_address': '2nd Floor, 511, Dr Nanjappa Rd, behind HP Petrol Station, Gopalapuram, Gandhipuram, Coimbatore, Tamil Nadu 641018',
        'city': 'Coimbatore',
        'pincode': '641018',
        'phone': '9884678282',
    },
    'sholinganallur': {
        'name': 'Sholinganallur (OMR)',
        'aliases': ['sholinganallur', 'omr', 'sholinganallur (omr)'],
        'address_lines': [
            'Rajiv Gandhi Salai, Pallikoodam Theru',
            'New Kumaran Nagar, Sholinganallur, Chennai, Tamil Nadu 600119'
        ],
        'full_address': 'Rajiv Gandhi Salai, Pallikoodam Theru, New Kumaran Nagar, Sholinganallur, Chennai, Tamil Nadu 600119',
        'city': 'Chennai',
        'pincode': '600119',
        'phone': '7825000067',
    },
    'porur': {
        'name': 'Porur',
        'aliases': ['porur', 'mount poonamallee'],
        'address_lines': [
            'Ground Floor, Door No. 208 & 209, Mount Poonamallee Road',
            'Theru Veedhi Amman Koil Streets, Porur, Chennai, Tamil Nadu 600116'
        ],
        'full_address': 'Ground Floor, Door No. 208 & 209, Mount Poonamallee Road, Theru Veedhi Amman Koil Streets, Porur, Chennai, Tamil Nadu 600116',
        'city': 'Chennai',
        'pincode': '600116',
        'phone': '7449111162',
    },
    'kochi': {
        'name': 'Kochi',
        'aliases': ['kochi', 'cochin', 'ernakulam'],
        'address_lines': [
            'Techpanda Learning Center, MG Road',
            'Kochi, Kerala 682016'
        ],
        'full_address': 'Techpanda Learning Center, MG Road, Kochi, Kerala 682016',
        'city': 'Kochi',
        'pincode': '682016',
        'phone': '7994500126',
    },
}

# =====================================================================
# CANONICAL GOOGLE CALL RECEIVING NUMBERS DIRECTORY
# =====================================================================

GOOGLE_CALL_BRANCH_NUMBERS = {
    't_nagar': {
        'branch_name': 'T. Nagar',
        'aliases': ['t nagar', 't. nagar', 't.nagar', 't-nagar', 'main branch'],
        'numbers': ['+91 98846 78282', '+91 89258 75467'],
        'clean_numbers': ['9884678282', '8925875467'],
        'primary_number': '+91 98846 78282',
        'secondary_number': '+91 89258 75467',
        'display_all': '+91 98846 78282 / +91 89258 75467',
    },
    'velachery': {
        'branch_name': 'Velachery',
        'aliases': ['velachery', 'velachary'],
        'numbers': ['+91 98846 78383', '+91 89259 76439'],
        'clean_numbers': ['9884678383', '8925976439'],
        'primary_number': '+91 98846 78383',
        'secondary_number': '+91 89259 76439',
        'display_all': '+91 98846 78383 / +91 89259 76439',
    },
    'sholinganallur': {
        'branch_name': 'Sholinganallur',
        'aliases': ['sholinganallur', 'omr', 'sholinganallur (omr)'],
        'numbers': ['+91 78250 00067'],
        'clean_numbers': ['7825000067'],
        'primary_number': '+91 78250 00067',
        'secondary_number': '',
        'display_all': '+91 78250 00067',
    },
    'tambaram': {
        'branch_name': 'Tambaram',
        'aliases': ['tambaram', 'kadaperi'],
        'numbers': ['+91 96000 51868'],
        'clean_numbers': ['9600051868'],
        'primary_number': '+91 96000 51868',
        'secondary_number': '',
        'display_all': '+91 96000 51868',
    },
    'anna_nagar': {
        'branch_name': 'Anna Nagar',
        'aliases': ['anna nagar', 'annanagar', 'anna-nagar'],
        'numbers': ['+91 74491 11156'],
        'clean_numbers': ['7449111156'],
        'primary_number': '+91 74491 11156',
        'secondary_number': '',
        'display_all': '+91 74491 11156',
    },
    'porur': {
        'branch_name': 'Porur',
        'aliases': ['porur', 'mount poonamallee'],
        'numbers': ['+91 74491 11162'],
        'clean_numbers': ['7449111162'],
        'primary_number': '+91 74491 11162',
        'secondary_number': '',
        'display_all': '+91 74491 11162',
    },
    'kochi': {
        'branch_name': 'Kochi',
        'aliases': ['kochi', 'cochin', 'ernakulam'],
        'numbers': ['+91 79945 00126'],
        'clean_numbers': ['7994500126'],
        'primary_number': '+91 79945 00126',
        'secondary_number': '',
        'display_all': '+91 79945 00126',
    },
}

# Reverse lookup map: clean 10-digit number -> branch dict & formatted number
ALL_GOOGLE_CALL_NUMBERS_MAP = {}
for _bkey, _bdata in GOOGLE_CALL_BRANCH_NUMBERS.items():
    for _idx, _clean in enumerate(_bdata['clean_numbers']):
        _formatted = _bdata['numbers'][_idx]
        ALL_GOOGLE_CALL_NUMBERS_MAP[_clean] = {
            'branch_key': _bkey,
            'branch_name': _bdata['branch_name'],
            'formatted': _formatted,
            'is_primary': (_idx == 0),
            'display_all': _bdata['display_all'],
        }

def clean_google_phone_digits(raw: str) -> str:
    """Extracts the last 10 digits from any raw phone string."""
    if not raw:
        return ''
    digits = re.sub(r'\D', '', str(raw))
    if len(digits) >= 10:
        return digits[-10:]
    return digits

def get_google_call_info_by_number(raw_number: str) -> dict | None:
    """Returns directory details if raw_number matches any canonical Google Call number."""
    digits = clean_google_phone_digits(raw_number)
    return ALL_GOOGLE_CALL_NUMBERS_MAP.get(digits)

def is_google_call_number(raw_number: str) -> bool:
    """Returns True if raw_number is in the canonical Google Call directory."""
    return get_google_call_info_by_number(raw_number) is not None

def format_google_call_number(raw_number: str) -> str:
    """Returns standardized formatted Google Call number (e.g. +91 98846 78282)."""
    info = get_google_call_info_by_number(raw_number)
    if info:
        return info['formatted']
    return str(raw_number).strip()

def get_google_call_numbers_for_branch(branch_name_or_obj, sim_account_id=None) -> str:
    """
    Returns the designated Google Call number for a branch.
    If sim_account_id is '2' and the branch has a secondary number, returns the secondary.
    Otherwise returns the primary number, or display_all.
    """
    if not branch_name_or_obj:
        return ''
    raw_name = str(getattr(branch_name_or_obj, 'name', branch_name_or_obj) or '').strip().lower()
    for _bkey, _bdata in GOOGLE_CALL_BRANCH_NUMBERS.items():
        if raw_name == _bkey or any(alias in raw_name for alias in _bdata['aliases']):
            if str(sim_account_id).strip() == '2' and _bdata.get('secondary_number'):
                return _bdata['secondary_number']
            return _bdata['primary_number']
    return ''

def resolve_branch_for_google_number(raw_number):
    """Returns the CRM Branch that owns a Google Call number, or None."""
    info = get_google_call_info_by_number(raw_number)
    if not info:
        return None
    from branches.models import Branch
    bdata = GOOGLE_CALL_BRANCH_NUMBERS[info['branch_key']]
    branches = list(Branch.objects.all().order_by('id'))
    names = [bdata['branch_name']] + list(bdata['aliases'])
    for b in branches:  # exact name first
        if b.name.strip().lower() in [n.lower() for n in names]:
            return b
    for b in branches:  # then contains, e.g. "Velachery Branch"
        low = b.name.strip().lower()
        if any(n.lower() in low for n in names if len(n) > 3):
            return b
    return None

def get_google_call_display_for_branch(branch_name_or_obj) -> str:
    """Returns full display string of all Google Call numbers for a branch."""
    if not branch_name_or_obj:
        return ''
    raw_name = str(getattr(branch_name_or_obj, 'name', branch_name_or_obj) or '').strip().lower()
    for _bkey, _bdata in GOOGLE_CALL_BRANCH_NUMBERS.items():
        if raw_name == _bkey or any(alias in raw_name for alias in _bdata['aliases']):
            return _bdata['display_all']
    return ''


def resolve_branch_address(branch):
    """
    Returns a dict with:
      - branch_name: formatted branch name
      - address_lines: list of 2 formatted lines
      - full_address: complete single-line address
      - phone: contact phone number
    Checks database branch.address first; if blank or missing, matches against canonical addresses.
    Falls back gracefully to T. Nagar (Main Branch).
    """
    default_branch_info = TECHPANDA_BRANCH_ADDRESSES['t_nagar']

    if not branch:
        return {
            'branch_name': default_branch_info['name'],
            'address_lines': list(default_branch_info['address_lines']),
            'full_address': default_branch_info['full_address'],
            'phone': default_branch_info['phone'],
        }

    raw_name = (branch.name or '').strip().lower()

    # Match by key or alias
    matched_canonical = None
    for key, data in TECHPANDA_BRANCH_ADDRESSES.items():
        if raw_name == key or any(alias in raw_name for alias in data['aliases']):
            matched_canonical = data
            break

    # If database branch already has an address entered
    db_address = (getattr(branch, 'address', '') or '').strip()
    if db_address:
        # Split into lines if comma or newline separated
        if '\n' in db_address:
            lines = [l.strip() for l in db_address.split('\n') if l.strip()]
        elif ',' in db_address:
            parts = [p.strip() for p in db_address.split(',') if p.strip()]
            if len(parts) >= 4:
                half = len(parts) // 2
                lines = [', '.join(parts[:half]), ', '.join(parts[half:])]
            else:
                lines = [db_address]
        else:
            lines = [db_address]

        return {
            'branch_name': branch.name,
            'address_lines': lines,
            'full_address': db_address,
            'phone': branch.phone or (matched_canonical['phone'] if matched_canonical else default_branch_info['phone']),
        }

    # Use matched canonical if DB address was blank
    if matched_canonical:
        return {
            'branch_name': branch.name or matched_canonical['name'],
            'address_lines': list(matched_canonical['address_lines']),
            'full_address': matched_canonical['full_address'],
            'phone': branch.phone or matched_canonical['phone'],
        }

    # Fallback default
    return {
        'branch_name': branch.name or default_branch_info['name'],
        'address_lines': list(default_branch_info['address_lines']),
        'full_address': default_branch_info['full_address'],
        'phone': branch.phone or default_branch_info['phone'],
    }

