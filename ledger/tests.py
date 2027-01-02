from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from ledger.models import (
    Account,
    ImportJob,
    Price,
    Split,
    SystemSettings,
    Transaction,
    UserPreferences,
    get_price,
)
from ledger.templatetags import ledger_tags


class AccountTests(TestCase):
    def test_full_path_root(self):
        acct = Account.objects.create(name='Assets', account_type=Account.ASSET)
        self.assertEqual(acct.full_path(), 'Assets')

    def test_full_path_nested(self):
        root = Account.objects.create(name='Assets', account_type=Account.ASSET)
        bank = Account.objects.create(name='Bank', account_type=Account.BANK, parent=root)
        checking = Account.objects.create(name='Checking', account_type=Account.BANK, parent=bank)
        self.assertEqual(checking.full_path(), 'Assets:Bank:Checking')
        self.assertEqual(str(checking), 'Assets:Bank:Checking')

    def test_normal_balance_debit_types(self):
        for t in (Account.ASSET, Account.BANK, Account.CASH,
                  Account.RECEIVABLE, Account.STOCK, Account.MUTUAL, Account.EXPENSE):
            acct = Account(account_type=t)
            self.assertEqual(acct.normal_balance, 1, f'{t} should be debit-positive')

    def test_normal_balance_credit_types(self):
        for t in (Account.LIABILITY, Account.CREDIT, Account.PAYABLE,
                  Account.INCOME, Account.EQUITY):
            acct = Account(account_type=t)
            self.assertEqual(acct.normal_balance, -1, f'{t} should be credit-positive')


class BalanceTests(TestCase):
    def setUp(self):
        self.txn = Transaction.objects.create(post_date=date(2026, 1, 1), description='t')

    def _split(self, account, value, quantity=None):
        return Split.objects.create(
            transaction=self.txn, account=account,
            value_num=Decimal(value),
            quantity_num=None if quantity is None else Decimal(quantity),
        )

    def test_balance_empty_account_is_zero(self):
        acct = Account.objects.create(name='Bank', account_type=Account.BANK)
        self.assertEqual(acct.balance(), Decimal('0'))

    def test_balance_debit_account_sums_positive(self):
        acct = Account.objects.create(name='Bank', account_type=Account.BANK)
        self._split(acct, '100.00')
        self._split(acct, '25.50')
        self.assertEqual(acct.balance(), Decimal('125.50'))

    def test_balance_credit_account_flips_sign(self):
        acct = Account.objects.create(name='Salary', account_type=Account.INCOME)
        # Income splits are stored negative; normal_balance flips them positive.
        self._split(acct, '-2000.00')
        self.assertEqual(acct.balance(), Decimal('2000.00'))

    def test_balance_prefers_quantity_over_value(self):
        acct = Account.objects.create(name='Shares', account_type=Account.STOCK)
        # quantity_num (native commodity) is used when present, else value_num.
        self._split(acct, '1500.00', quantity='10')
        self._split(acct, '300.00')  # no quantity -> value_num used
        self.assertEqual(acct.balance(), Decimal('310'))


class TransactionTests(TestCase):
    def test_is_balanced_true_when_splits_sum_to_zero(self):
        txn = Transaction.objects.create(post_date=date(2026, 1, 1))
        a = Account.objects.create(name='Bank', account_type=Account.BANK)
        b = Account.objects.create(name='Food', account_type=Account.EXPENSE)
        Split.objects.create(transaction=txn, account=a, value_num=Decimal('-50.00'))
        Split.objects.create(transaction=txn, account=b, value_num=Decimal('50.00'))
        self.assertTrue(txn.is_balanced())

    def test_is_balanced_false_when_unbalanced(self):
        txn = Transaction.objects.create(post_date=date(2026, 1, 1))
        a = Account.objects.create(name='Bank', account_type=Account.BANK)
        Split.objects.create(transaction=txn, account=a, value_num=Decimal('-50.00'))
        self.assertFalse(txn.is_balanced())

    def test_is_balanced_true_with_no_splits(self):
        txn = Transaction.objects.create(post_date=date(2026, 1, 1))
        self.assertTrue(txn.is_balanced())


class SplitTests(TestCase):
    def setUp(self):
        self.txn = Transaction.objects.create(post_date=date(2026, 1, 1))
        self.acct = Account.objects.create(name='Bank', account_type=Account.BANK)

    def test_display_amount_uses_value_when_no_quantity(self):
        s = Split.objects.create(transaction=self.txn, account=self.acct, value_num=Decimal('42.00'))
        self.assertEqual(s.display_amount, Decimal('42.00'))

    def test_display_amount_uses_quantity_when_present(self):
        s = Split.objects.create(
            transaction=self.txn, account=self.acct,
            value_num=Decimal('1500.00'), quantity_num=Decimal('10.000000'),
        )
        self.assertEqual(s.display_amount, Decimal('10.000000'))

    def test_display_amount_zero_quantity_is_not_treated_as_missing(self):
        s = Split.objects.create(
            transaction=self.txn, account=self.acct,
            value_num=Decimal('5.00'), quantity_num=Decimal('0'),
        )
        self.assertEqual(s.display_amount, Decimal('0'))


class UserPreferencesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('alice')

    def test_for_user_creates_once(self):
        p1 = UserPreferences.for_user(self.user)
        p2 = UserPreferences.for_user(self.user)
        self.assertEqual(p1.pk, p2.pk)
        self.assertEqual(UserPreferences.objects.filter(user=self.user).count(), 1)

    def test_format_amount_period_separator(self):
        p = UserPreferences(currency_symbol='$', currency_before=True, decimal_separator='.')
        self.assertEqual(p.format_amount(Decimal('1234.5')), '$1,234.50')

    def test_format_amount_comma_separator(self):
        p = UserPreferences(currency_symbol='€', currency_before=True, decimal_separator=',')
        self.assertEqual(p.format_amount(Decimal('1234.5')), '€1.234,50')

    def test_format_amount_symbol_after(self):
        p = UserPreferences(currency_symbol='€', currency_before=False, decimal_separator=',')
        self.assertEqual(p.format_amount(Decimal('1234.5')), '1.234,50 €')


class GetPriceTests(TestCase):
    def test_same_currency_is_one(self):
        self.assertEqual(get_price('EUR', 'EUR'), Decimal('1'))

    def test_direct_lookup(self):
        Price.objects.create(commodity_mnemonic='EUR', currency='USD',
                             date=date(2026, 1, 1), value_num=Decimal('1.1'))
        self.assertEqual(get_price('EUR', 'USD', date(2026, 1, 5)), Decimal('1.1'))

    def test_returns_most_recent_on_or_before_date(self):
        Price.objects.create(commodity_mnemonic='EUR', currency='USD',
                             date=date(2026, 1, 1), value_num=Decimal('1.10'))
        Price.objects.create(commodity_mnemonic='EUR', currency='USD',
                             date=date(2026, 1, 3), value_num=Decimal('1.20'))
        Price.objects.create(commodity_mnemonic='EUR', currency='USD',
                             date=date(2026, 1, 10), value_num=Decimal('1.30'))
        self.assertEqual(get_price('EUR', 'USD', date(2026, 1, 5)), Decimal('1.20'))

    def test_ignores_future_dates(self):
        Price.objects.create(commodity_mnemonic='EUR', currency='USD',
                             date=date(2026, 2, 1), value_num=Decimal('1.5'))
        self.assertIsNone(get_price('EUR', 'USD', date(2026, 1, 1)))

    def test_inverse_lookup(self):
        # Only USD->EUR stored; asking EUR->USD should invert it.
        Price.objects.create(commodity_mnemonic='USD', currency='EUR',
                             date=date(2026, 1, 1), value_num=Decimal('0.8'))
        self.assertEqual(get_price('EUR', 'USD', date(2026, 1, 5)), Decimal('1') / Decimal('0.8'))

    def test_no_price_returns_none(self):
        self.assertIsNone(get_price('EUR', 'JPY', date(2026, 1, 1)))


class ImportJobTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('bob')

    def test_result_roundtrip(self):
        job = ImportJob.objects.create(user=self.user)
        job.set_result({'accounts': 3, 'transactions': 10})
        job.save()
        job.refresh_from_db()
        self.assertEqual(job.get_result(), {'accounts': 3, 'transactions': 10})

    def test_get_result_empty_default(self):
        job = ImportJob.objects.create(user=self.user)
        self.assertEqual(job.get_result(), {})

    def test_defaults(self):
        job = ImportJob.objects.create(user=self.user)
        self.assertEqual(job.status, ImportJob.PENDING)
        self.assertEqual(job.kind, ImportJob.GNUCASH)


class SystemSettingsTests(TestCase):
    def test_get_creates_singleton(self):
        s = SystemSettings.get()
        self.assertEqual(s.pk, 1)
        self.assertEqual(SystemSettings.objects.count(), 1)

    def test_save_always_forces_pk_one(self):
        s = SystemSettings.get()
        s.base_currency = 'GBP'
        s.save()
        self.assertEqual(s.pk, 1)
        self.assertEqual(SystemSettings.objects.count(), 1)
        self.assertEqual(SystemSettings.get().base_currency, 'GBP')

    def test_delete_is_noop(self):
        s = SystemSettings.get()
        s.delete()
        self.assertEqual(SystemSettings.objects.count(), 1)


