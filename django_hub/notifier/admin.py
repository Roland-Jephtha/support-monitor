"""
Customized Django Admin: the "Discord Outreach Command Center".

Built so a non-technical manager can run 70-80+ accounts from desktop or mobile:
color-coded status pills, masked tokens, bulk actions, a 1-click token-grab
helper box, and a singleton settings page.
"""

from django.contrib import admin
from django.utils.html import format_html

from django.utils import timezone

from .models import (
    DiscordAccount,
    NotificationLog,
    WorkerRuntimeState,
    WorkerSettings,
)

# ---------------------------------------------------------------------------
# Site-wide branding
# ---------------------------------------------------------------------------
admin.site.site_header = "Discord Outreach Command Center"
admin.site.site_title = "Discord Notifier Admin"
admin.site.index_title = "Account & Worker Management"


# ---------------------------------------------------------------------------
# WorkerSettings (singleton)
# ---------------------------------------------------------------------------
@admin.register(WorkerSettings)
class WorkerSettingsAdmin(admin.ModelAdmin):
    readonly_fields = ("updated_at",)

    fieldsets = (
        (
            "Timing & Sync Controls",
            {
                "fields": (
                    "sync_interval_minutes",
                    "startup_delay_seconds",
                    "active_start_hour",
                    "active_end_hour",
                ),
                "description": (
                    "Controls how often workers poll for config and report in, "
                    "how logins are staggered, and the daily active window "
                    "(0-24 = always on)."
                ),
            },
        ),
        (
            "Rotation (free-tier coverage)",
            {
                "fields": (
                    "rotation_enabled",
                    "rotation_batch_size",
                    "rotation_window_minutes",
                ),
                "description": (
                    "A single free worker can't keep every account online at once. "
                    "With rotation ON it keeps a batch online and cycles through them. "
                    "Example: 64 accounts, batch 16, 20-min window → each account is "
                    "online ~25% of the time and the last batch waits ~1 hour. "
                    "Shorter window = fresher but more logins on the one IP."
                ),
            },
        ),
        (
            "Presence",
            {
                "fields": (
                    "presence_alerts_enabled",
                    "presence_throttle_minutes",
                ),
                "description": (
                    "Alert when a FRIEND comes online (online-only, ignores "
                    "idle/DND). Throttled per friend per account so the group "
                    "isn't flooded. Only fires while an account is in the live "
                    "rotation batch."
                ),
            },
        ),
        (
            "Global Switches",
            {
                "fields": ("telegram_notifications_enabled", "updated_at"),
                "description": (
                    "Master kill-switch for all Telegram alerts across every "
                    "worker group."
                ),
            },
        ),
    )

    def has_add_permission(self, request):
        # Only ever allow a single settings row.
        return not WorkerSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        # The singleton should never be deleted.
        return False


# ---------------------------------------------------------------------------
# DiscordAccount
# ---------------------------------------------------------------------------
# The 1-click token bookmarklet shown inside the Add/Edit form. Kept as a module
# constant so the format_html call stays readable.
_BOOKMARKLET = (
    "javascript:(function()%7Bvar%20i%3Ddocument.createElement('iframe')"
    "%3Bdocument.body.appendChild(i)%3Bvar%20t%3Di.contentWindow.localStorage"
    ".token%3Bif(t)%7Bt%3Dt.replace(%2F%5E%22%7C%22%24%2Fg%2C'')%3B"
    "navigator.clipboard.writeText(t)%3Balert('Discord%20token%20copied%20"
    "to%20clipboard!')%7Delse%7Balert('No%20token%20found%20%E2%80%93%20log"
    "%20into%20Discord%20in%20this%20browser%20first.')%7D%7D)()"
)


