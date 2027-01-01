from datetime import date as date_type
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction as db_transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from ledger.models import Account, Split, UserPreferences

from .common import _parse_finite_decimal


def _get_account_ids(account, include_subaccounts=False):
    ids = [account.pk]
    if include_subaccounts:
        visited = {account.pk}

        def collect(acc):
            for child in acc.children.all():
                if child.pk in visited:
                    continue
                visited.add(child.pk)
                ids.append(child.pk)
                collect(child)

        collect(account)
    return ids


@login_required
def reconcile_start(request, account_id):
    if request.method != 'POST':
        return redirect('account_register', account_id=account_id)
    statement_date = request.POST.get('statement_date', '').strip()
    ending_balance = request.POST.get('ending_balance', '').strip()
    include_subaccounts = request.POST.get('include_subaccounts') == 'on'
    try:
        date_type.fromisoformat(statement_date)
        _parse_finite_decimal(ending_balance)
    except ValueError:
        messages.error(request, 'Invalid date or ending balance.')
        return redirect('account_register', account_id=account_id)
    request.session[f'reconcile_{account_id}'] = {
        'statement_date': statement_date,
        'ending_balance': ending_balance,
        'include_subaccounts': include_subaccounts,
    }
    return redirect('reconcile_view', account_id=account_id)


@login_required
def reconcile_view(request, account_id):
    account = get_object_or_404(Account, pk=account_id)
    session_key = f'reconcile_{account_id}'
    params = request.session.get(session_key)
    if not params:
        messages.error(request, 'No reconciliation in progress.')
        return redirect('account_register', account_id=account_id)

    statement_date = params['statement_date']
    ending_balance = _parse_finite_decimal(params['ending_balance'])
    include_subaccounts = params.get('include_subaccounts', False)
    account_ids = _get_account_ids(account, include_subaccounts)

    starting_balance = (
        Split.objects.filter(account_id__in=account_ids, reconciled=True)
        .aggregate(s=Sum(Coalesce('quantity_num', 'value_num')))['s'] or Decimal('0')
    ) * account.normal_balance

    splits = (
        Split.objects
        .filter(
            account_id__in=account_ids,
            reconciled=False,
            transaction__post_date__lte=statement_date,
        )
        .select_related('transaction', 'account')
        .order_by('transaction__post_date', 'transaction__enter_date')
    )

    base_prefs = UserPreferences.for_user(request.user)
    funds_in = []
    funds_out = []
    for split in splits:
        amount = split.quantity_num if split.quantity_num is not None else split.value_num
        display = amount * account.normal_balance
        item = {
            'split': split,
            'txn': split.transaction,
            'display': display,
            'abs_display': abs(display),
        }
        if display >= 0:
            funds_in.append(item)
        else:
            funds_out.append(item)

    return render(request, 'ledger/reconcile.html', {
        'account': account,
        'statement_date': statement_date,
        'ending_balance': ending_balance,
        'starting_balance': starting_balance,
        'funds_in': funds_in,
        'funds_out': funds_out,
        'prefs': base_prefs,
    })


@login_required
def reconcile_done(request, account_id):
    if request.method != 'POST':
        return redirect('account_register', account_id=account_id)
    account = get_object_or_404(Account, pk=account_id)
    session_key = f'reconcile_{account_id}'
    params = request.session.get(session_key)
    if not params:
        return redirect('account_register', account_id=account_id)

    try:
        rec_date = date_type.fromisoformat(params['statement_date'])
        ending_balance = _parse_finite_decimal(params['ending_balance'])
    except (KeyError, ValueError):
        request.session.pop(session_key, None)
        messages.error(request, 'Invalid reconciliation session parameters.')
        return redirect('account_register', account_id=account_id)

    raw_ids = request.POST.getlist('selected_splits')
    parsed_ids = []
    for raw_id in raw_ids:
        try:
            pid = int(raw_id)
        except (TypeError, ValueError):
            messages.error(request, 'Invalid split selection.')
            return redirect('reconcile_view', account_id=account_id)
        if pid <= 0:
            messages.error(request, 'Invalid split selection.')
            return redirect('reconcile_view', account_id=account_id)
        parsed_ids.append(pid)
    parsed_ids = list(dict.fromkeys(parsed_ids))

    include_subaccounts = bool(params.get('include_subaccounts', False))
    account_ids = _get_account_ids(account, include_subaccounts)

    with db_transaction.atomic():
        eligible_qs = Split.objects.filter(
            pk__in=parsed_ids,
            account_id__in=account_ids,
            reconciled=False,
            transaction__post_date__lte=rec_date,
        )
        if eligible_qs.count() != len(parsed_ids):
            messages.error(request, 'One or more selected splits are not eligible for this reconciliation.')
            return redirect('reconcile_view', account_id=account_id)

        starting_balance = (
            Split.objects.filter(account_id__in=account_ids, reconciled=True)
            .aggregate(s=Sum(Coalesce('quantity_num', 'value_num')))['s'] or Decimal('0')
        ) * account.normal_balance

        selected_total = (
            eligible_qs.aggregate(s=Sum(Coalesce('quantity_num', 'value_num')))['s'] or Decimal('0')
        ) * account.normal_balance

        reconciled_balance = starting_balance + selected_total
        difference = ending_balance - reconciled_balance
        if abs(difference) >= Decimal('0.005'):
            messages.error(
                request,
                f'Reconciliation cannot be finalized while difference is non-zero ({difference:+.2f}).',
            )
            return redirect('reconcile_view', account_id=account_id)

        updated = eligible_qs.update(
            reconciled=True, reconcile_date=rec_date, confirmed=True
        )

    del request.session[session_key]
    messages.success(request, f'Reconciliation complete — {updated} transaction(s) marked as reconciled.')
    return redirect('account_register', account_id=account_id)


@login_required
def reconcile_postpone(request, account_id):
    messages.info(request, 'Reconciliation postponed. Your progress has been saved.')
    return redirect('account_register', account_id=account_id)


@login_required
def reconcile_cancel(request, account_id):
    session_key = f'reconcile_{account_id}'
    request.session.pop(session_key, None)
    return redirect('account_register', account_id=account_id)


@login_required
def split_unreconcile(request, split_id):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    split = get_object_or_404(Split, pk=split_id)
    if not split.reconciled:
        return JsonResponse({'error': 'not_reconciled'}, status=400)
    split.reconciled = False
    split.reconcile_date = None
    split.confirmed = False
    split.save(update_fields=['reconciled', 'reconcile_date', 'confirmed'])
    return JsonResponse({'ok': True})


@login_required
def split_toggle_confirmed(request, split_id):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    split = get_object_or_404(Split, pk=split_id)
    if split.reconciled:
        return JsonResponse({'error': 'reconciled', 'confirmed': True}, status=400)
    split.confirmed = not split.confirmed
    split.save(update_fields=['confirmed'])
    return JsonResponse({'confirmed': split.confirmed})
