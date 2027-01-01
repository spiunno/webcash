from calendar import monthrange
from collections import defaultdict
from datetime import date as date_type, datetime as dt_type, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Q, Subquery
from django.http import JsonResponse
from django.shortcuts import render

from ledger.models import CURRENCIES, Account, Split, Transaction, UserPreferences
from ledger.services.prices import PriceLookupCache


def _parse_report_date(s):
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y'):
        try:
            return dt_type.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f'Cannot parse date: {s}')


def _next_report_date(d, step):
    if step == 'day':
        return d + timedelta(days=1)
    if step == 'week':
        return d + timedelta(weeks=1)
    if step == '2week':
        return d + timedelta(weeks=2)
    months = {'month': 1, 'quarter': 3, 'halfyear': 6, 'year': 12}.get(step, 1)
    m = d.month + months
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, monthrange(y, m)[1]))


@login_required
def saved_reports(request):
    return render(request, 'ledger/saved_reports.html')


@login_required
def networth_report(request):
    all_accounts = list(Account.objects.all())

    ASSET_TYPES = {
        Account.ASSET, Account.BANK, Account.CASH, Account.RECEIVABLE,
        Account.STOCK, Account.MUTUAL,
    }
    LIAB_TYPES = {Account.LIABILITY, Account.CREDIT, Account.PAYABLE}
    EQUITY_TYPES = {Account.EQUITY}

    accounts_json = []
    for a in all_accounts:
        if a.account_type in ASSET_TYPES:
            cat = 'asset'
        elif a.account_type in LIAB_TYPES:
            cat = 'liability'
        elif a.account_type in EQUITY_TYPES:
            cat = 'equity'
        else:
            cat = 'other'
        accounts_json.append({
            'id': a.pk,
            'name': a.name,
            'type': a.account_type,
            'category': cat,
            'parent': a.parent_id,
            'hidden': a.hidden,
            'placeholder': a.placeholder,
            'commodity': a.commodity_mnemonic,
        })

    prefs = UserPreferences.for_user(request.user)
    return render(request, 'ledger/networth_report.html', {
        'accounts_data': accounts_json,
        'currencies': CURRENCIES,
        'prefs': prefs,
    })


@login_required
def networth_report_data(request):
    start_str = request.GET.get('start', '')
    end_str = request.GET.get('end', '')
    step = request.GET.get('step', 'month')
    report_currency = request.GET.get('currency', 'EUR').upper()
    account_ids_str = request.GET.get('accounts', '')

    try:
        start = _parse_report_date(start_str)
        end = _parse_report_date(end_str)
    except ValueError:
        return JsonResponse({'error': 'Invalid dates'}, status=400)
    if start > end:
        return JsonResponse({'error': 'Start must be before end'}, status=400)

    account_ids = (
        [int(x) for x in account_ids_str.split(',') if x.strip().isdigit()]
        if account_ids_str.strip() else []
    )
    if not account_ids:
        return JsonResponse({
            'dates': [], 'assets': [], 'liabilities': [], 'net_worth': [],
            'currency': report_currency, 'missing_prices': [],
        })

    ASSET_TYPES = {
        Account.ASSET, Account.BANK, Account.CASH, Account.RECEIVABLE,
        Account.STOCK, Account.MUTUAL,
    }
    LIAB_TYPES = {Account.LIABILITY, Account.CREDIT, Account.PAYABLE}

    accounts = list(Account.objects.filter(pk__in=account_ids))

    dates, current = [], start
    while current <= end and len(dates) < 500:
        dates.append(current)
        current = _next_report_date(current, step)

    # Bounded split prefetch (only splits on or before end date)
    splits_by_account = defaultdict(list)
    for acc_id, post_date, qty_num, val_num in (
        Split.objects
        .filter(account_id__in=account_ids, transaction__post_date__lte=end)
        .order_by('transaction__post_date')
        .values_list('account_id', 'transaction__post_date', 'quantity_num', 'value_num')
    ):
        amt = qty_num if qty_num is not None else val_num
        splits_by_account[acc_id].append((post_date, amt))

    price_cache = PriceLookupCache(max_date=end)
    missing_prices = set()

    # Running index & cumulative native balance per account for O(S + D) evaluation
    cursors = {acc.pk: 0 for acc in accounts}
    running_raw = {acc.pk: Decimal('0') for acc in accounts}

    result = {'dates': [], 'assets': [], 'liabilities': [], 'net_worth': []}
    for d in dates:
        assets_total = Decimal('0')
        liab_total = Decimal('0')
        for acc in accounts:
            sp_list = splits_by_account[acc.pk]
            idx = cursors[acc.pk]
            bal = running_raw[acc.pk]
            while idx < len(sp_list) and sp_list[idx][0] <= d:
                bal += sp_list[idx][1]
                idx += 1
            cursors[acc.pk] = idx
            running_raw[acc.pk] = bal

            native_bal = bal * acc.normal_balance
            if native_bal == Decimal('0'):
                continue
            rate = price_cache.get(acc.commodity_mnemonic, report_currency, d)
            if rate is None:
                missing_prices.add(f'{acc.commodity_mnemonic}/{report_currency}')
                continue
            converted = native_bal * rate
            if acc.account_type in ASSET_TYPES:
                assets_total += converted
            elif acc.account_type in LIAB_TYPES:
                liab_total += converted
        result['dates'].append(str(d))
        result['assets'].append(round(float(assets_total), 2))
        result['liabilities'].append(round(float(liab_total), 2))
        result['net_worth'].append(round(float(assets_total - liab_total), 2))

    result['currency'] = report_currency
    result['missing_prices'] = sorted(missing_prices)
    return JsonResponse(result)


