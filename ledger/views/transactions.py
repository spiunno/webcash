from datetime import date as date_type
from decimal import Decimal
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction as db_transaction
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from ledger.models import Account, Split, Transaction, UserPreferences, get_price

from .common import _parse_finite_decimal, _safe_redirect_url

_ACCOUNT_REGISTER_PATH_RE = re.compile(r'^/account/\d+/$')


def _with_focused_txn(url, txn_id):
    """When returning to an account register URL, focus the saved transaction."""
    if not isinstance(url, str):
        return url
    parts = urlsplit(url)
    if not _ACCOUNT_REGISTER_PATH_RE.match(parts.path):
        return url
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != 'txn']
    params.append(('txn', str(txn_id)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), f'txn-{txn_id}'))


@login_required
def transaction_delete(request, txn_id):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    txn = get_object_or_404(Transaction, pk=txn_id)
    back = _safe_redirect_url(request, request.POST.get('back', ''), 'dashboard')
    if txn.splits.filter(reconciled=True).exists():
        messages.error(request, 'This transaction cannot be deleted because it contains reconciled splits.')
        return redirect(back)
    txn.delete()
    return redirect(back)


@login_required
def transaction_duplicate(request, txn_id):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    txn = get_object_or_404(Transaction, pk=txn_id)
    back = _safe_redirect_url(request, request.POST.get('back', ''), 'dashboard')
    with db_transaction.atomic():
        new_txn = Transaction.objects.create(
            post_date=date_type.today(),
            description=txn.description,
            notes=txn.notes,
            currency=txn.currency,
        )
        for sp in txn.splits.all():
            Split.objects.create(
                transaction=new_txn,
                account=sp.account,
                memo=sp.memo,
                value_num=sp.value_num,
                quantity_num=sp.quantity_num,
            )
    return redirect(back)


