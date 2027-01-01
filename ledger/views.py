import json
import os
import tempfile
import threading
from decimal import Decimal, InvalidOperation
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import connection, transaction as db_transaction
from django.db.models import Sum
from django.contrib import messages
from django.http import HttpResponseNotAllowed, JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme

from .models import Account, Transaction, Split, UserPreferences, Price, CURRENCIES, get_price, ImportJob, SystemSettings
from .gnucash_import import import_file
from .fineco_import import import_file as import_fineco_file
from .amex_import import import_file as import_amex_file
from .cedolino_import import import_file as import_cedolino_file


_MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
_VALID_CURRENCY_CODES = {code for code, _ in CURRENCIES}
_MIN_PRICE_DAYS = 1
_MAX_PRICE_DAYS = 3650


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


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    error = None
    if request.method == 'POST':
        user = authenticate(request,
                            username=request.POST.get('username'),
                            password=request.POST.get('password'))
        if user:
            login(request, user)
            next_url = request.POST.get('next') or request.GET.get('next', '')
            return redirect(_safe_redirect_url(request, next_url, 'dashboard'))
        error = 'Invalid username or password.'
    return render(request, 'ledger/login.html', {'error': error})


def logout_view(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    logout(request)
    return redirect('login')


# ---------------------------------------------------------------------------
# Dashboard / summary
# ---------------------------------------------------------------------------

@login_required
def dashboard(request):
    from django.db.models.functions import Coalesce

    ASSET_TYPES = {Account.ASSET, Account.BANK, Account.CASH, Account.RECEIVABLE,
                   Account.STOCK, Account.MUTUAL}
    LIAB_TYPES  = {Account.LIABILITY, Account.CREDIT, Account.PAYABLE}

    base_currency = SystemSettings.get().base_currency or 'EUR'
    raw_by_account = {
        row['account_id']: (row['total'] or Decimal('0'))
        for row in Split.objects.values('account_id').annotate(
            total=Sum(Coalesce('quantity_num', 'value_num'))
        )
    }

    rate_cache = {}
    missing_prices = set()

    def convert_to_base(acc, raw_balance):
        if raw_balance == Decimal('0'):
            return Decimal('0')
        ccy = acc.commodity_mnemonic
        if ccy == base_currency:
            return raw_balance
        if ccy not in rate_cache:
            rate_cache[ccy] = get_price(ccy, base_currency)
        rate = rate_cache[ccy]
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

    account_tree = _build_tree()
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
        'account_tree': account_tree,
        'recent_txns': recent_txns,
    })


# ---------------------------------------------------------------------------
# Account register
# ---------------------------------------------------------------------------

_REGISTER_PAGE_SIZE = 100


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
    import math as _math
    sf = account.smallest_fraction or 100
    dp = round(_math.log10(sf)) if sf > 1 else 0
    base_prefs = UserPreferences.for_user(user)
    class _AccountPrefs:
        decimal_separator = base_prefs.decimal_separator
        decimal_places    = dp
    return _AccountPrefs()


@login_required
def account_register(request, account_id):
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    account = get_object_or_404(Account, pk=account_id)
    account_tree = _build_tree()

    base_qs = (
        Split.objects
        .filter(account=account)
        .order_by('transaction__post_date', 'transaction__enter_date', 'pk')
    )
    total_count = base_qs.count()
    offset = max(0, total_count - _REGISTER_PAGE_SIZE)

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
        'account_tree': account_tree,
        'account_prefs': account_prefs,
        'current_offset': offset,
        'has_more': offset > 0,
        'reconcile_ending_balance': f'{account.balance():.{account_prefs.decimal_places}f}',
    })


@login_required
def account_register_rows(request, account_id):
    from django.db.models import Sum
    from django.db.models.functions import Coalesce
    from django.http import HttpResponse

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


# ---------------------------------------------------------------------------
# GnuCash import
# ---------------------------------------------------------------------------

def _make_throttled_progress_cb(job_id, min_interval=0.25, min_step=50):
    """Return a progress callback that throttles ImportJob UPDATE queries."""
    import time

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


def _run_import_job(job_id, tmp_path):
    """Run the GnuCash import in a background thread."""
    # Each thread needs its own DB connection
    connection.close()

    progress_cb = _make_throttled_progress_cb(job_id)

    try:
        ImportJob.objects.filter(pk=job_id).update(status=ImportJob.RUNNING)
        stats = import_file(tmp_path, progress_cb=progress_cb)
        job = ImportJob.objects.get(pk=job_id)
        job.status = ImportJob.DONE
        job.set_result(stats)
        job.phase = 'Done'
        job.save(update_fields=['status', 'result_json', 'phase'])
    except Exception as exc:
        ImportJob.objects.filter(pk=job_id).update(
            status=ImportJob.ERROR,
            error_msg=str(exc),
            phase='Error',
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        connection.close()


@login_required
def import_gnucash(request):
    if request.method == 'POST' and request.FILES.get('gnucash_file'):
        uploaded = request.FILES['gnucash_file']
        if uploaded.size > _MAX_UPLOAD_BYTES:
            messages.error(request, 'File is too large (maximum 25 MB).')
            return render(request, 'ledger/import.html', {'account_tree': _build_tree()})
        with tempfile.NamedTemporaryFile(delete=False, suffix='.gnucash') as tmp:
            for chunk in uploaded.chunks():
                tmp.write(chunk)
            tmp_path = tmp.name

        job = ImportJob.objects.create(user=request.user)
        thread = threading.Thread(target=_run_import_job, args=(job.pk, tmp_path), daemon=True)
        thread.start()
        return redirect('import_job_status', job_id=job.pk)

    account_tree = _build_tree()
    return render(request, 'ledger/import.html', {'account_tree': account_tree})


@login_required
def import_job_status(request, job_id):
    job = get_object_or_404(ImportJob, pk=job_id, user=request.user)
    templates_by_kind = {
        ImportJob.FINECO: 'ledger/import_fineco_progress.html',
        ImportJob.AMEX: 'ledger/import_amex_progress.html',
        ImportJob.CEDOLINO: 'ledger/import_cedolino_progress.html',
    }
    template = templates_by_kind.get(job.kind, 'ledger/import_progress.html')
    return render(request, template, {'job': job})


@login_required
def import_job_progress(request, job_id):
    job = get_object_or_404(ImportJob, pk=job_id, user=request.user)
    data = {
        'status':   job.status,
        'phase':    job.phase,
        'progress': job.progress,
        'total':    job.total,
        'result':   job.get_result() if job.status == ImportJob.DONE else None,
        'error':    job.error_msg   if job.status == ImportJob.ERROR else None,
    }
    return JsonResponse(data)


# ---------------------------------------------------------------------------
# Fineco PDF import
# ---------------------------------------------------------------------------

def _run_fineco_import_job(job_id, tmp_path, account_id, card_account_id):
    """Run the Fineco PDF import in a background thread."""
    # Each thread needs its own DB connection
    connection.close()

    progress_cb = _make_throttled_progress_cb(job_id)

    try:
        ImportJob.objects.filter(pk=job_id).update(status=ImportJob.RUNNING)
        account = Account.objects.get(pk=account_id)
        card_account = Account.objects.get(pk=card_account_id)
        stats = import_fineco_file(tmp_path, account, card_account=card_account, progress_cb=progress_cb)
        job = ImportJob.objects.get(pk=job_id)
        job.status = ImportJob.DONE
        job.set_result(stats)
        job.phase = 'Done'
        job.save(update_fields=['status', 'result_json', 'phase'])
    except Exception as exc:
        ImportJob.objects.filter(pk=job_id).update(
            status=ImportJob.ERROR,
            error_msg=str(exc),
            phase='Error',
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        connection.close()


@login_required
def import_fineco(request):
    bank_accounts = Account.objects.filter(account_type=Account.BANK, hidden=False).order_by('name')
    credit_accounts = Account.objects.filter(account_type=Account.CREDIT, hidden=False).order_by('name')
    errors = []

    if request.method == 'POST':
        account_id = request.POST.get('account_id')
        card_account_id = request.POST.get('card_account_id')
        account = Account.objects.filter(pk=account_id, account_type=Account.BANK).first() if account_id else None
        card_account = Account.objects.filter(pk=card_account_id, account_type=Account.CREDIT).first() if card_account_id else None
        uploaded = request.FILES.get('fineco_file')

        if account is None:
            errors.append('Please choose a target bank account.')
        if card_account is None:
            errors.append('Please choose a target credit card account.')
        if not uploaded:
            errors.append('Please choose a PDF file.')
        elif uploaded.size > _MAX_UPLOAD_BYTES:
            errors.append('File is too large (maximum 25 MB).')

        if not errors:
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
                for chunk in uploaded.chunks():
                    tmp.write(chunk)
                tmp_path = tmp.name

            job = ImportJob.objects.create(user=request.user, kind=ImportJob.FINECO)
            thread = threading.Thread(
                target=_run_fineco_import_job,
                args=(job.pk, tmp_path, account.pk, card_account.pk),
                daemon=True,
            )
            thread.start()
            return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import_fineco.html', {
        'bank_accounts': bank_accounts,
        'credit_accounts': credit_accounts,
        'errors': errors,
    })


