import io
import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from .models import Account, ImportJob, Price, Split, SystemSettings, Transaction


class _FakeHttpResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode('utf-8')

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class AuthenticationAndAuthorizationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='member', password='StrongPass!987')
        self.other = User.objects.create_user(username='other', password='StrongPass!654')
        self.staff = User.objects.create_user(
            username='adminuser', password='StrongPass!321', is_staff=True
        )
        self.bank = Account.objects.create(name='Checking', account_type=Account.BANK)

    def test_anonymous_users_redirected_to_login(self):
        protected_urls = [
            reverse('dashboard'),
            reverse('accounts_overview'),
            reverse('account_register', args=[self.bank.pk]),
            reverse('system_settings'),
            reverse('integrity_report'),
            reverse('price_list'),
            reverse('saved_reports'),
            reverse('exchange_rate_api'),
            reverse('preferences'),
            reverse('profile'),
            reverse('import_gnucash'),
        ]
        for url in protected_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302, f'Expected redirect for {url}')
            self.assertIn('/login/', resp['Location'])

    def test_login_invalid_credentials_and_authenticated_redirect(self):
        resp = self.client.post(reverse('login'), {
            'username': 'member',
            'password': 'wrong-password',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Invalid username or password.')

        self.client.force_login(self.user)
        resp_logged_in = self.client.get(reverse('login'))
        self.assertRedirects(resp_logged_in, reverse('dashboard'))

    def test_system_settings_requires_staff_on_get_and_post(self):
        self.client.force_login(self.user)

        get_resp = self.client.get(reverse('system_settings'))
        self.assertRedirects(get_resp, reverse('dashboard'))

        post_resp = self.client.post(reverse('system_settings'), {
            'base_currency': 'USD',
            'exchange_rate_provider': 'manual',
            'maintenance_mode': '1',
            'notes': 'unauthorized edit',
        })
        self.assertRedirects(post_resp, reverse('dashboard'))

        sys_cfg = SystemSettings.get()
        self.assertEqual(sys_cfg.base_currency, 'EUR')
        self.assertFalse(sys_cfg.maintenance_mode)
        self.assertEqual(sys_cfg.notes, '')

    def test_system_settings_allows_staff_to_view_and_update(self):
        self.client.force_login(self.staff)

        get_resp = self.client.get(reverse('system_settings'))
        self.assertEqual(get_resp.status_code, 200)

        post_resp = self.client.post(reverse('system_settings'), {
            'base_currency': 'usd',
            'exchange_rate_provider': 'frankfurter',
            'exchange_rate_api_key': 'secret-key',
            'maintenance_mode': '1',
            'registration_open': '1',
            'notes': 'staff note',
        })
        self.assertEqual(post_resp.status_code, 200)
        self.assertTrue(post_resp.context['saved'])

        sys_cfg = SystemSettings.get()
        self.assertEqual(sys_cfg.base_currency, 'USD')
        self.assertTrue(sys_cfg.maintenance_mode)
        self.assertTrue(sys_cfg.registration_open)
        self.assertEqual(sys_cfg.notes, 'staff note')

    def test_import_job_views_are_scoped_to_owner(self):
        job = ImportJob.objects.create(user=self.user, kind=ImportJob.GNUCASH)

        self.client.force_login(self.other)
        self.assertEqual(
            self.client.get(reverse('import_job_status', args=[job.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('import_job_progress', args=[job.pk])).status_code,
            404,
        )

        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse('import_job_status', args=[job.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse('import_job_progress', args=[job.pk])).status_code,
            200,
        )


class AccountRegisterAndSplitActionsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='reguser', password='StrongPass!987')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Checking', account_type=Account.BANK)
        self.card = Account.objects.create(name='Credit Card', account_type=Account.CREDIT)
        self.groceries = Account.objects.create(name='Groceries', account_type=Account.EXPENSE)

    def _add_txn(self, post_date, desc, from_acct, to_acct, amount):
        txn = Transaction.objects.create(post_date=post_date, description=desc)
        s1 = Split.objects.create(transaction=txn, account=from_acct, value_num=amount)
        s2 = Split.objects.create(transaction=txn, account=to_acct, value_num=-amount)
        return txn, s1, s2

    def test_account_register_computes_running_balances_and_paginates(self):
        start = date(2025, 1, 1)
        for i in range(105):
            self._add_txn(
                start + timedelta(days=i),
                f'Deposit {i}',
                self.bank,
                self.groceries,
                Decimal('10.00'),
            )

        resp = self.client.get(reverse('account_register', args=[self.bank.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context['has_more'])
        self.assertEqual(resp.context['current_offset'], 5)
        rows = resp.context['rows']
        self.assertEqual(len(rows), 100)
        # First 5 transactions sum to 50.00, so row 0 running balance is 60.00 and last is 1050.00
        self.assertEqual(rows[0]['running'], Decimal('60.00'))
        self.assertEqual(rows[-1]['running'], Decimal('1050.00'))

        # Fetch the older page via account_register_rows
        older = self.client.get(
            reverse('account_register_rows', args=[self.bank.pk]),
            {'before': '5'},
        )
        self.assertEqual(older.status_code, 200)
        self.assertFalse(older.context['has_more'])
        self.assertEqual(older.context['new_offset'], 0)
        self.assertEqual(len(older.context['rows']), 5)
        self.assertEqual(older.context['rows'][0]['running'], Decimal('10.00'))
        self.assertEqual(older.context['rows'][-1]['running'], Decimal('50.00'))

        # Edge cases: before<=0 or non-integer
        self.assertEqual(
            self.client.get(
                reverse('account_register_rows', args=[self.bank.pk]),
                {'before': '0'},
            ).content,
            b'',
        )
        self.assertEqual(
            self.client.get(
                reverse('account_register_rows', args=[self.bank.pk]),
                {'before': 'not-an-int'},
            ).content,
            b'',
        )

    def test_account_register_credit_account_flips_running_sign(self):
        # Buying 45 EUR on credit card: credit card split is -45, normal_balance is -1 -> +45 owed
        self._add_txn(date(2025, 3, 1), 'Market', self.groceries, self.card, Decimal('45.00'))
        resp = self.client.get(reverse('account_register', args=[self.card.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['rows'][0]['running'], Decimal('45.00'))

    def test_account_register_focus_txn_expands_window_for_older_transactions(self):
        # Create 150 transactions sharing dates to exercise post_date + enter_date + pk ordering
        start = date(2025, 1, 1)
        txns = []
        for i in range(150):
            txn, _, _ = self._add_txn(
                start + timedelta(days=i // 3),
                f'Entry {i}',
                self.bank,
                self.groceries,
                Decimal('10.00'),
            )
            txns.append(txn)

        register_url = reverse('account_register', args=[self.bank.pk])

        # Focusing an older transaction (index 25) lowers offset to 25 - 20 = 5
        resp = self.client.get(register_url, {'txn': str(txns[25].pk)})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['current_offset'], 5)
        self.assertTrue(resp.context['has_more'])
        rows = resp.context['rows']
        self.assertEqual(len(rows), 145)
        self.assertEqual(rows[0]['txn'].pk, txns[5].pk)
        self.assertEqual(rows[0]['running'], Decimal('60.00'))
        self.assertEqual(rows[20]['txn'].pk, txns[25].pk)
        self.assertEqual(rows[20]['running'], Decimal('260.00'))
        self.assertEqual(rows[-1]['running'], Decimal('1500.00'))

        # Focusing near the beginning (index 5) clamps offset to 0
        resp_near_start = self.client.get(register_url, {'txn': str(txns[5].pk)})
        self.assertEqual(resp_near_start.context['current_offset'], 0)
        self.assertFalse(resp_near_start.context['has_more'])
        self.assertEqual(len(resp_near_start.context['rows']), 150)

        # Focusing a recent transaction (within last 100) keeps default offset 50
        resp_recent = self.client.get(register_url, {'txn': str(txns[120].pk)})
        self.assertEqual(resp_recent.context['current_offset'], 50)
        self.assertTrue(resp_recent.context['has_more'])
        self.assertEqual(len(resp_recent.context['rows']), 100)

        # Invalid or unrelated txn parameter falls back cleanly to default offset 50
        other_txn, _, _ = self._add_txn(
            date(2025, 1, 1), 'Card only', self.groceries, self.card, Decimal('15.00')
        )
        for bad_val in ('not-an-int', '9999999', str(other_txn.pk)):
            resp_bad = self.client.get(register_url, {'txn': bad_val})
            self.assertEqual(resp_bad.status_code, 200)
            self.assertEqual(resp_bad.context['current_offset'], 50)
            self.assertEqual(len(resp_bad.context['rows']), 100)

    def test_transaction_edit_redirect_focuses_saved_txn_on_account_register(self):
        txn, s1, s2 = self._add_txn(
            date(2025, 4, 1), 'Old desc', self.bank, self.groceries, Decimal('-25.00')
        )
        register_url = reverse('account_register', args=[self.bank.pk])
        payload = {
            'post_date': '2025-04-01',
            'description': 'New desc',
            'back': register_url,
            'split_0_id': str(s1.pk),
            'split_0_account': str(self.bank.pk),
            'split_0_value': '-25.00',
            'split_0_memo': '',
            'split_1_id': str(s2.pk),
            'split_1_account': str(self.groceries.pk),
            'split_1_value': '25.00',
            'split_1_memo': '',
        }
        resp = self.client.post(reverse('transaction_edit', args=[txn.pk]), payload)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], f'{register_url}?txn={txn.pk}#txn-{txn.pk}')

        # Non-register back URLs are preserved without adding txn query/hash
        payload['back'] = reverse('integrity_report')
        resp_other = self.client.post(reverse('transaction_edit', args=[txn.pk]), payload)
        self.assertRedirects(resp_other, reverse('integrity_report'))

    def test_register_template_preserves_saved_txn_position_and_jump_links(self):
        txn, _, _ = self._add_txn(
            date(2025, 5, 1), 'Lunch', self.bank, self.groceries, Decimal('-14.00')
        )
        resp = self.client.get(reverse('account_register', args=[self.bank.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f"SAVED_TXN_STORAGE_KEY = 'webcash_saved_txn_{self.bank.pk}'")
        self.assertContains(resp, "url.searchParams.set('txn', targetTxnId)")
        self.assertContains(resp, 'row-just-saved')
        self.assertContains(
            resp,
            f'{reverse("account_register", args=[self.groceries.pk])}?txn={txn.pk}#txn-{txn.pk}',
        )

    def test_split_toggle_confirmed_and_unreconcile(self):
        _, split, _ = self._add_txn(
            date(2025, 2, 1), 'Coffee', self.bank, self.groceries, Decimal('-3.50')
        )

        # GET rejected with 405
        self.assertEqual(
            self.client.get(reverse('split_toggle_confirmed', args=[split.pk])).status_code,
            405,
        )
        self.assertEqual(
            self.client.get(reverse('split_unreconcile', args=[split.pk])).status_code,
            405,
        )

        # Toggle confirmed False -> True -> False
        r1 = self.client.post(reverse('split_toggle_confirmed', args=[split.pk]))
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.json()['confirmed'])
        split.refresh_from_db()
        self.assertTrue(split.confirmed)

        r2 = self.client.post(reverse('split_toggle_confirmed', args=[split.pk]))
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(r2.json()['confirmed'])

        # Unreconcile on non-reconciled split returns 400
        r_err = self.client.post(reverse('split_unreconcile', args=[split.pk]))
        self.assertEqual(r_err.status_code, 400)
        self.assertEqual(r_err.json()['error'], 'not_reconciled')

        # Reconcile split -> toggle-confirmed rejected with 400
        split.reconciled = True
        split.confirmed = True
        split.reconcile_date = date(2025, 2, 28)
        split.save()

        r_locked = self.client.post(reverse('split_toggle_confirmed', args=[split.pk]))
        self.assertEqual(r_locked.status_code, 400)
        self.assertEqual(r_locked.json()['error'], 'reconciled')

        # Unreconcile succeeds and clears reconciled, reconcile_date, confirmed
        r_unrec = self.client.post(reverse('split_unreconcile', args=[split.pk]))
        self.assertEqual(r_unrec.status_code, 200)
        self.assertTrue(r_unrec.json()['ok'])
        split.refresh_from_db()
        self.assertFalse(split.reconciled)
        self.assertIsNone(split.reconcile_date)
        self.assertFalse(split.confirmed)

    def test_reconcile_postpone_and_cancel_session_lifecycle(self):
        self.client.post(reverse('reconcile_start', args=[self.bank.pk]), {
            'statement_date': '2025-03-31',
            'ending_balance': '100.00',
        })
        session_key = f'reconcile_{self.bank.pk}'
        self.assertIn(session_key, self.client.session)

        resp_postpone = self.client.get(reverse('reconcile_postpone', args=[self.bank.pk]))
        self.assertRedirects(resp_postpone, reverse('account_register', args=[self.bank.pk]))
        self.assertIn(session_key, self.client.session)

        resp_cancel = self.client.get(reverse('reconcile_cancel', args=[self.bank.pk]))
        self.assertRedirects(resp_cancel, reverse('account_register', args=[self.bank.pk]))
        self.assertNotIn(session_key, self.client.session)

    def test_reconcile_done_button_not_hidden_by_css_rule(self):
        import re

        self._add_txn(date(2025, 3, 10), 'Purchase', self.groceries, self.card, Decimal('100.00'))
        self.client.post(reverse('reconcile_start', args=[self.card.pk]), {
            'statement_date': '2025-03-31',
            'ending_balance': '100.00',
        })
        resp = self.client.get(reverse('reconcile_view', args=[self.card.pk]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        # Regression guard for #48: #rec-done-btn CSS rule must not hardcode display: none
        css_block = re.search(r'#rec-done-btn\s*\{[^}]*\}', html)
        self.assertIsNotNone(css_block)
        self.assertNotIn('display: none', css_block.group(0))
        self.assertIn("doneBtn.style.display = isBalanced ? 'inline-block' : 'none';", html)


class TransactionCrudAndAutocompleteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='txuser', password='StrongPass!987')
        self.client.force_login(self.user)
        self.eur_bank = Account.objects.create(
            name='EUR Bank', account_type=Account.BANK, commodity_mnemonic='EUR'
        )
        self.usd_bank = Account.objects.create(
            name='USD Bank', account_type=Account.BANK, commodity_mnemonic='USD'
        )
        self.food = Account.objects.create(name='Food', account_type=Account.EXPENSE)
        self.transport = Account.objects.create(name='Transport', account_type=Account.EXPENSE)

    def test_transaction_new_simple_cross_currency_auto_and_manual_quantity(self):
        Price.objects.create(
            commodity_mnemonic='EUR',
            currency='USD',
            date=date(2025, 4, 1),
            value_num=Decimal('1.10'),
        )

        # Auto rate conversion via partial JSON endpoint
        resp = self.client.post(
            reverse('transaction_new', args=[self.eur_bank.pk]) + '?partial=1',
            {
                'mode': 'simple',
                'post_date': '2025-04-10',
                'description': 'Wire to USD',
                'to_account': str(self.usd_bank.pk),
                'debit': '0',
                'credit': '100.00',
                'memo': 'fx transfer',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'ok': True})
        self.assertEqual(self.client.session['last_txn_date'], '2025-04-10')

        txn = Transaction.objects.get(description='Wire to USD')
        usd_split = txn.splits.get(account=self.usd_bank)
        self.assertEqual(usd_split.value_num, Decimal('100.00'))
        self.assertEqual(usd_split.quantity_num, Decimal('110.0000'))

        # Manual to_quantity override
        resp2 = self.client.post(
            reverse('transaction_new', args=[self.eur_bank.pk]),
            {
                'mode': 'simple',
                'post_date': '2025-04-11',
                'description': 'Wire manual FX',
                'to_account': str(self.usd_bank.pk),
                'debit': '0',
                'credit': '50.00',
                'to_quantity': '56.25',
            },
        )
        self.assertRedirects(resp2, reverse('account_register', args=[self.eur_bank.pk]))
        txn2 = Transaction.objects.get(description='Wire manual FX')
        self.assertEqual(txn2.splits.get(account=self.usd_bank).quantity_num, Decimal('56.25'))

    def test_transaction_new_multi_mode_validation_and_creation(self):
        # Unbalanced fails cleanly without creating a transaction
        bad = self.client.post(
            reverse('transaction_new', args=[self.eur_bank.pk]),
            {
                'mode': 'multi',
                'post_date': '2025-04-12',
                'description': 'Bad split',
                'split_0_account': str(self.eur_bank.pk),
                'split_0_value': '-100.00',
                'split_1_account': str(self.food.pk),
                'split_1_value': '60.00',
            },
        )
        self.assertEqual(bad.status_code, 200)
        self.assertTrue(bad.context['errors'])
        self.assertFalse(Transaction.objects.filter(description='Bad split').exists())

        # Balanced 3-split succeeds
        good = self.client.post(
            reverse('transaction_new', args=[self.eur_bank.pk]),
            {
                'mode': 'multi',
                'post_date': '2025-04-12',
                'description': 'Trip expenses',
                'split_0_account': str(self.eur_bank.pk),
                'split_0_value': '-100.00',
                'split_1_account': str(self.food.pk),
                'split_1_value': '65.00',
                'split_2_account': str(self.transport.pk),
                'split_2_value': '35.00',
            },
        )
        self.assertRedirects(good, reverse('account_register', args=[self.eur_bank.pk]))
        txn = Transaction.objects.get(description='Trip expenses')
        self.assertEqual(txn.splits.count(), 3)
        self.assertTrue(txn.is_balanced)

    def test_transaction_delete_enforces_post_and_blocks_reconciled(self):
        txn = Transaction.objects.create(post_date=date(2025, 5, 1), description='Rent')
        s1 = Split.objects.create(transaction=txn, account=self.eur_bank, value_num=Decimal('-500.00'))
        Split.objects.create(transaction=txn, account=self.food, value_num=Decimal('500.00'))

        # GET rejected
        self.assertEqual(
            self.client.get(reverse('transaction_delete', args=[txn.pk])).status_code,
            405,
        )
        self.assertTrue(Transaction.objects.filter(pk=txn.pk).exists())

        # Reconciled transaction cannot be deleted
        s1.reconciled = True
        s1.save(update_fields=['reconciled'])
        resp_blocked = self.client.post(
            reverse('transaction_delete', args=[txn.pk]),
            {'back': reverse('account_register', args=[self.eur_bank.pk])},
        )
        self.assertRedirects(resp_blocked, reverse('account_register', args=[self.eur_bank.pk]))
        self.assertTrue(Transaction.objects.filter(pk=txn.pk).exists())

        # Unreconciled transaction deletes cleanly
        s1.reconciled = False
        s1.save(update_fields=['reconciled'])
        resp_ok = self.client.post(
            reverse('transaction_delete', args=[txn.pk]),
            {'back': reverse('account_register', args=[self.eur_bank.pk])},
        )
        self.assertRedirects(resp_ok, reverse('account_register', args=[self.eur_bank.pk]))
        self.assertFalse(Transaction.objects.filter(pk=txn.pk).exists())

    def test_transaction_autocomplete_filters_deduplicates_and_marks_multi(self):
        # Short query returns empty
        short = self.client.get(
            reverse('transaction_autocomplete', args=[self.eur_bank.pk]), {'q': 'a'}
        )
        self.assertEqual(short.json(), {'results': []})

        # Two transactions with same description (should deduplicate, keeping most recent)
        t_old = Transaction.objects.create(post_date=date(2025, 1, 1), description='Supermarket')
        Split.objects.create(transaction=t_old, account=self.eur_bank, value_num=Decimal('-20.00'))
        Split.objects.create(transaction=t_old, account=self.food, value_num=Decimal('20.00'))

        t_new = Transaction.objects.create(post_date=date(2025, 2, 1), description='Supermarket')
        Split.objects.create(transaction=t_new, account=self.eur_bank, value_num=Decimal('-35.50'))
        Split.objects.create(transaction=t_new, account=self.food, value_num=Decimal('35.50'))

        # Multi-split transaction matching query
        t_multi = Transaction.objects.create(post_date=date(2025, 2, 5), description='Supermarket Trip')
        Split.objects.create(transaction=t_multi, account=self.eur_bank, value_num=Decimal('-50.00'))
        Split.objects.create(transaction=t_multi, account=self.food, value_num=Decimal('40.00'))
        Split.objects.create(transaction=t_multi, account=self.transport, value_num=Decimal('10.00'))

        resp = self.client.get(
            reverse('transaction_autocomplete', args=[self.eur_bank.pk]), {'q': 'super'}
        )
        results = resp.json()['results']
        self.assertEqual(len(results), 2)
        by_desc = {r['description']: r for r in results}
        self.assertFalse(by_desc['Supermarket']['multi'])
        self.assertEqual(by_desc['Supermarket']['amount'], '35.50')
        self.assertEqual(by_desc['Supermarket']['account_id'], self.food.pk)
        self.assertTrue(by_desc['Supermarket Trip']['multi'])


class AccountCrudTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='accuser', password='StrongPass!987')
        self.client.force_login(self.user)
        self.root_assets = Account.objects.create(
            name='Assets', account_type=Account.ASSET, placeholder=True
        )

    def test_account_new_validation_and_creation(self):
        self.assertEqual(self.client.get(reverse('account_new')).status_code, 200)

        # Missing name & invalid type
        bad = self.client.post(reverse('account_new'), {
            'name': '',
            'account_type': 'INVALID',
        })
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(len(bad.context['errors']), 2)

        # Valid creation
        good = self.client.post(reverse('account_new'), {
            'name': 'Savings',
            'code': '1010',
            'account_type': Account.BANK,
            'parent': str(self.root_assets.pk),
            'commodity_namespace': Account.NAMESPACE_CURRENCY,
            'commodity_mnemonic': 'chf',
            'smallest_fraction': '100',
            'description': 'Emergency fund',
            'hidden': '0',
            'placeholder': '0',
        })
        self.assertRedirects(good, reverse('accounts_overview'))
        acct = Account.objects.get(name='Savings')
        self.assertEqual(acct.parent_id, self.root_assets.pk)
        self.assertEqual(acct.commodity_mnemonic, 'CHF')
        self.assertEqual(acct.code, '1010')

    def test_account_form_parent_picker_is_searchable_and_alphabetical(self):
        # Create accounts across multiple types & depths in non-alphabetical order
        zebra = Account.objects.create(
            name='Zebra', account_type=Account.BANK, parent=self.root_assets
        )
        bank = Account.objects.create(
            name='bank', account_type=Account.BANK, parent=self.root_assets
        )
        sub_bank = Account.objects.create(
            name='Checking', account_type=Account.BANK, parent=bank
        )
        expenses = Account.objects.create(
            name='Expenses', account_type=Account.EXPENSE, placeholder=True
        )
        dining = Account.objects.create(
            name='Dining', account_type=Account.EXPENSE, parent=expenses
        )
        liab = Account.objects.create(
            name='Liabilities', account_type=Account.LIABILITY, placeholder=True
        )

        # New account page: all accounts sorted alphabetically (case-insensitive) by full_path
        resp_new = self.client.get(reverse('account_new'))
        self.assertEqual(resp_new.status_code, 200)
        self.assertContains(resp_new, 'id="parent-account-picker"')
        self.assertContains(resp_new, 'id="parent-accounts-data"')
        self.assertContains(resp_new, 'allowEmpty: true')
        names_new = [entry['name'] for entry in resp_new.context['parent_accounts_json']]
        self.assertEqual(names_new, [
            'Assets',
            'Assets:bank',
            'Assets:bank:Checking',
            'Assets:Zebra',
            'Expenses',
            'Expenses:Dining',
            'Liabilities',
        ])

        # Edit account page: excludes self ('Assets:bank') and its descendant ('Assets:bank:Checking')
        resp_edit = self.client.get(reverse('account_edit', args=[bank.pk]))
        self.assertEqual(resp_edit.status_code, 200)
        names_edit = [entry['name'] for entry in resp_edit.context['parent_accounts_json']]
        self.assertEqual(names_edit, [
            'Assets',
            'Assets:Zebra',
            'Expenses',
            'Expenses:Dining',
            'Liabilities',
        ])
        self.assertEqual(resp_edit.context['initial']['parent_id'], str(self.root_assets.pk))
        # Ensure unused locals are referenced cleanly
        self.assertTrue(all(a.pk for a in (zebra, sub_bank, dining, liab)))


class PriceEndpointsAndCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='fxuser', password='StrongPass!987')
        self.client.force_login(self.user)

    def test_price_list_shows_latest_per_pair(self):
        Price.objects.create(
            commodity_mnemonic='EUR', currency='USD', date=date(2025, 1, 1), value_num=Decimal('1.05')
        )
        Price.objects.create(
            commodity_mnemonic='EUR', currency='USD', date=date(2025, 2, 1), value_num=Decimal('1.09')
        )
        Price.objects.create(
            commodity_mnemonic='EUR', currency='GBP', date=date(2025, 1, 15), value_num=Decimal('0.84')
        )

        resp = self.client.get(reverse('price_list'))
        self.assertEqual(resp.status_code, 200)
        rows = resp.context['rows']
        self.assertEqual(len(rows), 2)
        usd_row = next(r for r in rows if r.currency == 'USD')
        self.assertEqual(usd_row.value_num, Decimal('1.09'))

    def test_exchange_rate_api(self):
        Price.objects.create(
            commodity_mnemonic='EUR', currency='USD', date=date(2025, 3, 1), value_num=Decimal('1.08')
        )

        ok = self.client.get(
            reverse('exchange_rate_api'),
            {'from': 'eur', 'to': 'usd', 'date': '2025-03-10'},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(Decimal(ok.json()['rate']), Decimal('1.08'))

        same = self.client.get(
            reverse('exchange_rate_api'),
            {'from': 'EUR', 'to': 'EUR', 'date': 'bad-date'},
        )
        self.assertEqual(Decimal(same.json()['rate']), Decimal('1'))

        missing = self.client.get(
            reverse('exchange_rate_api'),
            {'from': 'EUR', 'to': 'JPY', 'date': '2025-03-10'},
        )
        self.assertIsNone(missing.json()['rate'])
        self.assertIn('error', missing.json())

    def test_update_prices_ajax_persists_rates_and_handles_upstream_error(self):
        payload = {
            'rates': {
                '2025-05-01': {'USD': 1.12, 'GBP': 0.85},
                '2025-05-02': {'USD': 1.13},
            }
        }
        with patch('urllib.request.urlopen', return_value=_FakeHttpResponse(payload)):
            resp = self.client.post(
                reverse('update_prices_ajax'), {'base': 'EUR', 'days': '7'}
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['created'], 3)
        self.assertEqual(body['updated'], 0)
        self.assertEqual(body['dates'], 2)

        # Re-running updates existing records
        with patch('urllib.request.urlopen', return_value=_FakeHttpResponse(payload)):
            resp2 = self.client.post(
                reverse('update_prices_ajax'), {'base': 'EUR', 'days': '7'}
            )
        self.assertEqual(resp2.json()['created'], 0)
        self.assertEqual(resp2.json()['updated'], 3)

        # Upstream error yields 502
        with patch('urllib.request.urlopen', side_effect=OSError('network down')):
            resp_err = self.client.post(
                reverse('update_prices_ajax'), {'base': 'EUR', 'days': '7'}
            )
        self.assertEqual(resp_err.status_code, 502)

    def test_update_prices_management_command_creates_and_updates(self):
        payload = {'rates': {'2025-06-01': {'USD': 1.15, 'CHF': 0.94}}}
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('urllib.request.urlopen', return_value=_FakeHttpResponse(payload)):
            call_command('update_prices', '--base', 'EUR', '--days', '5', stdout=stdout, stderr=stderr)
        self.assertIn('2 created, 0 updated', stdout.getvalue())
        self.assertEqual(Price.objects.count(), 2)

        # Network error logs to stderr cleanly without raising
        stdout2 = io.StringIO()
        stderr2 = io.StringIO()
        with patch('urllib.request.urlopen', side_effect=OSError('timeout')):
            call_command('update_prices', '--base', 'EUR', '--days', '5', stdout=stdout2, stderr=stderr2)
        self.assertIn('Download failed', stderr2.getvalue())


class IntegrityReportAndReportPagesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='repuser', password='StrongPass!987')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Checking', account_type=Account.BANK)
        self.expense = Account.objects.create(name='Dining', account_type=Account.EXPENSE)

    def test_report_pages_render(self):
        for name in ('saved_reports', 'networth_report', 'income_report', 'expense_report'):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, f'Failed to render {name}')

    def test_integrity_report_clean_ledger_has_no_issues(self):
        txn = Transaction.objects.create(post_date=date(2025, 4, 1), description='Lunch')
        Split.objects.create(transaction=txn, account=self.bank, value_num=Decimal('-12.00'))
        Split.objects.create(transaction=txn, account=self.expense, value_num=Decimal('12.00'))

        resp = self.client.get(reverse('integrity_report'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['issues'], [])

    def test_integrity_report_detects_all_ten_issue_categories(self):
        placeholder = Account.objects.create(
            name='Assets Header', account_type=Account.ASSET, placeholder=True
        )
        hidden = Account.objects.create(
            name='Old Bank', account_type=Account.BANK, hidden=True
        )
        imbalance = Account.objects.create(
            name='Imbalance-EUR', account_type=Account.BANK
        )

        # 1 & 2: Unbalanced + fewer than 2 splits
        t_unbal = Transaction.objects.create(post_date=date(2025, 1, 10), description='Broken')
        Split.objects.create(transaction=t_unbal, account=self.bank, value_num=Decimal('25.00'))

        # 3: Zero-value split
        t_zero = Transaction.objects.create(post_date=date(2025, 1, 11), description='Zero line')
        Split.objects.create(transaction=t_zero, account=self.bank, value_num=Decimal('0.00'))
        Split.objects.create(transaction=t_zero, account=self.expense, value_num=Decimal('0.00'))

        # 4: Ancient date (< 1990)
        t_old = Transaction.objects.create(post_date=date(1985, 5, 1), description='Ancient')
        Split.objects.create(transaction=t_old, account=self.bank, value_num=Decimal('-5.00'))
        Split.objects.create(transaction=t_old, account=self.expense, value_num=Decimal('5.00'))

        # 5: Future date
        t_fut = Transaction.objects.create(
            post_date=date.today() + timedelta(days=30), description='Future'
        )
        Split.objects.create(transaction=t_fut, account=self.bank, value_num=Decimal('-5.00'))
        Split.objects.create(transaction=t_fut, account=self.expense, value_num=Decimal('5.00'))

        # 6: Missing description
        t_nodesc = Transaction.objects.create(post_date=date(2025, 1, 12), description='')
        Split.objects.create(transaction=t_nodesc, account=self.bank, value_num=Decimal('-8.00'))
        Split.objects.create(transaction=t_nodesc, account=self.expense, value_num=Decimal('8.00'))

        # 7 & 8 & 9: Placeholder, hidden, and Imbalance splits
        t_acct_issues = Transaction.objects.create(post_date=date(2025, 1, 13), description='Bad accounts')
        Split.objects.create(transaction=t_acct_issues, account=placeholder, value_num=Decimal('-30.00'))
        Split.objects.create(transaction=t_acct_issues, account=hidden, value_num=Decimal('10.00'))
        Split.objects.create(transaction=t_acct_issues, account=imbalance, value_num=Decimal('20.00'))

        # 10: Possible duplicates
        for _ in range(2):
            t_dup = Transaction.objects.create(post_date=date(2025, 2, 2), description='Coffee Shop')
            Split.objects.create(transaction=t_dup, account=self.bank, value_num=Decimal('-4.00'))
            Split.objects.create(transaction=t_dup, account=self.expense, value_num=Decimal('4.00'))

        resp = self.client.get(reverse('integrity_report'))
        self.assertEqual(resp.status_code, 200)
        titles = {issue['title'] for issue in resp.context['issues']}
        expected = {
            'Unbalanced transactions',
            'Transactions with fewer than 2 splits',
            'Zero-value splits',
            'Transactions dated before 1990',
            'Transactions dated in the future',
            'Transactions without a description',
            'Splits assigned to placeholder accounts',
            'Splits assigned to hidden accounts',
            'Transactions routed through Imbalance account',
            'Possible duplicate transactions',
        }
        self.assertEqual(titles, expected)


class ImportUploadViewsAndJobProgressTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='impuser', password='StrongPass!987')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Fineco Bank', account_type=Account.BANK)
        self.card = Account.objects.create(name='Fineco Card', account_type=Account.CREDIT)

    def test_import_pages_render_on_get(self):
        for name in ('import_gnucash', 'import_fineco', 'import_amex', 'import_cedolino'):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, f'Failed to render {name}')

    def test_import_fineco_validates_missing_fields(self):
        resp = self.client.post(reverse('import_fineco'), {})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['errors']), 3)

    def test_import_views_reject_oversized_files_without_spawning_threads(self):
        oversized = SimpleUploadedFile('big.gnucash', b'x' * 20)

        with patch('ledger.views._MAX_UPLOAD_BYTES', 10), \
             patch('ledger.views.threading.Thread') as mock_thread:
            resp = self.client.post(reverse('import_gnucash'), {'gnucash_file': oversized})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'too large')
        mock_thread.assert_not_called()

        oversized_pdf = SimpleUploadedFile('big.pdf', b'x' * 20, content_type='application/pdf')
        with patch('ledger.views._MAX_UPLOAD_BYTES', 10), \
             patch('ledger.views.threading.Thread') as mock_thread:
            resp_fineco = self.client.post(reverse('import_fineco'), {
                'account_id': str(self.bank.pk),
                'card_account_id': str(self.card.pk),
                'fineco_file': oversized_pdf,
            })
        self.assertEqual(resp_fineco.status_code, 200)
        self.assertTrue(any('too large' in e for e in resp_fineco.context['errors']))
        mock_thread.assert_not_called()

    def test_import_job_progress_serializes_done_and_error_states(self):
        done_job = ImportJob.objects.create(
            user=self.user,
            kind=ImportJob.FINECO,
            status=ImportJob.DONE,
            phase='Done',
            progress=10,
            total=10,
        )
        done_job.set_result({'imported': 10, 'skipped': 0})
        done_job.save()

        r_done = self.client.get(reverse('import_job_progress', args=[done_job.pk]))
        self.assertEqual(r_done.status_code, 200)
        self.assertEqual(r_done.json()['result'], {'imported': 10, 'skipped': 0})
        self.assertIsNone(r_done.json()['error'])

        err_job = ImportJob.objects.create(
            user=self.user,
            kind=ImportJob.AMEX,
            status=ImportJob.ERROR,
            phase='Error',
            error_msg='Corrupt PDF',
        )
        r_err = self.client.get(reverse('import_job_progress', args=[err_job.pk]))
        self.assertEqual(r_err.status_code, 200)
        self.assertIsNone(r_err.json()['result'])
        self.assertEqual(r_err.json()['error'], 'Corrupt PDF')


class ProfileAndPreferencesViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='profuser', email='old@example.com', password='OldStrong!Password1'
        )
        self.client.force_login(self.user)

    def test_profile_updates_identity_and_valid_password_keeps_session(self):
        resp_id = self.client.post(reverse('profile'), {
            'section': 'identity',
            'first_name': 'Ada',
            'last_name': 'Lovelace',
            'email': 'ada@example.com',
        })
        self.assertEqual(resp_id.status_code, 200)
        self.assertEqual(resp_id.context['saved_section'], 'identity')
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Ada')
        self.assertEqual(self.user.email, 'ada@example.com')

        # Wrong current password rejected
        resp_bad = self.client.post(reverse('profile'), {
            'section': 'password',
            'current_password': 'wrong',
            'new_password1': 'NewStrong!Password2',
            'new_password2': 'NewStrong!Password2',
        })
        self.assertIsNone(resp_bad.context['saved_section'])

        # Mismatched passwords rejected
        resp_mismatch = self.client.post(reverse('profile'), {
            'section': 'password',
            'current_password': 'OldStrong!Password1',
            'new_password1': 'NewStrong!Password2',
            'new_password2': 'Different!Password3',
        })
        self.assertIsNone(resp_mismatch.context['saved_section'])

        # Valid password change succeeds and keeps user authenticated
        resp_pw = self.client.post(reverse('profile'), {
            'section': 'password',
            'current_password': 'OldStrong!Password1',
            'new_password1': 'NewStrong!Password2',
            'new_password2': 'NewStrong!Password2',
        })
        self.assertEqual(resp_pw.context['saved_section'], 'password')
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('NewStrong!Password2'))
        # Still authenticated on subsequent request
        self.assertEqual(self.client.get(reverse('preferences')).status_code, 200)