class TemplateTagTests(TestCase):
    def test_account_type_label_known(self):
        self.assertEqual(ledger_tags.account_type_label('ASSET'), 'Assets')
        self.assertEqual(ledger_tags.account_type_label('EXPENSE'), 'Expenses')

    def test_account_type_label_unknown_titlecased(self):
        self.assertEqual(ledger_tags.account_type_label('MUTUAL'), 'Mutual')

    def test_amt_none_prefs_or_value_passthrough(self):
        self.assertIsNone(ledger_tags.amt(None, object()))
        self.assertEqual(ledger_tags.amt(Decimal('1'), None), Decimal('1'))

    def test_amt_period_positive(self):
        p = UserPreferences(currency_symbol='$', currency_before=True, decimal_separator='.')
        self.assertEqual(ledger_tags.amt(Decimal('1234.5'), p), '$1,234.50')

    def test_amt_comma_negative(self):
        p = UserPreferences(currency_symbol='€', currency_before=True, decimal_separator=',')
        self.assertEqual(ledger_tags.amt(Decimal('-1234.5'), p), '-€1.234,50')

    def test_amt_symbol_after(self):
        p = UserPreferences(currency_symbol='€', currency_before=False, decimal_separator='.')
        # A non-breaking space separates amount and symbol so they don't wrap in HTML.
        self.assertEqual(ledger_tags.amt(Decimal('10'), p), '10.00 €')

    def test_amt_invalid_value_passthrough(self):
        p = UserPreferences(currency_symbol='$', currency_before=True, decimal_separator='.')
        self.assertEqual(ledger_tags.amt('not-a-number', p), 'not-a-number')

    def test_num_default_two_places(self):
        p = UserPreferences(decimal_separator='.')
        self.assertEqual(ledger_tags.num(Decimal('1234.5'), p), '1,234.50')

    def test_num_respects_decimal_places_override(self):
        class Prefs:
            decimal_separator = '.'
            decimal_places = 4
        self.assertEqual(ledger_tags.num(Decimal('1.23456'), Prefs()), '1.2346')

    def test_num_comma_negative(self):
        p = UserPreferences(decimal_separator=',')
        self.assertEqual(ledger_tags.num(Decimal('-1234.5'), p), '-1.234,50')

    def test_num_for_acct_uses_smallest_fraction(self):
        acct = Account(name='JPY', account_type=Account.CASH, smallest_fraction=1)
        p = UserPreferences(decimal_separator='.')
        self.assertEqual(ledger_tags.num_for_acct(Decimal('1234.5'), p, acct), '1,234')

    def test_num_for_acct_thousandths(self):
        acct = Account(name='Fund', account_type=Account.MUTUAL, smallest_fraction=1000)
        p = UserPreferences(decimal_separator='.')
        self.assertEqual(ledger_tags.num_for_acct(Decimal('12.3456'), p, acct), '12.346')

    def test_num_for_acct_none_account_returns_value_unformatted(self):
        # With no account there's no fraction to format against; the value passes through.
        self.assertEqual(ledger_tags.num_for_acct(Decimal('5'), None, None), Decimal('5'))

    def test_num_for_acct_none_value(self):
        self.assertEqual(ledger_tags.num_for_acct(None, None, None), '')

    def test_udate_formats_with_preference(self):
        p = UserPreferences(date_format='%d/%m/%Y')
        self.assertEqual(ledger_tags.udate(date(2026, 1, 31), p), '31/01/2026')

    def test_udate_none_passthrough(self):
        self.assertIsNone(ledger_tags.udate(None, UserPreferences()))


