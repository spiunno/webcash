import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db.utils import OperationalError
from django.test import TestCase

from ledger.models import SystemSettings
from webcash import version as version_mod


class HealthCheckTests(TestCase):
    def tearDown(self):
        version_mod.get_version.cache_clear()

    def test_health_endpoint_works_unauthenticated_with_and_without_slash(self):
        version_mod.get_version.cache_clear()
        with patch.dict(os.environ, {'WEBCASH_VERSION': 'v1.2.3'}):
            for path in ('/health', '/health/'):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, f'Expected 200 on {path}')
                self.assertIn('no-store', resp['Cache-Control'])
                self.assertEqual(resp.json(), {
                    'status': 'ok',
                    'version': 'v1.2.3',
                    'database': 'ok',
                })

            head_resp = self.client.head('/health')
            self.assertEqual(head_resp.status_code, 200)

    def test_health_endpoint_rejects_post(self):
        resp = self.client.post('/health')
        self.assertEqual(resp.status_code, 405)

    def test_health_endpoint_stays_available_during_maintenance_mode(self):
        cfg = SystemSettings.get()
        cfg.maintenance_mode = True
        cfg.save()

        version_mod.get_version.cache_clear()
        with patch.dict(os.environ, {'WEBCASH_VERSION': 'v0.3'}):
            resp = self.client.get('/health')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['version'], 'v0.3')

    def test_health_endpoint_returns_503_when_database_fails(self):
        version_mod.get_version.cache_clear()
        with patch.dict(os.environ, {'WEBCASH_VERSION': 'v0.3'}), \
             patch('ledger.views.health.connection.cursor', side_effect=OperationalError('db down')):
            resp = self.client.get('/health')
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json(), {
            'status': 'error',
            'version': 'v0.3',
            'database': 'error',
        })

    def test_version_resolution_order(self):
        # 1. Env var takes precedence
        version_mod.get_version.cache_clear()
        with patch.dict(os.environ, {'WEBCASH_VERSION': 'v9.9.9'}):
            self.assertEqual(version_mod.get_version(), 'v9.9.9')

        # 2. VERSION file when env var unset
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            (tmp_path / 'VERSION').write_text('v2.4.0\n', encoding='utf-8')
            version_mod.get_version.cache_clear()
            with patch.dict(os.environ, {'WEBCASH_VERSION': ''}), \
                 patch.object(version_mod, 'BASE_DIR', tmp_path):
                self.assertEqual(version_mod.get_version(), 'v2.4.0')

            # 3. git describe when no env var and no VERSION file
            (tmp_path / 'VERSION').unlink()
            version_mod.get_version.cache_clear()
            with patch.dict(os.environ, {'WEBCASH_VERSION': ''}), \
                 patch.object(version_mod, 'BASE_DIR', tmp_path), \
                 patch.object(version_mod, '_read_git_version', return_value='v0.2'):
                self.assertEqual(version_mod.get_version(), 'v0.2')

            # 4. Fallback when git is unavailable
            version_mod.get_version.cache_clear()
            with patch.dict(os.environ, {'WEBCASH_VERSION': ''}), \
                 patch.object(version_mod, 'BASE_DIR', tmp_path), \
                 patch.object(version_mod, '_read_git_version', return_value=None):
                self.assertEqual(version_mod.get_version(), version_mod.FALLBACK_VERSION)