# ---------------------------------------------------------------------------
# American Express PDF import
# ---------------------------------------------------------------------------

def _run_amex_import_job(job_id, tmp_path, account_id):
    """Run the American Express PDF import in a background thread."""
    # Each thread needs its own DB connection
    connection.close()

    progress_cb = _make_throttled_progress_cb(job_id)

    try:
        ImportJob.objects.filter(pk=job_id).update(status=ImportJob.RUNNING)
        account = Account.objects.get(pk=account_id)
        stats = import_amex_file(tmp_path, account, progress_cb=progress_cb)
        job = ImportJob.objects.get(pk=job_id)
        job.status = ImportJob.DONE
        job.set_result(stats)
        job.phase = 'Done'
        job.save(update_fields=['status', 'result_json', 'phase'])
    except Exception as exc:
        ImportJob.objects.filter(pk=job_id).update(
            status=ImportJob.ERROR,
            error_msg=str(exc),
            phase='Error',
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        connection.close()


@login_required
def import_amex(request):
    credit_accounts = Account.objects.filter(account_type=Account.CREDIT, hidden=False).order_by('name')
    errors = []

    if request.method == 'POST':
        account_id = request.POST.get('account_id')
        account = Account.objects.filter(pk=account_id, account_type=Account.CREDIT).first() if account_id else None
        uploaded = request.FILES.get('amex_file')

        if account is None:
            errors.append('Please choose a target credit card account.')
        if not uploaded:
            errors.append('Please choose a PDF file.')
        elif uploaded.size > _MAX_UPLOAD_BYTES:
            errors.append('File is too large (maximum 25 MB).')

        if not errors:
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
                for chunk in uploaded.chunks():
                    tmp.write(chunk)
                tmp_path = tmp.name

            job = ImportJob.objects.create(user=request.user, kind=ImportJob.AMEX)
            thread = threading.Thread(
                target=_run_amex_import_job,
                args=(job.pk, tmp_path, account.pk),
                daemon=True,
            )
            thread.start()
            return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import_amex.html', {
        'credit_accounts': credit_accounts,
        'errors': errors,
    })


# ---------------------------------------------------------------------------
# Payslip / cedolino PDF import
# ---------------------------------------------------------------------------

