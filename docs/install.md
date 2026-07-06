# Installation

## Prerequisites

| Requirement | Version | Notes |
|---|---|---|
| Python | 3.10 or later | `python3 --version` (developed on 3.14) |
| pip | any recent | comes with Python |
| Git | any | to clone the repo |
| PostgreSQL | 12 or later | optional — SQLite is used by default |

No Node.js, no Docker required.

## 1. Clone the repository

```bash
git clone <repo-url> webcash
cd webcash
```

## 2. Create a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
```

## 3. Install dependencies

```bash
pip install -r requirements.txt
```

This installs:

- **Django** 5.2.x — the web framework
- **psycopg2-binary** — the PostgreSQL driver (harmless if you stay on SQLite)
- **pdfplumber** — used by the Fineco / Amex / payslip PDF importers
- plus their supporting packages (`asgiref`, `sqlparse`, `typing_extensions`)

Optional: `python-dotenv` lets the app read settings from a `.env` file (see
step 4). It is not in `requirements.txt`; install it with `pip install
python-dotenv` if you want to use a `.env` file. Without it, WebCash falls back
to environment variables and built-in defaults.

## 4. Configure settings (optional for local use)

Settings are read from environment variables, optionally loaded from a `.env`
file in the project root:

| Variable | Default | Purpose |
|---|---|---|
| `SECRET_KEY` | built-in insecure key | Django secret key — **set a real one for any non-local use** |
| `DEBUG` | `True` | set to `False` in production |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | comma-separated hostnames |
| `DATABASE_URL` | *(unset → SQLite)* | `postgres://…` to use PostgreSQL |

Example `.env`:

```
SECRET_KEY=replace-with-a-long-random-string
DEBUG=False
ALLOWED_HOSTS=webcash.example.com
```

For local development you can skip this entirely — the defaults work out of the box.

## 5. Choose a database

### Option A — SQLite (default, zero config)

Nothing to do. Skip to step 6.

### Option B — PostgreSQL

**5a.** Create the database:

```bash
createdb webcash
```

**5b.** Set the connection URL before running any `manage.py` command:

```bash
export DATABASE_URL=postgres://your_user:your_password@localhost:5432/webcash
```

If your PostgreSQL uses peer/trust auth (no password needed), omit the password:

```bash
export DATABASE_URL=postgres://your_user@localhost:5432/webcash
```

Add this `export` to your shell profile (`.zshrc`, `.bashrc`, etc.) or to your `.env` file, so you don't have to repeat it every session. Any `DATABASE_URL` that starts with `postgres` switches WebCash to PostgreSQL; anything else falls back to SQLite.

## 6. Apply database migrations

```bash
python manage.py migrate
```

With SQLite this creates `db.sqlite3` in the project root. With PostgreSQL it populates the database you created above.

## 7. Create user accounts

WebCash ships without any users. Create the two household accounts:

```bash
python manage.py createsuperuser --username husband
python manage.py createsuperuser --username wife
```

Or do it non-interactively in a shell:

```bash
python manage.py shell -c "
from django.contrib.auth.models import User
User.objects.create_user('husband', password='choose-a-strong-password')
User.objects.create_user('wife',    password='choose-a-strong-password')
"
```

Both users share the same ledger. There is no data separation between them.

## 8. (Optional) Load data

If you have a GnuCash file, you can import it from the command line before
starting the server:

```bash
python manage.py shell -c "
from ledger.gnucash_import import import_file
stats = import_file('path/to/your-file.gnucash')
print(stats)
"
```

Or use the web UI (**File → Import…**) after the server is running — GnuCash,
Fineco, American Express, and payslip PDFs are all supported. See
[gnucash-import.md](gnucash-import.md) and [statement-import.md](statement-import.md).

## 9. (Optional) Download exchange rates

If you use more than one currency, seed the price table from the free
Frankfurter (ECB) API:

```bash
python manage.py update_prices --days 365 --base EUR
```

## Directory layout after install

```
webcash/
├── db.sqlite3          ← SQLite database (git-ignored)
├── manage.py
├── requirements.txt
├── webcash/            ← project settings / root URLs / WSGI
├── ledger/             ← app: models, views, importers, static, commands
├── templates/          ← HTML templates
├── staticfiles/        ← collectstatic output (git-ignored)
└── docs/               ← this documentation
```
