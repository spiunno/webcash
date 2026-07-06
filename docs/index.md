# WebCash Documentation

WebCash is a self-hosted family finance ledger built with Django. It runs on
SQLite by default and can use PostgreSQL instead. It follows the GnuCash
double-entry bookkeeping model, can import GnuCash XML files directly, and also
imports Fineco, American Express, and Italian payslip PDF statements.

## Contents

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | System design, data model, request flow |
| [install.md](install.md) | Prerequisites and first-time setup |
| [running.md](running.md) | Starting the server, day-to-day commands |
| [gnucash-import.md](gnucash-import.md) | How the GnuCash XML importer works |
| [statement-import.md](statement-import.md) | Fineco, Amex, and payslip PDF importers |

## Quick orientation

```
webcash/          ← Django project package (settings, root URLs, WSGI)
ledger/           ← Single Django app
  models.py         accounts, transactions, splits, prices, jobs, settings
  views.py          request handlers (register, reports, imports, reconcile)
  urls.py           app-level URL patterns
  gnucash_import.py GnuCash XML parser (stdlib only)
  fineco_import.py  Fineco statement PDF parser (pdfplumber)
  amex_import.py    American Express statement PDF parser
  cedolino_import.py Italian payslip PDF parser
  management/commands/update_prices.py  download FX rates from Frankfurter
templates/ledger/ ← HTML templates
ledger/static/    ← app.css and static assets
docs/             ← This documentation tree
db.sqlite3        ← SQLite database (created on first migrate, git-ignored)
```
