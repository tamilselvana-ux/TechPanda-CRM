from __future__ import annotations

"""
json_errors: views called with fetch() from a page must always answer JSON.

Without it, an exception gives Django's HTML 500 page and an expired session / missing permission
gives a 302 to the login page; fetch() follows it, gets HTML and the page shows
"Unexpected token '<' ... is not valid JSON". Put @json_errors ABOVE the permission decorator.
"""

import logging
from functools import wraps

from django.http import JsonResponse

logger = logging.getLogger('crm')


def json_errors(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        try:
            response = view_func(request, *args, **kwargs)
        except Exception:
            logger.exception("JSON endpoint %s failed", request.path)
            return JsonResponse({'success': False,
                                 'error': 'Server error while processing this request. The details are in the server log.'},
                                status=500)
        status = getattr(response, 'status_code', 200)
        ctype = response.get('Content-Type', '') if hasattr(response, 'get') else ''
        if status in (301, 302, 303, 307, 308):
            return JsonResponse({'success': False,
                                 'error': 'Your session has expired or you do not have permission for this action. '
                                          'Reload the page and sign in again.'}, status=401)
        if 'application/json' not in ctype and status >= 400:
            return JsonResponse({'success': False, 'error': f'Request failed (HTTP {status}).'}, status=status)
        return response
    return _wrapped