@login_required
def transaction_edit(request, txn_id):
    txn = get_object_or_404(Transaction, pk=txn_id)
    prefs = UserPreferences.for_user(request.user)
    accts_qs = Account.objects if prefs.show_hidden_accounts else Account.objects.filter(hidden=False)
    all_accounts = sorted(accts_qs.select_related('parent'), key=lambda a: a.full_path().lower())
    back = request.POST.get('back') or request.GET.get('back', '')
    is_partial = bool(request.GET.get('partial') or request.POST.get('partial'))

    errors = []
    if request.method == 'POST':
        post_date_str = request.POST.get('post_date', '').strip()
        description = request.POST.get('description', '').strip()

        split_data = []
        i = 0
        while True:
            account_id = request.POST.get(f'split_{i}_account')
            if account_id is None:
                break
            value_str = request.POST.get(f'split_{i}_value', '').strip()
            memo = request.POST.get(f'split_{i}_memo', '').strip()
            qty_str = request.POST.get(f'split_{i}_quantity', '').strip()
            split_id_str = request.POST.get(f'split_{i}_id', '').strip()
            split_data.append((split_id_str, account_id, value_str, memo, qty_str))
            i += 1

        parsed_date = None
        if not post_date_str:
            errors.append('Date is required.')
        else:
            try:
                parsed_date = date_type.fromisoformat(post_date_str)
            except ValueError:
                errors.append('Invalid date.')

        if len(split_data) < 2:
            errors.append('A transaction needs at least two splits.')

        parsed_splits = []
        total = Decimal('0')
        for idx, (split_id_str, account_id, value_str, memo, qty_str) in enumerate(split_data):
            try:
                account = Account.objects.get(pk=account_id)
            except (Account.DoesNotExist, ValueError, TypeError):
                errors.append(f'Split {idx+1}: invalid account.')
                continue
            if account.placeholder:
                errors.append(f'Split {idx+1}: cannot post to placeholder account "{account.name}".')
                continue
            try:
                value = _parse_finite_decimal(value_str)
            except ValueError:
                errors.append(f'Split {idx+1}: invalid amount "{value_str}".')
                continue
            qty = None
            if qty_str:
                try:
                    qty = _parse_finite_decimal(qty_str)
                except ValueError:
                    errors.append(f'Split {idx+1}: invalid quantity "{qty_str}".')
                    continue
            split_id = int(split_id_str) if split_id_str.isdigit() else None
            total += value
            parsed_splits.append((split_id, account, value, memo, qty))

        if not errors and total != Decimal('0'):
            errors.append(f'Splits are not balanced (sum = {total}). Debits must equal credits.')

        if not errors and txn.splits.filter(reconciled=True).exists():
            errors.append('This transaction cannot be edited because it contains reconciled splits.')

        if not errors:
            with db_transaction.atomic():
                existing_splits = list(txn.splits.select_related('account').all())
                if any(sp.reconciled for sp in existing_splits):
                    errors.append('This transaction cannot be edited because it contains reconciled splits.')
                else:
                    existing_by_id = {sp.pk: sp for sp in existing_splits}
                    unmatched_existing = {sp.pk: sp for sp in existing_splits}
                    kept_ids = set()

                    txn.post_date = parsed_date
                    txn.description = description
                    txn.save(update_fields=['post_date', 'description'])

                    for split_id, account, value, memo, qty in parsed_splits:
                        existing = None
                        if split_id is not None and split_id in existing_by_id and split_id not in kept_ids:
                            existing = existing_by_id[split_id]
                        elif split_id is None:
                            for cand_id, cand in unmatched_existing.items():
                                if cand.account_id == account.pk and cand.value_num == value:
                                    existing = cand
                                    break

                        if account.commodity_mnemonic == txn.currency:
                            quantity_num = None
                        elif (
                            is_partial
                            and existing is not None
                            and existing.account_id == account.pk
                        ):
                            if value == existing.value_num:
                                quantity_num = qty if qty is not None else existing.quantity_num
                            elif existing.quantity_num is not None and existing.value_num:
                                quantity_num = (
                                    existing.quantity_num * (value / existing.value_num)
                                ).quantize(Decimal('0.000001'))
                            else:
                                rate = get_price(txn.currency, account.commodity_mnemonic, txn.post_date)
                                quantity_num = value * rate if rate else None
                        else:
                            quantity_num = qty
                            if quantity_num is None:
                                rate = get_price(txn.currency, account.commodity_mnemonic, txn.post_date)
                                if rate:
                                    quantity_num = value * rate

                        if existing is not None:
                            existing.account = account
                            existing.value_num = value
                            existing.quantity_num = quantity_num
                            existing.memo = memo
                            existing.save(update_fields=['account', 'value_num', 'quantity_num', 'memo'])
                            kept_ids.add(existing.pk)
                            unmatched_existing.pop(existing.pk, None)
                        else:
                            Split.objects.create(
                                transaction=txn,
                                account=account,
                                value_num=value,
                                quantity_num=quantity_num,
                                memo=memo,
                            )

                    removed_ids = [sp.pk for sp in existing_splits if sp.pk not in kept_ids]
                    if removed_ids:
                        txn.splits.filter(pk__in=removed_ids).delete()

            if not errors:
                messages.success(request, 'Transaction saved.')
                if is_partial:
                    return JsonResponse({'ok': True})
                return redirect(_with_focused_txn(_safe_redirect_url(request, back, 'dashboard'), txn.pk))

    splits = list(txn.splits.select_related('account').all())
    account_currencies = {str(acc.id): acc.commodity_mnemonic for acc in all_accounts}
    ctx = {
        'txn': txn,
        'splits': splits,
        'all_accounts': all_accounts,
        'errors': errors,
        'back': back,
        'account_currencies': account_currencies,
        'txn_currency': txn.currency,
    }
    if is_partial:
        return render(request, 'ledger/transaction_edit_partial.html', ctx)
    return render(request, 'ledger/transaction_edit.html', ctx)


