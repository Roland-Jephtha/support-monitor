"""
discord_hub URL configuration.

The Django admin is mounted at the site root ("/") so the control panel is the
landing page. The worker-facing API lives under "/api/".
"""

from django.contrib import admin
from django.urls import include, path

from notifier import views as notifier_views

urlpatterns = [
    path("api/", include("notifier.urls")),
    path("dashboard/", notifier_views.dashboard, name="dashboard"),
    path("", admin.site.urls),
]
