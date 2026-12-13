"""URL routes for the worker-facing API."""

from django.urls import path

from . import views

urlpatterns = [
    path("active-accounts/", views.active_accounts, name="active-accounts"),
    path("report-status/", views.report_status, name="report-status"),
    path("recent-events/", views.recent_events, name="recent-events"),
    path("set-token/", views.set_token, name="set-token"),
    path("upsert-account/", views.upsert_account, name="upsert-account"),
    path("worker-runtime/", views.worker_runtime, name="worker-runtime"),
    path("dashboard-state/", views.dashboard_state, name="dashboard-state"),
]
