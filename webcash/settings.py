"""
Django settings for webcash project.

Environment variables (optionally loaded from a .env file in the project root):
  SECRET_KEY                  Django secret key (required when DEBUG=False)
  DEBUG                       'True' (default) or 'False'
  ALLOWED_HOSTS               Comma-separated hostnames (default: localhost,127.0.0.1)
  CSRF_TRUSTED_ORIGINS        Optional comma-separated origins (e.g. https://webcash.example.com)
  DATABASE_URL                postgres:// or postgresql:// URL (unset -> SQLite)
  SECURE_SSL_REDIRECT         Default True when DEBUG=False
  SESSION_COOKIE_SECURE       Default True when DEBUG=False
  CSRF_COOKIE_SECURE          Default True when DEBUG=False
  SECURE_HSTS_SECONDS         Default 31536000 when DEBUG=False
  SECURE_HSTS_INCLUDE_SUBDOMAINS  Default True when DEBUG=False
  SECURE_HSTS_PRELOAD         Default True when DEBUG=False
  USE_X_FORWARDED_PROTO       Set True behind an HTTPS reverse proxy
"""

import os
import urllib.parse as _up
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from .env without overriding existing env vars."""
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
        return
    except ImportError:
        pass

    # Minimal stdlib fallback when python-dotenv is not installed.
    for raw_line in env_path.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        if line.startswith('export '):
            line = line[len('export '):].strip()
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def _env_list(name: str, default: str = '') -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(',') if item.strip()]


def _parse_database_url(db_url: str, base_dir: Path = BASE_DIR) -> dict:
    """Build Django's default DATABASES entry from DATABASE_URL (or SQLite fallback)."""
    db_url = (db_url or '').strip()
    if db_url.startswith(('postgres://', 'postgresql://')):
        parsed = _up.urlparse(db_url)
        cfg = {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': _up.unquote(parsed.path.lstrip('/')),
            'USER': _up.unquote(parsed.username or ''),
            'PASSWORD': _up.unquote(parsed.password or ''),
            'HOST': parsed.hostname or 'localhost',
            'PORT': str(parsed.port or 5432),
        }
        query_params = _up.parse_qs(parsed.query)
        options = {k: vals[-1] for k, vals in query_params.items() if vals}
        if options:
            cfg['OPTIONS'] = options
        return cfg

    return {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': base_dir / 'db.sqlite3',
        'OPTIONS': {
            'timeout': 20,
        },
    }


# Load .env BEFORE reading any environment variables (including DATABASE_URL).
_load_dotenv(BASE_DIR / '.env')


# Core security settings

DEBUG = _env_bool('DEBUG', True)

_DEFAULT_DEV_SECRET_KEY = 'django-insecure-5j0agtnl9p8)()dv+or*6dubj0r9x_yi+5*g9!$og=iyp2$ipn'
_raw_secret_key = os.environ.get('SECRET_KEY', '').strip()
if not DEBUG and (not _raw_secret_key or _raw_secret_key.startswith('django-insecure-')):
    raise ImproperlyConfigured(
        'SECRET_KEY must be set to a strong, non-default value when DEBUG=False.'
    )
SECRET_KEY = _raw_secret_key or _DEFAULT_DEV_SECRET_KEY

ALLOWED_HOSTS = _env_list('ALLOWED_HOSTS', 'localhost,127.0.0.1')

_csrf_trusted_origins = _env_list('CSRF_TRUSTED_ORIGINS', '')
if _csrf_trusted_origins:
    CSRF_TRUSTED_ORIGINS = _csrf_trusted_origins

if not DEBUG:
    SECURE_SSL_REDIRECT = _env_bool('SECURE_SSL_REDIRECT', True)
    SECURE_REDIRECT_EXEMPT = [r'^health/?$']
    SESSION_COOKIE_SECURE = _env_bool('SESSION_COOKIE_SECURE', True)
    CSRF_COOKIE_SECURE = _env_bool('CSRF_COOKIE_SECURE', True)
    SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS', '31536000'))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool('SECURE_HSTS_INCLUDE_SUBDOMAINS', True)
    SECURE_HSTS_PRELOAD = _env_bool('SECURE_HSTS_PRELOAD', True)
    if _env_bool('USE_X_FORWARDED_PROTO', False):
        SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'ledger',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'ledger.middleware.MaintenanceModeMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'webcash.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'ledger.context_processors.preferences',
            ],
        },
    },
]

WSGI_APPLICATION = 'webcash.wsgi.application'


# Database
# Set DATABASE_URL to use PostgreSQL, e.g.:
#   DATABASE_URL=postgres://user:password@localhost:5432/webcash?sslmode=require
# Leave unset to use SQLite (default).

DATABASES = {
    'default': _parse_database_url(os.environ.get('DATABASE_URL', ''), BASE_DIR)
}


# Password validation

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'


# Default primary key field type

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'
