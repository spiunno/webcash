from datetime import date as date_type
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.shortcuts import render

from ledger.models import Account, Split, SystemSettings, Transaction
from ledger.services.prices import PriceLookupCache


@login_required
def dashboard(request):
    ASSET_TYPES = {
        Account.ASSET, Account.BANK, Account.CASH, Account.RECEIVABLE,
        Account.STOCK, Account.MUTUAL,
    }
    LIAB_TYPES = {Account.LIABILITY, Account.CREDIT, Account.PAYABLE}

    base_currency = SystemSettings.get().base_currency or 'EUR'
    raw_by_account = {
        row['account_id']: (row['total'] or Decimal('0'))
        for row in Split.objects.values('account_id').annotate(
            total=Sum(Coalesce('quantity_num', 'value_num'))
        )
    }

    today = date_type.today()
    price_cache = PriceLookupCache(max_date=today)
    missing_prices = set()

    def convert_to_base(acc, raw_balance):
        if raw_balance == Decimal('0'):
            return Decimal('0')
        ccy = acc.commodity_mnemonic
        if ccy == base_currency:
            return raw_balance
        rate = price_cache.get(ccy, base_currency, today)
        if rate is None:
            missing_prices.add(f'{ccy}/{base_currency}')
            return Decimal('0')
        return raw_balance * rate

    assets = Decimal('0')
    liabilities = Decimal('0')
    income = Decimal('0')
    expenses = Decimal('0')

    for acc in Account.objects.filter(
        account_type__in=ASSET_TYPES | LIAB_TYPES | {Account.INCOME, Account.EXPENSE}
    ):
        raw = raw_by_account.get(acc.pk, Decimal('0'))
        converted = convert_to_base(acc, raw)
        if acc.account_type in ASSET_TYPES:
            assets += converted
        elif acc.account_type in LIAB_TYPES:
            liabilities += -converted
        elif acc.account_type == Account.INCOME:
            income += -converted
        elif acc.account_type == Account.EXPENSE:
            expenses += converted

    net_worth = assets - liabilities
    net_income = income - expenses
    recent_txns = Transaction.objects.prefetch_related('splits__account').order_by('-post_date', '-enter_date')[:20]

    return render(request, 'ledger/dashboard.html', {
        'assets': assets,
        'liabilities': liabilities,
        'income': income,
        'expenses': expenses,
        'net_worth': net_worth,
        'net_income': net_income,
        'base_currency': base_currency,
        'missing_prices': sorted(missing_prices),
        'recent_txns': recent_txns,
    })
