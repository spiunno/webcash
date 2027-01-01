from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from ledger.models import Account, Price, Split, Transaction
from ledger.services.prices import PriceLookupCache


class ImpliedSplitPriceFallbackTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='investor', password='StrongPass!987')
        self.client.force_login(self.user)

        self.assets_hdr = Account.objects.create(
            name='Investments', account_type=Account.ASSET,
            commodity_mnemonic='EUR', placeholder=True,
        )
        self.income_hdr = Account.objects.create(
            name='Income', account_type=Account.INCOME,
            commodity_mnemonic='EUR', placeholder=True,
        )
        self.bank = Account.objects.create(
            name='Checking', account_type=Account.BANK,
            commodity_mnemonic='EUR', parent=self.assets_hdr,
        )
        self.bond = Account.objects.create(
            name='BTP Futura', account_type=Account.STOCK,
            commodity_namespace=Account.NAMESPACE_SECURITY,
            commodity_mnemonic='BTP-Futura 16nv33',
            parent=self.assets_hdr,
        )
        self.etf_usd = Account.objects.create(
            name='World ETF', account_type=Account.MUTUAL,
            commodity_namespace=Account.NAMESPACE_SECURITY,
            commodity_mnemonic='XDWD',
            parent=self.assets_hdr,
        )
        self.usd_bank = Account.objects.create(
            name='USD Cash', account_type=Account.BANK,
            commodity_mnemonic='USD', parent=self.assets_hdr,
        )

    def test_security_without_explicit_price_uses_latest_split_price_and_clears_warning(self):
        # Buy 100 units of BTP-Futura 16nv33 for 9,800 EUR (98 EUR/unit)
        t1 = Transaction.objects.create(
            post_date=date(2026, 1, 10), description='Buy BTP', currency='EUR'
        )
        Split.objects.create(
            transaction=t1, account=self.bond,
            value_num=Decimal('9800.00'), quantity_num=Decimal('100.000000'),
        )
        Split.objects.create(transaction=t1, account=self.bank, value_num=Decimal('-9800.00'))

        # Dashboard values bond at 9,800 EUR (checking -9,800 + bond +9,800 = 0 net assets) with no warning
        resp = self.client.get(reverse('dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['missing_prices'], [])
        self.assertEqual(resp.context['assets'], Decimal('0.00'))

        # Accounts overview rolls up bond at 9,800 EUR into parent Investments
        ov = self.client.get(reverse('accounts_overview'))
        self.assertEqual(ov.status_code, 200)
        self.assertEqual(ov.context['missing_prices'], [])
        by_id = {row['account'].pk: row['account'] for row in ov.context['flat']}
        self.assertEqual(by_id[self.assets_hdr.pk].cum_balance, Decimal('0.00'))

        # Second purchase at 102 EUR/unit updates the implied price on/after Feb 10
        t2 = Transaction.objects.create(
            post_date=date(2026, 2, 10), description='Buy more BTP', currency='EUR'
        )
        Split.objects.create(
            transaction=t2, account=self.bond,
            value_num=Decimal('5100.00'), quantity_num=Decimal('50.000000'),
        )
        Split.objects.create(transaction=t2, account=self.bank, value_num=Decimal('-5100.00'))

        # Net worth report on Jan 31 uses 98 EUR/unit (100 * 98 = 9800); on Feb 28 uses 102 EUR/unit (150 * 102 = 15300)
        nw = self.client.get(reverse('networth_report_data'), {
            'start': '2026-01-31',
            'end': '2026-02-28',
            'step': 'month',
            'currency': 'EUR',
            'accounts': str(self.bond.pk),
        })
        self.assertEqual(nw.status_code, 200)
        data = nw.json()
        self.assertEqual(data['missing_prices'], [])
        self.assertEqual(data['assets'], [9800.0, 15300.0])

    def test_explicit_price_overrides_implied_split_price(self):
        t1 = Transaction.objects.create(
            post_date=date(2026, 1, 10), description='Buy BTP', currency='EUR'
        )
        Split.objects.create(
            transaction=t1, account=self.bond,
            value_num=Decimal('9800.00'), quantity_num=Decimal('100.000000'),
        )
        Split.objects.create(transaction=t1, account=self.bank, value_num=Decimal('-9800.00'))

        # Add explicit manual market price of 105 EUR/unit
        Price.objects.create(
            commodity_namespace=Account.NAMESPACE_SECURITY,
            commodity_mnemonic='BTP-Futura 16nv33',
            currency='EUR',
            date=date(2026, 1, 20),
            value_num=Decimal('105.000000'),
            source='user',
        )

        cache = PriceLookupCache(max_date=date(2026, 2, 1))
        self.assertEqual(cache.get('BTP-Futura 16nv33', 'EUR', date(2026, 1, 25)), Decimal('105.000000'))
        # Before the manual price date, falls back to the Jan 10 implied trade price (98)
        self.assertEqual(cache.get('BTP-Futura 16nv33', 'EUR', date(2026, 1, 15)), Decimal('98'))

    def test_usd_security_bridges_via_explicit_fx_rate_and_lazy_loads_once(self):
        Price.objects.create(
            commodity_mnemonic='USD', currency='EUR',
            date=date(2026, 1, 1), value_num=Decimal('0.900000'),
        )
        # Buy 10 shares of XDWD for 1,000 USD (100 USD/share -> 90 EUR/share)
        t1 = Transaction.objects.create(
            post_date=date(2026, 1, 5), description='Buy XDWD', currency='USD'
        )
        Split.objects.create(
            transaction=t1, account=self.etf_usd,
            value_num=Decimal('1000.00'), quantity_num=Decimal('10.000000'),
        )
        Split.objects.create(transaction=t1, account=self.usd_bank, value_num=Decimal('-1000.00'))

        with self.assertNumQueries(1):
            cache = PriceLookupCache(max_date=date(2026, 2, 1))

        # Multiple misses trigger at most 1 lazy implied-price query total
        with self.assertNumQueries(1):
            self.assertEqual(cache.get('XDWD', 'EUR', date(2026, 1, 10)), Decimal('90.000000'))
            self.assertIsNone(cache.get('UNKNOWN_1', 'EUR', date(2026, 1, 10)))
            self.assertIsNone(cache.get('UNKNOWN_2', 'EUR', date(2026, 1, 10)))


class ManualPriceUiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='priceuser', password='StrongPass!987')
        self.client.force_login(self.user)
        self.bank = Account.objects.create(name='Checking', account_type=Account.BANK)
        self.stock = Account.objects.create(
            name='Enel', account_type=Account.STOCK,
            commodity_namespace=Account.NAMESPACE_SECURITY,
            commodity_mnemonic='ENEL.MI',
        )

    def test_price_list_shows_manual_form_and_unpriced_commodities(self):
        txn = Transaction.objects.create(post_date=date(2026, 3, 1), description='Buy Enel', currency='EUR')
        Split.objects.create(
            transaction=txn, account=self.stock,
            value_num=Decimal('685.00'), quantity_num=Decimal('100.000000'),
        )
        Split.objects.create(transaction=txn, account=self.bank, value_num=Decimal('-685.00'))

        resp = self.client.get(reverse('price_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Add / Update Manual Price')
        self.assertContains(resp, 'ENEL.MI')
        unpriced = resp.context['unpriced_commodities']
        self.assertEqual(len(unpriced), 1)
        self.assertEqual(unpriced[0]['mnemonic'], 'ENEL.MI')
        self.assertEqual(unpriced[0]['implied_price'], '6.85')

    def test_price_add_and_delete_validation_and_persistence(self):
        # GET rejected with 405
        self.assertEqual(self.client.get(reverse('price_add')).status_code, 405)

        # Invalid submissions do not create Price rows
        bad_payloads = [
            {'commodity_mnemonic': '', 'currency': 'EUR', 'date': '2026-04-01', 'value_num': '6.50'},
            {'commodity_mnemonic': 'ENEL.MI', 'currency': 'INVALID', 'date': '2026-04-01', 'value_num': '6.50'},
            {'commodity_mnemonic': 'EUR', 'currency': 'EUR', 'date': '2026-04-01', 'value_num': '1.00'},
            {'commodity_mnemonic': 'ENEL.MI', 'currency': 'EUR', 'date': 'bad-date', 'value_num': '6.50'},
            {'commodity_mnemonic': 'ENEL.MI', 'currency': 'EUR', 'date': '2026-04-01', 'value_num': '-5'},
            {'commodity_mnemonic': 'ENEL.MI', 'currency': 'EUR', 'date': '2026-04-01', 'value_num': 'NaN'},
        ]
        for payload in bad_payloads:
            resp = self.client.post(reverse('price_add'), payload)
            self.assertRedirects(resp, reverse('price_list'))
        self.assertEqual(Price.objects.count(), 0)

        # Valid security price preserves exact symbol casing (including spaces/long names)
        resp_ok = self.client.post(reverse('price_add'), {
            'commodity_mnemonic': 'BTP-Futura 16nv33',
            'currency': 'EUR',
            'date': '2026-04-01',
            'value_num': '99,45',
            'commodity_namespace': 'SECURITY',
        })
        self.assertRedirects(resp_ok, reverse('price_list'))
        p = Price.objects.get(commodity_mnemonic='BTP-Futura 16nv33', currency='EUR', date=date(2026, 4, 1))
        self.assertEqual(p.value_num, Decimal('99.450000'))
        self.assertEqual(p.source, 'user')
        self.assertEqual(p.commodity_namespace, Account.NAMESPACE_SECURITY)

        # Upsert on same (commodity, currency, date) updates existing row
        self.client.post(reverse('price_add'), {
            'commodity_mnemonic': 'BTP-Futura 16nv33',
            'currency': 'EUR',
            'date': '2026-04-01',
            'value_num': '101.20',
            'commodity_namespace': 'SECURITY',
        })
        p.refresh_from_db()
        self.assertEqual(p.value_num, Decimal('101.200000'))
        self.assertEqual(Price.objects.count(), 1)

        # Delete requires POST
        self.assertEqual(self.client.get(reverse('price_delete', args=[p.pk])).status_code, 405)
        resp_del = self.client.post(reverse('price_delete', args=[p.pk]))
        self.assertRedirects(resp_del, reverse('price_list'))
        self.assertEqual(Price.objects.count(), 0)