@login_required
def income_report(request):
    return _flow_report_view(request, 'income')


@login_required
def expense_report(request):
    return _flow_report_view(request, 'expense')


def _flow_report_view(request, mode):
    FLOW_TYPES = {Account.INCOME} if mode == 'income' else {Account.EXPENSE}
    all_accounts = list(Account.objects.all())
    accounts_by_id = {a.pk: a for a in all_accounts}
    children_map = defaultdict(list)
    for a in all_accounts:
        if a.parent_id is not None:
            children_map[a.parent_id].append(a.pk)

    memo = {}

    def has_flow_descendant(acc_id, visiting=None):
        if acc_id in memo:
            return memo[acc_id]
        if visiting is None:
            visiting = set()
        if acc_id in visiting:
            return False
        a = accounts_by_id.get(acc_id)
        if not a:
            return False
        if a.account_type in FLOW_TYPES:
            memo[acc_id] = True
            return True
        visiting.add(acc_id)
        res = any(has_flow_descendant(cid, visiting) for cid in children_map[acc_id])
        visiting.remove(acc_id)
        memo[acc_id] = res
        return res

    accounts_json = []
    for a in all_accounts:
        if a.account_type in FLOW_TYPES or (a.placeholder and has_flow_descendant(a.pk)):
            accounts_json.append({
                'id': a.pk,
                'name': a.name,
                'full_name': a.full_path(),
                'type': a.account_type,
                'parent': a.parent_id,
                'hidden': a.hidden,
                'placeholder': a.placeholder,
                'commodity': a.commodity_mnemonic,
            })

    prefs = UserPreferences.for_user(request.user)
    return render(request, 'ledger/flow_report.html', {
        'accounts_data': accounts_json,
        'currencies': CURRENCIES,
        'prefs': prefs,
        'mode': mode,
        'mode_label': 'Income' if mode == 'income' else 'Expense',
    })


@login_required
def income_report_data(request):
    return _flow_report_data(request, 'income')


@login_required
def expense_report_data(request):
    return _flow_report_data(request, 'expense')