def _run_cedolino_import_job(job_id, tmp_path, account_id, post_date):
    """Run the payslip PDF import in a background thread."""
    # Each thread needs its own DB connection
    connection.close()

    progress_cb = _make_throttled_progress_cb(job_id)

    try:
        ImportJob.objects.filter(pk=job_id).update(status=ImportJob.RUNNING)
        account = Account.objects.get(pk=account_id)
        stats = import_cedolino_file(tmp_path, account, post_date, progress_cb=progress_cb)
        job = ImportJob.objects.get(pk=job_id)
        job.status = ImportJob.DONE
        job.set_result(stats)
        job.phase = 'Done'
        job.save(update_fields=['status', 'result_json', 'phase'])
    except Exception as exc:
        ImportJob.objects.filter(pk=job_id).update(
            status=ImportJob.ERROR,
            error_msg=str(exc),
            phase='Error',
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        connection.close()


@login_required
def import_cedolino(request):
    from datetime import date as date_type

    accounts = Account.objects.filter(hidden=False, placeholder=False).order_by('name')
    errors = []

    if request.method == 'POST':
        account_id = request.POST.get('account_id')
        post_date_str = request.POST.get('post_date', '')
        account = Account.objects.filter(pk=account_id).first() if account_id else None
        uploaded = request.FILES.get('cedolino_file')

        post_date = None
        if post_date_str:
            try:
                post_date = date_type.fromisoformat(post_date_str)
            except ValueError:
                pass

        if account is None:
            errors.append('Please choose a target account.')
        if post_date is None:
            errors.append('Please choose a valid post date.')
        if not uploaded:
            errors.append('Please choose a PDF file.')
        elif uploaded.size > _MAX_UPLOAD_BYTES:
            errors.append('File is too large (maximum 25 MB).')

        if not errors:
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
                for chunk in uploaded.chunks():
                    tmp.write(chunk)
                tmp_path = tmp.name

            job = ImportJob.objects.create(user=request.user, kind=ImportJob.CEDOLINO)
            thread = threading.Thread(
                target=_run_cedolino_import_job,
                args=(job.pk, tmp_path, account.pk, post_date),
                daemon=True,
            )
            thread.start()
            return redirect('import_job_status', job_id=job.pk)

    return render(request, 'ledger/import_cedolino.html', {
        'accounts': accounts,
        'default_date': date_type.today().isoformat(),
        'errors': errors,
    })


# ---------------------------------------------------------------------------
# Transaction delete / duplicate
# ---------------------------------------------------------------------------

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
    from datetime import date
    from django.db import transaction as db_transaction
    txn = get_object_or_404(Transaction, pk=txn_id)
    back = _safe_redirect_url(request, request.POST.get('back', ''), 'dashboard')
    with db_transaction.atomic():
        new_txn = Transaction.objects.create(
            post_date=date.today(),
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


# ---------------------------------------------------------------------------
# Transaction edit
# ---------------------------------------------------------------------------

def _parse_finite_decimal(raw_str):
    """Parse a user-supplied decimal string and reject NaN/Infinity."""
    try:
        val = Decimal(raw_str.replace(',', '.'))
    except (InvalidOperation, ValueError, AttributeError):
        raise ValueError('Invalid decimal')
    if not val.is_finite():
        raise ValueError('Non-finite decimal')
    return val


@login_required
def transaction_edit(request, txn_id):
    from datetime import date as date_type

    txn = get_object_or_404(Transaction, pk=txn_id)
    prefs = UserPreferences.for_user(request.user)
    accts_qs = Account.objects if prefs.show_hidden_accounts else Account.objects.filter(hidden=False)
    all_accounts = sorted(accts_qs.select_related('parent'), key=lambda a: a.full_path().lower())
    account_tree = _build_tree()
    back = request.POST.get('back') or request.GET.get('back', '')
    is_partial = bool(request.GET.get('partial') or request.POST.get('partial'))

    errors = []
    if request.method == 'POST':
        post_date_str = request.POST.get('post_date', '').strip()
        description = request.POST.get('description', '').strip()

        # Collect splits: fields named split_N_account, split_N_value, split_N_memo, split_N_quantity, split_N_id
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

        # Validate date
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
                                quantity_num = (existing.quantity_num * (value / existing.value_num)).quantize(Decimal('0.000001'))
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
                return redirect(_safe_redirect_url(request, back, 'dashboard'))

    splits = list(txn.splits.select_related('account').all())
    account_currencies = {str(acc.id): acc.commodity_mnemonic for acc in all_accounts}
    ctx = {
        'txn': txn,
        'splits': splits,
        'all_accounts': all_accounts,
        'account_tree': account_tree,
        'errors': errors,
        'back': back,
        'account_currencies': account_currencies,
        'txn_currency': txn.currency,
    }
    if is_partial:
        return render(request, 'ledger/transaction_edit_partial.html', ctx)
    return render(request, 'ledger/transaction_edit.html', ctx)


# ---------------------------------------------------------------------------
# New transaction
# ---------------------------------------------------------------------------

@login_required
def transaction_new(request, account_id):
    from datetime import date as date_type

    account = get_object_or_404(Account, pk=account_id)
    prefs = UserPreferences.for_user(request.user)
    accts_qs = Account.objects if prefs.show_hidden_accounts else Account.objects.filter(hidden=False)
    all_accounts = accts_qs.order_by('account_type', 'name')
    account_tree = _build_tree()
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
                            post_date=post_date, description=description,
                            currency=account.commodity_mnemonic,
                        )
                        Split.objects.create(transaction=txn, account=account, value_num=amount, memo=memo)
                        Split.objects.create(transaction=txn, account=to_account, value_num=-amount,
                                             quantity_num=to_quantity)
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
                split_data.append((a_id, request.POST.get(f'split_{i}_value', '').strip(),
                                   request.POST.get(f'split_{i}_memo', '').strip()))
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
                        post_date=post_date, description=description,
                        currency=account.commodity_mnemonic,
                    )
                    txn_ccy = account.commodity_mnemonic
                    for acc, value, memo in parsed_splits:
                        quantity_num = None
                        if acc.commodity_mnemonic != txn_ccy:
                            rate = get_price(txn_ccy, acc.commodity_mnemonic, post_date)
                            if rate:
                                quantity_num = value * rate
                        Split.objects.create(transaction=txn, account=acc, value_num=value,
                                             quantity_num=quantity_num, memo=memo)
                request.session['last_txn_date'] = post_date_str
                if request.GET.get('partial') or request.POST.get('partial'):
                    return JsonResponse({'ok': True})
                return redirect('account_register', account_id=account_id)

    default_date = request.session.get('last_txn_date') or date_type.today().isoformat()
    ctx = {
        'account': account,
        'all_accounts': all_accounts,
        'account_tree': account_tree,
        'errors': errors,
        'default_date': default_date,
    }
    return render(request, 'ledger/transaction_new_partial.html', ctx)


@login_required
def transaction_autocomplete(request, account_id):
    from django.http import JsonResponse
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


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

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
    from datetime import date as date_type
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
    account_tree = _build_tree()
    session_key = f'reconcile_{account_id}'
    params = request.session.get(session_key)
    if not params:
        messages.error(request, 'No reconciliation in progress.')
        return redirect('account_register', account_id=account_id)

    statement_date = params['statement_date']
    ending_balance = _parse_finite_decimal(params['ending_balance'])
    include_subaccounts = params.get('include_subaccounts', False)

    account_ids = _get_account_ids(account, include_subaccounts)

    from django.db.models.functions import Coalesce as _C
    starting_balance = (
        Split.objects.filter(account_id__in=account_ids, reconciled=True)
        .aggregate(s=Sum(_C('quantity_num', 'value_num')))['s'] or Decimal('0')
    ) * account.normal_balance

    splits = (
        Split.objects
        .filter(account_id__in=account_ids, reconciled=False,
                transaction__post_date__lte=statement_date)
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
        'account_tree': account_tree,
        'statement_date': statement_date,
        'ending_balance': ending_balance,
        'starting_balance': starting_balance,
        'funds_in': funds_in,
        'funds_out': funds_out,
        'prefs': base_prefs,
    })


@login_required
def reconcile_done(request, account_id):
    from datetime import date as date_type
    from django.db.models.functions import Coalesce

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
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(['POST'])
    split = get_object_or_404(Split, pk=split_id)
    if not split.reconciled:
        from django.http import JsonResponse
        return JsonResponse({'error': 'not_reconciled'}, status=400)
    split.reconciled = False
    split.reconcile_date = None
    split.confirmed = False
    split.save(update_fields=['reconciled', 'reconcile_date', 'confirmed'])
    from django.http import JsonResponse
    return JsonResponse({'ok': True})


