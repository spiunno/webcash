from bisect import bisect_right
from collections import defaultdict
from datetime import date as date_type, timedelta
from decimal import Decimal
import json
import urllib.parse
import urllib.request

from ledger.models import CURRENCIES, Price

VALID_CURRENCY_CODES = {code for code, _ in CURRENCIES}
MIN_PRICE_DAYS = 1
MAX_PRICE_DAYS = 3650


def validate_price_params(base, days):
    """Validate and normalize (base_currency, days) for Frankfurter price sync."""
    normalized_base = (base or 'EUR').strip().upper()
    if normalized_base not in VALID_CURRENCY_CODES:
        raise ValueError(f'Invalid base currency: {normalized_base}')

    try:
        parsed_days = int(days)
    except (TypeError, ValueError):
        raise ValueError('Invalid days value')

    if parsed_days < MIN_PRICE_DAYS or parsed_days > MAX_PRICE_DAYS:
        raise ValueError(f'days must be between {MIN_PRICE_DAYS} and {MAX_PRICE_DAYS}')

    return normalized_base, parsed_days


def fetch_and_store_frankfurter_rates(base, days, timeout=30):
    """Download historical FX rates from api.frankfurter.app and upsert Price rows."""
    end_date = date_type.today()
    start_date = end_date - timedelta(days=days)
    query = urllib.parse.urlencode({'from': base})
    url = f'https://api.frankfurter.app/{start_date}..{end_date}?{query}'

    req = urllib.request.Request(url, headers={'User-Agent': 'WebCash/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())

    rates_by_date = data.get('rates', {})
    created = 0
    updated = 0
    for date_str, rates in rates_by_date.items():
        for currency, value in rates.items():
            _, is_new = Price.objects.update_or_create(
                commodity_mnemonic=base,
                currency=currency,
                date=date_str,
                defaults={
                    'value_num': Decimal(str(value)),
                    'source': 'automatic',
                    'commodity_namespace': 'CURRENCY',
                },
            )
            if is_new:
                created += 1
            else:
                updated += 1

    return {
        'start_date': start_date,
        'end_date': end_date,
        'created': created,
        'updated': updated,
        'dates': len(rates_by_date),
    }


class PriceLookupCache:
    """In-memory historical price index preloaded with a single DB query.

    Matches ``ledger.models.get_price()`` semantics (direct lookup on or before
    ``on_date``, falling back to inverse ``1 / rate``), without per-point queries.
    """

    def __init__(self, max_date=None):
        qs = Price.objects.all()
        if max_date is not None:
            qs = qs.filter(date__lte=max_date)
        qs = qs.order_by('date').values_list(
            'commodity_mnemonic', 'currency', 'date', 'value_num'
        )
        self._dates = defaultdict(list)
        self._values = defaultdict(list)
        for commodity, currency, dt, val in qs:
            key = (commodity, currency)
            self._dates[key].append(dt)
            self._values[key].append(val)

    def _latest_on_or_before(self, commodity, currency, on_date):
        dates = self._dates.get((commodity, currency))
        if not dates:
            return None
        idx = bisect_right(dates, on_date) - 1
        if idx < 0:
            return None
        return self._values[(commodity, currency)][idx]

    def get(self, commodity_mnemonic, target_currency, on_date=None):
        if commodity_mnemonic == target_currency:
            return Decimal('1')
        d = on_date or date_type.today()
        direct = self._latest_on_or_before(commodity_mnemonic, target_currency, d)
        if direct is not None:
            return direct
        inv = self._latest_on_or_before(target_currency, commodity_mnemonic, d)
        if inv:
            return Decimal('1') / inv
        return None