@login_required
def transaction_new(request, account_id):
    account = get_object_or_404(Account, pk=account_id)
    prefs = UserPreferences.for_user(request.user)
    accts_qs = Account.objects if prefs.show_hidden_accounts else Account.objects.filter(hidden=False)
    all_accounts = accts_qs.order_by('account_type', 'name')
    errors = []

    if request.method == 'POST':
        post_date_str = request.POST.get('post_date', '').strip()
        description = request.POST.get('description', '').strip()
        mode = request.POST.get('mode', 'simple')

        try:
            post_date = date_type.fromisoformat(post_date_str)
        except ValueError:
            errors.append('Invalid date.')
            post_date = None

        if mode == 'simple' and post_date and not errors:
            if account.placeholder:
                errors.append(f'Cannot post to placeholder account "{account.name}".')
            to_account_id = request.POST.get('to_account', '').strip()
            debit_str = request.POST.get('debit', '').strip() or '0'
            credit_str = request.POST.get('credit', '').strip() or '0'
            memo = request.POST.get('memo', '').strip()
            try:
                amount = _parse_finite_decimal(debit_str) - _parse_finite_decimal(credit_str)
            except ValueError:
                errors.append('Invalid amount.')
                amount = Decimal('0')
            if not to_account_id:
                errors.append('Please select a destination account.')
            if amount == Decimal('0') and not errors:
                errors.append('Please enter an amount.')
            if not errors:
                try:
                    to_account = Account.objects.get(pk=to_account_id)
                except (Account.DoesNotExist, ValueError, TypeError):
                    errors.append('Invalid destination account.')
                    to_account = None

                if to_account is not None:
                    if to_account.pk == account.pk:
                        errors.append('Destination account must be different from the current account.')
                    elif to_account.placeholder:
                        errors.append(f'Cannot post to placeholder account "{to_account.name}".')

                to_quantity = None
                if not errors and to_account is not None:
                    from_ccy = account.commodity_mnemonic
                    to_ccy = to_account.commodity_mnemonic
                    if from_ccy != to_ccy:
                        to_qty_str = request.POST.get('to_quantity', '').strip()
                        if to_qty_str:
                            try:
                                to_quantity = _parse_finite_decimal(to_qty_str)
                            except ValueError:
                                errors.append('Invalid converted quantity.')
                        if not errors and to_quantity is None:
                            rate = get_price(from_ccy, to_ccy, post_date)
                            if rate:
                                to_quantity = -amount * rate

                if not errors and to_account is not None:
                    with db_transaction.atomic():
                        txn = Transaction.objects.create(
                            post_date=post_date,
                            description=description,
                            currency=account.commodity_mnemonic,
                        )
                        Split.objects.create(transaction=txn, account=account, value_num=amount, memo=memo)
                        Split.objects.create(
                            transaction=txn,
                            account=to_account,
                            value_num=-amount,
                            quantity_num=to_quantity,
                        )
                    request.session['last_txn_date'] = post_date_str
                    if request.GET.get('partial') or request.POST.get('partial'):
                        return JsonResponse({'ok': True})
                    return redirect('account_register', account_id=account_id)

        elif mode == 'multi' and post_date and not errors:
            split_data = []
            i = 0
            while True:
                a_id = request.POST.get(f'split_{i}_account')
                if a_id is None:
                    break
                split_data.append((
                    a_id,
                    request.POST.get(f'split_{i}_value', '').strip(),
                    request.POST.get(f'split_{i}_memo', '').strip(),
                ))
                i += 1
            if len(split_data) < 2:
                errors.append('A transaction needs at least two splits.')
            parsed_splits = []
            total = Decimal('0')
            for idx, (a_id, value_str, memo) in enumerate(split_data):
                try:
                    acc = Account.objects.get(pk=a_id)
                except (Account.DoesNotExist, ValueError, TypeError):
                    errors.append(f'Split {idx+1}: invalid account.')
                    continue
                if acc.placeholder:
                    errors.append(f'Split {idx+1}: cannot post to placeholder account "{acc.name}".')
                    continue
                try:
                    value = _parse_finite_decimal(value_str)
                except ValueError:
                    errors.append(f'Split {idx+1}: invalid amount.')
                    continue
                total += value
                parsed_splits.append((acc, value, memo))
            if not errors and total != Decimal('0'):
                errors.append(f'Splits not balanced (sum = {total}).')
            if not errors:
                with db_transaction.atomic():
                    txn = Transaction.objects.create(
                        post_date=post_date,
                        description=description,
                        currency=account.commodity_mnemonic,
                    )
                    txn_ccy = account.commodity_mnemonic
                    for acc, value, memo in parsed_splits:
                        quantity_num = None
                        if acc.commodity_mnemonic != txn_ccy:
                            rate = get_price(txn_ccy, acc.commodity_mnemonic, post_date)
                            if rate:
                                quantity_num = value * rate
                        Split.objects.create(
                            transaction=txn,
                            account=acc,
                            value_num=value,
                            quantity_num=quantity_num,
                            memo=memo,
                        )
                request.session['last_txn_date'] = post_date_str
                if request.GET.get('partial') or request.POST.get('partial'):
                    return JsonResponse({'ok': True})
                return redirect('account_register', account_id=account_id)

    default_date = request.session.get('last_txn_date') or date_type.today().isoformat()
    ctx = {
        'account': account,
        'all_accounts': all_accounts,
        'errors': errors,
        'default_date': default_date,
    }
    return render(request, 'ledger/transaction_new_partial.html', ctx)


@login_required
def transaction_autocomplete(request, account_id):
    q = request.GET.get('q', '').strip()
    if len(q) < 2:
        return JsonResponse({'results': []})
    splits = (
        Split.objects
        .filter(account_id=account_id, transaction__description__icontains=q)
        .select_related('transaction')
        .prefetch_related('transaction__splits__account')
        .order_by('-transaction__post_date')
    )
    seen = {}
    for split in splits:
        txn = split.transaction
        if txn.description in seen:
            continue
        all_sp = list(txn.splits.all())
        other = [s for s in all_sp if s.account_id != account_id]
        entry = {'description': txn.description, 'multi': len(other) != 1}
        if len(other) == 1:
            entry.update({
                'account_id': other[0].account_id,
                'account_name': other[0].account.name,
                'amount': f'{abs(split.value_num):.2f}',
                'debit': bool(split.value_num > 0),
            })
        seen[txn.description] = entry
        if len(seen) >= 8:
            break
    return JsonResponse({'results': list(seen.values())})
