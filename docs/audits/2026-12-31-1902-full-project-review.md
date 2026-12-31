# WebCash — Full Project Review

**Date:** 2026-12-31 19:02 (+01:00)  
**Baseline commit reviewed:** `d71df32`  
**Scope reviewed:** Configuration (`webcash/`), data model & migrations (`ledger/models.py`), all views & URLs (`ledger/views.py`, `ledger/urls.py`, `ledger/admin.py`, `ledger/templatetags/`), all 4 importers & management command, all 27 templates, test suite (`ledger/tests.py`), CI/Dependabot config, and `docs/`.  
**Baseline verification:** `manage.py test` passed (46/46 tests in 0.011s), `makemigrations --check` clean, `manage.py check --deploy` reported 6 warnings.

---

## Executive Summary

WebCash has a clear, pragmatic GnuCash-inspired architecture with a clean double-entry schema (`Account`, `Transaction`, `Split`, `Price`) and thoughtfully designed PDF importers. However, a full audit surfaced **critical bugs that break core features or corrupt/lose data**, **several security vulnerabilities (Stored/DOM XSS, Open Redirect, SSRF/query injection, missing authorization checks)**, **subtle multi-currency & accounting inaccuracies**, and **significant test coverage gaps** (0% view/importer test coverage).

### Severity Breakdown

