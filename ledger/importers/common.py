"""Shared helpers for PDF statement and payslip importers."""
from datetime import date
from decimal import Decimal, InvalidOperation

from django.db import transaction as db_transaction

from ledger.models import Account, Split, Transaction, get_price


def parse_short_date(short_date):
    """Convert 'DD.MM.YY' to a date object."""
    day, month, year = short_date.split(".")
    year_full = int(year) + (2000 if int(year) < 50 else 1900)
    return date(year_full, int(month), int(day))


def parse_italian_amount(amount_str):
    """Convert Italian-format amount (e.g. '1.234,56') to Decimal, or None if blank."""
    if not amount_str or not amount_str.strip():
        return None
    try:
        val = Decimal(amount_str.strip().replace(".", "").replace(",", "."))
        return val if val.is_finite() else None
    except InvalidOperation:
        return None


def is_imbalance_account(account):
    """Return True if account is an auto-created Imbalance suspense account."""
    return account.name.lower().startswith("imbalance")


def suggest_counterpart_account(account, description):
    """Reuse the counterpart account from a past transaction with the same description.

    Skips Imbalance-* accounts so previously uncategorized rows are not
    mistakenly reported as auto-categorized on subsequent imports.
    """
    if not description:
        return None
    candidates = (
        Split.objects
        .filter(account=account, transaction__description__iexact=description)
        .prefetch_related('transaction__splits__account')
        .order_by('-transaction__post_date')
    )
    for split in candidates:
        others = [s for s in split.transaction.splits.all() if s.account_id != account.pk]
        if len(others) == 1 and not is_imbalance_account(others[0].account):
            return others[0].account
    return None


def get_or_create_imbalance_account(currency):
    account, _ = Account.objects.get_or_create(
        name=f'Imbalance-{currency}',
        parent=None,
        defaults=dict(account_type=Account.EXPENSE, commodity_mnemonic=currency),
    )
    return account


def create_two_split_transaction(
    *,
    guid,
    post_date,
    description,
    currency,
    primary_account,
    primary_amount,
    counterpart_account,
    primary_memo='',
):
    """Atomically create a balanced two-split transaction with cross-currency support."""
    counterpart_value = -primary_amount
    counterpart_qty = None
    if counterpart_account.commodity_mnemonic != currency:
        rate = get_price(currency, counterpart_account.commodity_mnemonic, post_date)
        if rate is not None:
            counterpart_qty = counterpart_value * rate

    with db_transaction.atomic():
        txn = Transaction.objects.create(
            guid=guid,
            post_date=post_date,
            description=description,
            currency=currency,
        )
        Split.objects.create(
            transaction=txn,
            account=primary_account,
            value_num=primary_amount,
            memo=primary_memo,
        )
        Split.objects.create(
            transaction=txn,
            account=counterpart_account,
            value_num=counterpart_value,
            quantity_num=counterpart_qty,
        )
    return txn
