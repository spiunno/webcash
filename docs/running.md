# Running WebCash

## Development server

```bash
source .venv/bin/activate      # if not already active
python manage.py runserver
```

The server starts at **http://127.0.0.1:8000**. Django's auto-reloader watches for file changes and restarts automatically.

To bind to a different address or port:

```bash
python manage.py runserver 0.0.0.0:8080
```

## Key URLs

| URL | Purpose |
|---|---|
| `/login/`, `/logout/` | Sign in / out |
| `/` | Dashboard (redirects to login if not authenticated) |
| `/accounts/` | Account overview |
| `/account/<id>/` | Transaction register for one account |
| `/account/<id>/reconcile/start/` | Start a reconciliation session for an account |
| `/import/` | GnuCash XML import |
| `/import/fineco/` | Fineco statement (PDF) import |
| `/import/amex/` | American Express statement (PDF) import |
| `/import/cedolino/` | Payslip / *cedolino* (PDF) import |
| `/prices/` | Exchange rates & security prices (with on-demand download) |
| `/reports/networth/` | Net worth report |
| `/reports/income/`, `/reports/expense/` | Income / expense reports |
| `/reports/saved/` | Saved reports |
| `/reports/integrity/` | Data-integrity check |
| `/preferences/`, `/profile/` | Per-user preferences and profile |
| `/settings/` | App-wide system settings |
| `/admin/` | Django admin (superuser only) |

Most of these are reachable from the top menu bar (File / Edit / …) once signed in.

## Common management commands

```bash
# Apply new migrations after a model change
python manage.py migrate

# Download currency exchange rates from the Frankfurter (ECB) API
python manage.py update_prices --days 90 --base EUR

# Open an interactive Python shell with Django context
python manage.py shell

# Run the test suite
python manage.py test ledger

# Create a new database migration after editing models.py
python manage.py makemigrations ledger

# Reset the database (destructive — deletes all data, SQLite only)
rm db.sqlite3
python manage.py migrate
```

## Resetting a user password

```bash
python manage.py changepassword husband
```

## Backing up the database

With SQLite, the entire ledger lives in `db.sqlite3`. Copy it anywhere:

```bash
cp db.sqlite3 db.sqlite3.bak-$(date +%Y%m%d)
```

To restore, stop the server and copy the backup back.

With PostgreSQL, use `pg_dump` / `pg_restore` instead:

```bash
pg_dump webcash > webcash-$(date +%Y%m%d).sql
```

## Production deployment (brief notes)

The development server is not suitable for production. For a home-network
deployment behind a reverse proxy (e.g. nginx or Caddy):

1. Install `gunicorn`:  `pip install gunicorn`
2. Set `DEBUG=False`, a real `SECRET_KEY`, and `ALLOWED_HOSTS` via environment
   variables or `.env` (see [install.md](install.md))
3. Run `python manage.py collectstatic` and serve `staticfiles/` from nginx
4. Run: `gunicorn webcash.wsgi:application --bind 127.0.0.1:8000`
5. Optionally schedule `python manage.py update_prices` (e.g. via cron) to keep
   exchange rates current

Note that imports run in in-process background threads, so keep the worker
alive until a job finishes — a restart abandons any in-flight import.

Full production hardening is out of scope for this document — see the
[Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/).
