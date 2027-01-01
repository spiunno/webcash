from datetime import date as date_type
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Max, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from ledger.models import CURRENCIES, Account, Price, Split, SystemSettings, get_price
from ledger.services.prices import (
    PriceLookupCache,
    VALID_CURRENCY_CODES,
    fetch_and_store_frankfurter_rates,
    validate_price_params,
)
from .common import _parse_finite_decimal


@login_required
def price_list(request):
    latest = (
        Price.objects.values('commodity_mnemonic', 'currency')
        .annotate(latest_date=Max('date'))
        .order_by('commodity_mnemonic', 'currency')
    )
    rows = []
    explicit_pairs = set()
    for item in latest:
        p = Price.objects.filter(
            commodity_mnemonic=item['commodity_mnemonic'],
            currency=item['currency'],
            date=item['latest_date'],
        ).first()
        if p:
            rows.append(p)
            explicit_pairs.add((p.commodity_mnemonic, p.currency))
            explicit_pairs.add((p.currency, p.commodity_mnemonic))

    base_currency = SystemSettings.get().base_currency or 'EUR'
    today = date_type.today()

    # Known commodities from accounts for autocomplete + namespace auto-detection
    commodity_meta = {}
    for mnemonic, ns in (
        Account.objects
        .values_list('commodity_mnemonic', 'commodity_namespace')
        .distinct()
        .order_by('commodity_mnemonic')
    ):
        if mnemonic and mnemonic not in commodity_meta:
            commodity_meta[mnemonic] = ns

    # Active non-base-currency commodities lacking an explicit Price row
    raw_by_account = {
        row['account_id']: (row['total'] or Decimal('0'))
        for row in Split.objects.values('account_id').annotate(
            total=Sum(Coalesce('quantity_num', 'value_num'))
        )
    }
    price_cache = PriceLookupCache(max_date=today, include_implied=True)
    unpriced = {}
    for acc in Account.objects.exclude(commodity_mnemonic=base_currency):
        if raw_by_account.get(acc.pk, Decimal('0')) == Decimal('0'):
            continue
        ccy = acc.commodity_mnemonic
        if (ccy, base_currency) in explicit_pairs or ccy in unpriced:
            continue
        implied = price_cache.get(ccy, base_currency, today)
        unpriced[ccy] = {
            'mnemonic': ccy,
            'namespace': acc.commodity_namespace,
            'implied_price': f'{implied:.6f}'.rstrip('0').rstrip('.') if implied is not None else '',
        }

    return render(request, 'ledger/prices.html', {
        'rows': rows,
        'currencies': CURRENCIES,
        'base_currency': base_currency,
        'today': today.isoformat(),
        'known_commodities': sorted(commodity_meta.keys()),
        'commodity_namespaces': commodity_meta,
        'unpriced_commodities': [unpriced[k] for k in sorted(unpriced.keys())],
    })


@login_required
def price_add(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    mnemonic = request.POST.get('commodity_mnemonic', '').strip()
    currency = request.POST.get('currency', '').strip().upper()
    date_str = request.POST.get('date', '').strip()
    value_str = request.POST.get('value_num', '').strip()
    namespace = request.POST.get('commodity_namespace', '').strip().upper()

    errors = []
    if not mnemonic:
        errors.append('Commodity symbol is required.')
    elif len(mnemonic) > 32:
        errors.append('Commodity symbol must be 32 characters or fewer.')

    if currency not in VALID_CURRENCY_CODES:
        errors.append(f'Invalid target currency: {currency or "(empty)"}.')

    if mnemonic and currency and mnemonic.upper() == currency:
        errors.append('Commodity and target currency must be different.')

    parsed_date = None
    try:
        parsed_date = date_type.fromisoformat(date_str)
    except ValueError:
        errors.append('Invalid date.')

    parsed_val = None
    try:
        parsed_val = _parse_finite_decimal(value_str)
        if parsed_val <= Decimal('0'):
            errors.append('Price must be greater than zero.')
    except ValueError:
        errors.append('Invalid price amount.')

    if namespace not in (Account.NAMESPACE_CURRENCY, Account.NAMESPACE_SECURITY):
        namespace = (
            Account.NAMESPACE_CURRENCY
            if mnemonic.upper() in VALID_CURRENCY_CODES
            else Account.NAMESPACE_SECURITY
        )

    if errors:
        for err in errors:
            messages.error(request, err)
        return redirect('price_list')

    # Preserve exact case for security symbols (e.g. 'BTP 1AG26', 'Buzzi'), uppercase fiat codes
    if namespace == Account.NAMESPACE_CURRENCY:
        mnemonic = mnemonic.upper()

    Price.objects.update_or_create(
        commodity_mnemonic=mnemonic,
        currency=currency,
        date=parsed_date,
        defaults={
            'value_num': parsed_val.quantize(Decimal('0.000001')),
            'source': 'user',
            'commodity_namespace': namespace,
        },
    )
    messages.success(request, f'Saved price: 1 {mnemonic} = {parsed_val} {currency} ({parsed_date}).')
    return redirect('price_list')


@login_required
def price_delete(request, price_id):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    p = get_object_or_404(Price, pk=price_id)
    label = f'{p.commodity_mnemonic}/{p.currency} ({p.date})'
    p.delete()
    messages.success(request, f'Deleted price {label}.')
    return redirect('price_list')


@login_required
def update_prices_ajax(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        base, days = validate_price_params(
            request.POST.get('base', 'EUR'),
            request.POST.get('days', '90'),
        )
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    try:
        result = fetch_and_store_frankfurter_rates(base, days)
    except Exception as exc:
        return JsonResponse({'error': str(exc)}, status=502)

    return JsonResponse({
        'created': result['created'],
        'updated': result['updated'],
        'dates': result['dates'],
        'message': f"{result['created']} new, {result['updated']} updated across {result['dates']} trading days.",
    })


@login_required
def exchange_rate_api(request):
    frm = request.GET.get('from', '').strip()
    to = request.GET.get('to', '').strip().upper()
    date_str = request.GET.get('date', '')
    try:
        d = date_type.fromisoformat(date_str) if date_str else date_type.today()
    except ValueError:
        d = date_type.today()
    # Preserve security symbol casing if exact match exists, else fall back to uppercase fiat
    cache = PriceLookupCache(max_date=d, include_implied=True)
    rate = cache.get(frm, to, d)
    if rate is None and frm != frm.upper():
        rate = cache.get(frm.upper(), to, d)
    if rate is None:
        return JsonResponse({'rate': None, 'error': f'No price found for {frm}/{to}'})
    return JsonResponse({'rate': str(rate), 'from': frm, 'to': to, 'date': str(d)})
