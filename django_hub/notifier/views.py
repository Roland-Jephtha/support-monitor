"""
Worker-facing API endpoints.

All endpoints:
  * are CSRF-exempt (called by the Render workers, not browsers), and
  * require the header  X-Worker-Key == os.environ["WORKER_SECRET_KEY"].

Endpoints
---------
GET  /api/active-accounts/?group=<id>
POST /api/report-status/
GET  /api/recent-events/?account=<id>
"""

import json
import os

from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import (
    DiscordAccount,
    NotificationLog,
    WorkerRuntimeState,
    WorkerSettings,
)

# Keep at most this many NotificationLog rows (newest wins).
MAX_LOG_ROWS = 500

# Valid event types accepted from workers.
_VALID_EVENTS = {choice[0] for choice in NotificationLog.EVENT_CHOICES}


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------
def _authorized(request):
    """Return True if the request carries the correct worker secret key."""
    # HARDCODED worker secret (PythonAnywhere deployment). Must match the value
    # set on Render and in the desktop app's Token Sync. Do NOT push this file
    # to GitHub with a live secret in it.
    expected = "pIJy_Rg98nKVthIPQRp8HcZlNmIe6lva53A7-iFqYdp4ofABoVJUQWUZjx3mHptN"
    # Allow an env var to override the hardcoded value if one is set.
    expected = os.environ.get("WORKER_SECRET_KEY") or expected
    provided = request.headers.get("X-Worker-Key", "")
    # Reject if the server has no key configured, to avoid an open API.
    if not expected:
        return False
    return provided == expected


def _unauthorized():
    return JsonResponse({"error": "unauthorized"}, status=403)


def _settings_payload(settings_obj):
    return {
        "sync_interval_minutes": settings_obj.sync_interval_minutes,
        "active_start_hour": settings_obj.active_start_hour,
        "active_end_hour": settings_obj.active_end_hour,
        "startup_delay_seconds": settings_obj.startup_delay_seconds,
        "telegram_notifications_enabled": settings_obj.telegram_notifications_enabled,
        "rotation_enabled": settings_obj.rotation_enabled,
        "rotation_batch_size": settings_obj.rotation_batch_size,
        "rotation_window_minutes": settings_obj.rotation_window_minutes,
        "presence_alerts_enabled": settings_obj.presence_alerts_enabled,
        "presence_throttle_minutes": settings_obj.presence_throttle_minutes,
        "updated_at": settings_obj.updated_at.isoformat()
        if settings_obj.updated_at
        else None,
    }


def _account_payload(account):
    return {
        "id": account.id,
        "label": account.label,
        "discord_username": account.discord_username or "",
        "token": account.token,
        "worker_group": account.worker_group,
        "proxy_url": account.proxy_url or "",
        "is_active": account.is_active,
        "status": account.status,
        "last_seen": account.last_seen.isoformat() if account.last_seen else None,
    }


# ---------------------------------------------------------------------------
# GET /api/active-accounts/?group=<id>
# ---------------------------------------------------------------------------
@csrf_exempt
@require_GET
def active_accounts(request):
    if not _authorized(request):
        return _unauthorized()

    group_raw = request.GET.get("group")
    if group_raw is None:
        return JsonResponse({"error": "missing 'group' query parameter"}, status=400)

    all_groups = str(group_raw).lower() == "all"
    if not all_groups:
        try:
            group = int(group_raw)
        except (TypeError, ValueError):
            return JsonResponse(
                {"error": "'group' must be an integer or 'all'"}, status=400
            )

    settings_obj = WorkerSettings.load()

    accounts = (
        DiscordAccount.objects.filter(is_active=True)
        .exclude(token__isnull=True)
        .exclude(token="")
    )
    if not all_groups:
        accounts = accounts.filter(worker_group=group)
    # Stable ordering so the rotation scheduler's slices are deterministic.
    accounts = accounts.order_by("id")

    return JsonResponse(
        {
            "settings": _settings_payload(settings_obj),
            "accounts": [_account_payload(a) for a in accounts],
        }
    )