@admin.register(DiscordAccount)
class DiscordAccountAdmin(admin.ModelAdmin):
    list_display = (
        "label",
        "discord_username",
        "masked_token",
        "worker_group",
        "status_badge",
        "is_active",
        "last_seen",
    )
    list_editable = ("worker_group", "is_active")
    list_filter = ("status", "worker_group", "is_active")
    search_fields = ("label", "discord_username", "notes", "token")
    list_per_page = 50
    ordering = ("worker_group", "label")

    readonly_fields = (
        "source_profile_id",
        "source_email",
        "discord_username",
        "status",
        "last_seen",
        "error_message",
        "created_at",
        "updated_at",
        "token_helper_box",
    )

    fieldsets = (
        (
            "Account Credentials",
            {
                "fields": (
                    "label",
                    "source_profile_id",
                    "source_email",
                    "token",
                    "token_helper_box",
                ),
            },
        ),
        (
            "Routing & Network",
            {
                "fields": ("worker_group", "is_active", "proxy_url", "notes"),
            },
        ),
        (
            "Live Worker Telemetry (Read-Only)",
            {
                "fields": (
                    "discord_username",
                    "status",
                    "last_seen",
                    "error_message",
                    "created_at",
                    "updated_at",
                ),
            },
        ),
    )

    actions = (
        "activate_accounts",
        "pause_accounts",
        "assign_group_1",
        "assign_group_2",
        "assign_group_3",
        "assign_group_4",
        "assign_group_5",
        "reset_status_offline",
    )

    # ------------------------------------------------------------------ #
    # Computed / display columns
    # ------------------------------------------------------------------ #
    @admin.display(description="Token")
    def masked_token(self, obj):
        token = obj.token or ""
        if len(token) <= 12:
            return "••••••••"
        return format_html(
            "<code>{}…{}</code>", token[:8], token[-4:]
        )

    @admin.display(description="Status")
    def status_badge(self, obj):
        palette = {
            DiscordAccount.STATUS_ONLINE: ("#1e7e34", "#d4edda", "Online"),
            DiscordAccount.STATUS_OFFLINE: ("#5a6268", "#e2e3e5", "Offline"),
            DiscordAccount.STATUS_INVALID_TOKEN: ("#c82333", "#f8d7da", "Invalid Token"),
            DiscordAccount.STATUS_ERROR: ("#e67e22", "#fdebd0", "Error"),
            DiscordAccount.STATUS_NEEDS_TOKEN: ("#1b62d6", "#d6e4ff", "Awaiting Token"),
        }
        fg, bg, text = palette.get(obj.status, ("#5a6268", "#e2e3e5", obj.status))
        return format_html(
            '<span style="display:inline-block;padding:3px 10px;border-radius:'
            '12px;font-size:11px;font-weight:700;color:{};background:{};'
            'white-space:nowrap;">{}</span>',
            fg,
            bg,
            text,
        )

    @admin.display(description="How to grab a token in 5 seconds")
    def token_helper_box(self, obj):
        return format_html(
            """
            <div style="border:1px solid #d9d9d9;border-radius:8px;padding:16px;
                        background:#fafafa;max-width:720px;">
              <div style="font-weight:700;font-size:14px;margin-bottom:8px;
                          color:#5865F2;">
                🔑 1-Click Token Grabber
              </div>
              <ol style="margin:0 0 12px 18px;padding:0;line-height:1.6;
                         font-size:13px;color:#333;">
                <li>Drag the blue button below onto your browser's
                    <b>Bookmarks Bar</b> (do this once).</li>
                <li>Open <b>discord.com/app</b> and log in to the outreach
                    account in that browser.</li>
                <li>Click the bookmark &mdash; the token is copied to your
                    clipboard. Paste it into the <b>Token</b> field above.</li>
              </ol>
              <a href="{bookmarklet}"
                 onclick="alert('Do not click here \\u2013 drag this button to \
your Bookmarks Bar instead.');return false;"
                 style="display:inline-block;background:#5865F2;color:#fff;
                        text-decoration:none;padding:8px 16px;border-radius:6px;
                        font-weight:700;font-size:13px;cursor:move;">
                 ⬆ Copy Discord Token
              </a>
              <div style="margin-top:12px;font-size:11px;color:#888;">
                Tip: keep tokens private. Anyone with a token has full access to
                that Discord account.
              </div>
            </div>
            """,
            bookmarklet=_BOOKMARKLET,
        )

    # ------------------------------------------------------------------ #
    # Bulk actions
    # ------------------------------------------------------------------ #
    @admin.action(description="Activate selected accounts")
    def activate_accounts(self, request, queryset):
        updated = queryset.update(is_active=True)
        self.message_user(request, f"{updated} account(s) activated.")

    @admin.action(description="Pause selected accounts")
    def pause_accounts(self, request, queryset):
        updated = queryset.update(is_active=False)
        self.message_user(request, f"{updated} account(s) paused.")

    def _assign_group(self, request, queryset, group):
        updated = queryset.update(worker_group=group)
        self.message_user(
            request, f"{updated} account(s) assigned to Worker Group {group}."
        )

    @admin.action(description="Assign selected to Worker Group 1")
    def assign_group_1(self, request, queryset):
        self._assign_group(request, queryset, 1)

    @admin.action(description="Assign selected to Worker Group 2")
    def assign_group_2(self, request, queryset):
        self._assign_group(request, queryset, 2)

    @admin.action(description="Assign selected to Worker Group 3")
    def assign_group_3(self, request, queryset):
        self._assign_group(request, queryset, 3)

    @admin.action(description="Assign selected to Worker Group 4")
    def assign_group_4(self, request, queryset):
        self._assign_group(request, queryset, 4)

    @admin.action(description="Assign selected to Worker Group 5")
    def assign_group_5(self, request, queryset):
        self._assign_group(request, queryset, 5)

    @admin.action(description="Reset status to Offline")
    def reset_status_offline(self, request, queryset):
        updated = queryset.update(
            status=DiscordAccount.STATUS_OFFLINE, error_message=""
        )
        self.message_user(request, f"{updated} account(s) reset to Offline.")