class SettingsConfigurationTests(TestCase):
    def test_parse_database_url_sqlite_fallback(self):
        from pathlib import Path
        from webcash.settings import _parse_database_url

        base = Path('/tmp/webcash-test')
        cfg = _parse_database_url('', base)
        self.assertEqual(cfg['ENGINE'], 'django.db.backends.sqlite3')
        self.assertEqual(cfg['NAME'], base / 'db.sqlite3')

    def test_parse_database_url_postgres_unquotes_and_preserves_options(self):
        from pathlib import Path
        from webcash.settings import _parse_database_url

        url = 'postgresql://user%2B1:p%40ss%3Aword%2F1@db.internal:5433/my%20db?sslmode=require&connect_timeout=10'
        cfg = _parse_database_url(url, Path('/tmp'))
        self.assertEqual(cfg['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(cfg['NAME'], 'my db')
        self.assertEqual(cfg['USER'], 'user+1')
        self.assertEqual(cfg['PASSWORD'], 'p@ss:word/1')
        self.assertEqual(cfg['HOST'], 'db.internal')
        self.assertEqual(cfg['PORT'], '5433')
        self.assertEqual(cfg['OPTIONS'], {'sslmode': 'require', 'connect_timeout': '10'})

    def test_parse_database_url_postgres_defaults(self):
        from pathlib import Path
        from webcash.settings import _parse_database_url

        cfg = _parse_database_url('postgres://alice@localhost/webcash', Path('/tmp'))
        self.assertEqual(cfg['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(cfg['USER'], 'alice')
        self.assertEqual(cfg['PASSWORD'], '')
        self.assertEqual(cfg['PORT'], '5432')
        self.assertNotIn('OPTIONS', cfg)

    def test_env_helpers_trim_whitespace_and_parse_booleans(self):
        import os
        from unittest import mock
        from webcash.settings import _env_bool, _env_list

        with mock.patch.dict(os.environ, {'TEST_HOSTS': ' a.example.com , , b.example.com '}, clear=False):
            self.assertEqual(_env_list('TEST_HOSTS'), ['a.example.com', 'b.example.com'])

        with mock.patch.dict(os.environ, {'TEST_FLAG': 'false'}, clear=False):
            self.assertFalse(_env_bool('TEST_FLAG', True))
        with mock.patch.dict(os.environ, {'TEST_FLAG': 'True'}, clear=False):
            self.assertTrue(_env_bool('TEST_FLAG', False))

    def test_load_dotenv_sets_missing_vars_without_overriding(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from webcash.settings import _load_dotenv

        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / '.env'
            env_file.write_text(
                '# comment\n'
                'WEBCASH_TEST_A=from_dotenv\n'
                'export WEBCASH_TEST_B="quoted value"\n'
                'WEBCASH_TEST_EXISTING=from_dotenv\n',
                encoding='utf-8',
            )
            with mock.patch.dict(os.environ, {'WEBCASH_TEST_EXISTING': 'from_env'}, clear=False):
                os.environ.pop('WEBCASH_TEST_A', None)
                os.environ.pop('WEBCASH_TEST_B', None)
                _load_dotenv(env_file)
                self.assertEqual(os.environ.get('WEBCASH_TEST_A'), 'from_dotenv')
                self.assertEqual(os.environ.get('WEBCASH_TEST_B'), 'quoted value')
                self.assertEqual(os.environ.get('WEBCASH_TEST_EXISTING'), 'from_env')

    def test_production_mode_requires_non_default_secret_key(self):
        import subprocess
        import sys
        from webcash.settings import BASE_DIR

        env = {
            'PATH': '',
            'DEBUG': 'False',
            'SECRET_KEY': 'django-insecure-test',
        }
        res = subprocess.run(
            [sys.executable, '-c', 'import webcash.settings'],
            cwd=str(BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('ImproperlyConfigured', res.stderr)

    def test_dotenv_database_url_loaded_before_databases_evaluated(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        import importlib
        import webcash.settings as settings_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            (tmp_path / '.env').write_text(
                'DATABASE_URL=postgres://dotenv_user:s%40cret@pg.local:5432/ledgerdb?sslmode=require\n'
                'DEBUG=False\n'
                'SECRET_KEY=prod-super-secret-key-0123456789abcdefghijklmnopqrstuvwxyz!\n'
                'ALLOWED_HOSTS= webcash.example.com , \n'
                'CSRF_TRUSTED_ORIGINS=https://webcash.example.com\n'
                'USE_X_FORWARDED_PROTO=True\n',
                encoding='utf-8',
            )
            saved = {k: os.environ.get(k) for k in (
                'DATABASE_URL', 'DEBUG', 'SECRET_KEY', 'ALLOWED_HOSTS',
                'CSRF_TRUSTED_ORIGINS', 'USE_X_FORWARDED_PROTO',
            )}
            try:
                for k in saved:
                    os.environ.pop(k, None)
                orig_load = settings_mod._load_dotenv
                # Point _load_dotenv at the temp .env when module is re-executed
                ns = {'__file__': str(Path(settings_mod.__file__))}
                src = Path(settings_mod.__file__).read_text(encoding='utf-8')
                src = src.replace("_load_dotenv(BASE_DIR / '.env')", f"_load_dotenv(Path({str(tmp_path / '.env')!r}))")
                exec(compile(src, settings_mod.__file__, 'exec'), ns)
                self.assertEqual(ns['DATABASES']['default']['ENGINE'], 'django.db.backends.postgresql')
                self.assertEqual(ns['DATABASES']['default']['USER'], 'dotenv_user')
                self.assertEqual(ns['DATABASES']['default']['PASSWORD'], 's@cret')
                self.assertEqual(ns['DATABASES']['default']['OPTIONS'], {'sslmode': 'require'})
                self.assertFalse(ns['DEBUG'])
                self.assertEqual(ns['ALLOWED_HOSTS'], ['webcash.example.com'])
                self.assertEqual(ns['CSRF_TRUSTED_ORIGINS'], ['https://webcash.example.com'])
                self.assertTrue(ns['SECURE_SSL_REDIRECT'])
                self.assertTrue(ns['SESSION_COOKIE_SECURE'])
                self.assertTrue(ns['CSRF_COOKIE_SECURE'])
                self.assertEqual(ns['SECURE_HSTS_SECONDS'], 31536000)
                self.assertEqual(ns['SECURE_PROXY_SSL_HEADER'], ('HTTP_X_FORWARDED_PROTO', 'https'))
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
class TransactionDuplicateViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('alice', password='testpassword123')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Bank', account_type=Account.BANK, commodity_mnemonic='EUR')
        self.fx = Account.objects.create(name='USD Cash', account_type=Account.CASH, commodity_mnemonic='USD')
        self.txn = Transaction.objects.create(
            post_date=date(2026, 1, 10),
            description='Transfer to USD',
            notes='FX transfer',
            currency='EUR',
        )
        Split.objects.create(
            transaction=self.txn, account=self.bank,
            value_num=Decimal('-100.0000'), memo='out', reconciled=True, confirmed=True,
        )
        Split.objects.create(
            transaction=self.txn, account=self.fx,
            value_num=Decimal('100.0000'), quantity_num=Decimal('110.500000'), memo='in',
        )

    def test_duplicate_requires_post(self):
        resp = self.client.get(f'/transaction/{self.txn.pk}/duplicate/')
        self.assertEqual(resp.status_code, 405)

    def test_duplicate_copies_transaction_and_splits(self):
        back_url = f'/account/{self.bank.pk}/'
        resp = self.client.post(f'/transaction/{self.txn.pk}/duplicate/', {'back': back_url})
        self.assertRedirects(resp, back_url)
        self.assertEqual(Transaction.objects.count(), 2)

        dup = Transaction.objects.exclude(pk=self.txn.pk).get()
        self.assertEqual(dup.post_date, date.today())
        self.assertEqual(dup.description, 'Transfer to USD')
        self.assertEqual(dup.notes, 'FX transfer')
        self.assertEqual(dup.currency, 'EUR')

        splits = list(dup.splits.order_by('value_num'))
        self.assertEqual(len(splits), 2)
        self.assertEqual(splits[0].account, self.bank)
        self.assertEqual(splits[0].value_num, Decimal('-100.0000'))
        self.assertIsNone(splits[0].quantity_num)
        self.assertEqual(splits[0].memo, 'out')
        self.assertFalse(splits[0].reconciled)
        self.assertFalse(splits[0].confirmed)

        self.assertEqual(splits[1].account, self.fx)
        self.assertEqual(splits[1].value_num, Decimal('100.0000'))
        self.assertEqual(splits[1].quantity_num, Decimal('110.500000'))
        self.assertEqual(splits[1].memo, 'in')

    def test_duplicate_redirects_to_dashboard_without_back(self):
        resp = self.client.post(f'/transaction/{self.txn.pk}/duplicate/')
        self.assertRedirects(resp, '/')


class DashboardViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('bob', password='testpassword123')
        self.client.force_login(self.user)
        UserPreferences.objects.create(
            user=self.user, currency_symbol='€', currency_before=True, decimal_separator='.',
        )
        self.bank = Account.objects.create(name='Bank', account_type=Account.BANK)
        self.salary = Account.objects.create(name='Salary', account_type=Account.INCOME)
        self.food = Account.objects.create(name='Food', account_type=Account.EXPENSE)
        self.rent = Account.objects.create(name='Rent', account_type=Account.EXPENSE)

    def test_net_income_displays_income_minus_expenses(self):
        t1 = Transaction.objects.create(post_date=date(2026, 2, 1), description='Paycheck')
        Split.objects.create(transaction=t1, account=self.bank, value_num=Decimal('1000.00'))
        Split.objects.create(transaction=t1, account=self.salary, value_num=Decimal('-1000.00'))

        t2 = Transaction.objects.create(post_date=date(2026, 2, 2), description='Bills')
        Split.objects.create(transaction=t2, account=self.bank, value_num=Decimal('-1250.00'))
        Split.objects.create(transaction=t2, account=self.food, value_num=Decimal('250.00'))
        Split.objects.create(transaction=t2, account=self.rent, value_num=Decimal('1000.00'))

        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['income'], Decimal('1000.00'))
        self.assertEqual(resp.context['expenses'], Decimal('1250.00'))
        self.assertEqual(resp.context['net_income'], Decimal('-250.00'))
        self.assertContains(resp, '-€250.00')
        # Multi-split positive amounts render in separate divs rather than concatenated inline
        self.assertContains(resp, '<div>')


class RegisterAndFormWorkflowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('carol', password='testpassword123')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Checking', account_type=Account.BANK)
        self.food = Account.objects.create(name='Groceries', account_type=Account.EXPENSE)
        self.txn = Transaction.objects.create(post_date=date(2026, 3, 1), description='Market')
        Split.objects.create(transaction=self.txn, account=self.bank, value_num=Decimal('-40.00'))
        Split.objects.create(transaction=self.txn, account=self.food, value_num=Decimal('40.00'))

    def test_register_delegates_expand_and_excludes_reconciled_from_toggle(self):
        resp = self.client.get(f'/account/{self.bank.pk}/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("tbody.addEventListener('click'", html)
        self.assertIn('.clr-badge[data-split-id]:not(.clr-R):not(.clr-R-clickable)', html)
        self.assertIn('window.initDatepickers?.(inner)', html)
        self.assertNotIn('if (!tbody) return;', html)

    def test_new_transaction_partial_validation_error_defines_reinit_hook(self):
        resp = self.client.post(
            f'/account/{self.bank.pk}/new/?partial=1',
            {'partial': '1', 'mode': 'simple', 'post_date': '2026-03-05', 'description': 'Missing acct'},
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('Please select a destination account.', html)
        self.assertIn('window.attachNewTxnForm = function', html)
        self.assertIn('window.attachNewTxnForm();', html)

    def test_transaction_edit_guards_duplicate_fx_listeners(self):
        resp = self.client.get(f'/transaction/{self.txn.pk}/edit/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "fxRow.dataset.fxAttached === '1'")


class XssAndCssInjectionSecurityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('secuser', password='testpassword123')
        self.client.force_login(self.user)
        self.xss_name = '</script><script>alert(1)</script><img src=x onerror=alert(2)>'
        self.asset = Account.objects.create(
            name=self.xss_name, account_type=Account.BANK, commodity_mnemonic='EUR',
        )
        self.expense = Account.objects.create(
            name=self.xss_name, account_type=Account.EXPENSE, commodity_mnemonic='EUR',
        )
        self.txn = Transaction.objects.create(
            post_date=date(2026, 4, 1), description=self.xss_name, currency='EUR',
        )
        Split.objects.create(transaction=self.txn, account=self.asset, value_num=Decimal('-25.00'))
        Split.objects.create(transaction=self.txn, account=self.expense, value_num=Decimal('25.00'))

    def test_networth_report_escapes_script_breakout_with_json_script(self):
        resp = self.client.get('/reports/networth/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn('</script><script>alert(1)', html)
        self.assertIn('id="nw-accounts-data" type="application/json"', html)
        self.assertIn('escHtml(a.name)', html)

    def test_flow_reports_escape_script_breakout_with_json_script(self):
        for url in ('/reports/income/', '/reports/expense/'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertNotIn('</script><script>alert(1)', html)
            self.assertIn('id="flow-accounts-data" type="application/json"', html)
            self.assertIn('escHtml(a.name)', html)

    def test_transaction_edit_uses_json_script_for_account_currencies(self):
        evil_ccy = '</script><script>x()</script>'
        Account.objects.filter(pk=self.asset.pk).update(commodity_mnemonic=evil_ccy)
        resp = self.client.get(f'/transaction/{self.txn.pk}/edit/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn(evil_ccy, html)
        self.assertIn('id="acct-ccys-data" type="application/json"', html)

    def test_new_transaction_partial_avoids_innerhtml_in_autocomplete(self):
        resp = self.client.get(f'/account/{self.asset.pk}/new/?partial=1')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn('acDrop.innerHTML', html)
        self.assertIn('descSpan.textContent = r.description', html)
        self.assertIn('value="${escHtml(memo)}"', html)

    def test_preferences_rejects_invalid_choices_and_css_injection(self):
        prefs = UserPreferences.for_user(self.user)
        orig_accent = prefs.accent_color
        orig_lang = prefs.language
        resp = self.client.post('/preferences/', {
            'language': 'xx',
            'date_format': '%Y;evil',
            'decimal_separator': ';',
            'currency_symbol': '€',
            'currency_before': '1',
            'accent_color': 'red; background:url(x)',
            'show_hidden_accounts': '0',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['saved'])
        prefs.refresh_from_db()
        self.assertEqual(prefs.accent_color, orig_accent)
        self.assertEqual(prefs.language, orig_lang)

    def test_profile_preferences_rejects_invalid_accent_color(self):
        prefs = UserPreferences.for_user(self.user)
        orig_accent = prefs.accent_color
        resp = self.client.post('/profile/', {
            'section': 'preferences',
            'language': 'en',
            'date_format': '%Y-%m-%d',
            'decimal_separator': '.',
            'currency_symbol': '$',
            'currency_before': '1',
            'accent_color': '#000000;position:fixed',
            'show_hidden_accounts': '0',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context['saved_section'])
        prefs.refresh_from_db()
        self.assertEqual(prefs.accent_color, orig_accent)

    def test_preferences_accepts_valid_choices(self):
        resp = self.client.post('/preferences/', {
            'language': 'it',
            'date_format': '%d/%m/%Y',
            'decimal_separator': ',',
            'currency_symbol': '€',
            'currency_before': '0',
            'accent_color': '#3d8ef8',
            'show_hidden_accounts': '1',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['saved'])
        prefs = UserPreferences.for_user(self.user)
        self.assertEqual(prefs.language, 'it')
        self.assertEqual(prefs.date_format, '%d/%m/%Y')
        self.assertEqual(prefs.decimal_separator, ',')
        self.assertEqual(prefs.accent_color, '#3d8ef8')
        self.assertTrue(prefs.show_hidden_accounts)

    def test_base_template_uses_safe_accent_color_defense_in_depth(self):
        prefs = UserPreferences.for_user(self.user)
        UserPreferences.objects.filter(pk=prefs.pk).update(accent_color='red;color:blue')
        prefs.refresh_from_db()
        self.assertEqual(prefs.safe_accent_color, '#4a9238')
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'style="--accent:#4a9238;"')
        self.assertNotContains(resp, 'red;color:blue')


class TransactionAtomicityAndValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('atomicuser', password='testpassword123')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Bank', account_type=Account.BANK, commodity_mnemonic='EUR')
        self.usd = Account.objects.create(name='USD Wallet', account_type=Account.CASH, commodity_mnemonic='USD')
        self.food = Account.objects.create(name='Food', account_type=Account.EXPENSE, commodity_mnemonic='EUR')
        self.placeholder = Account.objects.create(
            name='Expenses Header', account_type=Account.EXPENSE, placeholder=True,
        )

    def test_edit_abs_dec_preserves_four_decimal_precision(self):
        self.assertEqual(ledger_tags.edit_abs_dec(Decimal('-10.0000')), '10.00')
        self.assertEqual(ledger_tags.edit_abs_dec(Decimal('10.1250')), '10.125')
        self.assertEqual(ledger_tags.edit_abs_dec(Decimal('-0.1234')), '0.1234')
        self.assertEqual(ledger_tags.edit_abs_dec(Decimal('NaN')), '')

    def test_inline_edit_preserves_confirmed_and_quantity_num(self):
        txn = Transaction.objects.create(post_date=date(2026, 6, 1), description='FX', currency='EUR')
        s1 = Split.objects.create(
            transaction=txn, account=self.bank, value_num=Decimal('-100.0000'), confirmed=True,
        )
        s2 = Split.objects.create(
            transaction=txn, account=self.usd, value_num=Decimal('100.0000'),
            quantity_num=Decimal('112.345678'), confirmed=False,
        )

        # No Price rows exist — inline edit must preserve both confirmed and custom quantity_num
        resp = self.client.post(f'/transaction/{txn.pk}/edit/?partial=1', {
            'partial': '1',
            'post_date': '2026-06-02',
            'description': 'FX renamed',
            'split_0_id': str(s1.pk),
            'split_0_account': str(self.bank.pk),
            'split_0_value': '-100.0000',
            'split_0_memo': 'updated memo',
            'split_0_quantity': '',
            'split_1_id': str(s2.pk),
            'split_1_account': str(self.usd.pk),
            'split_1_value': '100.0000',
            'split_1_memo': '',
            'split_1_quantity': '112.345678',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'ok': True})

        s1.refresh_from_db()
        s2.refresh_from_db()
        self.assertTrue(s1.confirmed)
        self.assertEqual(s1.memo, 'updated memo')
        self.assertEqual(s2.quantity_num, Decimal('112.345678'))

    def test_edit_forms_render_full_four_decimal_precision(self):
        txn = Transaction.objects.create(post_date=date(2026, 6, 3), description='Precise', currency='EUR')
        Split.objects.create(transaction=txn, account=self.bank, value_num=Decimal('-10.1234'))
        Split.objects.create(transaction=txn, account=self.food, value_num=Decimal('10.1234'))

        for url in (f'/transaction/{txn.pk}/edit/', f'/transaction/{txn.pk}/edit/?partial=1'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, '10.1234')

    def test_transaction_edit_rolls_back_atomically_on_error(self):
        from unittest import mock

        txn = Transaction.objects.create(post_date=date(2026, 6, 4), description='Original', currency='EUR')
        s1 = Split.objects.create(transaction=txn, account=self.bank, value_num=Decimal('-50.0000'))
        s2 = Split.objects.create(transaction=txn, account=self.food, value_num=Decimal('50.0000'))

        with mock.patch.object(Split.objects, 'create', side_effect=RuntimeError('DB failure')):
            with self.assertRaises(RuntimeError):
                self.client.post(f'/transaction/{txn.pk}/edit/', {
                    'post_date': '2026-06-05',
                    'description': 'Mutated',
                    'split_0_id': str(s1.pk),
                    'split_0_account': str(self.bank.pk),
                    'split_0_value': '-50.00',
                    'split_0_memo': 'changed',
                    'split_1_id': str(s2.pk),
                    'split_1_account': str(self.food.pk),
                    'split_1_value': '30.00',
                    'split_1_memo': '',
                    'split_2_account': str(self.usd.pk),
                    'split_2_value': '20.00',
                    'split_2_memo': '',
                })

        txn.refresh_from_db()
        s1.refresh_from_db()
        self.assertEqual(txn.description, 'Original')
        self.assertEqual(s1.memo, '')
        self.assertEqual(txn.splits.count(), 2)
        self.assertEqual(set(txn.splits.values_list('pk', flat=True)), {s1.pk, s2.pk})

    def test_transaction_edit_rejects_invalid_inputs_without_500(self):
        txn = Transaction.objects.create(post_date=date(2026, 6, 4), description='Valid', currency='EUR')
        Split.objects.create(transaction=txn, account=self.bank, value_num=Decimal('-20.00'))
        Split.objects.create(transaction=txn, account=self.food, value_num=Decimal('20.00'))

        bad_payloads = [
            # Invalid date
            {
                'post_date': 'not-a-date', 'description': 'x',
                'split_0_account': str(self.bank.pk), 'split_0_value': '-20',
                'split_1_account': str(self.food.pk), 'split_1_value': '20',
            },
            # Non-integer account id
            {
                'post_date': '2026-06-04', 'description': 'x',
                'split_0_account': 'abc', 'split_0_value': '-20',
                'split_1_account': str(self.food.pk), 'split_1_value': '20',
            },
            # NaN amount
            {
                'post_date': '2026-06-04', 'description': 'x',
                'split_0_account': str(self.bank.pk), 'split_0_value': 'NaN',
                'split_1_account': str(self.food.pk), 'split_1_value': '20',
            },
            # Placeholder account
            {
                'post_date': '2026-06-04', 'description': 'x',
                'split_0_account': str(self.bank.pk), 'split_0_value': '-20',
                'split_1_account': str(self.placeholder.pk), 'split_1_value': '20',
            },
            # Invalid quantity
            {
                'post_date': '2026-06-04', 'description': 'x',
                'split_0_account': str(self.bank.pk), 'split_0_value': '-20',
                'split_1_account': str(self.usd.pk), 'split_1_value': '20',
                'split_1_quantity': 'Infinity',
            },
        ]
        for payload in bad_payloads:
            resp = self.client.post(f'/transaction/{txn.pk}/edit/', payload)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.context['errors'], f'Expected errors for {payload}')

        txn.refresh_from_db()
        self.assertEqual(txn.description, 'Valid')

    def test_transaction_new_rejects_self_transfer_placeholder_and_non_finite(self):
        bad_simple = [
            # Self-transfer
            {'mode': 'simple', 'post_date': '2026-06-10', 'to_account': str(self.bank.pk), 'debit': '10'},
            # Placeholder destination
            {'mode': 'simple', 'post_date': '2026-06-10', 'to_account': str(self.placeholder.pk), 'debit': '10'},
            # Non-integer to_account
            {'mode': 'simple', 'post_date': '2026-06-10', 'to_account': 'not-an-id', 'debit': '10'},
            # Non-finite amount
            {'mode': 'simple', 'post_date': '2026-06-10', 'to_account': str(self.food.pk), 'debit': 'Infinity'},
            # Invalid converted quantity
            {
                'mode': 'simple', 'post_date': '2026-06-10',
                'to_account': str(self.usd.pk), 'debit': '10', 'to_quantity': 'NaN',
            },
        ]
        for payload in bad_simple:
            resp = self.client.post(f'/account/{self.bank.pk}/new/', payload)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.context['errors'], f'Expected errors for {payload}')

        # Posting directly on a placeholder register is rejected
        resp = self.client.post(f'/account/{self.placeholder.pk}/new/', {
            'mode': 'simple', 'post_date': '2026-06-10',
            'to_account': str(self.bank.pk), 'debit': '10',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['errors'])

        # Multi mode rejects placeholder & non-finite & non-integer ID
        resp = self.client.post(f'/account/{self.bank.pk}/new/', {
            'mode': 'multi', 'post_date': '2026-06-10',
            'split_0_account': str(self.bank.pk), 'split_0_value': '-10',
            'split_1_account': str(self.placeholder.pk), 'split_1_value': '10',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['errors'])
        self.assertEqual(Transaction.objects.count(), 0)

    def test_account_edit_prevents_parent_cycles_and_bad_parent_id(self):
        a = Account.objects.create(name='A', account_type=Account.ASSET)
        b = Account.objects.create(name='B', account_type=Account.ASSET, parent=a)
        c = Account.objects.create(name='C', account_type=Account.ASSET, parent=b)

        # Indirect cycle: A -> B -> C -> A
        resp = self.client.post(f'/accounts/{a.pk}/edit/', {
            'name': 'A', 'account_type': Account.ASSET, 'parent': str(c.pk),
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['errors'])
        a.refresh_from_db()
        self.assertIsNone(a.parent)

        # Non-integer parent ID
        resp = self.client.post(f'/accounts/{a.pk}/edit/', {
            'name': 'A', 'account_type': Account.ASSET, 'parent': 'not-int',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['errors'])

        # Defense-in-depth: full_path terminates even if DB has a forced cycle
        Account.objects.filter(pk=a.pk).update(parent=c)
        a.refresh_from_db()
        self.assertIsInstance(a.full_path(), str)


class AuthRedirectSsrfXmlSecurityTests(TestCase):
    def setUp(self):
        self.password = 'Str0ng!Pass#2026'
        self.user = User.objects.create_user('hardened', password=self.password)
        self.bank = Account.objects.create(name='Bank', account_type=Account.BANK)
        self.food = Account.objects.create(name='Food', account_type=Account.EXPENSE)
        self.txn = Transaction.objects.create(post_date=date(2026, 5, 1), description='Lunch', currency='EUR')
        Split.objects.create(transaction=self.txn, account=self.bank, value_num=Decimal('-15.00'))
        Split.objects.create(transaction=self.txn, account=self.food, value_num=Decimal('15.00'))

    def test_login_blocks_external_open_redirects(self):
        for evil in ('https://evil.example/phish', '//evil.example/phish', 'http://evil.example'):
            resp = self.client.post(
                f'/login/?next={evil}',
                {'username': 'hardened', 'password': self.password},
            )
            self.assertRedirects(resp, '/')
            self.client.logout()

    def test_login_allows_local_next_redirect(self):
        resp = self.client.post(
            '/login/?next=/accounts/',
            {'username': 'hardened', 'password': self.password},
        )
        self.assertRedirects(resp, '/accounts/')

    def test_transaction_mutations_block_external_back_redirect(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            f'/transaction/{self.txn.pk}/duplicate/',
            {'back': 'https://evil.example/steal'},
        )
        self.assertRedirects(resp, '/')

        resp = self.client.post(
            f'/transaction/{self.txn.pk}/edit/',
            {
                'back': '//evil.example/steal',
                'post_date': '2026-05-01',
                'description': 'Lunch edited',
                'split_0_account': str(self.bank.pk),
                'split_0_value': '-15.00',
                'split_0_memo': '',
                'split_1_account': str(self.food.pk),
                'split_1_value': '15.00',
                'split_1_memo': '',
            },
        )
        self.assertRedirects(resp, '/')

        resp = self.client.post(
            f'/transaction/{self.txn.pk}/delete/',
            {'back': 'https://evil.example/steal'},
        )
        self.assertRedirects(resp, '/')

    def test_logout_requires_post(self):
        self.client.force_login(self.user)
        get_resp = self.client.get('/logout/')
        self.assertEqual(get_resp.status_code, 405)
        # User should still be authenticated after GET /logout/
        self.assertEqual(self.client.get('/').status_code, 200)

        post_resp = self.client.post('/logout/')
        self.assertRedirects(post_resp, '/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_profile_password_change_enforces_validators(self):
        self.client.force_login(self.user)
        # '12345678' is >= 8 chars but fails NumericPasswordValidator / CommonPasswordValidator
        resp = self.client.post('/profile/', {
            'section': 'password',
            'current_password': self.password,
            'new_password1': '12345678',
            'new_password2': '12345678',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context['saved_section'])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.password))

        # Strong password succeeds
        new_pw = 'An0ther!Valid#Pass99'
        resp = self.client.post('/profile/', {
            'section': 'password',
            'current_password': self.password,
            'new_password1': new_pw,
            'new_password2': new_pw,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['saved_section'], 'password')
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new_pw))

    def test_update_prices_ajax_validates_currency_and_days(self):
        self.client.force_login(self.user)
        for payload in (
            {'base': 'EUR&to=USD', 'days': '30'},
            {'base': 'XXX', 'days': '30'},
            {'base': 'EUR', 'days': '0'},
            {'base': 'EUR', 'days': '999999'},
            {'base': 'EUR', 'days': 'abc'},
        ):
            resp = self.client.post('/prices/update/', payload)
            self.assertEqual(resp.status_code, 400, f'Expected 400 for {payload}')

    def test_update_prices_command_validates_currency_and_days(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command('update_prices', base='INVALID', days=30)
        with self.assertRaises(CommandError):
            call_command('update_prices', base='EUR', days=5000)
        with self.assertRaises(CommandError):
            call_command('update_prices', base='EUR', days=0)

    def test_gnucash_xml_rejects_doctype_entity_and_gzip_bomb(self):
        import gzip
        import tempfile
        from pathlib import Path
        from ledger.gnucash_import import _parse_xml_root

        xxe_xml = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b'<gnc-v2>&xxe;</gnc-v2>'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            xxe_path = Path(tmpdir) / 'xxe.gnucash'
            xxe_path.write_bytes(xxe_xml)
            with self.assertRaises(ValueError):
                _parse_xml_root(str(xxe_path))

            bomb_path = Path(tmpdir) / 'bomb.gnucash'
            with gzip.open(bomb_path, 'wb') as gz:
                gz.write(b'A' * (256 * 1024))
            with self.assertRaises(ValueError):
                _parse_xml_root(str(bomb_path), max_bytes=1024)

    def test_external_links_and_vendored_chartjs(self):
        self.client.force_login(self.user)
        prices_resp = self.client.get('/prices/')
        self.assertContains(prices_resp, 'rel="noopener noreferrer"')

        for url in ('/', '/reports/networth/', '/reports/income/'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'chart.umd.min.js')
            self.assertNotContains(resp, 'cdn.jsdelivr.net')


class ReconciliationSecurityAndBalanceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('recuser', password='testpassword123')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Bank', account_type=Account.BANK)
        self.sub_bank = Account.objects.create(name='Savings Sub', account_type=Account.BANK, parent=self.bank)
        self.other_bank = Account.objects.create(name='Other Bank', account_type=Account.BANK)
        self.income = Account.objects.create(name='Salary', account_type=Account.INCOME)

        # Already-reconciled opening split on self.bank: +100
        t0 = Transaction.objects.create(post_date=date(2026, 1, 1), description='Opening')
        self.s_open = Split.objects.create(
            transaction=t0, account=self.bank, value_num=Decimal('100.00'),
            reconciled=True, reconcile_date=date(2026, 1, 1), confirmed=True,
        )
        Split.objects.create(transaction=t0, account=self.income, value_num=Decimal('-100.00'))

        # Unreconciled split on self.bank on 2026-01-15: +50
        t1 = Transaction.objects.create(post_date=date(2026, 1, 15), description='Deposit')
        self.s_bank = Split.objects.create(transaction=t1, account=self.bank, value_num=Decimal('50.00'))
        Split.objects.create(transaction=t1, account=self.income, value_num=Decimal('-50.00'))

        # Unreconciled split on self.sub_bank on 2026-01-16: +25
        t2 = Transaction.objects.create(post_date=date(2026, 1, 16), description='Sub Deposit')
        self.s_sub = Split.objects.create(transaction=t2, account=self.sub_bank, value_num=Decimal('25.00'))
        Split.objects.create(transaction=t2, account=self.income, value_num=Decimal('-25.00'))

        # Unreconciled split on self.other_bank on 2026-01-15: +50
        t3 = Transaction.objects.create(post_date=date(2026, 1, 15), description='Other Deposit')
        self.s_other = Split.objects.create(transaction=t3, account=self.other_bank, value_num=Decimal('50.00'))
        Split.objects.create(transaction=t3, account=self.income, value_num=Decimal('-50.00'))

        # Future split on self.bank after statement_date (2026-02-05): +50
        t4 = Transaction.objects.create(post_date=date(2026, 2, 5), description='Later Deposit')
        self.s_future = Split.objects.create(transaction=t4, account=self.bank, value_num=Decimal('50.00'))
        Split.objects.create(transaction=t4, account=self.income, value_num=Decimal('-50.00'))

    def _start(self, ending_balance, statement_date='2026-01-31', include_subaccounts=False):
        data = {'statement_date': statement_date, 'ending_balance': ending_balance}
        if include_subaccounts:
            data['include_subaccounts'] = 'on'
        return self.client.post(f'/account/{self.bank.pk}/reconcile/start/', data)

    def test_reconcile_start_rejects_non_finite_balance(self):
        resp = self._start('NaN')
        self.assertRedirects(resp, f'/account/{self.bank.pk}/')
        self.assertNotIn(f'reconcile_{self.bank.pk}', self.client.session)

    def test_reconcile_done_rejects_foreign_account_split(self):
        self._start('150.00')
        resp = self.client.post(
            f'/account/{self.bank.pk}/reconcile/done/',
            {'selected_splits': [str(self.s_other.pk)]},
        )
        self.assertRedirects(resp, f'/account/{self.bank.pk}/reconcile/')
        self.s_other.refresh_from_db()
        self.assertFalse(self.s_other.reconciled)

    def test_reconcile_done_rejects_future_split(self):
        self._start('150.00', statement_date='2026-01-31')
        resp = self.client.post(
            f'/account/{self.bank.pk}/reconcile/done/',
            {'selected_splits': [str(self.s_future.pk)]},
        )
        self.assertRedirects(resp, f'/account/{self.bank.pk}/reconcile/')
        self.s_future.refresh_from_db()
        self.assertFalse(self.s_future.reconciled)

    def test_reconcile_done_rejects_non_integer_split_id(self):
        self._start('150.00')
        resp = self.client.post(
            f'/account/{self.bank.pk}/reconcile/done/',
            {'selected_splits': ['not-an-id']},
        )
        self.assertRedirects(resp, f'/account/{self.bank.pk}/reconcile/')
        self.s_bank.refresh_from_db()
        self.assertFalse(self.s_bank.reconciled)

    def test_reconcile_done_rejects_nonzero_difference_server_side(self):
        self._start('200.00')  # starting 100 + s_bank 50 = 150 != 200
        resp = self.client.post(
            f'/account/{self.bank.pk}/reconcile/done/',
            {'selected_splits': [str(self.s_bank.pk)]},
        )
        self.assertRedirects(resp, f'/account/{self.bank.pk}/reconcile/')
        self.s_bank.refresh_from_db()
        self.assertFalse(self.s_bank.reconciled)
        self.assertIn(f'reconcile_{self.bank.pk}', self.client.session)

    def test_reconcile_done_succeeds_when_balanced(self):
        self._start('150.00')  # starting 100 + s_bank 50 = 150
        resp = self.client.post(
            f'/account/{self.bank.pk}/reconcile/done/',
            {'selected_splits': [str(self.s_bank.pk)]},
        )
        self.assertRedirects(resp, f'/account/{self.bank.pk}/')
        self.s_bank.refresh_from_db()
        self.assertTrue(self.s_bank.reconciled)
        self.assertTrue(self.s_bank.confirmed)
        self.assertEqual(self.s_bank.reconcile_date, date(2026, 1, 31))
        self.assertNotIn(f'reconcile_{self.bank.pk}', self.client.session)

    def test_reconcile_done_supports_subaccounts_when_enabled(self):
        self._start('175.00', include_subaccounts=True)  # 100 + 50 + 25 = 175
        resp = self.client.post(
            f'/account/{self.bank.pk}/reconcile/done/',
            {'selected_splits': [str(self.s_bank.pk), str(self.s_sub.pk)]},
        )
        self.assertRedirects(resp, f'/account/{self.bank.pk}/')
        self.s_bank.refresh_from_db()
        self.s_sub.refresh_from_db()
        self.assertTrue(self.s_bank.reconciled)
        self.assertTrue(self.s_sub.reconciled)


class PdfImporterTests(TestCase):
    def setUp(self):
        self.bank = Account.objects.create(name='Fineco Bank', account_type=Account.BANK, commodity_mnemonic='EUR')
        self.card = Account.objects.create(name='Amex Card', account_type=Account.CREDIT, commodity_mnemonic='EUR')
        self.hub = Account.objects.create(name='Payroll Clearing', account_type=Account.ASSET, commodity_mnemonic='EUR')
        self.usd_exp = Account.objects.create(name='US SaaS', account_type=Account.EXPENSE, commodity_mnemonic='USD')
        self.food = Account.objects.create(name='Groceries', account_type=Account.EXPENSE, commodity_mnemonic='EUR')

    def test_suggest_counterpart_ignores_imbalance_accounts(self):
        from ledger.importers.common import get_or_create_imbalance_account, suggest_counterpart_account

        imb = get_or_create_imbalance_account('EUR')
        t1 = Transaction.objects.create(post_date=date(2026, 1, 1), description='Mystery Merchant', currency='EUR')
        Split.objects.create(transaction=t1, account=self.bank, value_num=Decimal('-12.00'))
        Split.objects.create(transaction=t1, account=imb, value_num=Decimal('12.00'))

        # Must NOT suggest Imbalance-EUR as a real counterpart
        self.assertIsNone(suggest_counterpart_account(self.bank, 'Mystery Merchant'))

        # Once a categorized transaction exists, suggest that real account
        t2 = Transaction.objects.create(post_date=date(2026, 1, 2), description='Mystery Merchant', currency='EUR')
        Split.objects.create(transaction=t2, account=self.bank, value_num=Decimal('-15.00'))
        Split.objects.create(transaction=t2, account=self.food, value_num=Decimal('15.00'))
        self.assertEqual(suggest_counterpart_account(self.bank, 'Mystery Merchant'), self.food)

    def test_create_two_split_transaction_atomic_and_cross_currency(self):
        import uuid
        from unittest import mock
        from ledger.importers.common import create_two_split_transaction

        Price.objects.create(
            commodity_mnemonic='EUR', currency='USD',
            date=date(2026, 1, 1), value_num=Decimal('1.100000'),
        )
        txn = create_two_split_transaction(
            guid=uuid.uuid4(),
            post_date=date(2026, 1, 5),
            description='Cloud Hosting',
            currency='EUR',
            primary_account=self.bank,
            primary_amount=Decimal('-50.00'),
            counterpart_account=self.usd_exp,
        )
        usd_split = txn.splits.get(account=self.usd_exp)
        self.assertEqual(usd_split.value_num, Decimal('50.00'))
        self.assertEqual(usd_split.quantity_num, Decimal('55.00'))

        # Failure on second split must roll back the Transaction too
        real_create = Split.objects.create
        calls = {'n': 0}

        def fail_second(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:
                raise RuntimeError('split boom')
            return real_create(*args, **kwargs)

        before_count = Transaction.objects.count()
        with mock.patch.object(Split.objects, 'create', side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                create_two_split_transaction(
                    guid=uuid.uuid4(),
                    post_date=date(2026, 1, 6),
                    description='Should rollback',
                    currency='EUR',
                    primary_account=self.bank,
                    primary_amount=Decimal('-10.00'),
                    counterpart_account=self.food,
                )
        self.assertEqual(Transaction.objects.count(), before_count)

    def test_fineco_fix_amounts_stays_within_movimenti_section(self):
        from types import SimpleNamespace
        from ledger.fineco_import import _fix_amounts_with_positions

        words = [
            # Pre-section two-date line (must be ignored!)
            {'text': '01.01.26', 'x0': 10, 'top': 10},
            {'text': '31.03.26', 'x0': 50, 'top': 10},
            {'text': '999,99', 'x0': 120, 'top': 10},
            # Movimenti header
            {'text': 'DATA', 'x0': 10, 'top': 40},
            {'text': 'DATA', 'x0': 50, 'top': 40},
            {'text': 'USCITE', 'x0': 120, 'top': 40},
            {'text': 'ENTRATE', 'x0': 200, 'top': 40},
            # Real Movimenti row (ENTRATE at x0=205)
            {'text': '10.01.26', 'x0': 10, 'top': 60},
            {'text': '10.01.26', 'x0': 50, 'top': 60},
            {'text': '1.250,00', 'x0': 205, 'top': 60},
            {'text': 'Bonifico', 'x0': 280, 'top': 60},
            # End of Movimenti
            {'text': 'Saldo', 'x0': 10, 'top': 90},
            {'text': 'finale', 'x0': 50, 'top': 90},
            {'text': 'in', 'x0': 90, 'top': 90},
            {'text': 'euro', 'x0': 110, 'top': 90},
            # Card section line after Saldo finale (must be ignored!)
            {'text': '12.01.26', 'x0': 10, 'top': 120},
            {'text': '13.01.26', 'x0': 50, 'top': 120},
            {'text': '42,00', 'x0': 120, 'top': 120},
        ]
        fake_pdf = SimpleNamespace(pages=[SimpleNamespace(extract_words=lambda: words)])
        rows = [{'data_operazione': '10.01.26', 'data_valuta': '10.01.26', 'uscite': '1.250,00', 'entrate': '', 'descrizione': 'Bonifico'}]
        _fix_amounts_with_positions(fake_pdf, rows)
        self.assertEqual(rows[0]['entrate'], '1.250,00')
        self.assertEqual(rows[0]['uscite'], '')

    def test_fineco_checking_nets_dual_amounts_and_counts_imbalance_as_uncategorized(self):
        from ledger.fineco_import import _import_checking_rows

        rows = [
            {'data_operazione': '10.01.26', 'data_valuta': '10.01.26', 'uscite': '25,00', 'entrate': '100,00', 'descrizione': 'Netted Row'},
            {'data_operazione': '15.01.26', 'data_valuta': '15.01.26', 'uscite': '10,00', 'entrate': '', 'descrizione': 'Netted Row'},
        ]
        stats = {'transactions_created': 0, 'transactions_skipped': 0, 'categorized': 0, 'uncategorized': 0}
        _import_checking_rows(rows, self.bank, stats, lambda *a: None)

        self.assertEqual(stats['transactions_created'], 2)
        self.assertEqual(stats['categorized'], 0)
        self.assertEqual(stats['uncategorized'], 2)
        first_txn = Transaction.objects.get(post_date=date(2026, 1, 10))
        self.assertEqual(first_txn.splits.get(account=self.bank).value_num, Decimal('75.00'))

    def test_amex_import_flips_payment_sign_and_is_idempotent(self):
        from types import SimpleNamespace
        from unittest import mock
        from ledger import amex_import

        class _FakePdf:
            def __init__(self, pages):
                self.pages = pages
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        page_text = "\n".join([
            "Carta xxxx-xxxxxx-12345",
            "Data Contabilizzata in Descrizione dell'operazione Importo",
            "operazione data",
            "05.01.26 06.01.26 RISTORANTE ROMA 50,00",
            "10.01.26 10.01.26 ADDEBITO IN C/C SALVO BUON FINE 50,00",
            "Totale nuove spese 50,00",
            "Cashback",
        ])
        fake_pdf = _FakePdf([SimpleNamespace(extract_text=lambda: page_text)])
        with mock.patch('ledger.amex_import.pdfplumber.open', return_value=fake_pdf):
            stats1 = amex_import.import_file('dummy.pdf', self.card)
            stats2 = amex_import.import_file('dummy.pdf', self.card)

        self.assertEqual(stats1['transactions_created'], 2)
        self.assertEqual(stats1['total_warnings'], [])
        self.assertEqual(stats2['transactions_created'], 0)
        self.assertEqual(stats2['transactions_skipped'], 2)
        self.assertEqual(self.card.balance(), Decimal('0'))

    def test_amex_import_recognizes_cr_reversals_and_italian_foreign_amounts(self):
        from types import SimpleNamespace
        from unittest import mock
        from ledger import amex_import

        class _FakePdf:
            def __init__(self, pages):
                self.pages = pages
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        # Reproduces the issue #44 statement layout plus domestic/inline/interessi CR variants
        # and an ADDEBITO IN C/C payment line that also carries CR (must not double-flip).
        page_text = "\n".join([
            "Carta xxxx-xxxxxx-12345",
            "Data Contabilizzata in Descrizione dell'operazione Importo",
            "operazione data",
            "01.06.26 02.06.26 UNICOOP FIRENZE 31,95",
            "TAN applicabile** 14,00 %",
            "02.06.26 02.06.26 Scandic CPH Strandpark Kastrup 1.417,50 194,69",
            "Corone Danesi CR",
            "Tasso di Cambio 7.4628 + Commissione pari ad Euro 4,75",
            "TAN applicabile** 14,00 %",
            "03.06.26 04.06.26 HOTEL MILANO 100,00",
            "TAN applicabile** 14,00 %",
            "03.06.26 04.06.26 HOTEL MILANO 100,00",
            "TAN applicabile** 14,00 % CR",
            "05.06.26 05.06.26 ONLINE SHOP 20,00 CR",
            "06.06.26 06.06.26 STANDALONE CREDIT 10,00",
            "CR",
            "10.06.26 10.06.26 ADDEBITO IN C/C SALVO BUON FINE 50,00",
            "CR",
            "Totale nuove spese 192,74",
            "CR",
            "INTERESSI, ALTRI ADDEBITI E ACCREDITI",
            "15.06.26 15.06.26 CASHBACK BLU 25,00",
            "CR",
            "Totale interessi, altri addebiti e accrediti 25,00",
            "CR",
        ])
        fake_pdf = _FakePdf([SimpleNamespace(extract_text=lambda: page_text)])
        with mock.patch('ledger.amex_import.pdfplumber.open', return_value=fake_pdf):
            stats1 = amex_import.import_file('dummy.pdf', self.card)
            stats2 = amex_import.import_file('dummy.pdf', self.card)

        self.assertEqual(stats1['transactions_created'], 8)
        self.assertEqual(stats1['total_warnings'], [])
        self.assertEqual(stats2['transactions_created'], 0)
        self.assertEqual(stats2['transactions_skipped'], 8)

        # Scandic reversal: foreign amount 1.417,50 stripped from description,
        # credited (+194.69) on the credit card split and (-194.69) on counterpart.
        scandic = Transaction.objects.get(description='Scandic CPH Strandpark Kastrup')
        self.assertEqual(scandic.splits.get(account=self.card).value_num, Decimal('194.69'))
        other_split = scandic.splits.exclude(account=self.card).get()
        self.assertEqual(other_split.value_num, Decimal('-194.69'))

        # Normal purchase is an expense (-31.95 on card)
        unicoop = Transaction.objects.get(description='UNICOOP FIRENZE')
        self.assertEqual(unicoop.splits.get(account=self.card).value_num, Decimal('-31.95'))

        # Same-day purchase + reversal both imported and cancel out
        hotel_splits = sorted(
            Split.objects.filter(account=self.card, transaction__description='HOTEL MILANO')
            .values_list('value_num', flat=True)
        )
        self.assertEqual(hotel_splits, [Decimal('-100.00'), Decimal('100.00')])

        # Inline CR, standalone CR, ADDEBITO IN C/C + CR (no double flip), and interessi CR
        self.assertEqual(
            Transaction.objects.get(description='ONLINE SHOP').splits.get(account=self.card).value_num,
            Decimal('20.00'),
        )
        self.assertEqual(
            Transaction.objects.get(description='STANDALONE CREDIT').splits.get(account=self.card).value_num,
            Decimal('10.00'),
        )
        self.assertEqual(
            Transaction.objects.get(description='ADDEBITO IN C/C SALVO BUON FINE')
            .splits.get(account=self.card).value_num,
            Decimal('50.00'),
        )
        self.assertEqual(
            Transaction.objects.get(description='CASHBACK BLU').splits.get(account=self.card).value_num,
            Decimal('25.00'),
        )

        # Card balance (liability, normal_balance=-1):
        # +31.95 - 194.69 + 100 - 100 - 20 - 10 - 50 - 25 = -267.74
        self.assertEqual(self.card.balance(), Decimal('-267.74'))

    def test_amex_import_ignores_cr_outside_amount_column_when_coords_available(self):
        from types import SimpleNamespace
        from unittest import mock
        from ledger import amex_import

        class _FakePdf:
            def __init__(self, pages):
                self.pages = pages
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        lines = [
            {"text": "Carta xxxx-xxxxxx-12345", "x0": 30, "x1": 200},
            {"text": "Data Contabilizzata in Descrizione dell'operazione Importo", "x0": 30, "x1": 560},
            {"text": "operazione data", "x0": 30, "x1": 150},
            # Normal purchase followed by a description-column line ending in 'CR' (e.g. Cremona)
            {"text": "01.06.26 02.06.26 BIANCHI SRL 40,00", "x0": 30, "x1": 560},
            {"text": "CREMONA CR", "x0": 140, "x1": 260},
            # Actual reversal with CR in the right-hand Importo column
            {"text": "02.06.26 02.06.26 Scandic CPH Strandpark Kastrup 1.417,50 194,69", "x0": 30, "x1": 560},
            {"text": "Corone Danesi CR", "x0": 380, "x1": 560},
            {"text": "Totale nuove spese 154,69", "x0": 30, "x1": 560},
            {"text": "CR", "x0": 540, "x1": 560},
        ]
        page = SimpleNamespace(
            width=595,
            extract_text_lines=lambda strip=True, return_chars=False: lines,
        )
        with mock.patch('ledger.amex_import.pdfplumber.open', return_value=_FakePdf([page])):
            stats = amex_import.import_file('dummy.pdf', self.card)

        self.assertEqual(stats['transactions_created'], 2)
        self.assertEqual(stats['total_warnings'], [])
        bianchi = Transaction.objects.get(description='BIANCHI SRL')
        scandic = Transaction.objects.get(description='Scandic CPH Strandpark Kastrup')
        self.assertEqual(bianchi.splits.get(account=self.card).value_num, Decimal('-40.00'))
        self.assertEqual(scandic.splits.get(account=self.card).value_num, Decimal('194.69'))

    def test_cedolino_skips_keyword_without_column_amount_and_balances(self):
        from types import SimpleNamespace
        from unittest import mock
        from ledger import cedolino_import

        words = [
            # Table header anchors
            {'text': 'BASE', 'x0': 100, 'x1': 150, 'top': 20},
            {'text': 'TRATTENUTE', 'x0': 200, 'x1': 300, 'top': 20},
            {'text': 'COMPETENZE', 'x0': 350, 'x1': 450, 'top': 20},
            # Earlier note line mentioning IRPEF with NO amount in TRATTENUTE (must NOT stop scan!)
            {'text': 'Scaglione', 'x0': 10, 'x1': 60, 'top': 40},
            {'text': 'IRPEF', 'x0': 65, 'x1': 100, 'top': 40},
            {'text': '23%', 'x0': 105, 'x1': 130, 'top': 40},
            # Actual COMPETENZE line
            {'text': 'COMPETENZE', 'x0': 10, 'x1': 80, 'top': 60},
            {'text': 'MENSILI', 'x0': 85, 'x1': 130, 'top': 60},
            {'text': '2.000,00', 'x0': 400, 'x1': 450, 'top': 60},
            # Actual IRPEF deduction line below the note
            {'text': 'IRPEF', 'x0': 10, 'x1': 50, 'top': 80},
            {'text': 'netta', 'x0': 55, 'x1': 85, 'top': 80},
            {'text': '450,00', 'x0': 260, 'x1': 300, 'top': 80},
            # Netto a pagare box
            {'text': 'NETTO', 'x0': 360, 'x1': 400, 'top': 120},
            {'text': 'PAGARE', 'x0': 405, 'x1': 450, 'top': 120},
            {'text': '1.550,00', 'x0': 400, 'x1': 450, 'top': 140},
        ]
        class _FakePdf:
            def __init__(self, pages):
                self.pages = pages
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        fake_pdf = _FakePdf([SimpleNamespace(extract_words=lambda: words)])
        with mock.patch('ledger.cedolino_import.pdfplumber.open', return_value=fake_pdf):
            stats = cedolino_import.import_file('dummy.pdf', self.hub, date(2026, 1, 27))

        self.assertEqual(stats['transactions_created'], 3)
        self.assertEqual(stats['clearing_residual'], '0.00')
        self.assertEqual(self.hub.balance(), Decimal('0.00'))
        self.assertNotIn('IRPEF', stats['missing_lines'])


class GnuCashImporterTests(TestCase):
    def _write_xml(self, tmpdir, body):
        from pathlib import Path
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<gnc-v2 '
            'xmlns:gnc="http://www.gnucash.org/XML/gnc" '
            'xmlns:act="http://www.gnucash.org/XML/act" '
            'xmlns:trn="http://www.gnucash.org/XML/trn" '
            'xmlns:split="http://www.gnucash.org/XML/split" '
            'xmlns:ts="http://www.gnucash.org/XML/ts" '
            'xmlns:cmdty="http://www.gnucash.org/XML/cmdty" '
            'xmlns:slot="http://www.gnucash.org/XML/slot">\n'
            '<gnc:book version="2.0.0">\n'
            f'{body}\n'
            '</gnc:book>\n'
            '</gnc-v2>\n'
        )
        p = Path(tmpdir) / 'sample.gnucash'
        p.write_text(xml, encoding='utf-8')
        return str(p)

    def test_out_of_order_accounts_link_parents_and_reimport_is_idempotent(self):
        import tempfile
        import uuid
        from ledger.gnucash_import import import_file

        parent_guid = str(uuid.uuid4())
        child_guid = str(uuid.uuid4())
        exp_guid = str(uuid.uuid4())
        trn_guid = str(uuid.uuid4())
        sp1_guid = str(uuid.uuid4())
        sp2_guid = str(uuid.uuid4())

        # Deliberately put child account BEFORE its parent account in XML
        body = f"""
        <gnc:account version="2.0.0">
          <act:name>Checking</act:name>
          <act:id type="guid">{child_guid}</act:id>
          <act:type>BANK</act:type>
          <act:commodity><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></act:commodity>
          <act:parent type="guid">{parent_guid}</act:parent>
        </gnc:account>
        <gnc:account version="2.0.0">
          <act:name>Assets</act:name>
          <act:id type="guid">{parent_guid}</act:id>
          <act:type>ASSET</act:type>
          <act:commodity><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></act:commodity>
        </gnc:account>
        <gnc:account version="2.0.0">
          <act:name>Food</act:name>
          <act:id type="guid">{exp_guid}</act:id>
          <act:type>EXPENSE</act:type>
          <act:commodity><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></act:commodity>
        </gnc:account>
        <gnc:transaction version="2.0.0">
          <trn:id type="guid">{trn_guid}</trn:id>
          <trn:currency><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></trn:currency>
          <trn:date-posted><ts:date>2026-01-20 00:00:00 +0000</ts:date></trn:date-posted>
          <trn:description>Supermarket</trn:description>
          <trn:splits>
            <trn:split>
              <split:id type="guid">{sp1_guid}</split:id>
              <split:reconciled-state>y</split:reconciled-state>
              <split:reconcile-date><ts:date>2026-02-01 00:00:00 +0000</ts:date></split:reconcile-date>
              <split:value>-4500/100</split:value>
              <split:quantity>-4500/100</split:quantity>
              <split:account type="guid">{child_guid}</split:account>
            </trn:split>
            <trn:split>
              <split:id type="guid">{sp2_guid}</split:id>
              <split:reconciled-state>c</split:reconciled-state>
              <split:value>4500/100</split:value>
              <split:quantity>4500/100</split:quantity>
              <split:account type="guid">{exp_guid}</split:account>
            </trn:split>
          </trn:splits>
        </gnc:transaction>
        """

        with tempfile.TemporaryDirectory() as tmpdir:
            xml_path = self._write_xml(tmpdir, body)
            stats1 = import_file(xml_path)

            self.assertEqual(stats1['accounts_created'], 3)
            self.assertEqual(stats1['transactions_created'], 1)
            checking = Account.objects.get(guid=uuid.UUID(child_guid))
            assets = Account.objects.get(guid=uuid.UUID(parent_guid))
            self.assertEqual(checking.parent, assets)

            sp1 = Split.objects.get(guid=uuid.UUID(sp1_guid))
            sp2 = Split.objects.get(guid=uuid.UUID(sp2_guid))
            self.assertTrue(sp1.reconciled)
            self.assertTrue(sp1.confirmed)
            self.assertEqual(sp1.reconcile_date, date(2026, 2, 1))
            self.assertFalse(sp2.reconciled)
            self.assertTrue(sp2.confirmed)

            # Manual edit must survive re-import (existing GUIDs are skipped, not wiped)
            txn = Transaction.objects.get(guid=uuid.UUID(trn_guid))
            txn.description = 'Manually edited'
            txn.save()
            sp2.memo = 'Keep me'
            sp2.save()

            stats2 = import_file(xml_path)
            self.assertEqual(stats2['accounts_skipped'], 3)
            self.assertEqual(stats2['transactions_skipped'], 1)
            self.assertEqual(stats2['transactions_created'], 0)
            txn.refresh_from_db()
            sp2.refresh_from_db()
            self.assertEqual(txn.description, 'Manually edited')
            self.assertEqual(sp2.memo, 'Keep me')

    def test_unknown_split_account_raises_without_unbalanced_transaction(self):
        import tempfile
        import uuid
        from ledger.gnucash_import import import_file

        acct_guid = str(uuid.uuid4())
        missing_guid = str(uuid.uuid4())
        trn_guid = str(uuid.uuid4())
        body = f"""
        <gnc:account version="2.0.0">
          <act:name>Bank</act:name>
          <act:id type="guid">{acct_guid}</act:id>
          <act:type>BANK</act:type>
          <act:commodity><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></act:commodity>
        </gnc:account>
        <gnc:transaction version="2.0.0">
          <trn:id type="guid">{trn_guid}</trn:id>
          <trn:currency><cmdty:space>CURRENCY</cmdty:space><cmdty:id>EUR</cmdty:id></trn:currency>
          <trn:date-posted><ts:date>2026-01-20 00:00:00 +0000</ts:date></trn:date-posted>
          <trn:description>Broken</trn:description>
          <trn:splits>
            <trn:split>
              <split:id type="guid">{uuid.uuid4()}</split:id>
              <split:value>-100/100</split:value>
              <split:quantity>-100/100</split:quantity>
              <split:account type="guid">{acct_guid}</split:account>
            </trn:split>
            <trn:split>
              <split:id type="guid">{uuid.uuid4()}</split:id>
              <split:value>100/100</split:value>
              <split:quantity>100/100</split:quantity>
              <split:account type="guid">{missing_guid}</split:account>
            </trn:split>
          </trn:splits>
        </gnc:transaction>
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            xml_path = self._write_xml(tmpdir, body)
            with self.assertRaises(ValueError):
                import_file(xml_path)
        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(Split.objects.count(), 0)

    def test_parse_value_rejects_zero_denominator(self):
        from ledger.gnucash_import import _parse_value

        with self.assertRaises(ValueError):
            _parse_value('100/0')
        with self.assertRaises(ValueError):
            _parse_value('NaN')

    def test_throttled_progress_cb_batches_db_updates_and_flushes_end(self):
        from ledger.views import _make_throttled_progress_cb

        user = User.objects.create_user('impuser', password='testpassword123')
        job = ImportJob.objects.create(user=user)
        cb = _make_throttled_progress_cb(job.pk, min_interval=60.0, min_step=50)

        with self.assertNumQueries(3):
            for i in range(101):
                cb('Importing transactions', i, 100)

        job.refresh_from_db()
        self.assertEqual(job.phase, 'Importing transactions')
        self.assertEqual(job.progress, 100)
        self.assertEqual(job.total, 100)

    def test_sqlite_database_config_sets_busy_timeout(self):
        from pathlib import Path
        from webcash.settings import _parse_database_url

        cfg = _parse_database_url('', Path('/tmp'))
        self.assertEqual(cfg['OPTIONS']['timeout'], 20)
class MultiCurrencyAggregationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('fxuser', password='testpassword123')
        self.client.force_login(self.user)
        sys_cfg = SystemSettings.get()
        sys_cfg.base_currency = 'EUR'
        sys_cfg.save()

        self.assets_hdr = Account.objects.create(
            name='Assets', account_type=Account.ASSET, commodity_mnemonic='EUR', placeholder=True,
        )
        self.eur_bank = Account.objects.create(
            name='EUR Bank', account_type=Account.BANK, commodity_mnemonic='EUR', parent=self.assets_hdr,
        )
        self.usd_bank = Account.objects.create(
            name='USD Bank', account_type=Account.BANK, commodity_mnemonic='USD', parent=self.assets_hdr,
        )
        self.jpy_cash = Account.objects.create(
            name='JPY Cash', account_type=Account.CASH, commodity_mnemonic='JPY', parent=self.assets_hdr,
        )
        self.exp_hdr = Account.objects.create(
            name='Expenses', account_type=Account.EXPENSE, commodity_mnemonic='EUR', placeholder=True,
        )
        self.eur_food = Account.objects.create(
            name='Food', account_type=Account.EXPENSE, commodity_mnemonic='EUR', parent=self.exp_hdr,
        )
        self.jpy_travel = Account.objects.create(
            name='Japan Trip', account_type=Account.EXPENSE, commodity_mnemonic='JPY', parent=self.exp_hdr,
        )
        self.income = Account.objects.create(
            name='Income', account_type=Account.INCOME, commodity_mnemonic='EUR',
        )

        # 1 USD = 0.80 EUR
        Price.objects.create(
            commodity_mnemonic='USD', currency='EUR',
            date=date(2026, 1, 1), value_num=Decimal('0.800000'),
        )

    def test_dashboard_converts_currencies_and_warns_missing_prices(self):
        t1 = Transaction.objects.create(post_date=date(2026, 1, 10), description='EUR deposit', currency='EUR')
        Split.objects.create(transaction=t1, account=self.eur_bank, value_num=Decimal('1000.00'))
        Split.objects.create(transaction=t1, account=self.income, value_num=Decimal('-1000.00'))

        t2 = Transaction.objects.create(post_date=date(2026, 1, 10), description='USD deposit', currency='USD')
        Split.objects.create(transaction=t2, account=self.usd_bank, value_num=Decimal('100.00'))
        Split.objects.create(transaction=t2, account=self.income, value_num=Decimal('-100.00'), quantity_num=Decimal('-80.00'))

        t3 = Transaction.objects.create(post_date=date(2026, 1, 10), description='JPY cash', currency='JPY')
        Split.objects.create(transaction=t3, account=self.jpy_cash, value_num=Decimal('10000.00'))
        Split.objects.create(transaction=t3, account=self.income, value_num=Decimal('-10000.00'), quantity_num=Decimal('0.00'))

        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        # 1000 EUR + (100 USD * 0.80) = 1080 EUR; unpriced JPY excluded & flagged
        self.assertEqual(resp.context['assets'], Decimal('1080.00'))
        self.assertEqual(resp.context['missing_prices'], ['JPY/EUR'])
        self.assertContains(resp, 'JPY/EUR')

    def test_accounts_overview_converts_children_into_placeholder_parent(self):
        t1 = Transaction.objects.create(post_date=date(2026, 1, 10), description='EUR', currency='EUR')
        Split.objects.create(transaction=t1, account=self.eur_bank, value_num=Decimal('500.00'))
        Split.objects.create(transaction=t1, account=self.income, value_num=Decimal('-500.00'))

        t2 = Transaction.objects.create(post_date=date(2026, 1, 10), description='USD', currency='USD')
        Split.objects.create(transaction=t2, account=self.usd_bank, value_num=Decimal('100.00'))
        Split.objects.create(transaction=t2, account=self.income, value_num=Decimal('-100.00'), quantity_num=Decimal('-80.00'))

        t3 = Transaction.objects.create(post_date=date(2026, 1, 10), description='JPY', currency='JPY')
        Split.objects.create(transaction=t3, account=self.jpy_cash, value_num=Decimal('10000.00'))
        Split.objects.create(transaction=t3, account=self.income, value_num=Decimal('-10000.00'), quantity_num=Decimal('0.00'))

        resp = self.client.get('/accounts/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['missing_prices'], ['JPY/EUR'])

        by_id = {row['account'].pk: row['account'] for row in resp.context['flat']}
        # Assets placeholder rolls up 500 EUR + 100 USD * 0.80 = 580 EUR
        self.assertEqual(by_id[self.assets_hdr.pk].cum_balance, Decimal('580.00'))
        self.assertContains(resp, '580.00')
        self.assertContains(resp, 'JPY/EUR')

    def test_networth_report_data_converts_and_reports_missing_prices(self):
        t1 = Transaction.objects.create(post_date=date(2026, 1, 5), description='EUR', currency='EUR')
        Split.objects.create(transaction=t1, account=self.eur_bank, value_num=Decimal('500.00'))
        Split.objects.create(transaction=t1, account=self.income, value_num=Decimal('-500.00'))

        t2 = Transaction.objects.create(post_date=date(2026, 1, 5), description='USD', currency='USD')
        Split.objects.create(transaction=t2, account=self.usd_bank, value_num=Decimal('100.00'))
        Split.objects.create(transaction=t2, account=self.income, value_num=Decimal('-100.00'), quantity_num=Decimal('-80.00'))

        t3 = Transaction.objects.create(post_date=date(2026, 1, 5), description='JPY', currency='JPY')
        Split.objects.create(transaction=t3, account=self.jpy_cash, value_num=Decimal('10000.00'))
        Split.objects.create(transaction=t3, account=self.income, value_num=Decimal('-10000.00'), quantity_num=Decimal('0.00'))

        ids = f'{self.eur_bank.pk},{self.usd_bank.pk},{self.jpy_cash.pk}'
        resp = self.client.get(
            f'/reports/networth/data/?start=2026-01-31&end=2026-01-31&step=month&currency=EUR&accounts={ids}'
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['assets'], [580.0])
        self.assertEqual(data['net_worth'], [580.0])
        self.assertEqual(data['missing_prices'], ['JPY/EUR'])

    def test_flow_report_nets_refunds_and_reports_missing_prices(self):
        # Month 1: +100 EUR spent on Food
        t1 = Transaction.objects.create(post_date=date(2026, 1, 15), description='Groceries', currency='EUR')
        Split.objects.create(transaction=t1, account=self.eur_food, value_num=Decimal('100.00'))
        Split.objects.create(transaction=t1, account=self.eur_bank, value_num=Decimal('-100.00'))

        # Month 2: -30 EUR refund on Food (nets total to 70, NOT 130)
        t2 = Transaction.objects.create(post_date=date(2026, 2, 10), description='Refund', currency='EUR')
        Split.objects.create(transaction=t2, account=self.eur_food, value_num=Decimal('-30.00'))
        Split.objects.create(transaction=t2, account=self.eur_bank, value_num=Decimal('30.00'))

        # Month 1: unpriced JPY expense
        t3 = Transaction.objects.create(post_date=date(2026, 1, 20), description='Ramen', currency='JPY')
        Split.objects.create(transaction=t3, account=self.jpy_travel, value_num=Decimal('2000.00'))
        Split.objects.create(transaction=t3, account=self.jpy_cash, value_num=Decimal('-2000.00'))

        ids = f'{self.eur_food.pk},{self.jpy_travel.pk}'
        resp = self.client.get(
            f'/reports/expense/data/?start=2026-01-01&end=2026-02-28&step=month&currency=EUR&accounts={ids}'
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['missing_prices'], ['JPY/EUR'])
        cats = {c['name']: c for c in data['categories']}
        self.assertEqual(cats['Food']['data'], [100.0, -30.0])
        self.assertEqual(cats['Food']['total'], 70.0)
        self.assertEqual(cats['Japan Trip']['total'], 0.0)

    def test_report_templates_enable_sub_button_on_placeholders_and_have_warning_banner(self):
        for url in ('/reports/networth/', '/reports/expense/', '/reports/income/'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertIn('id="rpt-missing-prices"', html)
            self.assertNotIn('if (children.length && !a.placeholder)', html)
            self.assertIn('if (children.length)', html)