# ---------------------------------------------------------------------------
# POST /api/report-status/
# ---------------------------------------------------------------------------
@csrf_exempt
@require_POST
def report_status(request):
    if not _authorized(request):
        return _unauthorized()

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid JSON body"}, status=400)

    # Identify the account by id or label.
    account_id = payload.get("account_id")
    label = payload.get("label")

    account = None
    if account_id is not None:
        account = DiscordAccount.objects.filter(id=account_id).first()
    if account is None and label:
        account = DiscordAccount.objects.filter(label=label).first()

    if account is None:
        return JsonResponse({"error": "account not found"}, status=404)

    # Update telemetry fields if provided.
    status = payload.get("status")
    if status is not None:
        valid_status = {c[0] for c in DiscordAccount.STATUS_CHOICES}
        if status not in valid_status:
            return JsonResponse(
                {"error": f"invalid status '{status}'"}, status=400
            )
        account.status = status

    discord_username = payload.get("discord_username")
    if discord_username is not None:
        account.discord_username = discord_username[:100]

    error_message = payload.get("error_message")
    if error_message is not None:
        account.error_message = error_message

    account.last_seen = timezone.now()
    account.save(
        update_fields=[
            "status",
            "discord_username",
            "error_message",
            "last_seen",
            "updated_at",
        ]
    )

    # Optionally create a NotificationLog entry.
    log_created = False
    event = payload.get("event")
    if event:
        event_type = event.get("event_type")
        if event_type in _VALID_EVENTS:
            with transaction.atomic():
                NotificationLog.objects.create(
                    account=account,
                    event_type=event_type,
                    client_display_name=(event.get("client_display_name") or "")[:150],
                    client_username=(event.get("client_username") or "")[:100],
                    client_user_id=(event.get("client_user_id") or "")[:50],
                    message_preview=event.get("message_preview") or "",
                )
                log_created = True
                _prune_logs()

    return JsonResponse(
        {
            "ok": True,
            "account_id": account.id,
            "status": account.status,
            "log_created": log_created,
        }
    )


def _prune_logs():
    """Keep only the newest MAX_LOG_ROWS NotificationLog rows."""
    total = NotificationLog.objects.count()
    if total <= MAX_LOG_ROWS:
        return
    # Find the created_at cutoff of the newest MAX_LOG_ROWS rows, then delete
    # everything older. Using ids avoids slicing-in-delete limitations.
    keep_ids = list(
        NotificationLog.objects.order_by("-created_at")
        .values_list("id", flat=True)[:MAX_LOG_ROWS]
    )
    NotificationLog.objects.exclude(id__in=keep_ids).delete()


