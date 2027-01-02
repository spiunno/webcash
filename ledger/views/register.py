from decimal import Decimal
import math

from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render

from ledger.models import Account, Split, UserPreferences

_REGISTER_PAGE_SIZE = 100
_REGISTER_FOCUS_CONTEXT = 20


def _build_register_rows(account, splits, balance_before):
    rows = []
    running = balance_before
    for split in splits:
        display_amount = split.quantity_num if split.quantity_num is not None else split.value_num
        running += display_amount * account.normal_balance
        other_splits = [s for s in split.transaction.splits.all() if s.pk != split.pk]
        if len(other_splits) == 1:
            other_label = other_splits[0].account.name
        elif len(other_splits) > 1:
            other_label = 'Split transaction'
        else:
            other_label = '—'
        other_account_id = other_splits[0].account_id if len(other_splits) == 1 else None
        rows.append({
            'split': split,
            'txn': split.transaction,
            'other_label': other_label,
            'other_account_id': other_account_id,
            'running': running,
            'display_amount': display_amount,
        })
    return rows


def _make_account_prefs(account, user):
    sf = account.smallest_fraction or 100
    dp = round(math.log10(sf)) if sf > 1 else 0
    base_prefs = UserPreferences.for_user(user)

    class _AccountPrefs:
        decimal_separator = base_prefs.decimal_separator
        decimal_places = dp

    return _AccountPrefs()


@login_required
def account_register(request, account_id):
    account = get_object_or_404(Account, pk=account_id)

    base_qs = (
        Split.objects
        .filter(account=account)
        .order_by('transaction__post_date', 'transaction__enter_date', 'pk')
    )
    total_count = base_qs.count()
    offset = max(0, total_count - _REGISTER_PAGE_SIZE)

    focus_txn_param = request.GET.get('txn', '').strip()
    focus_txn_id = None
    if focus_txn_param:
        try:
            focus_txn_id = int(focus_txn_param)
        except ValueError:
            focus_txn_id = None

    if focus_txn_id is not None and offset > 0:
        focus_split = (
            base_qs.filter(transaction_id=focus_txn_id)
            .values('pk', 'transaction__post_date', 'transaction__enter_date')
            .first()
        )
        if focus_split is not None:
            preceding_count = base_qs.filter(
                Q(transaction__post_date__lt=focus_split['transaction__post_date'])
                | Q(
                    transaction__post_date=focus_split['transaction__post_date'],
                    transaction__enter_date__lt=focus_split['transaction__enter_date'],
                )
                | Q(
                    transaction__post_date=focus_split['transaction__post_date'],
                    transaction__enter_date=focus_split['transaction__enter_date'],
                    pk__lt=focus_split['pk'],
                )
            ).count()
            if preceding_count < offset:
                offset = max(0, preceding_count - _REGISTER_FOCUS_CONTEXT)

    if offset > 0:
        balance_before_raw = (
            base_qs[:offset]
            .aggregate(total=Sum(Coalesce('quantity_num', 'value_num')))['total']
            or Decimal('0')
        )
        balance_before = balance_before_raw * account.normal_balance
    else:
        balance_before = Decimal('0')

    splits = list(
        base_qs[offset:]
        .select_related('transaction')
        .prefetch_related('transaction__splits__account')
    )
    rows = _build_register_rows(account, splits, balance_before)
    account_prefs = _make_account_prefs(account, request.user)

    return render(request, 'ledger/register.html', {
        'account': account,
        'rows': rows,
        'account_prefs': account_prefs,
        'current_offset': offset,
        'has_more': offset > 0,
        'reconcile_ending_balance': f'{account.balance():.{account_prefs.decimal_places}f}',
    })


@login_required
def account_register_rows(request, account_id):
    account = get_object_or_404(Account, pk=account_id)

    try:
        before_offset = int(request.GET.get('before', '0'))
    except ValueError:
        before_offset = 0

    if before_offset <= 0:
        return HttpResponse('')

    start = max(0, before_offset - _REGISTER_PAGE_SIZE)

    base_qs = (
        Split.objects
        .filter(account=account)
        .order_by('transaction__post_date', 'transaction__enter_date', 'pk')
    )

    if start > 0:
        balance_before_raw = (
            base_qs[:start]
            .aggregate(total=Sum(Coalesce('quantity_num', 'value_num')))['total']
            or Decimal('0')
        )
        balance_before = balance_before_raw * account.normal_balance
    else:
        balance_before = Decimal('0')

    splits = list(
        base_qs[start:before_offset]
        .select_related('transaction')
        .prefetch_related('transaction__splits__account')
    )
    rows = _build_register_rows(account, splits, balance_before)

    return render(request, 'ledger/register_rows_partial.html', {
        'account': account,
        'rows': rows,
        'account_prefs': _make_account_prefs(account, request.user),
        'new_offset': start,
        'has_more': start > 0,
    })
