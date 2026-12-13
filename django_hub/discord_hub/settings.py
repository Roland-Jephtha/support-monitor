"""
Django settings for discord_hub project.

Centralized control panel for the Discord -> Telegram support monitoring system.
Tuned to run on the PythonAnywhere free tier.

All sensitive / environment-specific values are read from environment variables
with safe fallbacks for local development. In production (PythonAnywhere) you set
these in the WSGI configuration file (see README.md).
"""

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Load a .env file (optional) so secrets can live in a file you upload instead
# of being set in the WSGI config. The .env sits next to manage.py
# (django_hub/.env) and is git-ignored, so it is never committed. If
# python-dotenv isn't installed or there is no .env, we fall back to the real
# process environment (e.g. vars set in the PythonAnywhere WSGI file).
# ---------------------------------------------------------------------------
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except Exception:  # noqa: BLE001 - never let env loading crash startup
    pass


# ---------------------------------------------------------------------------
# Core security settings (read from environment)
# ---------------------------------------------------------------------------
# SECRET_KEY: override in production via the SECRET_KEY env var.
SECRET_KEY = os.environ.get(
    "SECRET_KEY",
    "django-insecure-change-me-in-production-0123456789abcdef0123456789",
)

# DEBUG defaults to False. Set DJANGO_DEBUG=1 locally to enable.
DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"

# WORKER_SECRET_KEY: shared secret the Render workers must send in the
# "X-Worker-Key" header to use the API. Read here so views.py can import it,
# but views.py reads os.environ directly as the source of truth.
WORKER_SECRET_KEY = os.environ.get("WORKER_SECRET_KEY", "")

# ALLOWED_HOSTS: comma-separated list from env. On PythonAnywhere set this to
# e.g. "yourusername.pythonanywhere.com".
_allowed = os.environ.get(
    "DJANGO_ALLOWED_HOSTS",
    "localhost,127.0.0.1,.pythonanywhere.com",
)
ALLOWED_HOSTS = [h.strip() for h in _allowed.split(",") if h.strip()]

# CSRF trusted origins (needed for the admin over HTTPS on PythonAnywhere).
_csrf = os.environ.get(
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    "https://*.pythonanywhere.com",
)
CSRF_TRUSTED_ORIGINS = [o.strip() for o in _csrf.split(",") if o.strip()]


# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "notifier",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "discord_hub.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "discord_hub.wsgi.application"
ASGI_APPLICATION = "discord_hub.asgi.application"


# ---------------------------------------------------------------------------
# Database  (SQLite is ideal for the PythonAnywhere free tier / 512MB limit)
# ---------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}


# ---------------------------------------------------------------------------
# Password validation
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation."
        "UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation."
        "MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation."
        "CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation."
        "NumericPasswordValidator",
    },
]


# ---------------------------------------------------------------------------
# Internationalization  (timestamps in the Telegram cards are rendered in WAT
# by the worker; Django itself stores UTC)
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True


# ---------------------------------------------------------------------------
# Static files  (so the custom Django Admin UI looks clean after collectstatic)
# ---------------------------------------------------------------------------
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"


# ---------------------------------------------------------------------------
# Default primary key field type
# ---------------------------------------------------------------------------
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# ---------------------------------------------------------------------------
# Production hardening (only when DEBUG is off)
# ---------------------------------------------------------------------------
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"
