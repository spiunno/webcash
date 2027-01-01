# GnuCash XML Import

## Supported file formats

| Format | Extension | Notes |
|---|---|---|
| GnuCash XML (plain) | `.gnucash`, `.xml` | Standard uncompressed export |
| GnuCash XML (compressed) | `.gnucash`, `.gz` | Default GnuCash save format — detected automatically by magic bytes |

The importer reads the file header to detect gzip compression and decompresses
boundedly (up to 100 MB decompressed; web uploads are capped at 25 MB). You do
not need to decompress the file first.

## How to import

### Via the web UI

1. Sign in and choose **File → Import GnuCash file…** (or go to `/import/`).
2. Choose your `.gnucash` file and click **Import**.
3. The import runs in the background with a throttled progress bar; when it
   finishes, a summary reports how many accounts and transactions were created
   or skipped.

### Via the command line

```bash
python manage.py shell -c "
from ledger.gnucash_import import import_file
stats = import_file('/path/to/your-file.gnucash')
print(stats)
"
```

`import_file` returns a dict:

```python
{
  'accounts_created': 42,
  'accounts_skipped': 0,
  'transactions_created': 1839,
  'transactions_skipped': 0,
}
```

## Idempotency

Every account and transaction is keyed on its **GnuCash GUID** (a UUID stored
in `act:id` / `trn:id`). Re-importing the same file skips any transaction whose
GUID already exists in the database so existing edits, cleared flags, and
reconciliations are never overwritten. Accounts use `get_or_create` and link
missing parents without duplicating existing accounts.

## What gets imported

### Accounts

- Full account tree, preserving parent/child hierarchy even when child accounts
  appear before their parent in the XML file
- Account type is preserved granularly — WebCash keeps GnuCash's specific types
  rather than collapsing them, so they map (almost) one-to-one:

  | GnuCash type | WebCash type |
  |---|---|
  | ASSET | ASSET |
  | BANK | BANK |
  | CASH | CASH |
  | CREDIT, CREDIT CARD | CREDIT |
  | LIABILITY | LIABILITY |
  | INCOME | INCOME |
  | EXPENSE | EXPENSE |
  | EQUITY | EQUITY |
  | STOCK | STOCK |
  | MUTUAL | MUTUAL |
  | RECEIVABLE | RECEIVABLE |
  | PAYABLE | PAYABLE |
  | ROOT | EQUITY (invisible root) |

  Each of these still belongs to one of two normal-balance families — see
  [architecture.md](architecture.md#double-entry-bookkeeping).

- Commodity mnemonic (e.g. `USD`, `EUR`, a ticker) and its namespace
  (`CURRENCY` vs `SECURITY`) are preserved per account
- `placeholder` and `hidden` flags (read from account slots) and `smallest_fraction`

### Transactions

- Post date (the date the transaction occurred, not when it was entered)
- Description and transaction currency
- All splits with exact decimal values, including each split's `quantity`
  (the amount in the account's own commodity) when it differs from the value
- Split reconcile metadata: `reconcile-state` (`c` → `confirmed=True`,
  `y` → `confirmed=True, reconciled=True`) and `reconcile-date`

### What is NOT imported

- Scheduled transactions
- Budget data
- Standalone price history / currency exchange rates (import those with the
  `update_prices` command instead)
- Account slot data beyond `placeholder`, `hidden`, and `notes`

## Value precision

GnuCash stores monetary values as integer fractions, e.g. `−500000/100`
meaning −5000.00. The importer validates non-zero denominators and finite
values, converting them to Python `Decimal` before writing to the database
(`decimal(18,4)` / `decimal(18,6)`). No floating-point arithmetic is involved.

## Parsing internals

The importer is in [`ledger/gnucash_import.py`](../ledger/gnucash_import.py).
It uses `defusedxml.ElementTree` to block DTD/XXE/entity-expansion payloads and
enforces a 100 MB maximum decompressed XML size.

The parsing runs in two main stages:

1. **Pass 1 — accounts (two sub-passes)**: first create or fetch every
   `gnc:account` via `Account.objects.get_or_create(guid=...)`, then link
   `parent` foreign keys in a second pass so out-of-order XML hierarchies never
   orphan child accounts.

2. **Pass 2 — transactions**: iterate `gnc:transaction` elements, skip any
   whose GUID already exists, validate every split (raising `ValueError` if a
   split references an unknown account GUID), and create the `Transaction` and
   all child `Split` rows atomically inside `transaction.atomic()`.
