from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import SystemSettings, UserPreferences


class MaintenanceModeAndUiPolishTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='member', password='StrongPass!987')
        self.staff = User.objects.create_user(
            username='staffer', password='StrongPass!987', is_staff=True
        )

    def test_maintenance_mode_blocks_non_staff_but_allows_staff_and_login(self):
        cfg = SystemSettings.get()
        cfg.maintenance_mode = True
        cfg.save()

        # Anonymous user still reaches /login/
        self.assertEqual(self.client.get(reverse('login')).status_code, 200)

        # Authenticated non-staff gets 503 on app pages
        self.client.force_login(self.user)
        resp_user = self.client.get(reverse('dashboard'))
        self.assertEqual(resp_user.status_code, 503)
        self.assertContains(resp_user, 'under maintenance', status_code=503)

        # Staff user can still access dashboard and settings to disable it
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 200)
        self.assertEqual(self.client.get(reverse('system_settings')).status_code, 200)

        # Turning off restores access for non-staff
        cfg.maintenance_mode = False
        cfg.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 200)

    def test_system_settings_page_exposes_only_active_controls(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse('system_settings'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="base_currency"')
        self.assertContains(resp, 'name="maintenance_mode"')
        self.assertContains(resp, 'name="notes"')
        self.assertNotContains(resp, 'name="registration_open"')
        self.assertNotContains(resp, 'name="exchange_rate_api_key"')

    def test_edit_menu_has_no_admin_links_and_html_exposes_date_format(self):
        prefs = UserPreferences.for_user(self.user)
        prefs.date_format = '%m/%d/%Y'
        prefs.save()

        self.client.force_login(self.user)
        resp = self.client.get(reverse('dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, '/admin/ledger/transaction')
        self.assertContains(resp, 'data-date-format="%m/%d/%Y"')

    def test_saved_reports_and_dashboard_wire_all_three_report_stores(self):
        self.client.force_login(self.user)
        for route in ('saved_reports', 'dashboard'):
            resp = self.client.get(reverse(route))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'webcash_nw_configs_v1')
            self.assertContains(resp, 'webcash_income_configs_v1')
            self.assertContains(resp, 'webcash_expense_configs_v1')

    def test_reports_harden_csv_and_pdf_exports(self):
        self.client.force_login(self.user)
        for route in ('networth_report', 'income_report', 'expense_report'):
            resp = self.client.get(reverse(route))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'function csvCell(')
            self.assertContains(resp, 'if (!win)')

    def test_no_italian_account_picker_placeholders_remain(self):
        tpl_dir = Path(settings.BASE_DIR) / 'templates' / 'ledger'
        for path in tpl_dir.glob('*.html'):
            content = path.read_text(encoding='utf-8')
            self.assertNotIn('Cerca conto', content, f'Italian placeholder left in {path.name}')
