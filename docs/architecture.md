# Architecture

## Overview

WebCash is a standard Django monolith. There is one Django project (`webcash/`) and one app (`ledger/`). The database is SQLite by default (stored in `db.sqlite3` at the repository root with WAL mode and a 20-second busy timeout) and can be switched to PostgreSQL by setting `DATABASE_URL`. No other external services are required — currency rates are fetched on demand from the Frankfurter (ECB) HTTP API.

```
Browser
  │  HTTP
  ▼
Django (manage.py runserver / gunicorn)
  │
  ├── webcash/urls.py             root URL dispatcher
  ├── ledger/urls.py              app-level URL patterns
  ├── ledger/middleware.py        MaintenanceModeMiddleware (503 for non-staff)
  ├── ledger/views/               modular request handlers (auth, dashboard, register,
  │                               transactions, reconcile, accounts, prices, reports,
  │                               imports, settings)
  ├── ledger/services/prices.py   Frankfurter FX client & bulk PriceLookupCache
  ├── ledger/models.py            ORM models → SQLite / PostgreSQL
  ├── ledger/importers/common.py  shared PDF importer helpers
  ├── ledger/gnucash_import.py    GnuCash XML parser (defusedxml)
  ├── ledger/fineco_import.py     Fineco statement PDF parser (pdfplumber)
  ├── ledger/amex_import.py       American Express statement PDF parser
  ├── ledger/cedolino_import.py   Italian payslip PDF parser
  ├── ledger/static/ledger/       app.css, app.js, vendored chart.umd.min.js
  └── templates/ledger/           Django templates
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
  account_type  enum (indexed): ASSET | BANK | CASH | RECEIVABLE | STOCK | MUTUAL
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
  post_date   date (indexed)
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
  reconciled  bool (indexed) — true = Reconciled (R), set by reconciliation workflow
  reconcile_date  date (nullable)

Price
  commodity_namespace  varchar(20)  CURRENCY | SECURITY
  commodity_mnemonic   varchar(20)
  currency             varchar(32)
  date                 date
  value_num            decimal(18,6)  — 1 mnemonic = value_num currency
  source               varchar(20)    'automatic' (API) or 'user'
  unique: (commodity_mnemonic, currency, date)
  index:  (commodity_mnemonic, currency, date)

UserPreferences (one-to-one with auth User)
  language, date_format, decimal_separator, currency_symbol,
  currency_before, accent_color, show_hidden_accounts

ImportJob
  user, kind (gnucash | fineco | amex | cedolino),
  status (pending | running | done | error),
  phase, progress, total, result_json, error_msg, created_at

SystemSettings (singleton, pk always 1)
  base_currency, maintenance_mode, notes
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

Clicking the badge in the register toggles between N and C via `POST`. The R state is set by the reconciliation workflow (which verifies account scoping and zero balance difference server-side inside `transaction.atomic()`) and cannot be toggled manually (there is a separate `POST` unreconcile action).

### Prices and multi-currency

`Price` rows record "1 unit of `commodity_mnemonic` = `value_num` of
`currency`" on a given date. `get_price()` (and the bulk-preloaded
`PriceLookupCache` in `ledger/services/prices.py`) resolves a rate for a date
by taking the most recent price on or before that date, falling back to the
inverse rate (e.g. deriving EUR→USD from a stored USD→EUR row). When a rate is
missing, views exclude the unconverted amount and return a `missing_prices`
warning rather than silently assuming 1:1. Rates are downloaded from the free
Frankfurter (ECB) API — on demand from the Prices page, or via the
`update_prices` management command.

### Account hierarchy

Accounts form an arbitrary-depth tree via the `parent` self-foreign-key (with cycle detection on create/edit). The Accounts Overview page (`/accounts/`) flattens the tree in Python and rolls up subaccount balances bottom-up into each parent's currency. Navigation across open accounts and reports uses a browser-persisted tab bar at the top of the page.

## Request / response flow

```
GET /account/<id>/
  → login_required + MaintenanceModeMiddleware
  → account_register(request, account_id)
      → fetch Account by PK
      → aggregate prior splits before the latest 100-row window
      → fetch latest 100 Splits with select_related / prefetch_related
      → compute running balance in Python (single pass)
      → render register.html (older rows lazy-loaded via /account/<id>/rows/)
```

## Authentication & access control

Django's built-in `auth` framework is used. Household users share a single ledger — there is no per-user data isolation of financial records. `@login_required` is applied to every view except login/logout, logout and all mutating actions require `POST` with CSRF protection, redirect targets are validated against the current host, and `profile` password changes enforce Django's `AUTH_PASSWORD_VALIDATORS`. `UserPreferences` and `ImportJob` are per-user rows. `/settings/` is restricted to staff users (`is_staff=True`), and enabling `maintenance_mode` returns HTTP 503 to non-staff visitors via `MaintenanceModeMiddleware`.

## Importers

There are four importers under `ledger/`:

| Module | Source | Library |
|---|---|---|
| `gnucash_import.py` | GnuCash XML (plain/gzip) | `defusedxml` |
| `fineco_import.py` | Fineco statement PDF | `pdfplumber` |
| `amex_import.py` | American Express statement PDF | `pdfplumber` |
| `cedolino_import.py` | Italian payslip PDF | `pdfplumber` |

The PDF importers share helpers from `ledger/importers/common.py` (`_parse_amount`, `_parse_short_date`, `_get_or_create_imbalance_account`, `_suggest_counterpart_account`): each imported row becomes an atomic two-split transaction whose counterpart account is guessed from a past non-Imbalance transaction with the same description, falling back to an `Imbalance-<currency>` account for later recategorization. All importers derive a stable GUID per record so re-importing the same file is idempotent.

### Asynchronous imports

Uploads are validated against a 25 MB limit, saved to a temporary file, and processed in a background `threading.Thread` via `_run_background_import` in `ledger/views/imports.py` with throttled `ImportJob` progress updates (at most every 50 items or 250 ms) and guaranteed temp-file cleanup. The browser polls `/import/<job_id>/progress/` (scoped to the owning user) until the job reaches `done` or `error`. Because it uses in-process threads (not Celery or a queue), a server restart abandons any in-flight job.

See [gnucash-import.md](gnucash-import.md) and [statement-import.md](statement-import.md) for per-importer detail.

## Reports

Report views live in `ledger/views/reports.py` and render a page plus a `…/data/` JSON
endpoint that the page renders with the locally vendored Chart.js library:

- **Net worth** (`/reports/networth/`) — assets, liabilities, and net worth over time
- **Income** and **Expense** (`/reports/income/`, `/reports/expense/`) — category breakdowns over a period (equity book-closing entries excluded via subquery)
- **Saved reports** (`/reports/saved/`) — manage browser-saved Net Worth, Income, and Expense report configurations and pin widgets to the dashboard
- **Integrity** (`/reports/integrity/`) — 10 consistency checks (unbalanced transactions, single-split transactions, zero-value splits, ancient/future dates, missing descriptions, placeholder/hidden/Imbalance splits, possible duplicates)

## Static files & front-end

No build pipeline and no JavaScript framework. Styling lives in `ledger/static/ledger/app.css` (themed at runtime via CSS custom properties validated against `UserPreferences.ACCENT_CHOICES`), shared client helpers (`initAccountPicker`, date presets) live in `ledger/static/ledger/app.js`, and Chart.js is vendored locally at `ledger/static/ledger/chart.umd.min.js`. Inline JSON payloads use Django's `json_script` filter. Run `python manage.py collectstatic` before serving behind a web server.
