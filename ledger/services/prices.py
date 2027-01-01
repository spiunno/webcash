from bisect import bisect_right
from collections import defaultdict
from datetime import date as date_type, timedelta
from decimal import Decimal
import json
import urllib.parse
import urllib.request

from django.db.models import F

from ledger.models import CURRENCIES, Price, Split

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

    When ``include_implied=True`` (the default) and no explicit ``Price`` row
    exists for a commodity on or before ``on_date``, lazily falls back to the
    most recent implied unit price (``value_num / quantity_num``) derived from
    cross-commodity transaction splits (e.g. stock, bond, or ETF purchases).
    """

    def __init__(self, max_date=None, include_implied=True):
        self._max_date = max_date
        self._include_implied = include_implied
        self._implied_loaded = False
        self._implied_dates = defaultdict(list)
        self._implied_values = defaultdict(list)
        self._implied_currencies_for = defaultdict(set)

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

    def _load_implied(self):
        if self._implied_loaded:
            return
        self._implied_loaded = True
        qs = (
            Split.objects
            .filter(quantity_num__isnull=False)
            .exclude(quantity_num=0)
            .exclude(value_num=0)
            .exclude(account__commodity_mnemonic=F('transaction__currency'))
        )
        if self._max_date is not None:
            qs = qs.filter(transaction__post_date__lte=self._max_date)
        qs = qs.order_by('transaction__post_date', 'pk').values_list(
            'account__commodity_mnemonic',
            'transaction__currency',
            'transaction__post_date',
            'value_num',
            'quantity_num',
        )
        for commodity, txn_ccy, dt, val_num, qty_num in qs:
            unit_price = val_num / qty_num
            if unit_price <= 0:
                continue
            key = (commodity, txn_ccy)
            self._implied_dates[key].append(dt)
            self._implied_values[key].append(unit_price)
            self._implied_currencies_for[commodity].add(txn_ccy)

    @staticmethod
    def _latest_in(dates_map, values_map, commodity, currency, on_date):
        dates = dates_map.get((commodity, currency))
        if not dates:
            return None
        idx = bisect_right(dates, on_date) - 1
        if idx < 0:
            return None
        return values_map[(commodity, currency)][idx]

    def _get_explicit(self, commodity_mnemonic, target_currency, d):
        direct = self._latest_in(self._dates, self._values, commodity_mnemonic, target_currency, d)
        if direct is not None:
            return direct
        inv = self._latest_in(self._dates, self._values, target_currency, commodity_mnemonic, d)
        if inv:
            return Decimal('1') / inv
        return None

    def get(self, commodity_mnemonic, target_currency, on_date=None):
        if commodity_mnemonic == target_currency:
            return Decimal('1')
        d = on_date or date_type.today()

        # 1. Explicit Price table (direct, then inverse) always wins
        explicit = self._get_explicit(commodity_mnemonic, target_currency, d)
        if explicit is not None:
            return explicit

        if not self._include_implied:
            return None

        # 2. Lazily load implied unit prices from cross-commodity splits (1 query max)
        self._load_implied()

        # 2a. Direct implied split price (e.g. ENEL.MI bought in EUR)
        direct_imp = self._latest_in(
            self._implied_dates, self._implied_values, commodity_mnemonic, target_currency, d
        )
        if direct_imp is not None:
            return direct_imp

        # 2b. Inverse implied split price
        inv_imp = self._latest_in(
            self._implied_dates, self._implied_values, target_currency, commodity_mnemonic, d
        )
        if inv_imp:
            return Decimal('1') / inv_imp

        # 2c. One-hop bridge via an explicit FX rate (e.g. ETF bought in USD -> EUR)
        for bridge_ccy in self._implied_currencies_for.get(commodity_mnemonic, ()):
            if bridge_ccy == target_currency:
                continue
            imp_rate = self._latest_in(
                self._implied_dates, self._implied_values, commodity_mnemonic, bridge_ccy, d
            )
            if imp_rate is None:
                continue
            fx_rate = self._get_explicit(bridge_ccy, target_currency, d)
            if fx_rate is not None:
                return imp_rate * fx_rate

        return None