@login_required
def split_toggle_confirmed(request, split_id):
    if request.method != 'POST':
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(['POST'])
    split = get_object_or_404(Split, pk=split_id)
    if split.reconciled:
        from django.http import JsonResponse
        return JsonResponse({'error': 'reconciled', 'confirmed': True}, status=400)
    split.confirmed = not split.confirmed
    split.save(update_fields=['confirmed'])
    from django.http import JsonResponse
    return JsonResponse({'confirmed': split.confirmed})


# ---------------------------------------------------------------------------
# Accounts Overview
# ---------------------------------------------------------------------------

@login_required
def accounts_overview(request):
    from collections import defaultdict
    all_accounts = list(Account.objects.all())

    # Direct balances per account — use quantity_num (native commodity) when available
    from django.db.models.functions import Coalesce as _Coalesce
    from django.db.models import F as _F
    direct = defaultdict(lambda: Decimal('0'))
    for row in Split.objects.values('account_id').annotate(
        total=Sum(_Coalesce('quantity_num', 'value_num'))
    ):
        direct[row['account_id']] = row['total'] or Decimal('0')

    # Build tree and compute cumulative balances bottom-up
    by_id = {a.pk: a for a in all_accounts}
    for a in all_accounts:
        a.child_list = []           # must be a separate pass before appending
    children_map = defaultdict(list)
    for a in all_accounts:
        if a.parent_id and a.parent_id in by_id:
            children_map[a.parent_id].append(a.pk)
            by_id[a.parent_id].child_list.append(a)

    cum_cache = {}
    rate_cache = {}
    missing_prices = set()

    def cum_balance(acc_id, visiting=None):
        if acc_id in cum_cache:
            return cum_cache[acc_id]
        if visiting is None:
            visiting = set()
        if acc_id in visiting:
            return Decimal('0')
        visiting.add(acc_id)
        acc = by_id[acc_id]
        total = direct[acc_id]
        for child_id in children_map[acc_id]:
            child = by_id[child_id]
            child_total = cum_balance(child_id, visiting)
            if child_total == Decimal('0'):
                continue
            if child.commodity_mnemonic == acc.commodity_mnemonic:
                total += child_total
            else:
                pair = (child.commodity_mnemonic, acc.commodity_mnemonic)
                if pair not in rate_cache:
                    rate_cache[pair] = get_price(pair[0], pair[1])
                rate = rate_cache[pair]
                if rate is not None:
                    total += child_total * rate
                else:
                    missing_prices.add(f'{pair[0]}/{pair[1]}')
        visiting.remove(acc_id)
        cum_cache[acc_id] = total
        return total

    for a in all_accounts:
        a.cum_balance = cum_balance(a.pk) * a.normal_balance

    # Flatten tree with depth (cycle-safe)
    def flatten(nodes, depth=0, ancestor_has_more=None, seen=None):
        if ancestor_has_more is None:
            ancestor_has_more = []
        if seen is None:
            seen = set()
        result = []
        sorted_nodes = sorted(nodes, key=lambda x: x.name)
        for i, node in enumerate(sorted_nodes):
            if node.pk in seen:
                continue
            seen.add(node.pk)
            is_last = (i == len(sorted_nodes) - 1)
            result.append({
                'account': node,
                'depth': depth,
                'has_children': bool(node.child_list),
                'ancestor_has_more': list(ancestor_has_more),
            })
            if node.child_list:
                result.extend(flatten(node.child_list, depth + 1, ancestor_has_more + [not is_last], seen))
        return result

    raw_roots = [a for a in all_accounts if a.parent_id is None]
    if len(raw_roots) == 1 and (raw_roots[0].placeholder or raw_roots[0].name == 'Root Account'):
        roots = raw_roots[0].child_list
    else:
        roots = raw_roots

    flat = flatten(sorted(roots, key=lambda x: x.name))

    return render(request, 'ledger/accounts.html', {
        'flat': flat,
        'missing_prices': sorted(missing_prices),
        'account_tree': [],  # no sidebar needed
    })


# ---------------------------------------------------------------------------
# Price list / exchange rates
# ---------------------------------------------------------------------------

@login_required
def price_list(request):
    from django.db.models import Max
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
    from datetime import date as date_type, timedelta
    import urllib.parse
    import urllib.request

    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    base = request.POST.get('base', 'EUR').strip().upper()
    if base not in _VALID_CURRENCY_CODES:
        return JsonResponse({'error': f'Invalid base currency: {base}'}, status=400)

    try:
        days = int(request.POST.get('days', '90'))
    except ValueError:
        return JsonResponse({'error': 'Invalid days value'}, status=400)
    if days < _MIN_PRICE_DAYS or days > _MAX_PRICE_DAYS:
        return JsonResponse(
            {'error': f'days must be between {_MIN_PRICE_DAYS} and {_MAX_PRICE_DAYS}'},
            status=400,
        )

    end_date = date_type.today()
    start_date = end_date - timedelta(days=days)
    query = urllib.parse.urlencode({'from': base})
    url = f'https://api.frankfurter.app/{start_date}..{end_date}?{query}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'WebCash/1.0'})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=502)
    rates_by_date = data.get('rates', {})
    created = updated = 0
    for date_str, rates in rates_by_date.items():
        for currency, value in rates.items():
            _, is_new = Price.objects.update_or_create(
                commodity_mnemonic=base,
                currency=currency,
                date=date_str,
                defaults={'value_num': Decimal(str(value)), 'source': 'automatic',
                          'commodity_namespace': 'CURRENCY'},
            )
            if is_new:
                created += 1
            else:
                updated += 1
    return JsonResponse({
        'created': created,
        'updated': updated,
        'dates': len(rates_by_date),
        'message': f'{created} new, {updated} updated across {len(rates_by_date)} trading days.',
    })


@login_required
def saved_reports(request):
    account_tree = _build_tree()
    return render(request, 'ledger/saved_reports.html', {'account_tree': account_tree})


@login_required
def networth_report(request):
    import json as _json
    account_tree = _build_tree()
    all_accounts = list(Account.objects.all())

    ASSET_TYPES  = {Account.ASSET, Account.BANK, Account.CASH, Account.RECEIVABLE, Account.STOCK, Account.MUTUAL}
    LIAB_TYPES   = {Account.LIABILITY, Account.CREDIT, Account.PAYABLE}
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
        'account_tree': account_tree,
        'accounts_data': accounts_json,
        'currencies': CURRENCIES,
        'prefs': prefs,
    })