# ---------------------------------------------------------------------------
# GET /api/recent-events/?account=<id>
# ---------------------------------------------------------------------------
@csrf_exempt
@require_GET
def recent_events(request):
    """Return recent event fingerprints for one account, for worker-side
    catch-up de-duplication after a reconnect."""
    if not _authorized(request):
        return _unauthorized()

    account_raw = request.GET.get("account")
    if account_raw is None:
        return JsonResponse(
            {"error": "missing 'account' query parameter"}, status=400
        )
    try:
        account_id = int(account_raw)
    except (TypeError, ValueError):
        return JsonResponse({"error": "'account' must be an integer"}, status=400)

    try:
        limit = int(request.GET.get("limit", "200"))
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, 500))

    rows = (
        NotificationLog.objects.filter(account_id=account_id)
        .order_by("-created_at")
        .values("event_type", "client_user_id", "message_preview", "created_at")[:limit]
    )

    events = [
        {
            "event_type": r["event_type"],
            "client_user_id": r["client_user_id"],
            "message_preview": r["message_preview"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]

    return JsonResponse({"account_id": account_id, "events": events})


# ---------------------------------------------------------------------------
# Account sync from the OutreachBrowser desktop app
# ---------------------------------------------------------------------------
# Default target size when auto-assigning a worker group to a brand-new account.
DEFAULT_GROUP_SIZE = 16


def _match_account(source_profile_id, source_email, name):
    """Find an existing account by the stable profile id, then email, then label."""
    if source_profile_id is not None:
        acct = DiscordAccount.objects.filter(source_profile_id=source_profile_id).first()
        if acct:
            return acct
    if source_email:
        acct = DiscordAccount.objects.filter(source_email=source_email).first()
        if acct:
            return acct
    if name:
        return DiscordAccount.objects.filter(label=name).first()
    return None


def _unique_label(base, exclude_pk=None):
    """Return a label not used by any other account (appends a counter if needed)."""
    base = (base or "Account").strip() or "Account"
    label = base[:100]
    i = 2
    qs = DiscordAccount.objects.all()
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    while qs.filter(label=label).exists():
        suffix = f" ({i})"
        label = base[: 100 - len(suffix)] + suffix
        i += 1
    return label


def _auto_worker_group(group_size=DEFAULT_GROUP_SIZE):
    """Pick a worker group for a new account: the lowest-numbered group that is
    not yet full (< group_size), else the next new group number."""
    from django.db.models import Count

    counts = {
        row["worker_group"]: row["n"]
        for row in DiscordAccount.objects.values("worker_group").annotate(n=Count("id"))
    }
    group = 1
    while counts.get(group, 0) >= group_size:
        group += 1
    return group


@csrf_exempt
@require_POST
def set_token(request):
    """Set/refresh an account's Discord token (called by the desktop app when a
    token is captured on login). Self-heals expired accounts."""
    if not _authorized(request):
        return _unauthorized()

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid JSON body"}, status=400)

    token = (payload.get("token") or "").strip()
    source_email = (payload.get("source_email") or "").strip()
    name = (payload.get("name") or "").strip()
    source_profile_id = payload.get("source_profile_id")

    if not token:
        return JsonResponse({"error": "missing token"}, status=400)
    if source_profile_id is None and not source_email and not name:
        return JsonResponse(
            {"error": "provide source_profile_id, source_email and/or name"},
            status=400,
        )

    account = _match_account(source_profile_id, source_email, name)

    created = False
    if account is None:
        account = DiscordAccount(
            label=_unique_label(name or source_email or "Imported account"),
            source_profile_id=source_profile_id,
            worker_group=_auto_worker_group(),
            is_active=True,
        )
        created = True

    account.token = token
    if source_profile_id is not None and account.source_profile_id is None:
        account.source_profile_id = source_profile_id
    if source_email and not account.source_email:
        account.source_email = source_email
    account.error_message = ""
    if account.status in (
        DiscordAccount.STATUS_NEEDS_TOKEN,
        DiscordAccount.STATUS_INVALID_TOKEN,
    ) or created:
        account.status = DiscordAccount.STATUS_OFFLINE
    account.save()

    return JsonResponse(
        {"ok": True, "account_id": account.id, "created": created, "status": account.status}
    )


@csrf_exempt
@require_POST
def upsert_account(request):
    """Create/update an account's metadata without a token (called when a
    profile is created or renamed in the desktop app)."""
    if not _authorized(request):
        return _unauthorized()

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid JSON body"}, status=400)

    source_email = (payload.get("source_email") or "").strip()
    name = (payload.get("name") or "").strip()
    is_active = payload.get("is_active", True)
    source_profile_id = payload.get("source_profile_id")

    if source_profile_id is None and not source_email and not name:
        return JsonResponse(
            {"error": "provide source_profile_id, source_email and/or name"},
            status=400,
        )

    account = _match_account(source_profile_id, source_email, name)

    created = False
    if account is None:
        account = DiscordAccount(
            label=_unique_label(name or source_email or f"Profile {source_profile_id}"),
            source_profile_id=source_profile_id,
            source_email=source_email,
            worker_group=_auto_worker_group(),
            status=DiscordAccount.STATUS_NEEDS_TOKEN,
        )
        created = True
    else:
        # Keep label in step with a rename, but don't clobber an assigned group.
        if name and name != account.label:
            account.label = _unique_label(name, exclude_pk=account.pk)
        if source_profile_id is not None and account.source_profile_id is None:
            account.source_profile_id = source_profile_id
        if source_email and not account.source_email:
            account.source_email = source_email

    account.is_active = bool(is_active)
    account.save()

    return JsonResponse(
        {
            "ok": True,
            "account_id": account.id,
            "created": created,
            "worker_group": account.worker_group,
            "status": account.status,
        }
    )


# ---------------------------------------------------------------------------
# POST /api/worker-runtime/  — live telemetry push from a worker (for dashboard)
# ---------------------------------------------------------------------------
@csrf_exempt
@require_POST
def worker_runtime(request):
    if not _authorized(request):
        return _unauthorized()

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid JSON body"}, status=400)

    try:
        group = int(payload.get("worker_group", 1))
    except (TypeError, ValueError):
        group = 1

    online_ids = payload.get("online_account_ids") or []
    if not isinstance(online_ids, list):
        online_ids = []
    online_ids = [int(x) for x in online_ids if str(x).lstrip("-").isdigit()]

    next_rotation_at = payload.get("next_rotation_at")
    parsed_next = parse_datetime(next_rotation_at) if next_rotation_at else None

    def _int(key, default=0):
        try:
            return int(payload.get(key, default))
        except (TypeError, ValueError):
            return default

    state, _ = WorkerRuntimeState.objects.update_or_create(
        worker_group=group,
        defaults={
            "last_heartbeat": timezone.now(),
            "online_account_ids": online_ids,
            "online_count": len(online_ids),
            "current_batch": _int("current_batch"),
            "total_batches": _int("total_batches"),
            "batch_size": _int("batch_size"),
            "window_minutes": _int("window_minutes"),
            "rotation_offset": _int("rotation_offset"),
            "next_rotation_at": parsed_next,
            "note": (payload.get("note") or "")[:255],
        },
    )

    return JsonResponse({"ok": True, "worker_group": state.worker_group})


# ---------------------------------------------------------------------------
# Dashboard (staff only): a page + a JSON state endpoint it polls.
# ---------------------------------------------------------------------------
_STALE_AFTER_SECONDS = 90


def _runtime_health(st, now):
    """Classify a worker's liveness from its last heartbeat age."""
    age = (now - st.last_heartbeat).total_seconds() if st.last_heartbeat else None
    if age is None:
        return "down"
    if age <= _STALE_AFTER_SECONDS:
        return "live"
    if age <= _STALE_AFTER_SECONDS * 4:
        return "stale"
    return "down"


def _worker_runtime_payload(now):
    out = []
    for st in WorkerRuntimeState.objects.all():
        health = _runtime_health(st, now)
        out.append(
            {
                "worker_group": st.worker_group,
                "health": health,
                "online_account_ids": st.online_account_ids or [],
                "online_count": st.online_count,
                "current_batch": st.current_batch,
                "total_batches": st.total_batches,
                "batch_size": st.batch_size,
                "window_minutes": st.window_minutes,
                "rotation_offset": st.rotation_offset,
                "next_rotation_at": st.next_rotation_at.isoformat()
                if st.next_rotation_at
                else None,
                "last_heartbeat": st.last_heartbeat.isoformat()
                if st.last_heartbeat
                else None,
                "note": st.note,
            }
        )
    return out


@staff_member_required
@require_GET
def dashboard_state(request):
    now = timezone.now()

    active_qs = DiscordAccount.objects.filter(is_active=True)
    tokened = active_qs.exclude(token__isnull=True).exclude(token="")

    # Only count accounts reported online by a worker that is still live/stale;
    # a worker that has gone "down" contributes 0 (its online list is stale), so
    # the KPI drops to match its own Down chip instead of staying stuck.
    online_ids = set()
    for st in WorkerRuntimeState.objects.all():
        if _runtime_health(st, now) == "down":
            continue
        for i in st.online_account_ids or []:
            online_ids.add(int(i))

    counts = {
        "total": DiscordAccount.objects.count(),
        "active": active_qs.count(),
        "tokened": tokened.count(),
        "online": len(online_ids),
        "needs_token": DiscordAccount.objects.filter(
            status=DiscordAccount.STATUS_NEEDS_TOKEN
        ).count(),
        "invalid": DiscordAccount.objects.filter(
            status=DiscordAccount.STATUS_INVALID_TOKEN
        ).count(),
        "offline": DiscordAccount.objects.filter(
            status=DiscordAccount.STATUS_OFFLINE
        ).count(),
        "error": DiscordAccount.objects.filter(
            status=DiscordAccount.STATUS_ERROR
        ).count(),
    }

    accounts = [
        {
            "id": a.id,
            "label": a.label,
            "discord_username": a.discord_username or "",
            "status": a.status,
            "worker_group": a.worker_group,
            "is_active": a.is_active,
            "has_token": bool(a.token),
            "online": a.id in online_ids,
            "last_seen": a.last_seen.isoformat() if a.last_seen else None,
        }
        for a in DiscordAccount.objects.all().order_by("worker_group", "label")
    ]

    # Event stream, id-cursored so the client appends instead of reloading.
    try:
        since_id = int(request.GET.get("since_id", "0"))
    except (TypeError, ValueError):
        since_id = 0
    ev_qs = NotificationLog.objects.all()
    if since_id > 0:
        ev_qs = ev_qs.filter(id__gt=since_id)
    ev_qs = ev_qs.select_related("account").order_by("-id")[:40]
    events = [
        {
            "id": e.id,
            "event_type": e.event_type,
            "event_label": e.get_event_type_display(),
            "account_label": e.account.label,
            "client_display_name": e.client_display_name,
            "client_username": e.client_username,
            "message_preview": e.message_preview,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in ev_qs
    ]

    return JsonResponse(
        {
            "server_time": now.isoformat(),
            "counts": counts,
            "workers": _worker_runtime_payload(now),
            "accounts": accounts,
            "events": events,
        }
    )


@staff_member_required
@require_GET
def dashboard(request):
    return render(request, "notifier/dashboard.html")
