# PDF statement & payslip import

Besides GnuCash XML, WebCash can read three kinds of PDF documents and turn
each line into a balanced two-split transaction:

| Importer | Source document | Module | Menu entry |
|---|---|---|---|
| Fineco | Fineco quarterly bank statement (checking + credit card) | `ledger/fineco_import.py` | File → Import Fineco statement (PDF)… |
| American Express | Amex Italy monthly card statement | `ledger/amex_import.py` | File → Import American Express statement (PDF)… |
| Payslip (*cedolino*) | Italian payslip / *busta paga* | `ledger/cedolino_import.py` | File → Import payslip / cedolino (PDF)… |

All three parse text with **pdfplumber**, run in a background thread with a
progress bar (see [architecture.md](architecture.md#asynchronous-imports)), and
are idempotent: each row's GUID is derived from its own fields, so re-importing
the same document creates nothing new.

## How counterpart accounts are guessed

None of these PDFs say which category each line belongs to. For every row the
importer posts one split to the account you chose, and picks the counterpart by
looking for a **past transaction with the same description on that account** and
reusing its counterpart. When nothing matches, it falls back to an
`Imbalance-<currency>` account (created on demand) so unmatched rows are easy to
find and recategorize later.

In practice: categorize each new payee once by hand, and subsequent imports of
the same payee land in the right account automatically.

## Fineco

1. **File → Import Fineco statement (PDF)…** (`/import/fineco/`).
2. Choose a target **Bank** account (for the *Movimenti* / checking section)
   and a target **Credit Card** account (for the *Carte di credito* section),
   then upload the PDF.
3. The importer reads both sections and posts each row against the matching
   account.

Only accounts of type Bank and Credit Card (and not hidden) appear in the two
pickers.

## American Express

1. **File → Import American Express statement (PDF)…** (`/import/amex/`).
2. Choose the target **Credit Card** account and upload the PDF.
3. Purchases and fees are posted as charges; reversals/refunds marked `CR` and
   the monthly direct-debit settlement line (`ADDEBITO IN C/C SALVO BUON FINE`)
   are posted with the sign flipped, since from the card's point of view they
   reduce the balance owed.

## Payslip (cedolino)

A payslip has no date or account of its own, so you supply both:

1. **File → Import payslip / cedolino (PDF)…** (`/import/cedolino/`).
2. Choose a target account to use as a **clearing/hub account**, pick the
   **post date**, and upload the PDF.
3. Each recognized line becomes a transaction on that date against the hub
   account:
   - **Competenze** (earnings) are booked positive on the hub;
   - **Trattenute** (deductions) and **Netto a pagare** are booked negative.

   With counterparts assigned, the hub account nets to roughly zero once a full
   payslip is entered.

The payslip is a two-column table (TRATTENUTE / COMPETENZE); the parser matches
each wanted line by a code/keyword regex and reads its amount from the column it
sits under, tolerating the rotated watermark that bleeds into the extracted
text.

## After importing

Because unmatched rows land in `Imbalance-<currency>`, open that account after a
first import and move each split to its real category by editing the
transaction. The next import of the same payee will then be categorized
automatically.
