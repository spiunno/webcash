"""
Parse an Italian payslip ("cedolino"/"busta paga") PDF and load its relevant
lines into the database.

Unlike the bank/card statements, a payslip has no date or account of its own
that we can post against: the caller chooses both a target account and a post
date in the import form. Every selected payslip line then becomes a balanced
two-split Transaction on that date:

  - the chosen account acts as a hub/clearing account, and
  - the counterpart (the "real" income/expense/bank account) is guessed from a
    past transaction with the same description on the hub account, falling back
    to an 'Imbalance-<currency>' account when nothing matches.

Sign convention on the hub account (so the clearing account nets to ~zero once
a full payslip is entered):

  - "Competenze" (earnings, COMPETENZE column) are booked positive on the hub
    (credited from an income account);
  - "Trattenute" (deductions, TRATTENUTE column) and "Netto a pagare" are booked
    negative on the hub (paid out to a tax/expense account or the bank).

The payslip is a two-column table (TRATTENUTE / COMPETENZE), and a rotated
watermark on the left margin bleeds mirrored text into the extracted lines, so
we can't anchor on the start of a line. Instead each wanted line is matched by
a code/keyword regex anywhere in the line, and its amount is picked by the
x-position of the column it sits under (column anchors are read from the table
header, so the parser tolerates small horizontal shifts).

Rows have no stable identifier of their own, so a guid is derived from the
target account, post date, line key and amount — re-importing the same payslip
against the same account/date is therefore a no-op.
"""
import re
import uuid
from decimal import Decimal, InvalidOperation

import pdfplumber

from .fineco_import import _get_or_create_imbalance_account, _suggest_counterpart_account
from .models import Split, Transaction

CEDOLINO_NAMESPACE = uuid.NAMESPACE_URL

# An Italian-formatted amount token, e.g. "13519,29", "1.234,56", "-24,20".
# Note the exactly-two decimals: it deliberately rejects the 5/6-decimal rates
# and unit values that also appear on payslip lines (e.g. "540,77160").
AMOUNT_TOKEN = re.compile(r"^-?\d[\d.]*,\d{2}$")

EARNING = "earning"      # COMPETENZE column, booked positive on the hub
DEDUCTION = "deduction"  # TRATTENUTE column, booked negative on the hub
NET = "net"              # "Netto a pagare", booked negative on the hub

# Each spec matches one payslip line. `pattern` is searched (case-insensitively)
# anywhere in the line's text; `label` becomes the transaction description, kept
# stable across months so counterpart-account guessing works. Order matters only
# where one pattern could match another's line — here the "Rata ADD.COMUNALE"
# and "ACCONTO ADD. COMUNALE" patterns are mutually exclusive by design.
LINE_SPECS = [
    ("competenze_mensili",     "Competenze mensili",           r"COMPETENZE\s+MENSILI",        EARNING),
    ("welfare",                "Welfare",                      r"Welfare",                     EARNING),
    ("rimborso_spese",         "Rimborso spese",               r"RIMBORSO\s+SPESE",            EARNING),
    ("retribuzione_variabile", "Retribuzione variabile",       r"RETRIBUZIONE\s+VARIABILE",    EARNING),
    ("cpdel",                  "Trattenuta C.P.D.E.L.",        r"C\.?P\.?D\.?E\.?L",           DEDUCTION),
    ("contr_ent",              "Trattenuta Contr.Ent.",        r"CONTR\.?\s*ENT",              DEDUCTION),
    ("fdo_cred",               "Trattenuta F.DO Cred.",        r"F\.?\s*DO\s+CRED",            DEDUCTION),
    ("cont_agg_438",           "Cont.Agg. L.438/92",           r"CONT\.?\s*AGG\.?\s*L\.?\s*438", DEDUCTION),
    ("irpef",                  "IRPEF",                        r"IRPEF",                       DEDUCTION),
    ("add_regionale",          "Addizionale regionale",        r"ADD\.?\s*REGIONALE",          DEDUCTION),
    ("acconto_add_comunale",   "Acconto addizionale comunale", r"ACCONTO\s+ADD\.?\s*COMUNALE", DEDUCTION),
    ("add_comunale",           "Addizionale comunale",         r"Rata\s+ADD\.?\s*COMUNALE",    DEDUCTION),
    ("trattenuta_device",      "Trattenuta device",            r"TRATTENUTA\s+DEVICE",         DEDUCTION),
    ("quota_tfr",              "Quota TFR Fondo",              r"Quota\s+TFR",                 DEDUCTION),
    ("netto",                  "Netto a pagare",               None,                           NET),
]

COLUMN_FOR_KIND = {EARNING: "competenze", DEDUCTION: "trattenute"}


