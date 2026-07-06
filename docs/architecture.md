# Architecture

## Overview

WebCash is a standard Django monolith. There is one Django project (`webcash/`) and one app (`ledger/`). The database is SQLite by default (stored in `db.sqlite3` at the repository root) and can be switched to PostgreSQL by setting `DATABASE_URL`. No other external services are required — currency rates are fetched on demand from a public HTTP API.

```
Browser
  │  HTTP
  ▼
Django (manage.py runserver / gunicorn)
  │
  ├── webcash/urls.py           root URL dispatcher
  ├── ledger/urls.py            app-level URL patterns
  ├── ledger/views.py           request handlers
  ├── ledger/models.py          ORM models → SQLite / PostgreSQL
  ├── ledger/gnucash_import.py  GnuCash XML parser (stdlib only)
  ├── ledger/fineco_import.py   Fineco statement PDF parser (pdfplumber)
  ├── ledger/amex_import.py     American Express statement PDF parser
  ├── ledger/cedolino_import.py Italian payslip PDF parser
  └── templates/ledger/         Django templates
```

## Data model

### Double-entry bookkeeping

Every financial event is a **Transaction** with two or more **Splits**. The splits across all accounts in a transaction must sum to zero — debits equal credits. WebCash stores the raw signed value (positive = debit, negative = credit) and interprets sign based on the account's *normal balance direction*.

Accounts use the full GnuCash-style type set, but each type belongs to one of two normal-balance families:

| Normal balance | Account types | Increases with |
|---|---|---|
| Debit (+) | ASSET, BANK, CASH, RECEIVABLE, STOCK, MUTUAL, EXPENSE | positive split value |
| Credit (−) | LIABILITY, CREDIT, PAYABLE, INCOME, EQUITY | negative split value |

`Account.normal_balance` returns `+1` or `−1` accordingly, and `Account.balance()` sums the account's splits (preferring `quantity_num` when present) times that sign.

### Schema

```
Account
  id            integer PK
  guid          UUID (unique) — matches GnuCash GUIDs for idempotent import
  name          varchar(255)
  code          varchar(32)   — optional account number/code
  account_type  enum: ASSET | BANK | CASH | RECEIVABLE | STOCK | MUTUAL
                    | LIABILITY | CREDIT | PAYABLE | INCOME | EXPENSE | EQUITY
  commodity_namespace  enum: CURRENCY | SECURITY  (default CURRENCY)
  commodity_mnemonic   varchar(32)  e.g. "EUR", "USD", a ticker (default "EUR")
  smallest_fraction    integer  1 / 10 / 100 / 1000  (default 100)
  parent_id     FK → Account (nullable, NULL = root; SET_NULL on delete)
  description   text
  notes         text
  placeholder   bool  — true means structural node, no direct postings
  hidden        bool

Transaction
  id          integer PK
  guid        UUID (unique)
  post_date   date
  enter_date  datetime (auto)
  description varchar(2048)
  notes       text
  currency    varchar(32)

Split
  id          integer PK
  guid        UUID (unique)
  transaction_id  FK → Transaction (CASCADE delete)
  account_id      FK → Account (PROTECT — won't delete account with splits)
  value_num   decimal(18,4)  — amount in the transaction currency; sums to 0
  quantity_num decimal(18,6) — amount in the account's native commodity
                              (NULL = same as value_num; used for FX/securities)
  memo        varchar(2048)
  confirmed   bool  — true = Cleared (C), toggled manually by the user
  reconciled  bool  — true = Reconciled (R), set by reconciliation workflow
  reconcile_date  date (nullable)

Price
  commodity_namespace  varchar(20)  CURRENCY | SECURITY
  commodity_mnemonic   varchar(20)
  currency             varchar(32)
  date                 date
  value_num            decimal(18,6)  — 1 mnemonic = value_num currency
  source               varchar(20)    'automatic' (API) or 'user'
  unique: (commodity_mnemonic, currency, date)

UserPreferences (one-to-one with auth User)
  language, date_format, decimal_separator, currency_symbol,
  currency_before, accent_color, show_hidden_accounts

ImportJob
  user, kind (gnucash | fineco | amex | cedolino),
  status (pending | running | done | error),
  phase, progress, total, result_json, error_msg, created_at

SystemSettings (singleton, pk always 1)
  exchange_rate_provider, exchange_rate_api_key, base_currency,
  maintenance_mode, registration_open, notes
```