def _flow_report_data(request, mode):
    start_str = request.GET.get('start', '')
    end_str = request.GET.get('end', '')
    step = request.GET.get('step', 'month')
    report_currency = request.GET.get('currency', 'EUR').upper()
    account_ids_str = request.GET.get('accounts', '')

    try:
        start = _parse_report_date(start_str)
        end = _parse_report_date(end_str)
    except ValueError:
        return JsonResponse({'error': 'Invalid dates'}, status=400)
    if start > end:
        return JsonResponse({'error': 'Start must be before end'}, status=400)

    FLOW_TYPES = {Account.INCOME} if mode == 'income' else {Account.EXPENSE}

    account_ids = (
        [int(x) for x in account_ids_str.split(',') if x.strip().isdigit()]
        if account_ids_str.strip() else []
    )
    if not account_ids:
        return JsonResponse({'dates': [], 'categories': [], 'currency': report_currency, 'missing_prices': []})

    accounts = list(Account.objects.filter(pk__in=account_ids, account_type__in=FLOW_TYPES))
    if not accounts:
        return JsonResponse({'dates': [], 'categories': [], 'currency': report_currency, 'missing_prices': []})

    all_accounts_list = list(Account.objects.all())
    accounts_by_id = {a.pk: a for a in all_accounts_list}

    interval_starts, current = [], start
    while current <= end and len(interval_starts) < 500:
        interval_starts.append(current)
        current = _next_report_date(current, step)

    def get_category(account):
        """Return the ancestor 2 levels below root (first real sub-category)."""
        chain, a, visited = [], account, set()
        while a and a.pk not in visited:
            visited.add(a.pk)
            chain.insert(0, a)
            a = accounts_by_id.get(a.parent_id)
        if len(chain) >= 3:
            return chain[2]
        if len(chain) == 2:
            return chain[1]
        return chain[0]

    account_to_cat = {a.pk: get_category(a) for a in accounts}
    cat_accounts = {account_to_cat[a.pk].pk: account_to_cat[a.pk] for a in accounts}

    # Exclude book-closing entries (transactions with an Equity leg) via subquery,
    # bounded to [start, end]
    closing_txns_sq = Subquery(
        Split.objects
        .filter(account__account_type=Account.EQUITY)
        .values('transaction_id')
    )

    splits_by_account = defaultdict(list)
    for acc_id, post_date, qty_num, val_num in (
        Split.objects
        .filter(
            account_id__in=[a.pk for a in accounts],
            transaction__post_date__gte=start,
            transaction__post_date__lte=end,
        )
        .exclude(transaction_id__in=closing_txns_sq)
        .order_by('transaction__post_date')
        .values_list('account_id', 'transaction__post_date', 'quantity_num', 'value_num')
    ):
        amt = qty_num if qty_num is not None else val_num
        splits_by_account[acc_id].append((post_date, amt))

    price_cache = PriceLookupCache(max_date=end)
    missing_prices = set()

    n = len(interval_starts)
    category_data = defaultdict(lambda: [Decimal('0')] * n)

    for acc in accounts:
        cat = account_to_cat[acc.pk]
        commodity = acc.commodity_mnemonic
        sp_list = splits_by_account[acc.pk]
        idx = 0
        for i, istart in enumerate(interval_starts):
            iend = interval_starts[i + 1] - timedelta(days=1) if i + 1 < n else end
            while idx < len(sp_list) and sp_list[idx][0] < istart:
                idx += 1
            period_total = Decimal('0')
            while idx < len(sp_list) and sp_list[idx][0] <= iend:
                period_total += sp_list[idx][1]
                idx += 1
            display = period_total * acc.normal_balance
            if display == Decimal('0'):
                continue
            rate = price_cache.get(commodity, report_currency, istart)
            if rate is None:
                missing_prices.add(f'{commodity}/{report_currency}')
                continue
            category_data[cat.pk][i] += display * rate

    result_categories = []
    for cat_id, cat_acc in cat_accounts.items():
        data = [round(float(v), 2) for v in category_data[cat_id]]
        result_categories.append({
            'id': cat_id,
            'name': cat_acc.name,
            'full_name': cat_acc.full_path(),
            'data': data,
            'total': round(float(sum(category_data[cat_id], Decimal('0'))), 2),
        })

    result_categories.sort(key=lambda c: c['total'], reverse=True)

    return JsonResponse({
        'dates': [str(d) for d in interval_starts],
        'categories': result_categories,
        'currency': report_currency,
        'missing_prices': sorted(missing_prices),
    })