# ---------------------------------------------------------------------------
# NotificationLog (read-only audit trail)
# ---------------------------------------------------------------------------
@admin.register(NotificationLog)
class NotificationLogAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "event_type",
        "account",
        "client_display_name",
        "client_username",
        "client_user_id",
    )
    list_filter = ("event_type", "account__worker_group", "account")
    search_fields = (
        "client_display_name",
        "client_username",
        "client_user_id",
        "message_preview",
        "account__label",
    )
    date_hierarchy = "created_at"
    list_per_page = 50

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        # Allow opening the detail page for reading, but no edits are saved
        # because every field is read-only below.
        return True

    def has_delete_permission(self, request, obj=None):
        # Manager may clear old entries manually if desired.
        return True

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]


# ---------------------------------------------------------------------------
# WorkerRuntimeState (read-only live telemetry; see the dashboard for the
# polished view)
# ---------------------------------------------------------------------------
@admin.register(WorkerRuntimeState)
class WorkerRuntimeStateAdmin(admin.ModelAdmin):
    list_display = (
        "worker_group",
        "health",
        "online_count",
        "batch_progress",
        "next_rotation_at",
        "last_heartbeat",
    )

    @admin.display(description="Health")
    def health(self, obj):
        if not obj.last_heartbeat:
            return "—"
        age = (timezone.now() - obj.last_heartbeat).total_seconds()
        if age <= 90:
            return "🟢 Live"
        if age <= 360:
            return "🟡 Stale"
        return "🔴 Down"

    @admin.display(description="Batch")
    def batch_progress(self, obj):
        if not obj.total_batches:
            return "—"
        return f"{obj.current_batch}/{obj.total_batches} (size {obj.batch_size})"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return True

    def has_delete_permission(self, request, obj=None):
        return True

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]
