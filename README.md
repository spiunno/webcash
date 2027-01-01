# WebCash

A self-hosted family finance ledger inspired by GnuCash, built with Django. Supports SQLite (default, WAL mode) and PostgreSQL.

- Double-entry bookkeeping with accounts, transactions, and splits
- Full account type set (bank, cash, stock, fund, credit card, receivable, payable, …) mapped onto debit-normal and credit-normal families
- Multi-currency support with stored exchange rates / security prices, currency-converted dashboard/overview/report totals with missing-rate warnings, and automatic rate download from the free Frankfurter (ECB) API
- Importers:
  - GnuCash XML file (plain or gzip-compressed, parsed with `defusedxml`)
  - Fineco bank/credit-card statement (PDF)
  - American Express statement (PDF)
  - Italian payslip / *cedolino* (PDF)
- Imports run in the background with a live throttled progress bar
- Tabbed accounts overview and paginated account register with running balance per account
- Reconciliation workflow with Not Cleared (N) / Cleared (C) / Reconciled (R) split status and server-side balance verification
- Reports: net worth, income, and expense charts with CSV/PDF export, saved & dashboard-pinned reports, and a 10-point data-integrity check
- Per-user preferences (language, date/number format, currency symbol, accent color) and staff-only system settings (base currency, maintenance mode)
- Shared ledger for household users

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser --username husband
python manage.py runserver
```

Open http://127.0.0.1:8000 and sign in.

By default the app runs with `DEBUG=True` and a built-in development `SECRET_KEY`. When `DEBUG=False`, a strong `SECRET_KEY` is required and secure cookie/HSTS/HTTPS defaults are enforced automatically — configure settings via environment variables or a `.env` file (`python-dotenv` is included in `requirements.txt`); see [docs/install.md](docs/install.md).

## Documentation

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | System design, data model, request flow |
| [docs/install.md](docs/install.md) | Prerequisites and first-time setup |
| [docs/running.md](docs/running.md) | Starting the server, day-to-day commands |
| [docs/gnucash-import.md](docs/gnucash-import.md) | How the GnuCash XML importer works |
| [docs/statement-import.md](docs/statement-import.md) | Fineco, Amex, and payslip PDF importers |