@login_required
def networth_report_data(request):
    from django.http import JsonResponse
    from datetime import date as date_type
    from calendar import monthrange
    from collections import defaultdict
    from django.db.models.functions import Coalesce

    start_str = request.GET.get('start', '')
    end_str   = request.GET.get('end', '')
    step      = request.GET.get('step', 'month')
    report_currency = request.GET.get('currency', 'EUR').upper()
    account_ids_str = request.GET.get('accounts', '')

    def _parse_date(s):
        from datetime import datetime as _dt
        for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y'):
            try:
                return _dt.strptime(s, fmt).date()
            except ValueError:
                continue
        raise ValueError(f'Cannot parse date: {s}')

    try:
        start = _parse_date(start_str)
        end   = _parse_date(end_str)
    except ValueError:
        return JsonResponse({'error': 'Invalid dates'}, status=400)
    if start > end:
        return JsonResponse({'error': 'Start must be before end'}, status=400)

    account_ids = [int(x) for x in account_ids_str.split(',') if x.strip().isdigit()] if account_ids_str.strip() else []
    if not account_ids:
        return JsonResponse({
            'dates': [], 'assets': [], 'liabilities': [], 'net_worth': [],
            'currency': report_currency, 'missing_prices': [],
        })

    ASSET_TYPES = {Account.ASSET, Account.BANK, Account.CASH, Account.RECEIVABLE, Account.STOCK, Account.MUTUAL}
    LIAB_TYPES  = {Account.LIABILITY, Account.CREDIT, Account.PAYABLE}

    accounts = list(Account.objects.filter(pk__in=account_ids))

    # Generate date series (cap at 500 points)
    dates, current = [], start
    while current <= end and len(dates) < 500:
        dates.append(current)
        current = _next_report_date(current, step)

    # Prefetch all splits for selected accounts (single query)
    splits_by_account = defaultdict(list)
    for s in (Split.objects
              .filter(account_id__in=account_ids)
              .select_related('transaction')
              .order_by('transaction__post_date')):
        amt = s.quantity_num if s.quantity_num is not None else s.value_num
        splits_by_account[s.account_id].append((s.transaction.post_date, amt))

    # Cache exchange rates to avoid repeated DB lookups
    price_cache = {}
    missing_prices = set()

    def cached_price(mnemonic, d):
        if mnemonic == report_currency:
            return Decimal('1')
        key = (mnemonic, d)
        if key not in price_cache:
            price_cache[key] = get_price(mnemonic, report_currency, d)
        return price_cache[key]

    result = {'dates': [], 'assets': [], 'liabilities': [], 'net_worth': []}
    for d in dates:
        assets_total = Decimal('0')
        liab_total   = Decimal('0')
        for acc in accounts:
            native_bal = sum((amt for dt, amt in splits_by_account[acc.pk] if dt <= d), Decimal('0')) * acc.normal_balance
            if native_bal == Decimal('0'):
                continue
            rate = cached_price(acc.commodity_mnemonic, d)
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


# ---------------------------------------------------------------------------
# Income / Expense flow reports
# ---------------------------------------------------------------------------

@login_required
def income_report(request):
    return _flow_report_view(request, 'income')


@login_required
def expense_report(request):
    return _flow_report_view(request, 'expense')


def _flow_report_view(request, mode):
    import json as _json
    account_tree = _build_tree()
    FLOW_TYPES = {Account.INCOME} if mode == 'income' else {Account.EXPENSE}
    all_accounts = list(Account.objects.all())
    accounts_by_id = {a.pk: a for a in all_accounts}

    def has_flow_descendant(acc_id, visited=None):
        if visited is None:
            visited = set()
        if acc_id in visited:
            return False
        visited.add(acc_id)
        a = accounts_by_id.get(acc_id)
        if not a:
            return False
        if a.account_type in FLOW_TYPES:
            return True
        return any(has_flow_descendant(c.pk, visited) for c in all_accounts if c.parent_id == acc_id)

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
        'account_tree': account_tree,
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
    from datetime import date as date_type, timedelta
    from collections import defaultdict

    start_str = request.GET.get('start', '')
    end_str   = request.GET.get('end', '')
    step      = request.GET.get('step', 'month')
    report_currency = request.GET.get('currency', 'EUR').upper()
    account_ids_str = request.GET.get('accounts', '')

    def _parse_date(s):
        from datetime import datetime as _dt
        for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y'):
            try:
                return _dt.strptime(s, fmt).date()
            except ValueError:
                continue
        raise ValueError(f'Cannot parse date: {s}')

    try:
        start = _parse_date(start_str)
        end   = _parse_date(end_str)
    except ValueError:
        return JsonResponse({'error': 'Invalid dates'}, status=400)
    if start > end:
        return JsonResponse({'error': 'Start must be before end'}, status=400)

    FLOW_TYPES = {Account.INCOME} if mode == 'income' else {Account.EXPENSE}

    account_ids = [int(x) for x in account_ids_str.split(',') if x.strip().isdigit()] if account_ids_str.strip() else []
    if not account_ids:
        return JsonResponse({'dates': [], 'categories': [], 'currency': report_currency, 'missing_prices': []})

    accounts = list(Account.objects.filter(pk__in=account_ids, account_type__in=FLOW_TYPES))
    if not accounts:
        return JsonResponse({'dates': [], 'categories': [], 'currency': report_currency, 'missing_prices': []})

    all_accounts_list = list(Account.objects.all())
    accounts_by_id    = {a.pk: a for a in all_accounts_list}

    # Build date intervals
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
    cat_accounts   = {account_to_cat[a.pk].pk: account_to_cat[a.pk] for a in accounts}

    # Transactions with a leg in an Equity account are book-closing entries
    # (year-end zeroing of income/expense into equity), not real flows.
    closing_txn_ids = set(
        Split.objects
        .filter(account__account_type=Account.EQUITY)
        .values_list('transaction_id', flat=True)
    )

    # Prefetch splits for selected accounts
    splits_by_account = defaultdict(list)
    for s in (Split.objects
              .filter(account_id__in=[a.pk for a in accounts])
              .exclude(transaction_id__in=closing_txn_ids)
              .select_related('transaction')
              .order_by('transaction__post_date')):
        amt = s.quantity_num if s.quantity_num is not None else s.value_num
        splits_by_account[s.account_id].append((s.transaction.post_date, amt))

    price_cache = {}
    missing_prices = set()

    def cached_price(mnemonic, d):
        if mnemonic == report_currency:
            return Decimal('1')
        key = (mnemonic, d)
        if key not in price_cache:
            price_cache[key] = get_price(mnemonic, report_currency, d)
        return price_cache[key]

    n = len(interval_starts)
    category_data = defaultdict(lambda: [Decimal('0')] * n)

    for acc in accounts:
        cat       = account_to_cat[acc.pk]
        commodity = acc.commodity_mnemonic
        for i, istart in enumerate(interval_starts):
            iend = interval_starts[i + 1] - timedelta(days=1) if i + 1 < n else end
            period_total = sum(
                (amt for dt, amt in splits_by_account[acc.pk] if istart <= dt <= iend),
                Decimal('0'),
            )
            display = period_total * acc.normal_balance
            if display == Decimal('0'):
                continue
            rate = cached_price(commodity, istart)
            if rate is None:
                missing_prices.add(f'{commodity}/{report_currency}')
                continue
            category_data[cat.pk][i] += display * rate

    result_categories = []
    for cat_id, cat_acc in cat_accounts.items():
        data = [round(float(v), 2) for v in category_data[cat_id]]
        result_categories.append({
            'id':        cat_id,
            'name':      cat_acc.name,
            'full_name': cat_acc.full_path(),
            'data':      data,
            'total':     round(float(sum(category_data[cat_id], Decimal('0'))), 2),
        })

    result_categories.sort(key=lambda c: c['total'], reverse=True)

    return JsonResponse({
        'dates':          [str(d) for d in interval_starts],
        'categories':     result_categories,
        'currency':       report_currency,
        'missing_prices': sorted(missing_prices),
    })


