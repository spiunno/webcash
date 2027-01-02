"""
Parse an American Express Italy ("Blu American Express" / Carta Platinum/Gold
Credit) monthly statement PDF and load its transactions into a single
Credit Card account.

The statement lists, in euro, every purchase/fee posted in the period,
reversals/refunds marked with ``CR`` (on the same line or on a continuation
line in the right-hand amount column), plus one "ADDEBITO IN C/C SALVO BUON
FINE" line: the direct-debit payment taken from the linked checking account to
settle the previous statement. From the card account's point of view both
payments and ``CR`` reversals/refunds are credits that reduce the balance owed,
so they are parsed with the sign flipped relative to ordinary purchases/fees.

Rows have no stable identifier of their own, so a guid is derived from the
row's fields — re-importing the same statement is therefore a no-op.
"""
import re
import uuid
from decimal import Decimal

import pdfplumber

from .importers.common import (
    create_two_split_transaction,
    get_or_create_imbalance_account as _get_or_create_imbalance_account,
    parse_italian_amount as _parse_amount,
    parse_short_date as _parse_short_date,
    suggest_counterpart_account as _suggest_counterpart_account,
)
from .models import Transaction

AMEX_NAMESPACE = uuid.NAMESPACE_URL

CARD_NUMBER_PATTERN = re.compile(r"\b(?P<carta>[xX]{4}-[xX]{6}-\d+)\b")
TRANSACTIONS_HEADER = re.compile(r"^Data\s+Contabilizzata in\s+Descrizione dell'operazione")
INTERESSI_HEADER = "INTERESSI, ALTRI ADDEBITI E ACCREDITI"
SECTION_END_MARKERS = ("Cashback",)

TRANSACTION_PATTERN = re.compile(
    r"^(?P<data_operazione>\d{2}\.\d{2}\.\d{2})\s+"
    r"(?P<data_registrazione>\d{2}\.\d{2}\.\d{2})\s+"
    r"(?P<descrizione>.+?)"
    r"(?:\s+-?(?:\d[\d,]*\.\d{2}|\d[\d.]*,\d{2}))?"  # optional foreign-currency amount (e.g. "58.41" or "1.417,50")
    r"\s+(?P<importo>-?\d[\d.]*,\d{2})(?P<cr>\s*CR)?$"
)
TOTAL_SPESE_PATTERN = re.compile(r"^Totale nuove spese.*?(?P<importo>-?\d[\d.]*,\d{2})(?P<cr>\s*CR)?$")
TOTAL_INTERESSI_PATTERN = re.compile(r"^Totale interessi.*?(?P<importo>-?\d[\d.]*,\d{2})(?P<cr>\s*CR)?$")
CREDIT_MARKER_PATTERN = re.compile(r"(?:^|\s)CR$")

PAYMENT_MARKER = "ADDEBITO IN C/C"


def _extract_page_lines(page):
    """Yield (line_text, has_credit_marker) pairs for a PDF page.

    When pdfplumber's ``extract_text_lines`` and numeric ``width`` are available
    (real PDF pages), a trailing ``CR`` is only treated as a credit marker if it
    sits in the right-hand amount column (x1 >= 75% of page width), preventing
    false positives from text in the description column (e.g. province code CR).
    """
    width = getattr(page, "width", None)
    if hasattr(page, "extract_text_lines") and isinstance(width, (int, float)) and width > 0:
        right_col_min_x = width * 0.75
        for tl in page.extract_text_lines(strip=True, return_chars=False) or []:
            text = (tl.get("text") or "").strip()
            if not text:
                continue
            has_cr = bool(
                CREDIT_MARKER_PATTERN.search(text)
                and tl.get("x1", 0) >= right_col_min_x
            )
            yield text, has_cr
        return

    text = page.extract_text() or ""
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        yield line, bool(CREDIT_MARKER_PATTERN.search(line))


def _mark_row_credit(row):
    """Mark a parsed transaction row as a credit/reversal (negative importo)."""
    if row["importo"] > 0:
        row["importo"] = -row["importo"]
    if not row["is_payment"] and not row["importo_str"].startswith("-"):
        row["importo_str"] = f"-{row['importo_str']}"
    row["is_credit"] = True


