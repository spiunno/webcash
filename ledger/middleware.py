from django.db.utils import OperationalError, ProgrammingError
from django.shortcuts import render

from ledger.models import SystemSettings


class MaintenanceModeMiddleware:
    """Block non-staff access with HTTP 503 when SystemSettings.maintenance_mode is enabled."""

    _EXEMPT_PREFIXES = ('/login/', '/logout/', '/admin/', '/static/')
    _EXEMPT_EXACT = ('/health', '/health/')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info or request.path
        if path in self._EXEMPT_EXACT or any(path.startswith(prefix) for prefix in self._EXEMPT_PREFIXES):
            return self.get_response(request)

        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and user.is_staff:
            return self.get_response(request)

        try:
            maintenance = SystemSettings.objects.filter(pk=1).values_list(
                'maintenance_mode', flat=True
            ).first()
        except (OperationalError, ProgrammingError):
            maintenance = False

        if maintenance:
            return render(request, 'ledger/maintenance.html', status=503)

        return self.get_response(request)