def _next_report_date(d, step):
    from datetime import timedelta
    from calendar import monthrange
    if step == 'day':   return d + timedelta(days=1)
    if step == 'week':  return d + timedelta(weeks=1)
    if step == '2week': return d + timedelta(weeks=2)
    months = {'month': 1, 'quarter': 3, 'halfyear': 6, 'year': 12}.get(step, 1)
    m = d.month + months
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, monthrange(y, m)[1]))


@login_required
def exchange_rate_api(request):
    from django.http import JsonResponse
    from datetime import date as date_type
    frm = request.GET.get('from', '').upper()
    to  = request.GET.get('to', '').upper()
    date_str = request.GET.get('date', '')
    try:
        d = date_type.fromisoformat(date_str) if date_str else date_type.today()
    except ValueError:
        d = date_type.today()
    rate = get_price(frm, to, d)
    if rate is None:
        return JsonResponse({'rate': None, 'error': f'No price found for {frm}/{to}'})
    return JsonResponse({'rate': str(rate), 'from': frm, 'to': to, 'date': str(d)})


# ---------------------------------------------------------------------------
# Account create / edit
# ---------------------------------------------------------------------------

def _account_form_ctx(all_accounts, instance=None, post=None):
    """Build template context for the account form.

    `initial` is a flat dict of field values — always safe to access in templates
    regardless of whether we're creating or editing.
    """
    if post:
        initial = {
            'name': post.get('name', ''),
            'code': post.get('code', ''),
            'account_type': post.get('account_type', ''),
            'parent_id': post.get('parent', ''),
            'description': post.get('description', ''),
            'commodity_namespace': post.get('commodity_namespace', Account.NAMESPACE_CURRENCY),
            'commodity_mnemonic': post.get('commodity_mnemonic', 'EUR'),
            'smallest_fraction': post.get('smallest_fraction', '100'),
            'hidden': post.get('hidden') == '1',
            'placeholder': post.get('placeholder') == '1',
            'notes': post.get('notes', ''),
        }
    elif instance:
        initial = {
            'name': instance.name,
            'code': instance.code,
            'account_type': instance.account_type,
            'parent_id': str(instance.parent_id) if instance.parent_id else '',
            'description': instance.description,
            'commodity_namespace': instance.commodity_namespace,
            'commodity_mnemonic': instance.commodity_mnemonic,
            'smallest_fraction': str(instance.smallest_fraction),
            'hidden': instance.hidden,
            'placeholder': instance.placeholder,
            'notes': instance.notes,
        }
    else:
        initial = {
            'name': '', 'code': '', 'account_type': '', 'parent_id': '',
            'description': '',
            'commodity_namespace': Account.NAMESPACE_CURRENCY,
            'commodity_mnemonic': 'EUR',
            'smallest_fraction': '100',
            'hidden': False, 'placeholder': False, 'notes': '',
        }
    return {
        'all_accounts': all_accounts,
        'type_choices': Account.TYPE_CHOICES,
        'namespace_choices': Account.NAMESPACE_CHOICES,
        'fraction_choices': Account.FRACTION_CHOICES,
        'currencies': CURRENCIES,
        'account': instance,
        'initial': initial,
    }


@login_required
def account_new(request):
    all_accounts = list(Account.objects.order_by('account_type', 'name'))
    errors = []

    if request.method == 'POST':
        errors = _save_account(request, None)
        if not errors:
            messages.success(request, 'Account created.')
            return redirect('accounts_overview')

    ctx = _account_form_ctx(all_accounts, post=request.POST if errors else None)
    ctx['errors'] = errors
    return render(request, 'ledger/account_form.html', ctx)


@login_required
def account_edit(request, account_id):
    acct = get_object_or_404(Account, pk=account_id)
    all_accounts = list(Account.objects.order_by('account_type', 'name'))
    errors = []

    if request.method == 'POST':
        errors = _save_account(request, acct)
        if not errors:
            messages.success(request, 'Account saved.')
            return redirect('accounts_overview')

    ctx = _account_form_ctx(all_accounts, instance=acct, post=request.POST if errors else None)
    ctx['errors'] = errors
    return render(request, 'ledger/account_form.html', ctx)


def _save_account(request, acct):
    errors = []
    name = request.POST.get('name', '').strip()
    if not name:
        errors.append('Account name is required.')
    parent_id = request.POST.get('parent', '').strip()
    parent = None
    if parent_id:
        try:
            parent = Account.objects.get(pk=parent_id)
            if acct:
                if parent.pk == acct.pk:
                    errors.append('An account cannot be its own parent.')
                else:
                    cur = parent
                    visited = set()
                    while cur is not None and cur.pk not in visited:
                        visited.add(cur.pk)
                        if cur.pk == acct.pk:
                            errors.append('Cannot set a descendant account as parent (would create a cycle).')
                            break
                        cur = cur.parent
        except (Account.DoesNotExist, ValueError, TypeError):
            errors.append('Selected parent account does not exist.')

    account_type = request.POST.get('account_type', '').strip()
    valid_types = [t[0] for t in Account.TYPE_CHOICES]
    if account_type not in valid_types:
        errors.append('Invalid account type.')

    if errors:
        return errors

    commodity_namespace = request.POST.get('commodity_namespace', Account.NAMESPACE_CURRENCY)
    commodity_mnemonic = request.POST.get('commodity_mnemonic', 'EUR').strip().upper() or 'EUR'
    try:
        smallest_fraction = int(request.POST.get('smallest_fraction', '100'))
        if smallest_fraction not in [1, 10, 100, 1000]:
            smallest_fraction = 100
    except ValueError:
        smallest_fraction = 100

    if acct is None:
        acct = Account()
    acct.name = name
    acct.code = request.POST.get('code', '').strip()
    acct.account_type = account_type
    acct.parent = parent
    acct.commodity_namespace = commodity_namespace
    acct.commodity_mnemonic = commodity_mnemonic
    acct.smallest_fraction = smallest_fraction
    acct.description = request.POST.get('description', '').strip()
    acct.notes = request.POST.get('notes', '').strip()
    acct.hidden = request.POST.get('hidden') == '1'
    acct.placeholder = request.POST.get('placeholder') == '1'
    acct.save()
    return []


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------