@login_required
def integrity_report(request):
    today = date_type.today()
    ancient_cutoff = date_type(1990, 1, 1)
    issues = []

    # Single scan of transactions + splits covers checks 1, 2, 4, 5, 6, 10 and totals
    unbalanced = []
    lonely = []
    ancient = []
    future = []
    no_desc = []
    dup_buckets = defaultdict(list)

    total_txns = 0
    total_splits = 0

    for txn in Transaction.objects.prefetch_related('splits').order_by('post_date'):
        total_txns += 1
        sp_list = list(txn.splits.all())
        sp_count = len(sp_list)
        total_splits += sp_count

        total_val = sum((s.value_num for s in sp_list), Decimal('0'))
        if abs(total_val) > Decimal('0.005'):
            unbalanced.append({'txn': txn, 'detail': f'sum = {total_val:+.4f}'})

        if sp_count < 2:
            lonely.append((txn, sp_count))

        if txn.post_date < ancient_cutoff:
            ancient.append(txn)

        if txn.post_date > today:
            future.append(txn)

        if not txn.description:
            no_desc.append((txn, sp_count))

        gross = abs(sum((s.value_num for s in sp_list if s.value_num > 0), Decimal('0')))
        dup_key = (txn.post_date, (txn.description or '').strip().lower(), gross)
        dup_buckets[dup_key].append(txn)

    # Single filtered query of flagged splits covers checks 3, 7, 8, 9
    zero_splits = []
    placeholder_splits = []
    hidden_splits = []
    suspense_splits = []

    flagged_splits = (
        Split.objects
        .filter(
            Q(value_num=0)
            | Q(account__placeholder=True)
            | Q(account__hidden=True)
            | Q(account__name__icontains='imbalance')
        )
        .select_related('transaction', 'account')
        .order_by('transaction__post_date')
    )
    for s in flagged_splits:
        if s.value_num == 0:
            zero_splits.append(s)
        if s.account.placeholder:
            placeholder_splits.append(s)
        if s.account.hidden:
            hidden_splits.append(s)
        if 'imbalance' in (s.account.name or '').lower():
            suspense_splits.append(s)

    if unbalanced:
        issues.append({
            'severity': 'error',
            'title': 'Unbalanced transactions',
            'description': 'Debits do not equal credits — double-entry integrity is broken.',
            'items': [
                {
                    'label': f'{i["txn"].post_date}  {i["txn"].description or "(no description)"}',
                    'detail': i['detail'],
                    'url': f'/transaction/{i["txn"].pk}/edit/',
                }
                for i in unbalanced
            ],
        })

    if lonely:
        issues.append({
            'severity': 'error',
            'title': 'Transactions with fewer than 2 splits',
            'description': 'Every transaction needs at least two splits for double-entry.',
            'items': [
                {
                    'label': f'{t.post_date}  {t.description or "(no description)"}',
                    'detail': f'{sc} split(s)',
                    'url': f'/transaction/{t.pk}/edit/',
                }
                for t, sc in lonely
            ],
        })

    if zero_splits:
        issues.append({
            'severity': 'warning',
            'title': 'Zero-value splits',
            'description': 'Splits with amount = 0 are usually data entry errors.',
            'items': [
                {
                    'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                    'detail': f'account: {s.account.name}',
                    'url': f'/transaction/{s.transaction.pk}/edit/',
                }
                for s in zero_splits
            ],
        })

    if ancient:
        issues.append({
            'severity': 'warning',
            'title': 'Transactions dated before 1990',
            'description': 'Unusually old dates may indicate import errors.',
            'items': [
                {
                    'label': f'{t.post_date}  {t.description or "(no description)"}',
                    'detail': '',
                    'url': f'/transaction/{t.pk}/edit/',
                }
                for t in ancient
            ],
        })

    if future:
        issues.append({
            'severity': 'warning',
            'title': 'Transactions dated in the future',
            'description': 'Post dates beyond today may be typos.',
            'items': [
                {
                    'label': f'{t.post_date}  {t.description or "(no description)"}',
                    'detail': f'{(t.post_date - today).days} day(s) ahead',
                    'url': f'/transaction/{t.pk}/edit/',
                }
                for t in future
            ],
        })

    if no_desc:
        issues.append({
            'severity': 'info',
            'title': 'Transactions without a description',
            'description': 'Empty descriptions make it harder to identify transactions later.',
            'items': [
                {
                    'label': f'{t.post_date}  (no description)',
                    'detail': f'{sc} split(s)',
                    'url': f'/transaction/{t.pk}/edit/',
                }
                for t, sc in no_desc
            ],
        })

    if placeholder_splits:
        issues.append({
            'severity': 'error',
            'title': 'Splits assigned to placeholder accounts',
            'description': 'Placeholder accounts are category headers and should not hold transactions.',
            'items': [
                {
                    'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                    'detail': f'account: {s.account.name}',
                    'url': f'/transaction/{s.transaction.pk}/edit/',
                }
                for s in placeholder_splits
            ],
        })

    if hidden_splits:
        issues.append({
            'severity': 'info',
            'title': 'Splits assigned to hidden accounts',
            'description': 'Hidden accounts are excluded from the sidebar; verify these are intentional.',
            'items': [
                {
                    'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                    'detail': f'account: {s.account.name}',
                    'url': f'/transaction/{s.transaction.pk}/edit/',
                }
                for s in hidden_splits
            ],
        })

    if suspense_splits:
        issues.append({
            'severity': 'error',
            'title': 'Transactions routed through Imbalance account',
            'description': 'GnuCash uses an Imbalance account when a transaction could not be balanced on import. These need a real counterpart account.',
            'items': [
                {
                    'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                    'detail': f'account: {s.account.name}  amount: {s.value_num:+.2f}',
                    'url': f'/transaction/{s.transaction.pk}/edit/',
                }
                for s in suspense_splits
            ],
        })

    duplicates = [group for group in dup_buckets.values() if len(group) > 1]
    if duplicates:
        items = []
        for group in duplicates:
            for txn in group:
                items.append({
                    'label': f'{txn.post_date}  {txn.description or "(no description)"}',
                    'detail': f'id {txn.pk} — same date, description and amount as {len(group)-1} other(s)',
                    'url': f'/transaction/{txn.pk}/edit/',
                })
        issues.append({
            'severity': 'warning',
            'title': 'Possible duplicate transactions',
            'description': 'Transactions sharing the same date, description and gross amount.',
            'items': items,
        })

    return render(request, 'ledger/integrity_report.html', {
        'issues': issues,
        'total_txns': total_txns,
        'total_splits': total_splits,
    })
