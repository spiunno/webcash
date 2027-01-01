from decimal import Decimal, InvalidOperation
import time

from django.utils.http import url_has_allowed_host_and_scheme

from ledger.models import ImportJob

_MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB


def _safe_redirect_url(request, candidate, fallback='dashboard'):
    """Return candidate if it is a safe local/same-host URL, else fallback."""
    url = (candidate or '').strip()
    if url and url_has_allowed_host_and_scheme(
        url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return url
    return fallback


def _parse_finite_decimal(raw_str):
    """Parse a user-supplied decimal string and reject NaN/Infinity."""
    try:
        val = Decimal(raw_str.replace(',', '.'))
    except (InvalidOperation, ValueError, AttributeError):
        raise ValueError('Invalid decimal')
    if not val.is_finite():
        raise ValueError('Non-finite decimal')
    return val


def _make_throttled_progress_cb(job_id, min_interval=0.25, min_step=50):
    """Return a progress callback that throttles ImportJob UPDATE queries."""
    last_phase = None
    last_current = -1
    last_ts = 0.0

    def progress_cb(phase, current, total):
        nonlocal last_phase, last_current, last_ts
        now = time.monotonic()
        phase_changed = (phase != last_phase)
        at_boundary = (current == 0 or (total > 0 and current >= total))
        step_reached = (current - last_current) >= min_step
        time_reached = (now - last_ts) >= min_interval
        if phase_changed or at_boundary or step_reached or time_reached:
            ImportJob.objects.filter(pk=job_id).update(
                phase=phase, progress=current, total=total
            )
            last_phase = phase
            last_current = current
            last_ts = now

    return progress_cb