def _apply_preferences_post(prefs, post_data):
    """Validate and apply submitted UserPreferences fields; return list of errors."""
    valid_languages = {k for k, _ in UserPreferences.LANGUAGE_CHOICES}
    valid_date_formats = {k for k, _ in UserPreferences.DATE_FORMAT_CHOICES}
    valid_decimal_seps = {k for k, _ in UserPreferences.DECIMAL_SEP_CHOICES}
    valid_accents = {k for k, _ in UserPreferences.ACCENT_CHOICES}

    errors = []
    language = post_data.get('language', prefs.language)
    date_format = post_data.get('date_format', prefs.date_format)
    decimal_separator = post_data.get('decimal_separator', prefs.decimal_separator)
    accent_color = post_data.get('accent_color', prefs.accent_color)
    currency_symbol = post_data.get('currency_symbol', prefs.currency_symbol).strip()[:5]

    if language not in valid_languages:
        errors.append('Invalid language selection.')
    if date_format not in valid_date_formats:
        errors.append('Invalid date format selection.')
    if decimal_separator not in valid_decimal_seps:
        errors.append('Invalid decimal separator selection.')
    if accent_color not in valid_accents:
        errors.append('Invalid accent color selection.')

    if errors:
        return errors

    prefs.language = language
    prefs.date_format = date_format
    prefs.decimal_separator = decimal_separator
    prefs.currency_symbol = currency_symbol or prefs.currency_symbol
    prefs.currency_before = post_data.get('currency_before') == '1'
    prefs.accent_color = accent_color
    prefs.show_hidden_accounts = post_data.get('show_hidden_accounts') == '1'
    prefs.save()
    return []


@login_required
def preferences(request):
    account_tree = _build_tree()
    prefs = UserPreferences.for_user(request.user)
    saved = False
    if request.method == 'POST':
        errors = _apply_preferences_post(prefs, request.POST)
        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            saved = True
    return render(request, 'ledger/preferences.html', {
        'prefs': prefs,
        'account_tree': account_tree,
        'saved': saved,
    })


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

@login_required
def profile(request):
    user = request.user
    prefs = UserPreferences.for_user(user)
    saved_section = None

    if request.method == 'POST':
        section = request.POST.get('section')

        if section == 'identity':
            user.first_name = request.POST.get('first_name', '').strip()
            user.last_name = request.POST.get('last_name', '').strip()
            new_email = request.POST.get('email', '').strip()
            if new_email and new_email != user.email:
                user.email = new_email
            user.save()
            saved_section = 'identity'

        elif section == 'password':
            from django.contrib.auth import update_session_auth_hash
            current = request.POST.get('current_password', '')
            new1 = request.POST.get('new_password1', '')
            new2 = request.POST.get('new_password2', '')
            if not user.check_password(current):
                messages.error(request, 'Current password is incorrect.')
            elif new1 != new2:
                messages.error(request, 'New passwords do not match.')
            else:
                try:
                    validate_password(new1, user=user)
                except ValidationError as exc:
                    for err in exc.messages:
                        messages.error(request, err)
                else:
                    user.set_password(new1)
                    user.save()
                    update_session_auth_hash(request, user)
                    saved_section = 'password'

        elif section == 'preferences':
            errors = _apply_preferences_post(prefs, request.POST)
            if errors:
                for err in errors:
                    messages.error(request, err)
            else:
                saved_section = 'preferences'

    return render(request, 'ledger/profile.html', {
        'prefs': prefs,
        'saved_section': saved_section,
    })


# ---------------------------------------------------------------------------
# System Settings (staff only)
# ---------------------------------------------------------------------------

@login_required
def system_settings(request):
    if not request.user.is_staff:
        messages.error(request, 'Access denied.')
        return redirect('dashboard')

    sys_settings = SystemSettings.get()
    saved = False

    if request.method == 'POST':
        sys_settings.exchange_rate_api_key = request.POST.get('exchange_rate_api_key', '').strip()
        sys_settings.exchange_rate_provider = request.POST.get('exchange_rate_provider', 'frankfurter')
        sys_settings.base_currency = request.POST.get('base_currency', 'EUR').strip().upper()[:3]
        sys_settings.maintenance_mode = request.POST.get('maintenance_mode') == '1'
        sys_settings.registration_open = request.POST.get('registration_open') == '1'
        sys_settings.notes = request.POST.get('notes', '').strip()
        sys_settings.save()
        saved = True

    return render(request, 'ledger/system_settings.html', {
        'prefs': UserPreferences.for_user(request.user),
        'sys': sys_settings,
        'saved': saved,
        'currencies': CURRENCIES,
    })


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_tree():
    """Return top-level accounts with nested children attached as .child_list.

    GnuCash files contain a single invisible ROOT account at the top level.
    If the only null-parent account is a placeholder (or has type ROOT mapped
    to ASSET with name 'Root Account'), we skip it and promote its children,
    so the sidebar starts at the real Assets/Liabilities/… level.
    """
    all_accounts = list(Account.objects.all())
    by_id = {a.pk: a for a in all_accounts}
    for a in all_accounts:
        a.child_list = []
    raw_roots = []
    for a in all_accounts:
        if a.parent_id and a.parent_id in by_id:
            by_id[a.parent_id].child_list.append(a)
        elif a.parent_id is None:
            raw_roots.append(a)

    # Unwrap the GnuCash invisible root: one placeholder root whose children
    # are the real top-level accounts.
    if len(raw_roots) == 1 and (raw_roots[0].placeholder or raw_roots[0].name == 'Root Account'):
        return raw_roots[0].child_list
    return raw_roots


# ---------------------------------------------------------------------------
# Integrity report
# ---------------------------------------------------------------------------

