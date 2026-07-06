# WebCash

A self-hosted family finance ledger inspired by GnuCash, built with Django. Supports SQLite (default) and PostgreSQL.

- Double-entry bookkeeping with accounts, transactions, and splits
- Full account type set (bank, cash, stock, fund, credit card, receivable, payable, …) mapped onto five normal-balance families
- Multi-currency support with stored exchange rates / security prices, plus automatic rate download from the free Frankfurter (ECB) API
- Importers:
  - GnuCash XML file (plain or gzip-compressed)
  - Fineco bank/credit-card statement (PDF)
  - American Express statement (PDF)
  - Italian payslip / *cedolino* (PDF)
- Imports run in the background with a live progress bar
- Account tree sidebar and register with running balance per account
- Reconciliation workflow with Cleared (C) / Reconciled (R) split status
- Reports: net worth, income, expense, cash-flow, plus saved reports and a data-integrity check
- Per-user preferences (language, date/number format, currency symbol, accent color) and app-wide system settings
- Shared ledger for two users (husband & wife)

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser --username husband
python manage.py runserver
```

Open http://127.0.0.1:8000 and sign in.

By default the app runs with `DEBUG=True` and a built-in insecure `SECRET_KEY`. For anything beyond local use, set a real key (and other settings) via environment variables or a `.env` file — see [docs/install.md](docs/install.md).

## Documentation

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | System design, data model, request flow |
| [docs/install.md](docs/install.md) | Prerequisites and first-time setup |
| [docs/running.md](docs/running.md) | Starting the server, day-to-day commands |
| [docs/gnucash-import.md](docs/gnucash-import.md) | How the GnuCash XML importer works |
| [docs/statement-import.md](docs/statement-import.md) | Fineco, Amex, and payslip PDF importers |