`value_num` vs `quantity_num`: `value_num` is always in the transaction's base
currency and is what must sum to zero across a transaction. `quantity_num`
holds the amount in the account's own commodity when it differs (a
foreign-currency or security account); registers display `quantity_num` when
present via `Split.display_amount`.

### Split CLR status

Each split carries a **cleared** status, following the GnuCash convention:

| Badge | Code | Meaning |
|-------|------|---------|
| N | `reconciled=False, confirmed=False` | Not cleared — default state |
| C | `reconciled=False, confirmed=True` | Cleared — manually confirmed by the user |
| R | `reconciled=True` | Reconciled — locked after a reconciliation session (stores `reconcile_date`) |

Clicking the badge in the register toggles between N and C. The R state is set by the reconciliation workflow and cannot be toggled manually (there is a separate "unreconcile" action).

### Prices and multi-currency

`Price` rows record "1 unit of `commodity_mnemonic` = `value_num` of
`currency`" on a given date. The `get_price()` helper in `models.py` resolves a
rate for a date by taking the most recent price on or before that date, and
falls back to the inverse rate (e.g. deriving EUR→USD from a stored USD→EUR
row). Rates are downloaded from the free Frankfurter (ECB) API — on demand from
the Prices page, or in bulk via the `update_prices` management command.

### Account tree

Accounts form an arbitrary-depth tree via the `parent` self-foreign-key. The root accounts (parent = NULL) are typically the top-level GnuCash type nodes. The sidebar renders the tree recursively using the `_account_node.html` partial.

## Request / response flow

```
GET /account/<id>/
  → login_required decorator checks session
  → account_register(request, account_id)
      → fetch Account by PK
      → fetch Splits for that account, ordered by post_date
      → compute running balance in Python (single pass)
      → _build_tree() for sidebar (one query, assembled in Python)
      → render register.html
```

`_build_tree()` loads all accounts in one query, builds a dict keyed by PK, then attaches children to parents in O(n) — no recursive SQL queries.

## Authentication

Django's built-in `auth` framework is used unchanged. Two users (`husband` and `wife`) share a single ledger — there is no per-user data isolation of financial records. `@login_required` is applied to every view except login/logout. `UserPreferences` and `ImportJob` are the only per-user rows. Self-registration is off unless `registration_open` is enabled in system settings.

## Importers

There are four importers, each a standalone module under `ledger/`:

| Module | Source | Library |
|---|---|---|
| `gnucash_import.py` | GnuCash XML (plain/gzip) | stdlib `xml.etree` |
| `fineco_import.py` | Fineco statement PDF | `pdfplumber` |
| `amex_import.py` | American Express statement PDF | `pdfplumber` |
| `cedolino_import.py` | Italian payslip PDF | `pdfplumber` |

The PDF importers share helpers from `fineco_import.py` (`_get_or_create_imbalance_account`, `_suggest_counterpart_account`): each imported row becomes a two-split transaction whose counterpart account is guessed from a past transaction with the same description, falling back to an `Imbalance-<currency>` account for later recategorization. All importers derive a stable GUID per record so re-importing the same file is idempotent.

### Asynchronous imports

Uploads are handled by an `ImportJob` row plus a background `threading.Thread` (`_run_import_job` and its per-kind variants in `views.py`). The upload view saves the file to a temp path, creates the job, spawns a daemon thread, and returns immediately. The browser polls `/import/<job_id>/progress/` for phase/progress/total until the job reaches `done` or `error`. Because it uses in-process threads (not Celery or a queue), a server restart abandons any in-flight job.

See [gnucash-import.md](gnucash-import.md) and [statement-import.md](statement-import.md) for per-importer detail.

## Reports

Report views live in `views.py` and render a page plus a `…/data/` JSON
endpoint that the page's inline JavaScript draws as a chart:

- **Net worth** (`/reports/networth/`) — assets − liabilities over time
- **Income** and **Expense** (`/reports/income/`, `/reports/expense/`) — category breakdowns over a period
- **Cash flow** — money in vs. out (closing entries excluded)
- **Saved reports** (`/reports/saved/`) — quick links to configured report views
- **Integrity** (`/reports/integrity/`) — unbalanced transactions and other data-consistency checks

## Static files & front-end

No build pipeline and no JavaScript framework. Styling lives in a single external stylesheet, `ledger/static/ledger/app.css`, referenced from `base.html` and themed at runtime via CSS custom properties (the accent color comes from the user's preferences). Interactive behavior — the top menu bar, the tab bar, account pickers, and the report charts — is plain inline `<script>` in the relevant templates, drawing charts directly onto `<canvas>`. Run `python manage.py collectstatic` before serving behind a web server.
