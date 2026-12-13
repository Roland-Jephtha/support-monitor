"""
Data models for the Discord Outreach Command Center.

Three models:
  * WorkerSettings  - a singleton (always id=1) holding global worker config.
  * DiscordAccount  - one row per monitored Discord outreach account.
  * NotificationLog - lightweight audit trail of client events (auto-pruned
                      to the newest 500 rows inside the report-status API view).
"""

from django.db import models


class WorkerSettings(models.Model):
    """Global, singleton configuration for all Render workers.

    Always stored as id=1. The admin prevents creating a second row, and the
    overridden save() below hard-pins the primary key to 1 as a safety net.
    """

    sync_interval_minutes = models.PositiveIntegerField(
        default=5,
        help_text="Rest/poll interval in minutes (e.g., 5, 10, 15).",
    )
    active_start_hour = models.PositiveSmallIntegerField(
        default=0,
        help_text="0-23 WAT. Keep 0 for 24/7 operation.",
    )
    active_end_hour = models.PositiveSmallIntegerField(
        default=24,
        help_text="1-24 WAT. Keep 24 for 24/7 operation.",
    )
    startup_delay_seconds = models.PositiveIntegerField(
        default=5,
        help_text="Staggered delay between account logins to prevent rate limits.",
    )
    telegram_notifications_enabled = models.BooleanField(
        default=True,
        help_text="Master kill-switch to pause all Telegram alerts globally.",
    )

    # --- Rotation (single free worker cannot keep all accounts online at once) ---
    rotation_enabled = models.BooleanField(
        default=True,
        help_text=(
            "ON: the worker keeps only a batch of accounts online at a time and "
            "rotates through them (fits a 512MB free instance). OFF: every account "
            "in the group stays online at once (needs more RAM)."
        ),
    )
    rotation_batch_size = models.PositiveSmallIntegerField(
        default=16,
        help_text=(
            "Max accounts online at once. Keep ~16 for a 512MB free instance; "
            "raise only with more RAM."
        ),
    )
    rotation_window_minutes = models.PositiveSmallIntegerField(
        default=12,
        help_text=(
            "Minutes each batch stays online before rotating to the next. "
            "Shorter = fresher coverage but more frequent logins on the one IP. "
            "~12 balances freshness and ban-risk; raise toward 20 to be gentler."
        ),
    )

    presence_alerts_enabled = models.BooleanField(
        default=True,
        help_text=(
            "Notify when a FRIEND comes online (online-only, throttled). "
            "Only fires while an account is in the live rotation batch."
        ),
    )
    presence_throttle_minutes = models.PositiveSmallIntegerField(
        default=180,
        help_text=(
            "Minimum minutes between 'friend came online' alerts for the same "
            "friend on the same account, so the group isn't flooded."
        ),
    )

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Worker Settings"
        verbose_name_plural = "Worker Settings"

    def __str__(self):
        return "Global Worker Settings"

    def save(self, *args, **kwargs):
        # Force singleton: this row is always id=1.
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Protect the singleton from accidental deletion.
        pass

    @classmethod
    def load(cls):
        """Return the singleton settings row, creating it with defaults if needed."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class DiscordAccount(models.Model):
    """A single monitored Discord outreach account."""

    STATUS_ONLINE = "ONLINE"
    STATUS_OFFLINE = "OFFLINE"
    STATUS_INVALID_TOKEN = "INVALID_TOKEN"
    STATUS_ERROR = "ERROR"
    STATUS_NEEDS_TOKEN = "NEEDS_TOKEN"

    STATUS_CHOICES = [
        (STATUS_ONLINE, "Online & Monitoring"),
        (STATUS_OFFLINE, "Offline / Paused"),
        (STATUS_INVALID_TOKEN, "Token Expired / Needs Reset"),
        (STATUS_ERROR, "Connection Error"),
        (STATUS_NEEDS_TOKEN, "Awaiting Token"),
    ]

    label = models.CharField(
        max_length=100,
        unique=True,
        help_text="Friendly name, e.g., 'Outreach 01 - Sarah'",
    )
    source_profile_id = models.IntegerField(
        blank=True,
        null=True,
        db_index=True,
        help_text="OutreachBrowser profile id — the stable key for desktop-app syncs.",
    )
    source_email = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        help_text="Discord login email, a secondary match key for desktop-app syncs.",
    )
    discord_username = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Auto-filled by worker upon connection",
    )
    token = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Discord user token. May be empty until captured from the desktop app.",
    )
    worker_group = models.PositiveSmallIntegerField(
        default=1,
        db_index=True,
        help_text=(
            "Assign 15-20 accounts per group "
            "(Group 1 = Render Bot 1, Group 2 = Render Bot 2, etc.)"
        ),
    )
    proxy_url = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Optional: http://user:pass@ip:port",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_OFFLINE,
    )
    last_seen = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Last heartbeat reported by Render worker",
    )
    error_message = models.TextField(blank=True, null=True)
    notes = models.TextField(
        blank=True,
        null=True,
        help_text="Optional notes, e.g., assigned agent or email",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Discord Account"
        verbose_name_plural = "Discord Accounts"
        ordering = ["worker_group", "label"]

    def __str__(self):
        return self.label


class WorkerRuntimeState(models.Model):
    """Live telemetry pushed by a worker, for the real-time dashboard.

    One row per worker_group (the single-worker setup uses group 1). The worker
    POSTs this on every rotation swap and heartbeat; the dashboard polls it.
    """

    worker_group = models.PositiveSmallIntegerField(unique=True, default=1)
    last_heartbeat = models.DateTimeField(blank=True, null=True)
    online_account_ids = models.JSONField(default=list, blank=True)
    online_count = models.PositiveIntegerField(default=0)
    current_batch = models.PositiveIntegerField(default=0)
    total_batches = models.PositiveIntegerField(default=0)
    batch_size = models.PositiveIntegerField(default=0)
    window_minutes = models.PositiveIntegerField(default=0)
    rotation_offset = models.PositiveIntegerField(default=0)
    next_rotation_at = models.DateTimeField(blank=True, null=True)
    note = models.CharField(max_length=255, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Worker Runtime State"
        verbose_name_plural = "Worker Runtime State"
        ordering = ["worker_group"]

    def __str__(self):
        return f"Worker {self.worker_group} runtime ({self.online_count} online)"


class NotificationLog(models.Model):
    """Lightweight audit trail of client events forwarded to Telegram.

    Pruned to the newest 500 rows inside the report-status API view so storage
    stays well within PythonAnywhere's 512MB free limit.
    """

    EVENT_DM_RECEIVED = "DM_RECEIVED"
    EVENT_FRIEND_REQUEST_IN = "FRIEND_REQUEST_IN"
    EVENT_FRIEND_REQUEST_ACCEPTED = "FRIEND_REQUEST_ACCEPTED"
    EVENT_FRIEND_ONLINE = "FRIEND_ONLINE"
    EVENT_TOKEN_EXPIRED = "TOKEN_EXPIRED"

    EVENT_CHOICES = [
        (EVENT_DM_RECEIVED, "DM Received"),
        (EVENT_FRIEND_REQUEST_IN, "Incoming Friend Request"),
        (EVENT_FRIEND_REQUEST_ACCEPTED, "Friend Request Accepted"),
        (EVENT_FRIEND_ONLINE, "Friend Came Online"),
        (EVENT_TOKEN_EXPIRED, "Token Expired"),
    ]

    account = models.ForeignKey(
        DiscordAccount,
        on_delete=models.CASCADE,
        related_name="logs",
    )
    event_type = models.CharField(max_length=50, choices=EVENT_CHOICES)
    client_display_name = models.CharField(max_length=150, blank=True)
    client_username = models.CharField(max_length=100, blank=True)
    client_user_id = models.CharField(max_length=50, blank=True)
    message_preview = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Notification Log"
        verbose_name_plural = "Notification Logs"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["account", "event_type", "client_user_id"]),
            models.Index(fields=["-created_at"]),
        ]

    def __str__(self):
        return f"{self.get_event_type_display()} - {self.account.label}"
