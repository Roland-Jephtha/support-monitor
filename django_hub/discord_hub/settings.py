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

# ===========================================================================
# HARDCODED CONFIG  (PythonAnywhere deployment)
# ---------------------------------------------------------------------------
# These values are set directly so the control panel always has them, no env
# vars or .env required. views.py reads WORKER_SECRET_KEY from os.environ, so
# we also push it into os.environ below so the whole app agrees.
#
# SECURITY: this file now contains live secrets. Do NOT commit/push it to
# GitHub. If you pull updates on PythonAnywhere, keep this file as-is locally.
# ===========================================================================

# Django's signing key (sessions / CSRF).
SECRET_KEY = "g0nzod4kxeZqVAju2ETwIpE2D0f4DRM5QQBNqYhpAFpPraJnoZsk4h3H1K82ICDicrc"

# Shared secret the Render worker + desktop app must send in X-Worker-Key.
WORKER_SECRET_KEY = "pIJy_Rg98nKVthIPQRp8HcZlNmIe6lva53A7-iFqYdp4ofABoVJUQWUZjx3mHptN"
# Make it visible to views.py (which reads os.environ as its source of truth).
os.environ["WORKER_SECRET_KEY"] = WORKER_SECRET_KEY

# Keep DEBUG off in production.
DEBUG = False

# Hosts allowed to serve this site.
ALLOWED_HOSTS = [
    "supportmon.pythonanywhere.com",
    "localhost",
    "127.0.0.1",
]

# Trusted HTTPS origins for the admin/dashboard over HTTPS.
CSRF_TRUSTED_ORIGINS = [
    "https://supportmon.pythonanywhere.com",
]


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