| Severity | Count | Highlights |
|---|---|---|
| **Critical (Broken / Data Loss / High-Risk Security)** | 9 | `transaction_duplicate` guaranteed crash; broken `new-txn` error handler; Stored XSS in reports & autocomplete; Open Redirect; `.env` loaded after `DATABASE_URL`; non-atomic `transaction_edit` split wipe; `reconcile_done` unscoped & unverified |
| **High (Functional Bugs / Security Hardening)** | 13 | Dashboard "Net Income" shows gross income; multi-currency sums ignore FX; parent-cycle infinite recursion; lazy-loaded register rows can't expand; `Imbalance-*` auto-categorized as "categorized"; Fineco/Cedolino parser bugs; SSRF/param injection in price updater; XXE/gzip-bomb in GnuCash import; CSRF logout |
| **Medium (UX / Performance / Architecture)** | 10 | Broken pinned/saved flow reports; dead `SystemSettings` features; unused `_build_tree()` on every view; unthrottled DB writes in background threads; N+1 & O(N·M) report/integrity queries; duplicate JS/Python code; broken Dependabot config |
| **Low (Docs / Hygiene / Polish)** | 6 | Docs contradict code (`gnucash_import` overwrites splits; cash-flow report & registration don't exist); hardcoded Italian strings in English UI; missing `rel="noopener noreferrer"` and SRI; untracked `.DS_Store` |

### Tracking Issues

| Issue | Priority | Scope |
|---|---|---|
| [#6](https://github.com/spiunno/webcash/issues/6) | P0 | Fix crashing and broken transaction, register, and dashboard workflows |
| [#7](https://github.com/spiunno/webcash/issues/7) | P0 | Fix `.env` loading order, `DATABASE_URL` parsing, and production settings |
| [#8](https://github.com/spiunno/webcash/issues/8) | P0 | Eliminate Stored/DOM XSS and CSS injection across templates and preferences |
| [#9](https://github.com/spiunno/webcash/issues/9) | P1 | Fix open redirects, CSRF logout, password validation, SSRF, and XML parsing security |
| [#10](https://github.com/spiunno/webcash/issues/10) | P0 | Make transaction mutations atomic, preserve split metadata, and prevent parent cycles |
| [#11](https://github.com/spiunno/webcash/issues/11) | P0 | Scope `reconcile_done` splits to account and verify balance server-side |
| [#12](https://github.com/spiunno/webcash/issues/12) | P1 | Fix multi-currency aggregation in dashboard, accounts overview, and reports |
| [#13](https://github.com/spiunno/webcash/issues/13) | P1 | Fix Fineco, Amex, and Cedolino PDF parser and categorization bugs |
| [#14](https://github.com/spiunno/webcash/issues/14) | P1 | Fix GnuCash XML importer parent ordering, re-import safety, and progress throttling |
| [#15](https://github.com/spiunno/webcash/issues/15) | P1 | Add automated test coverage for views, security, reports, and importers + fix CI & Dependabot |
| [#16](https://github.com/spiunno/webcash/issues/16) | P2 | Remove dead code, deduplicate JS/Python, split `views.py`, and optimize queries |
| [#17](https://github.com/spiunno/webcash/issues/17) | P2 | Resolve incomplete UI/settings features and align documentation |

---

## 1. Critical Findings

### 1.1 `transaction_duplicate` crashes on every invocation (`TypeError`)
- **Location:** [ledger/views.py](../../ledger/views.py#L596-L605)
- **Issue:** Passes `value_denom=sp.value_denom` and `quantity_denom=sp.quantity_denom` to `Split.objects.create()`, but [Split](../../ledger/models.py#L121-L143) has no `value_denom` or `quantity_denom` fields (only `value_num` and `quantity_num`). Clicking **Duplicate** in any register raises an unhandled `AttributeError`/`TypeError`.
- **Fix:** Remove `value_denom` and `quantity_denom`, and wrap transaction + split creation in `transaction.atomic()`.

### 1.2 New-transaction form crashes on validation error (`ReferenceError`)
- **Location:** [templates/ledger/transaction_new_partial.html](../../templates/ledger/transaction_new_partial.html#L538-L541)
- **Issue:** When server-side validation returns errors, the `submit` handler replaces `panel.innerHTML` and calls `attachNewTxnForm()`, which **does not exist anywhere in the codebase**. The re-rendered form is left completely non-functional (no submit handler, no datepicker, no account picker, no Cancel button).
- **Fix:** Extract form initialization into a named function (and call `window.initDatepickers(panel)`), matching how `register.html` handles inline edits (and also call `window.initDatepickers(inner)` on inline-edit error in [templates/ledger/register.html](../../templates/ledger/register.html#L974-L976)).

### 1.3 Stored & DOM XSS across templates
- **Locations:**
  - [templates/ledger/flow_report.html](../../templates/ledger/flow_report.html#L173) and [templates/ledger/networth_report.html](../../templates/ledger/networth_report.html#L149): `const ACCOUNTS = {{ accounts_json|safe }};` (and [templates/ledger/transaction_edit.html](../../templates/ledger/transaction_edit.html#L443) `{{ account_currencies|safe }}`). Standard `json.dumps()` does **not** escape `</script>`, so an account name containing `</script><script>...` breaks out of the script tag.
  - [templates/ledger/flow_report.html](../../templates/ledger/flow_report.html#L251) & [templates/ledger/networth_report.html](../../templates/ledger/networth_report.html#L242): `${a.name}` is interpolated unescaped into `container.innerHTML`.
  - [templates/ledger/transaction_new_partial.html](../../templates/ledger/transaction_new_partial.html#L331-L337) & [templates/ledger/transaction_new_partial.html](../../templates/ledger/transaction_new_partial.html#L378): Transaction `r.description`, `r.account_name`, and `memo` are injected unescaped into `innerHTML` / HTML attributes.
  - [templates/ledger/dashboard.html](../../templates/ledger/dashboard.html#L191-L220), [templates/ledger/saved_reports.html](../../templates/ledger/saved_reports.html#L73-L86), [templates/ledger/flow_report.html](../../templates/ledger/flow_report.html#L400-L407), [templates/ledger/networth_report.html](../../templates/ledger/networth_report.html#L398-L405): `localStorage` config fields (`name`, `id`, `savedAt`, `e.message`) are interpolated unescaped into `innerHTML` and inline `onclick` handlers.
- **Fix:** Replace all `|safe` JSON blocks with Django's `{{ data|json_script:"..." }}` filter and `JSON.parse(...)`. Escape all dynamic strings before inserting into HTML or prefer DOM APIs (`document.createElement`, `textContent`, `addEventListener`).

### 1.4 Open Redirect vulnerabilities on `next` and `back` parameters
- **Locations:**
  - [ledger/views.py](../../ledger/views.py#L34): `return redirect(request.GET.get('next', 'dashboard'))`
  - [ledger/views.py](../../ledger/views.py#L574-L580), [ledger/views.py](../../ledger/views.py#L606-L608), [ledger/views.py](../../ledger/views.py#L696): `return redirect(back)` where `back` comes directly from `request.POST` / `request.GET`.
- **Issue:** An attacker can craft `/login/?next=https://evil.example` (or a `back` URL) to redirect authenticated users to an arbitrary external domain.
- **Fix:** Validate `next`/`back` with `django.utils.http.url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}, require_https=request.is_secure())` before redirecting; otherwise fall back to `'dashboard'`.

### 1.5 `.env` loaded AFTER `DATABASE_URL` is read (and `python-dotenv` missing)
- **Location:** [webcash/settings.py](../../webcash/settings.py#L82-L102) vs [webcash/settings.py](../../webcash/settings.py#L150-L165), [requirements.txt](../../requirements.txt#L1-L6)
- **Issue:**
  1. `DATABASE_URL` is read at line 82, while `load_dotenv(BASE_DIR / '.env')` runs at line 156 — so setting `DATABASE_URL` in `.env` (explicitly recommended in [docs/install.md](../install.md#L96)) **never takes effect**.
  2. `python-dotenv` is not in `requirements.txt`, so `.env` is silently ignored on clean installs.
  3. `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `STATIC_ROOT`, `os`, and `Path` are defined twice in `settings.py`.
  4. Manual `urlparse` of `DATABASE_URL` does not `unquote()` URL-encoded passwords (breaking passwords with `@`, `:`, `/`, `#`) and drops query parameters such as `sslmode=require`.
- **Fix:** Load `.env` at the top of `settings.py` (add `python-dotenv` to `requirements.txt`), deduplicate settings, and `unquote()` credentials + preserve query options for `DATABASE_URL`.

### 1.6 Non-atomic writes & silent data loss in `transaction_edit` and `transaction_new`
- **Locations:** [ledger/views.py](../../ledger/views.py#L676-L691), [ledger/views.py](../../ledger/views.py#L769-L828), [templates/ledger/transaction_edit_partial.html](../../templates/ledger/transaction_edit_partial.html#L45-L84)
- **Issue:**
  1. `transaction_edit` runs `txn.splits.all().delete()` and then recreates splits in a loop **without `transaction.atomic()`**. Any error mid-loop permanently deletes the transaction's splits.
  2. Deleting and recreating splits **silently wipes `confirmed=True` (Cleared `C`)** on every edited transaction.
  3. Inline editing via `transaction_edit_partial.html` has no `split_N_quantity` inputs, so inline-editing any cross-currency or security transaction **destroys custom `quantity_num` values** (or sets them to `None` if no exchange rate exists).
  4. `floatformat:2` in both `transaction_edit.html` and `transaction_edit_partial.html` truncates 4-decimal splits (`DecimalField(..., decimal_places=4)`), potentially unbalancing transactions on edit.
  5. `date_type.fromisoformat(post_date)` is unguarded (500 on invalid date); `Account.objects.get(pk=...)` does not catch `ValueError` (500 on non-integer ID); `Decimal('NaN')` / `Decimal('Infinity')` are not rejected (`not value.is_finite()`); placeholder accounts are not blocked from receiving splits.
- **Fix:** Wrap mutations in `with transaction.atomic():`, preserve split `confirmed` state (and `quantity_num` in partial edits), validate finite `Decimal` values, reject placeholder accounts, and catch `(Account.DoesNotExist, ValueError)`.

### 1.7 `reconcile_done` neither scopes splits to the account nor verifies balance
- **Location:** [ledger/views.py](../../ledger/views.py#L949-L964)
- **Issue:**
  1. `Split.objects.filter(pk__in=selected_ids).update(...)` does **not** filter by `account_id__in=account_ids`, `reconciled=False`, or `transaction__post_date__lte=rec_date`. Any split ID in any account can be marked reconciled via a crafted POST.
  2. The zero-difference check (`ending_balance - reconciled_balance == 0`) is enforced **only in client-side JavaScript** ([templates/ledger/reconcile.html](../../templates/ledger/reconcile.html#L270)), never on the server.
  3. Non-integer values in `selected_ids` raise an unhandled `ValueError` (HTTP 500).
- **Fix:** Filter splits by `account_id__in=_get_account_ids(account, include_subaccounts)` and `reconciled=False`, sanitize integer IDs, and recompute & assert `difference == Decimal('0')` server-side inside `transaction.atomic()`.

### 1.8 Dashboard "Net Income" displays gross Income instead of `income - expenses`
- **Location:** [templates/ledger/dashboard.html](../../templates/ledger/dashboard.html#L39-L43), [ledger/views.py](../../ledger/views.py#L61-L75)
- **Issue:** The Net Income card renders `{{ income|amt:prefs }}` — identical to the Income card right next to it — instead of `income - expenses`.
- **Fix:** Compute `'net_income': income - expenses` in `dashboard()` and render `{{ net_income|amt:prefs }}`.

### 1.9 Multi-currency aggregation bugs in `dashboard` and `accounts_overview`
- **Locations:** [ledger/views.py](../../ledger/views.py#L56-L66), [ledger/views.py](../../ledger/views.py#L1017-L1035), [ledger/views.py](../../ledger/views.py#L1286-L1292), [ledger/views.py](../../ledger/views.py#L1462-L1468)
- **Issue:**
  1. `dashboard()` sums `Split.value_num` across **all transactions regardless of `transaction.currency`** — adding EUR, USD, GBP, etc. 1:1 without FX conversion.
  2. `accounts_overview()` sums `quantity_num` (native commodities — different currencies and security share counts!) bottom-up into parent accounts without currency conversion.
  3. `networth_report_data()` and `_flow_report_data()` silently default missing exchange rates to `Decimal('1')` (`get_price(...) or Decimal('1')`), silently corrupting totals (e.g., treating 1 JPY or 1 stock share as 1 EUR) with no warning to the user.
- **Fix:** Convert account balances to the user's/system's base currency via `get_price()`, and surface a warning banner in reports when any commodity lacks a price rather than silently multiplying by `1`.

---

## 2. High-Severity Findings

### 2.1 Security & Production Hardening
- **SSRF / URL parameter injection & unbounded range in `update_prices_ajax`:** [ledger/views.py](../../ledger/views.py#L1090-L1107) interpolates raw `base` directly into `https://api.frankfurter.app/{start_date}..{end_date}?from={base}` with no allowlist against `CURRENCIES` and no upper/lower bound on `days` (passing `days=9999999` triggers `OverflowError` or a massive external request). Validate `base` against known ISO currency codes and clamp `1 <= days <= 3650`.
- **Unvalidated user preferences & CSS injection:** [ledger/views.py](../../ledger/views.py#L1685-L1693) and [ledger/views.py](../../ledger/views.py#L1741-L1749) save `accent_color`, `language`, `date_format`, and `decimal_separator` without validating against model `choices` (`save()` does not call `full_clean()`, and SQLite does not enforce `max_length=7`). `accent_color` is rendered directly inside `style="--accent:{{ prefs.accent_color }};"` in [templates/ledger/base.html](../../templates/ledger/base.html#L4), enabling CSS injection.
- **Password change bypasses `AUTH_PASSWORD_VALIDATORS`:** [ledger/views.py](../../ledger/views.py#L1725-L1739) only checks `len(new1) < 8` instead of calling `django.contrib.auth.password_validation.validate_password(new1, user)`.
- **GET logout (CSRF logout):** [ledger/views.py](../../ledger/views.py#L39-L41) and [templates/ledger/base.html](../../templates/ledger/base.html#L31) log out on `GET`, allowing any third-party page `<img src="https://.../logout/">` to terminate sessions. Require `POST` with CSRF token.
- **XML parser vulnerable to XXE / Billion Laughs + gzip bomb:** [ledger/gnucash_import.py](../../ledger/gnucash_import.py#L63-L79) uses stdlib `xml.etree.ElementTree.parse` directly on unbounded gzip-decompressed uploads. Use `defusedxml` and cap decompressed/uploaded file sizes.
- **Production settings gaps (`manage.py check --deploy`):** [webcash/settings.py](../../webcash/settings.py#L161-L164) defaults `DEBUG` to `'True'` (fail-open), ships a hardcoded `SECRET_KEY` fallback even when `DEBUG=False`, and omits `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_HSTS_SECONDS`, `SECURE_SSL_REDIRECT`, `CSRF_TRUSTED_ORIGINS`, and `SECURE_PROXY_SSL_HEADER` when `not DEBUG`. Also `ALLOWED_HOSTS` does not strip whitespace or drop empty entries.

### 2.2 Accounting, Importer & Frontend Bugs
- **Account parent-cycle causes `RecursionError`:** [_save_account](../../ledger/views.py#L1606-L1617) only prevents `parent.pk == acct.pk`, not assigning a descendant as parent (`A -> B -> A`). Any cycle causes infinite recursion in `Account.full_path()`, `_get_account_ids()`, `accounts_overview()`, and `_build_tree()`. Walk ancestors of `parent` before saving to reject cycles.
- **Lazy-loaded register rows cannot be expanded:** [templates/ledger/register.html](../../templates/ledger/register.html#L681-L690) attaches click handlers directly to `.register-row` elements present at initial load. Rows prepended by the IntersectionObserver lazy loader ([templates/ledger/register.html](../../templates/ledger/register.html#L1005-L1060)) never receive expand/collapse handlers. Use event delegation on `tbody`.
- **Clicking an `R` (Reconciled) badge fires a bogus `toggle-confirmed` request:** [templates/ledger/register.html](../../templates/ledger/register.html#L742-L766) listens on `.clr-badge[data-split-id]`, which also matches `.clr-R-clickable`. Clicking `R` fires a failing `POST /split/<id>/toggle-confirmed/` (400) simultaneously with opening the unreconcile modal. Exclude `.clr-R-clickable` in the confirmed-toggle listener.
- **PDF importers auto-categorize unmatched payees to `Imbalance-*` as "categorized":** [_suggest_counterpart_account](../../ledger/fineco_import.py#L345-L358) does not exclude `Imbalance-*` accounts. If a user imports two statements before recategorizing an item, the second import matches the earlier `Imbalance-EUR` split and reports it as `categorized` instead of `uncategorized`.
- **Fineco parser column alignment & dual-amount bugs:**
  - [_fix_amounts_with_positions](../../ledger/fineco_import.py#L148-L185) scans **all pages** for any line starting with two `DD.MM.YY` dates — without restricting to the `Movimenti` section. Two-date lines in the credit card section or summary tables shift `row_index` and corrupt `uscite`/`entrate` on subsequent rows.
  - [_import_checking_rows](../../ledger/fineco_import.py#L378) drops `uscite_amt` if both `entrate` and `uscite` are present (`entrate_amt if entrate_amt is not None else -uscite_amt` instead of `(entrate_amt or 0) - (uscite_amt or 0)`).
  - `AMOUNT_ONLY` branch ([ledger/fineco_import.py](../../ledger/fineco_import.py#L127-L132)) is unreachable dead code because `AMOUNT_AT_START` makes the second amount optional.
  - All 3 PDF importers lack `transaction.atomic()` per transaction and do not set `quantity_num` when a guessed counterpart account has a different currency.
- **Cedolino parser prematurely stops scanning on keyword match without amount:** [ledger/cedolino_import.py](../../ledger/cedolino_import.py#L181-L188) places `break` outside `if amount is not None:`. If any earlier header/note line contains a keyword like `"IRPEF"` or `"Welfare"` without an amount in the expected column, the real payslip line below it is skipped.
- **GnuCash importer silently drops splits & overwrites manual edits on re-import:** [ledger/gnucash_import.py](../../ledger/gnucash_import.py#L122-L205) assumes accounts are strictly parent-before-child (if not, `parent=None`), deletes and recreates all splits on existing transactions without `transaction.atomic()`, drops `confirmed` (`reconcile-state == 'c'`) and `reconcile_date`, and silently drops splits whose account GUID isn't in `guid_to_account` (creating unbalanced transactions).
- **Flow report `total` adds refunds/credits as positive spending:** [ledger/views.py](../../ledger/views.py#L1484) computes `sum(abs(v) for v in category_data[cat_id])` — so a refund month inflates total expenses rather than netting against them.
- **Edit menu sends non-staff users to Django Admin:** [templates/ledger/base.html](../../templates/ledger/base.html#L43-L44) links `Edit -> New Transaction` and `All Transactions` to `/admin/ledger/transaction/...`, which fails for non-staff household users.

---

## 3. Medium-Severity Findings (Architecture, Performance & UX)

### 3.1 Incomplete / Broken Features
- **Saved Reports & Dashboard Widgets ignore Income/Expense reports:** [templates/ledger/flow_report.html](../../templates/ledger/flow_report.html#L175) saves configs to `webcash_income_configs_v1` / `webcash_expense_configs_v1` and offers a **Pin to dashboard** button, but [templates/ledger/dashboard.html](../../templates/ledger/dashboard.html#L90) and [templates/ledger/saved_reports.html](../../templates/ledger/saved_reports.html#L18) only read `webcash_nw_configs_v1`.
- **Dead `SystemSettings` controls:** [templates/ledger/system_settings.html](../../templates/ledger/system_settings.html#L15-L60) lets admins configure `exchange_rate_provider` (ExchangeRatesAPI.io, Open Exchange Rates), `exchange_rate_api_key`, `base_currency`, `registration_open`, and `maintenance_mode`, yet **none of these 5 fields are read anywhere in the app**.
- **Placeholder accounts hide balances & block `+sub` selection:** [templates/ledger/accounts.html](../../templates/ledger/accounts.html#L134) computes cumulative balances for every account including placeholders, then hides them with `{% if not acc.placeholder %}`. Similarly, [templates/ledger/networth_report.html](../../templates/ledger/networth_report.html#L243) and [templates/ledger/flow_report.html](../../templates/ledger/flow_report.html#L252) only show `+sub` on `!a.placeholder` nodes — the opposite of what users need for category headers.
- **Datepicker ignores user `date_format` preference:** [templates/ledger/base.html](../../templates/ledger/base.html#L211-L246) hardcodes `dd/mm/yyyy` regardless of `prefs.date_format`.
- **Register `#txn-<id>` jump fails for transactions older than the last 100 rows:** [templates/ledger/register.html](../../templates/ledger/register.html#L984-L995) only checks rows in the initial 100-row slice.

### 3.2 Performance & Scalability
- **Unused `_build_tree()` query on almost every view:** 11 views call `_build_tree()` (loading all `Account` rows into memory) and pass `'account_tree'` to templates, even though the sidebar was removed from [templates/ledger/base.html](../../templates/ledger/base.html) and `_account_node.html` is completely unused.
- **Background import threads + SQLite locking:** [ledger/views.py](../../ledger/views.py#L220-L254) spawns raw `threading.Thread(..., daemon=True)` and runs an `ImportJob.objects.filter(...).update(...)` **on every single account and transaction** (e.g. 10,000+ UPDATEs for a large GnuCash import). Under SQLite without WAL/timeout, concurrent polling + updates risk `OperationalError: database is locked`. Throttle progress callbacks (e.g. every ~50 items or 250ms) and consider SQLite `WAL` mode / `timeout`.
- **Report queries do full-history scans + N+1 price queries:** [networth_report_data](../../ledger/views.py#L1265-L1310) and [_flow_report_data](../../ledger/views.py#L1443-L1475) load all splits across all time (not bounded by `post_date__lte=end`), compute sums in Python O(`dates * splits`), query `Price` one date at a time, and pass an unbounded Python `set` of `closing_txn_ids` into `NOT IN (...)` (which can hit SQLite's parameter limit).
- **`integrity_report` scans the entire ledger multiple times + N+1 queries:** [ledger/views.py](../../ledger/views.py#L1808-L2024) loads all transactions with `prefetch_related('splits')` twice, calls `t.splits.count()` in a loop inside checks #2 and #6 (causing N+1 queries despite `.annotate(sc=Count('splits'))`), and uses hardcoded URLs instead of `reverse()`.
- **Missing database indexes:** `Transaction.post_date`, `Split.reconciled`, and `Account.account_type` are heavily filtered/ordered on without explicit indexes.

### 3.3 Code Structure, Duplication & CI
- **Monolithic `views.py` (2,024 lines):** Handles auth, dashboard, registers, 4 import flows, CRUD, reconciliation, reports, prices, settings, and integrity checks in one file. Splitting into `ledger/views/` (or domain modules + `ledger/services/prices.py` and `ledger/importers/common.py`) will improve maintainability.
- **Heavy code duplication:**
  - `initAccountPicker()` (~80 lines of JS) is copy-pasted across 6 templates. Move to a static JS file `ledger/static/ledger/app.js`.
  - `_run_*_import_job` is copy-pasted 4 times in `views.py` with identical boilerplate.
  - Frankfurter API download logic is duplicated between `views.update_prices_ajax` and `management/commands/update_prices.py`.
  - `getPreset()` / `fmtDate()` is copy-pasted across `dashboard.html`, `flow_report.html`, and `networth_report.html`.
- **Broken Dependabot config:** [.github/dependabot.yml](../../.github/dependabot.yml#L7) has `package-ecosystem: ""` (empty placeholder), so Dependabot version updates cannot run cleanly.
- **Outdated CI workflow:** [.github/workflows/django.yml](../../.github/workflows/django.yml#L18-L30) uses deprecated `actions/setup-python@v3` (upgrade to `v5`), only runs `manage.py test` (add `manage.py check` and `manage.py makemigrations --check --dry-run`), and has no linter/security check.
- **Duplicate event listeners in JS:** [templates/ledger/transaction_new_partial.html](../../templates/ledger/transaction_new_partial.html#L490) re-attaches `splitsBody.addEventListener('input', updateBalance)` on every multi-split toggle; [templates/ledger/transaction_edit.html](../../templates/ledger/transaction_edit.html#L637) re-attaches FX input listeners every time a foreign-currency account is selected.

---

## 4. Test Coverage Assessment

Current tests in [ledger/tests.py](../../ledger/tests.py) (46 tests, 286 lines) are clean and fast, **but exclusively test `models.py` helpers and `ledger_tags.py`**.

**0% automated test coverage** existed at baseline for:
- All 35+ views in `ledger/views.py`
- All 4 importers (`gnucash_import`, `fineco_import`, `amex_import`, `cedolino_import`)
- `update_prices` management command & `update_prices_ajax`
- Authentication, authorization (`system_settings` staff gate, open redirects, POST-only mutations)
- Report JSON endpoints (`networth_report_data`, `income_report_data`, `expense_report_data`) and `integrity_report`

---

## 5. Low-Severity Findings & Documentation Drift

- **Documentation contradicts implementation:**
  - [docs/gnucash-import.md](../gnucash-import.md#L44-L48) claims re-importing skips existing GUIDs via `get_or_create`, whereas `gnucash_import.py` uses `update_or_create` and deletes/recreates splits on existing transactions.
  - [docs/architecture.md](../architecture.md#L139) & [README.md](../../README.md#L16) mention a **Cash flow** report, sidebar via `_account_node.html`, and self-registration via `registration_open` — none of which exist in the current code.
  - [docs/install.md](../install.md#L96) tells users to put `DATABASE_URL` in `.env`, which failed prior to #7.
- **Mixed languages in UI:** Account pickers use Italian strings (`"Cerca conto…"`, `"Nessun conto trovato"`) while the rest of the UI is English (and `UserPreferences.language` is stored but never activates Django i18n).
- **Minor frontend polish:**
  - External links in [templates/ledger/prices.html](../../templates/ledger/prices.html#L15-L16) use `target="_blank"` without `rel="noopener noreferrer"`.
  - Chart.js CDN script tags (`dashboard.html`, `flow_report.html`, `networth_report.html`) lack Subresource Integrity (`integrity` + `crossorigin`) and prevent offline self-hosted use; vendoring `chart.umd.min.js` under `ledger/static/ledger/` solves both.
  - `exportCSV()` in [templates/ledger/flow_report.html](../../templates/ledger/flow_report.html#L676) doesn't escape embedded `"` (`""`) or formula prefixes (`=`, `+`, `-`, `@`).
  - `exportPDF()` in `networth_report.html` and `flow_report.html` doesn't check if `window.open()` returned `null` (blocked popup).
  - Multi-split transactions in [templates/ledger/dashboard.html](../../templates/ledger/dashboard.html#L66-L71) concatenate multiple positive split amounts with no separator.
- **Repository hygiene:** `.DS_Store` is present in the working directory and not listed in `.gitignore`.

---

## 6. Recommended Remediation Order

1. **Immediate bug fixes:** Fix `transaction_duplicate`, `dashboard.html` Net Income, `transaction_new_partial.html` error re-init, `register.html` delegated expand + Clr badge selector, and `settings.py` `.env` ordering + `python-dotenv` ([#6](https://github.com/spiunno/webcash/issues/6), [#7](https://github.com/spiunno/webcash/issues/7)).
2. **Security & data-integrity pass:** Fix all XSS (`json_script` + escaping), Open Redirects (`url_has_allowed_host_and_scheme`), `reconcile_done` scoping + server-side balance check, `transaction.atomic()` across all multi-write paths, account parent-cycle check, `update_prices_ajax` input validation, preference choices validation, POST-only logout, and `defusedxml` ([#8](https://github.com/spiunno/webcash/issues/8), [#9](https://github.com/spiunno/webcash/issues/9), [#10](https://github.com/spiunno/webcash/issues/10), [#11](https://github.com/spiunno/webcash/issues/11)).
3. **Accounting & importer accuracy:** Fix multi-currency conversion in dashboard/accounts/reports (with missing-price warnings), fix Fineco section-bounded position fix & dual-amount handling, fix Cedolino early `break`, exclude `Imbalance-*` from counterpart suggestions, and fix GnuCash re-import split preservation & two-pass parent linking ([#12](https://github.com/spiunno/webcash/issues/12), [#13](https://github.com/spiunno/webcash/issues/13), [#14](https://github.com/spiunno/webcash/issues/14)).
4. **Testing & CI foundation:** Add view, auth/security, report, and importer unit tests (using synthetic XML & mocked `pdfplumber` fixtures), fix `.github/dependabot.yml`, and upgrade `.github/workflows/django.yml` ([#15](https://github.com/spiunno/webcash/issues/15)).
5. **Cleanup & architecture:** Remove unused `_build_tree()` / `_account_node.html`, extract shared `app.js`, split `views.py`, wire up or remove unused `SystemSettings` fields, and sync `docs/` ([#16](https://github.com/spiunno/webcash/issues/16), [#17](https://github.com/spiunno/webcash/issues/17)).