class RefactoringAndPerformanceTests(TestCase):
    def setUp(self):
        from .models import UserPreferences

        self.user = User.objects.create_user(username='perfuser', password='StrongPass!987')
        UserPreferences.for_user(self.user)
        self.client.force_login(self.user)
        self.eur_bank = Account.objects.create(
            name='EUR Bank', account_type=Account.BANK, commodity_mnemonic='EUR'
        )
        self.usd_bank = Account.objects.create(
            name='USD Bank', account_type=Account.BANK, commodity_mnemonic='USD'
        )
        self.expense = Account.objects.create(
            name='Travel', account_type=Account.EXPENSE, commodity_mnemonic='USD'
        )

    def test_price_lookup_cache_matches_get_price_semantics(self):
        from ledger.models import get_price
        from ledger.services.prices import PriceLookupCache

        Price.objects.create(
            commodity_mnemonic='EUR', currency='USD', date=date(2025, 1, 1), value_num=Decimal('1.05')
        )
        Price.objects.create(
            commodity_mnemonic='EUR', currency='USD', date=date(2025, 3, 1), value_num=Decimal('1.10')
        )

        with self.assertNumQueries(1):
            cache = PriceLookupCache(max_date=date(2025, 12, 31), include_implied=False)

        with self.assertNumQueries(0):
            self.assertEqual(cache.get('EUR', 'EUR', date(2025, 2, 1)), Decimal('1'))
            self.assertEqual(cache.get('EUR', 'USD', date(2025, 2, 1)), Decimal('1.05'))
            self.assertEqual(cache.get('EUR', 'USD', date(2025, 3, 1)), Decimal('1.10'))
            self.assertEqual(cache.get('USD', 'EUR', date(2025, 3, 15)), Decimal('1') / Decimal('1.10'))
            self.assertIsNone(cache.get('EUR', 'USD', date(2024, 12, 31)))
            self.assertIsNone(cache.get('EUR', 'JPY', date(2025, 6, 1)))

        self.assertEqual(
            cache.get('USD', 'EUR', date(2025, 3, 15)),
            get_price('USD', 'EUR', date(2025, 3, 15)),
        )

    def test_integrity_report_has_no_n_plus_one_queries(self):
        # Create 15 transactions with missing descriptions and single splits
        # (previously each triggered an N+1 t.splits.count() query).
        for i in range(15):
            txn = Transaction.objects.create(post_date=date(2025, 1, 1) + timedelta(days=i), description='')
            Split.objects.create(transaction=txn, account=self.eur_bank, value_num=Decimal('10.00'))

        # Auth (session + user) + maintenance check + transactions + prefetched splits + flagged splits + prefs = 7 queries
        with self.assertNumQueries(7):
            resp = self.client.get(reverse('integrity_report'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_txns'], 15)
        self.assertEqual(resp.context['total_splits'], 15)

    def test_reports_preload_prices_without_per_interval_queries(self):
        for month in range(1, 13):
            Price.objects.create(
                commodity_mnemonic='USD',
                currency='EUR',
                date=date(2025, month, 1),
                value_num=Decimal('0.90') + Decimal(month) * Decimal('0.001'),
            )
            txn = Transaction.objects.create(
                post_date=date(2025, month, 15), description=f'Trip {month}', currency='USD'
            )
            Split.objects.create(transaction=txn, account=self.usd_bank, value_num=Decimal('-100.00'))
            Split.objects.create(transaction=txn, account=self.expense, value_num=Decimal('100.00'))

        # 12 monthly intervals must stay constant-query (session + user + maintenance + accounts + splits + prices = 6)
        with self.assertNumQueries(6):
            nw = self.client.get(reverse('networth_report_data'), {
                'start': '2025-01-01',
                'end': '2025-12-31',
                'step': 'month',
                'currency': 'EUR',
                'accounts': str(self.usd_bank.pk),
            })
        self.assertEqual(nw.status_code, 200)
        self.assertEqual(len(nw.json()['dates']), 12)
        self.assertEqual(nw.json()['missing_prices'], [])

        # Flow report: session + user + maintenance + selected accounts + all accounts + splits (with subquery) + prices = 7
        with self.assertNumQueries(7):
            fl = self.client.get(reverse('expense_report_data'), {
                'start': '2025-01-01',
                'end': '2025-12-31',
                'step': 'month',
                'currency': 'EUR',
                'accounts': str(self.expense.pk),
            })
        self.assertEqual(fl.status_code, 200)
        self.assertEqual(len(fl.json()['dates']), 12)
        self.assertEqual(fl.json()['missing_prices'], [])

    def test_shared_app_js_loaded_and_dead_template_removed(self):
        from pathlib import Path
        from django.conf import settings

        resp = self.client.get(reverse('dashboard'))
        self.assertContains(resp, '/static/ledger/app.js')
        self.assertFalse(
            (Path(settings.BASE_DIR) / 'templates' / 'ledger' / '_account_node.html').exists()
        )