def extract_rows(pdf_path):
    """
    Extract raw transaction rows (Italian-formatted dates/amounts) plus the
    statement's own section totals (for sanity-checking) and the masked card
    number, from the "Operazioni contabilizzate" section of the PDF.
    """
    rows = []
    totals = []  # list of (section, Decimal) tuples
    in_section = False
    section = "spese"
    card_number = ""
    last_row = None
    last_total_idx = None
    pending_interessi_end = False

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            for line, has_cr in _extract_page_lines(page):
                if pending_interessi_end:
                    if has_cr and last_total_idx is not None:
                        sec, val = totals[last_total_idx]
                        if val > 0:
                            totals[last_total_idx] = (sec, -val)
                    return rows, totals, card_number

                if not card_number:
                    m = CARD_NUMBER_PATTERN.search(line)
                    if m:
                        card_number = m.group("carta")

                if not in_section:
                    if TRANSACTIONS_HEADER.match(line):
                        in_section = True
                    continue

                if TRANSACTIONS_HEADER.match(line) or line == "operazione data":
                    last_row = None
                    last_total_idx = None
                    continue
                if any(line.startswith(marker) for marker in SECTION_END_MARKERS):
                    return rows, totals, card_number
                if line == INTERESSI_HEADER:
                    section = "interessi"
                    last_row = None
                    last_total_idx = None
                    continue

                total_match = TOTAL_SPESE_PATTERN.match(line) or TOTAL_INTERESSI_PATTERN.match(line)
                if total_match:
                    total_val = _parse_amount(total_match.group("importo"))
                    if total_val is not None:
                        if total_match.group("cr") and total_val > 0:
                            total_val = -total_val
                        totals.append((section, total_val))
                        last_total_idx = len(totals) - 1
                    else:
                        last_total_idx = None
                    last_row = None
                    if section == "interessi":
                        pending_interessi_end = True
                    continue

                m = TRANSACTION_PATTERN.match(line)
                if m:
                    descrizione = m.group("descrizione").strip()
                    importo = _parse_amount(m.group("importo"))
                    if importo is None:
                        last_row = None
                        last_total_idx = None
                        continue
                    is_payment = PAYMENT_MARKER in descrizione.upper()
                    is_credit = bool(m.group("cr")) or importo < 0
                    if is_payment and importo > 0:
                        importo = -importo
                    row = {
                        "data_operazione": m.group("data_operazione"),
                        "data_registrazione": m.group("data_registrazione"),
                        "descrizione": descrizione,
                        "importo": importo,
                        "importo_str": m.group("importo"),
                        "section": section,
                        "is_payment": is_payment,
                        "is_credit": is_credit or is_payment,
                    }
                    if is_credit:
                        _mark_row_credit(row)
                    rows.append(row)
                    last_row = row
                    last_total_idx = None
                    continue

                if has_cr:
                    if last_row is not None:
                        _mark_row_credit(last_row)
                    elif last_total_idx is not None:
                        sec, val = totals[last_total_idx]
                        if val > 0:
                            totals[last_total_idx] = (sec, -val)
                        last_total_idx = None

    return rows, totals, card_number


def _validate_totals(rows, totals):
    """Compare the PDF's own per-section totals against the extracted rows."""
    warnings = []
    for section, expected in totals:
        actual = sum(
            (r["importo"] for r in rows if r["section"] == section and not r["is_payment"]),
            Decimal("0"),
        )
        if actual != expected:
            warnings.append(
                f"{section}: statement total {expected:.2f} but extracted rows sum to {actual:.2f}"
            )
    return warnings


def _import_rows(rows, account, card_number, stats, _cb):
    currency = account.commodity_mnemonic
    _cb('Importing card transactions', 0, len(rows))
    seen_counts = {}

    for i, row in enumerate(rows):
        amount = row['importo']
        description = row['descrizione']
        post_date = _parse_short_date(row['data_operazione'])

        # Rows have no id of their own; an occurrence index disambiguates
        # genuinely repeated rows (e.g. two identical same-day charges) from
        # a rescan of the same statement, which reproduces the same sequence.
        key = (row['data_operazione'], row['data_registrazione'], row['importo_str'], description)
        occurrence = seen_counts.get(key, 0)
        seen_counts[key] = occurrence + 1

        guid = uuid.uuid5(
            AMEX_NAMESPACE,
            f"amex:{account.pk}:{row['data_operazione']}:{row['data_registrazione']}:"
            f"{row['importo_str']}:{description}:{occurrence}",
        )

        if Transaction.objects.filter(guid=guid).exists():
            stats['transactions_skipped'] += 1
            _cb('Importing card transactions', i + 1, len(rows))
            continue

        counterpart = _suggest_counterpart_account(account, description)
        if counterpart is not None:
            stats['categorized'] += 1
        else:
            counterpart = _get_or_create_imbalance_account(currency)
            stats['uncategorized'] += 1

        # A positive importo is a purchase/fee (increases what's owed); a
        # negative one (the ADDEBITO IN C/C payment row) is a credit. The
        # card account is a liability, so a purchase is a negative split
        # there (see Account.normal_balance).
        create_two_split_transaction(
            guid=guid,
            post_date=post_date,
            description=description,
            currency=currency,
            primary_account=account,
            primary_amount=-amount,
            counterpart_account=counterpart,
            primary_memo=card_number,
        )
        stats['transactions_created'] += 1

        _cb('Importing card transactions', i + 1, len(rows))


def import_file(pdf_path, account, progress_cb=None):
    """
    Import an American Express statement PDF into `account` (a Credit Card
    account). Returns a dict with counts of created/skipped transactions,
    how many were auto-categorized, and any statement-total mismatches.

    progress_cb(phase, current, total) is called periodically when provided.
    """
    def _cb(phase, current, total):
        if progress_cb:
            progress_cb(phase, current, total)

    _cb('Reading PDF', 0, 1)
    rows, totals, card_number = extract_rows(pdf_path)
    _cb('Reading PDF', 1, 1)

    stats = {
        'transactions_created': 0, 'transactions_skipped': 0,
        'categorized': 0, 'uncategorized': 0,
        'total_warnings': [],
    }

    stats['total_warnings'] = _validate_totals(rows, totals)
    _import_rows(rows, account, card_number, stats, _cb)

    return stats
