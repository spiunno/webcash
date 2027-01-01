from datetime import date as date_type

from django.contrib.auth.decorators import login_required
from django.db.models import Max
from django.http import JsonResponse
from django.shortcuts import render

from ledger.models import Price, get_price
from ledger.services.prices import (
    fetch_and_store_frankfurter_rates,
    validate_price_params,
)


@login_required
def price_list(request):
    latest = (
        Price.objects.values('commodity_mnemonic', 'currency')
        .annotate(latest_date=Max('date'))
        .order_by('commodity_mnemonic', 'currency')
    )
    rows = []
    for item in latest:
        p = Price.objects.filter(
            commodity_mnemonic=item['commodity_mnemonic'],
            currency=item['currency'],
            date=item['latest_date'],
        ).first()
        if p:
            rows.append(p)
    return render(request, 'ledger/prices.html', {'rows': rows})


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
    frm = request.GET.get('from', '').upper()
    to = request.GET.get('to', '').upper()
    date_str = request.GET.get('date', '')
    try:
        d = date_type.fromisoformat(date_str) if date_str else date_type.today()
    except ValueError:
        d = date_type.today()
    rate = get_price(frm, to, d)
    if rate is None:
        return JsonResponse({'rate': None, 'error': f'No price found for {frm}/{to}'})
    return JsonResponse({'rate': str(rate), 'from': frm, 'to': to, 'date': str(d)})