def _parse_amount(amount_str):
    """Convert an Italian-format amount (e.g. '1.234,56') to a Decimal, or None."""
    if not amount_str or not amount_str.strip():
        return None
    try:
        return Decimal(amount_str.replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None


def _group_lines(words):
    """Group extracted words into visual lines keyed by rounded vertical position."""
    lines = {}
    for w in words:
        key = round(float(w["top"]) / 3)
        lines.setdefault(key, []).append(w)
    return [sorted(lines[k], key=lambda w: float(w["x0"])) for k in sorted(lines)]


def _find_column_anchors(lines):
    """
    Read the table header to get the right-edge x of the DATO BASE, TRATTENUTE
    and COMPETENZE columns. Amounts are right-aligned, so an amount belongs to
    whichever column anchor its right edge (x1) is closest to.
    """
    for words in lines:
        texts = {w["text"] for w in words}
        if "TRATTENUTE" in texts and "COMPETENZE" in texts:
            anchors = {}
            for w in words:
                if w["text"] == "BASE":
                    anchors["dato_base"] = float(w["x1"])
                elif w["text"] == "TRATTENUTE":
                    anchors["trattenute"] = float(w["x1"])
                elif w["text"] == "COMPETENZE":
                    anchors["competenze"] = float(w["x1"])
            if "trattenute" in anchors and "competenze" in anchors:
                return anchors
    return None


def _nearest_column(x1, anchors):
    return min(anchors, key=lambda col: abs(x1 - anchors[col]))


def _amounts_by_column(words, anchors):
    """Map each amount token on a line to the column it sits under."""
    by_col = {}
    for w in words:
        if AMOUNT_TOKEN.match(w["text"]):
            col = _nearest_column(float(w["x1"]), anchors)
            by_col[col] = _parse_amount(w["text"])
    return by_col


def _extract_netto(lines, anchors):
    """
    "Netto a pagare" sits in its own box below the table, on the payment line
    (next to the IBAN). Find the NETTO A PAGARE header, then take the first
    amount below it that falls in the netto/competenze column band.
    """
    pagare_top = None
    for words in lines:
        for w in words:
            if w["text"] in ("PAGARE", "NETTO"):
                pagare_top = float(w["top"])
                break
        if pagare_top is not None:
            break
    if pagare_top is None:
        return None

    band_left = anchors["competenze"] - 40
    for words in lines:
        if not words or float(words[0]["top"]) <= pagare_top:
            continue
        for w in words:
            if AMOUNT_TOKEN.match(w["text"]) and float(w["x1"]) >= band_left:
                return _parse_amount(w["text"])
    return None


def extract_rows(pdf_path):
    """
    Extract the wanted payslip lines as a list of dicts:
        {key, label, kind, amount, raw}
    `raw` is the source line text (stored as the split memo for traceability).
    A spec with no match on the payslip is simply omitted.
    """
    found = {}

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            words = page.extract_words()
            if not words:
                continue
            lines = _group_lines(words)
            anchors = _find_column_anchors(lines)
            if anchors is None:
                continue

            line_texts = [(" ".join(w["text"] for w in words_), words_) for words_ in lines]

            for key, label, pattern, kind in LINE_SPECS:
                if key in found:
                    continue

                if kind is NET:
                    amount = _extract_netto(lines, anchors)
                    if amount is not None:
                        found[key] = {"key": key, "label": label, "kind": kind,
                                      "amount": amount, "raw": label}
                    continue

                regex = re.compile(pattern, re.IGNORECASE)
                column = COLUMN_FOR_KIND[kind]
                for text, words_ in line_texts:
                    if not regex.search(text):
                        continue
                    amount = _amounts_by_column(words_, anchors).get(column)
                    if amount is not None:
                        found[key] = {"key": key, "label": label, "kind": kind,
                                      "amount": amount, "raw": text.strip()}
                    break

    # Preserve the LINE_SPECS order for a predictable register/progress display.
    return [found[key] for key, *_ in LINE_SPECS if key in found]


def import_file(pdf_path, account, post_date, progress_cb=None):
    """
    Import a payslip PDF: each wanted line becomes a balanced two-split
    Transaction posted on `post_date`, with the chosen `account` as the hub and
    the counterpart guessed from history (or an Imbalance account).

    Returns a dict with counts of created/skipped transactions, how many were
    auto-categorized vs routed to Imbalance, the residual left on the hub
    account (0 means the selected lines balanced exactly), and any lines the
    parser expected but couldn't find.

    progress_cb(phase, current, total) is called periodically when provided.
    """
    def _cb(phase, current, total):
        if progress_cb:
            progress_cb(phase, current, total)

    _cb("Reading PDF", 0, 1)
    rows = extract_rows(pdf_path)
    _cb("Reading PDF", 1, 1)

    currency = account.commodity_mnemonic
    found_keys = {row["key"] for row in rows}
    stats = {
        "transactions_created": 0,
        "transactions_skipped": 0,
        "categorized": 0,
        "uncategorized": 0,
        "clearing_residual": "0.00",
        "missing_lines": [label for key, label, *_ in LINE_SPECS if key not in found_keys],
    }

    residual = Decimal("0")
    total = len(rows)
    _cb("Importing payslip", 0, total)

    for i, row in enumerate(rows):
        amount = row["amount"]
        # Earnings credit the hub (money in); deductions and net pay debit it.
        hub_value = amount if row["kind"] == EARNING else -amount
        residual += hub_value
        description = row["label"]

        guid = uuid.uuid5(
            CEDOLINO_NAMESPACE,
            f"cedolino:{account.pk}:{post_date.isoformat()}:{row['key']}:{amount}",
        )

        if Transaction.objects.filter(guid=guid).exists():
            stats["transactions_skipped"] += 1
            _cb("Importing payslip", i + 1, total)
            continue

        counterpart = _suggest_counterpart_account(account, description)
        if counterpart is not None:
            stats["categorized"] += 1
        else:
            counterpart = _get_or_create_imbalance_account(currency)
            stats["uncategorized"] += 1

        txn = Transaction.objects.create(
            guid=guid, post_date=post_date, description=description, currency=currency,
        )
        Split.objects.create(transaction=txn, account=account, value_num=hub_value, memo=row["raw"])
        Split.objects.create(transaction=txn, account=counterpart, value_num=-hub_value)
        stats["transactions_created"] += 1

        _cb("Importing payslip", i + 1, total)

    stats["clearing_residual"] = f"{residual:.2f}"
    return stats