@login_required
def integrity_report(request):
    from datetime import date, timedelta
    from django.db.models import Count, Q
    from django.db.models.functions import Coalesce

    today = date.today()
    issues = []

    # ── 1. Unbalanced transactions ──────────────────────────────────────────
    all_txns = Transaction.objects.prefetch_related('splits').all()
    unbalanced = []
    for txn in all_txns:
        total = sum(s.value_num for s in txn.splits.all())
        if abs(total) > Decimal('0.005'):
            unbalanced.append({'txn': txn, 'detail': f'sum = {total:+.4f}'})
    if unbalanced:
        issues.append({
            'severity': 'error',
            'title': 'Unbalanced transactions',
            'description': 'Debits do not equal credits — double-entry integrity is broken.',
            'items': [
                {'label': f'{i["txn"].post_date}  {i["txn"].description or "(no description)"}',
                 'detail': i['detail'],
                 'url': f'/transaction/{i["txn"].pk}/edit/'}
                for i in unbalanced
            ],
        })

    # ── 2. Transactions with fewer than 2 splits ───────────────────────────
    lonely = (Transaction.objects
              .annotate(sc=Count('splits'))
              .filter(sc__lt=2)
              .order_by('post_date'))
    if lonely.exists():
        issues.append({
            'severity': 'error',
            'title': 'Transactions with fewer than 2 splits',
            'description': 'Every transaction needs at least two splits for double-entry.',
            'items': [
                {'label': f'{t.post_date}  {t.description or "(no description)"}',
                 'detail': f'{t.splits.count()} split(s)',
                 'url': f'/transaction/{t.pk}/edit/'}
                for t in lonely
            ],
        })

    # ── 3. Splits with zero value ──────────────────────────────────────────
    zero_splits = (Split.objects
                   .filter(value_num=0)
                   .select_related('transaction', 'account')
                   .order_by('transaction__post_date'))
    if zero_splits.exists():
        issues.append({
            'severity': 'warning',
            'title': 'Zero-value splits',
            'description': 'Splits with amount = 0 are usually data entry errors.',
            'items': [
                {'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                 'detail': f'account: {s.account.name}',
                 'url': f'/transaction/{s.transaction.pk}/edit/'}
                for s in zero_splits
            ],
        })

    # ── 4. Dates far in the past (before 1990) ─────────────────────────────
    ancient_cutoff = date(1990, 1, 1)
    ancient = (Transaction.objects
               .filter(post_date__lt=ancient_cutoff)
               .order_by('post_date'))
    if ancient.exists():
        issues.append({
            'severity': 'warning',
            'title': 'Transactions dated before 1990',
            'description': 'Unusually old dates may indicate import errors.',
            'items': [
                {'label': f'{t.post_date}  {t.description or "(no description)"}',
                 'detail': '',
                 'url': f'/transaction/{t.pk}/edit/'}
                for t in ancient
            ],
        })

    # ── 5. Future dates ────────────────────────────────────────────────────
    future = (Transaction.objects
              .filter(post_date__gt=today)
              .order_by('post_date'))
    if future.exists():
        issues.append({
            'severity': 'warning',
            'title': 'Transactions dated in the future',
            'description': 'Post dates beyond today may be typos.',
            'items': [
                {'label': f'{t.post_date}  {t.description or "(no description)"}',
                 'detail': f'{(t.post_date - today).days} day(s) ahead',
                 'url': f'/transaction/{t.pk}/edit/'}
                for t in future
            ],
        })

    # ── 6. Missing description ─────────────────────────────────────────────
    no_desc = (Transaction.objects
               .filter(Q(description='') | Q(description__isnull=True))
               .order_by('post_date'))
    if no_desc.exists():
        issues.append({
            'severity': 'info',
            'title': 'Transactions without a description',
            'description': 'Empty descriptions make it harder to identify transactions later.',
            'items': [
                {'label': f'{t.post_date}  (no description)',
                 'detail': f'{t.splits.count()} split(s)',
                 'url': f'/transaction/{t.pk}/edit/'}
                for t in no_desc
            ],
        })

    # ── 7. Splits on placeholder accounts ─────────────────────────────────
    placeholder_splits = (Split.objects
                          .filter(account__placeholder=True)
                          .select_related('transaction', 'account')
                          .order_by('transaction__post_date'))
    if placeholder_splits.exists():
        issues.append({
            'severity': 'error',
            'title': 'Splits assigned to placeholder accounts',
            'description': 'Placeholder accounts are category headers and should not hold transactions.',
            'items': [
                {'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                 'detail': f'account: {s.account.name}',
                 'url': f'/transaction/{s.transaction.pk}/edit/'}
                for s in placeholder_splits
            ],
        })

    # ── 8. Splits on hidden accounts ───────────────────────────────────────
    hidden_splits = (Split.objects
                     .filter(account__hidden=True)
                     .select_related('transaction', 'account')
                     .order_by('transaction__post_date'))
    if hidden_splits.exists():
        issues.append({
            'severity': 'info',
            'title': 'Splits assigned to hidden accounts',
            'description': 'Hidden accounts are excluded from the sidebar; verify these are intentional.',
            'items': [
                {'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                 'detail': f'account: {s.account.name}',
                 'url': f'/transaction/{s.transaction.pk}/edit/'}
                for s in hidden_splits
            ],
        })

    # ── 9. Suspense / Imbalance accounts have splits ──────────────────────
    suspense_splits = (Split.objects
                       .filter(account__name__icontains='imbalance')
                       .select_related('transaction', 'account')
                       .order_by('transaction__post_date'))
    if suspense_splits.exists():
        issues.append({
            'severity': 'error',
            'title': 'Transactions routed through Imbalance account',
            'description': 'GnuCash uses an Imbalance account when a transaction could not be balanced on import. These need a real counterpart account.',
            'items': [
                {'label': f'{s.transaction.post_date}  {s.transaction.description or "(no description)"}',
                 'detail': f'account: {s.account.name}  amount: {s.value_num:+.2f}',
                 'url': f'/transaction/{s.transaction.pk}/edit/'}
                for s in suspense_splits
            ],
        })

    # ── 10. Possible duplicate transactions ────────────────────────────────
    from collections import defaultdict
    seen = defaultdict(list)
    for txn in Transaction.objects.prefetch_related('splits').order_by('post_date'):
        key = (txn.post_date, (txn.description or '').strip().lower(),
               abs(sum(s.value_num for s in txn.splits.all() if s.value_num > 0)))
        seen[key].append(txn)
    duplicates = [group for group in seen.values() if len(group) > 1]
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

    account_tree = _build_tree()
    return render(request, 'ledger/integrity_report.html', {
        'account_tree': account_tree,
        'issues': issues,
        'total_txns': Transaction.objects.count(),
        'total_splits': Split.objects.count(),
    })
