from django.db import connection
from django.http import HttpResponseNotAllowed, JsonResponse
from django.views.decorators.cache import never_cache

from webcash.version import get_version


@never_cache
def health_check(request):
    """Unauthenticated health endpoint for CI/CD and uptime checks."""
    if request.method not in ('GET', 'HEAD'):
        return HttpResponseNotAllowed(['GET', 'HEAD'])

    version = get_version()
    db_ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except Exception:
        db_ok = False

    payload = {
        'status': 'ok' if db_ok else 'error',
        'version': version,
        'database': 'ok' if db_ok else 'error',
    }
    response = JsonResponse(payload, status=200 if db_ok else 503)
    response['Cache-Control'] = 'no-store'
    return response
