"""
WSGI config for discord_hub project.

On PythonAnywhere, the platform's own WSGI file imports `application` from here.
Environment variables (SECRET_KEY, WORKER_SECRET_KEY, DJANGO_ALLOWED_HOSTS, ...)
should be set in that PythonAnywhere WSGI file *before* this module is imported.
See README.md for the exact snippet.
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "discord_hub.settings")

application = get_wsgi_application()
