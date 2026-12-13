"""
Ultra-light Render worker for the Discord -> Telegram support monitoring system.

One process per worker group (15-20 accounts). STRICTLY READ-ONLY: it never
sends Discord messages, friend requests, reactions, typing indicators, or
presence changes. It only listens on the gateway and forwards three inbound
events to a single Telegram group:

  1. New Direct Message / reply   (on_message in a DMChannel)
  2. Incoming friend request       (on_relationship_add, type incoming_request)
  3. Accepted outgoing request     (on_relationship_update, outgoing -> friend)

Plus a 4th alert when a token expires / the account is disconnected.

Engineered for Render's 512MB free tier + discord.py-self. Requires user tokens
(self-bot), which violates Discord's ToS; the operator has accepted that risk.

Canonical environment variables (must match README.md exactly):
  WORKER_GROUP            e.g. 1
  DJANGO_BASE_URL         e.g. https://yourname.pythonanywhere.com
  WORKER_SECRET_KEY       shared secret for the X-Worker-Key header
  TELEGRAM_BOT_TOKEN      Telegram bot token from @BotFather
  TELEGRAM_GROUP_CHAT_ID  target Telegram group chat id (e.g. -1001234567890)
  PORT                    port for the health server (Render injects this)

Optional:
  CATCHUP_DMS             "1" (default) to scan unread DMs on connect, "0" to skip
  REQUEST_TIMEOUT         HTTP timeout seconds for Telegram/Django calls (default 20)
"""

import asyncio
import html
import logging
import math
import os
import random
import sys
from datetime import datetime, timedelta, timezone

import requests

import discord

from keep_alive import keep_alive

# Optionally load a .env sitting next to this file, so secrets can live in a
# file for local runs. On Render you normally set env vars in the dashboard
# instead; if python-dotenv isn't installed or there's no .env, the real
# process environment is used unchanged.
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:  # noqa: BLE001 - never let env loading crash startup
    pass

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("worker")

# ---------------------------------------------------------------------------
# Environment / configuration
# ---------------------------------------------------------------------------
# WORKER_GROUP may be an integer (monitor just that group) or "all" (monitor
# every active account — the single free-worker setup). The numeric value is
# still used as the telemetry row key and in card footers.
_WG_RAW = os.environ.get("WORKER_GROUP", "1").strip()
MONITOR_ALL_GROUPS = _WG_RAW.lower() == "all"
try:
    WORKER_GROUP = 1 if MONITOR_ALL_GROUPS else int(_WG_RAW)
except (TypeError, ValueError):
    WORKER_GROUP = 1
ACCOUNT_GROUP_PARAM = "all" if MONITOR_ALL_GROUPS else str(WORKER_GROUP)

# How often to push live telemetry to the dashboard (seconds).
RUNTIME_PUSH_SECONDS = int(os.environ.get("RUNTIME_PUSH_SECONDS", "20"))

DJANGO_BASE_URL = os.environ.get("DJANGO_BASE_URL", "").rstrip("/")
WORKER_SECRET_KEY = os.environ.get("WORKER_SECRET_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_GROUP_CHAT_ID = os.environ.get("TELEGRAM_GROUP_CHAT_ID", "")
PORT = int(os.environ.get("PORT", "10000"))

CATCHUP_DMS = os.environ.get("CATCHUP_DMS", "1") == "1"
REQUEST_TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "20"))

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
TELEGRAM_CAPTION_LIMIT = 1024

# West Africa Time (UTC+1).
WAT = timezone(timedelta(hours=1))

DIVIDER = "━" * 20  # ━━━━━━━━━━━━━━━━━━━━


# ===========================================================================
# Shared context
# ===========================================================================
class Context:
    """Process-wide shared state."""

    def __init__(self):
        self.settings = {
            "sync_interval_minutes": 5,
            "active_start_hour": 0,
            "active_end_hour": 24,
            "startup_delay_seconds": 5,
            "telegram_notifications_enabled": True,
        }
        self.clients = {}        # account_id -> MonitorClient
        self.tasks = {}          # account_id -> asyncio.Task
        self.account_tokens = {} # account_id -> token last seen (detect rotation)
        # account_id -> (set_of_friend_user_ids, seeded_bool). Persists across
        # client restarts/rotations so accepted-while-offline outgoing requests
        # are detected on the NEXT connect, not lost when the client is recreated.
        self.known_friends = {}
        # account_id -> True once this process has seeded that account's DM
        # baseline. On the FIRST connect of an account that has no last_seen we
        # record the current DM heads and send nothing, so historical/already-read
        # DMs are never dumped; only genuinely new DMs are forwarded afterwards.
        self.dm_seeded = {}
        # (account_id, friend_user_id) -> datetime of last "friend online" alert,
        # for the presence throttle (survives client restarts across rotations).
        self.presence_last = {}
        self.status_note = "starting"

        # Rotation / telemetry state
        self.pool = []                 # full ordered list of active token-bearing accounts
        self.current_sel_ids = []      # account ids chosen for the current window
        self.rotation_offset = 0
        self.current_batch = 0
        self.total_batches = 0
        self.batch_size = 0
        self.window_minutes = 0
        self.next_rotation_at = None   # datetime (UTC) the current window ends

    @property
    def telegram_enabled(self):
        return bool(self.settings.get("telegram_notifications_enabled", True))

    def online_count(self):
        n = 0
        for c in self.clients.values():
            if getattr(c, "is_online", False):
                n += 1
        return n


# ===========================================================================
# Time helpers
# ===========================================================================
def _fmt_dt_wat(dt):
    """Format a datetime as 'Dec 12, 2026 • 11:15 PM WAT'."""
    if dt is None:
        return "Unknown"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(WAT)
    # %d is zero-padded; strip a single leading zero for a natural look.
    day = str(local.day)
    hour12 = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%b')} {day}, {local.strftime('%Y')} • " \
           f"{hour12}:{local.strftime('%M %p')} WAT"


def _fmt_date_wat(dt):
    """Format a datetime as 'Dec 12, 2026' (used for 'Joined Discord')."""
    if dt is None:
        return "Unknown"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(WAT)
    return f"{local.strftime('%b')} {local.day}, {local.strftime('%Y')}"


def _now_wat_str():
    return _fmt_dt_wat(datetime.now(timezone.utc))


def is_active_now(settings):
    """Return True if the current WAT hour is inside the active window."""
    start = int(settings.get("active_start_hour", 0))
    end = int(settings.get("active_end_hour", 24))
    if start == 0 and end >= 24:
        return True
    hour = datetime.now(WAT).hour
    if start <= end:
        return start <= hour < end
    # Wrapped window (e.g. 22 -> 6).
    return hour >= start or hour < end


# ===========================================================================
# Blocking HTTP helpers (always called via asyncio.to_thread)
# ===========================================================================
def _django_headers():
    return {"X-Worker-Key": WORKER_SECRET_KEY, "Content-Type": "application/json"}


def fetch_group_data():
    """GET the active accounts + settings for this worker group."""
    url = f"{DJANGO_BASE_URL}/api/active-accounts/"
    resp = requests.get(
        url,
        params={"group": ACCOUNT_GROUP_PARAM},
        headers=_django_headers(),
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def post_runtime(payload):
    """POST live rotation/online telemetry to Django (for the dashboard)."""
    url = f"{DJANGO_BASE_URL}/api/worker-runtime/"
    try:
        resp = requests.post(
            url,
            json=payload,
            headers=_django_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        log.debug("worker-runtime push failed: %s", exc)
        return None


def fetch_recent_events(account_id):
    """GET recent event fingerprints for one account (for de-dup)."""
    url = f"{DJANGO_BASE_URL}/api/recent-events/"
    try:
        resp = requests.get(
            url,
            params={"account": account_id},
            headers=_django_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json().get("events", [])
    except Exception as exc:  # noqa: BLE001
        log.warning("recent-events fetch failed for account %s: %s", account_id, exc)
        return []


def post_status(payload):
    """POST a status/event report to Django."""
    url = f"{DJANGO_BASE_URL}/api/report-status/"
    try:
        resp = requests.post(
            url,
            json=payload,
            headers=_django_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("report-status failed: %s", exc)
        return None


def tg_send_photo(photo_url, caption):
    """Send a photo card to Telegram. Returns True on success."""
    try:
        resp = requests.post(
            f"{TELEGRAM_API}/sendPhoto",
            data={
                "chat_id": TELEGRAM_GROUP_CHAT_ID,
                "photo": photo_url,
                "caption": caption,
                "parse_mode": "HTML",
            },
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 200 and resp.json().get("ok"):
            return True
        log.warning("sendPhoto non-ok: %s %s", resp.status_code, resp.text[:300])
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("sendPhoto error: %s", exc)
        return False


def tg_send_message(text):
    """Send a plain HTML message to Telegram. Returns True on success."""
    try:
        resp = requests.post(
            f"{TELEGRAM_API}/sendMessage",
            data={
                "chat_id": TELEGRAM_GROUP_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 200 and resp.json().get("ok"):
            return True
        log.warning("sendMessage non-ok: %s %s", resp.status_code, resp.text[:300])
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("sendMessage error: %s", exc)
        return False


async def send_card(caption, photo_url=None):
    """Send a card: try sendPhoto, fall back to sendMessage.

    Falls back automatically when there is no avatar, when the caption exceeds
    Telegram's 1024-char photo-caption limit, or when sendPhoto fails.
    """
    use_photo = bool(photo_url) and len(caption) <= TELEGRAM_CAPTION_LIMIT
    if use_photo:
        ok = await asyncio.to_thread(tg_send_photo, photo_url, caption)
        if ok:
            return True
    # Fallback path.
    return await asyncio.to_thread(tg_send_message, caption)


# ===========================================================================
# Discord field extraction
# ===========================================================================
def _avatar_url(user):
    try:
        return user.display_avatar.replace(format="png", size=512).url
    except Exception:  # noqa: BLE001
        try:
            return user.display_avatar.url
        except Exception:  # noqa: BLE001
            return None


def user_fields(user):
    """Return a dict of display fields for a Discord user (escaped where shown)."""
    display_name = getattr(user, "global_name", None) or getattr(
        user, "display_name", None
    ) or getattr(user, "name", "Unknown")
    username = getattr(user, "name", "unknown")
    user_id = str(getattr(user, "id", ""))
    created = getattr(user, "created_at", None)
    return {
        "display_name": display_name,
        "username": username,
        "user_id": user_id,
        "created_date": _fmt_date_wat(created),
        "avatar_url": _avatar_url(user),
    }


def rel_type_name(relationship):
    """Return the RelationshipType name as a string, version-robustly."""
    t = getattr(relationship, "type", None)
    if t is None:
        return ""
    return getattr(t, "name", str(t))


# ===========================================================================
# Telegram card templates (exact layouts)
# ===========================================================================
def card_dm(my_display, my_user, cf, body, profile="", worker_group=WORKER_GROUP,
            event_dt=None):
    return (
        f"\U0001F4AC <b>NEW MESSAGE RECEIVED</b>\n"
        f"{DIVIDER}\n"
        f"<b>Profile:</b> {html.escape(str(profile))}\n"
        f"<b>Account:</b> {html.escape(my_display)} "
        f"(<code>@{html.escape(my_user)}</code>)\n"
        f"<b>Worker Group:</b> Group {html.escape(str(worker_group))}\n\n"
        f"<b>Client Name:</b> {html.escape(cf['display_name'])}\n"
        f"<b>Client Username:</b> <code>@{html.escape(cf['username'])}</code>\n"
        f"<b>Client User ID:</b> <code>{html.escape(cf['user_id'])}</code>\n"
        f"<b>Joined Discord:</b> {html.escape(cf['created_date'])}\n\n"
        f"<b>Message:</b>\n"
        f"<blockquote>{html.escape(body)}</blockquote>\n"
        f"\U0001F552 <i>Sent: {html.escape(_fmt_dt_wat(event_dt))}</i>"
    )


def card_friend_request_in(my_display, my_user, cf, profile="", worker_group=WORKER_GROUP,
                           event_dt=None):
    return (
        f"\U0001F4E9 <b>INCOMING FRIEND REQUEST</b>\n"
        f"{DIVIDER}\n"
        f"<b>Profile:</b> {html.escape(str(profile))}\n"
        f"<b>Account:</b> {html.escape(my_display)} "
        f"(<code>@{html.escape(my_user)}</code>)\n"
        f"<b>Worker Group:</b> Group {html.escape(str(worker_group))}\n\n"
        f"<b>Client Name:</b> {html.escape(cf['display_name'])}\n"
        f"<b>Client Username:</b> <code>@{html.escape(cf['username'])}</code>\n"
        f"<b>Client User ID:</b> <code>{html.escape(cf['user_id'])}</code>\n"
        f"<b>Joined Discord:</b> {html.escape(cf['created_date'])}\n\n"
        f"\U0001F552 <i>Received: {html.escape(_fmt_dt_wat(event_dt))}</i>"
    )


def card_friend_accepted(my_display, my_user, cf, profile="", worker_group=WORKER_GROUP,
                         event_dt=None):
    return (
        f"\U0001F91D <b>FRIEND REQUEST ACCEPTED</b>\n"
        f"{DIVIDER}\n"
        f"<b>Profile:</b> {html.escape(str(profile))}\n"
        f"<b>Account:</b> {html.escape(my_display)} "
        f"(<code>@{html.escape(my_user)}</code>)\n"
        f"<b>Worker Group:</b> Group {html.escape(str(worker_group))}\n\n"
        f"<b>Client Name:</b> {html.escape(cf['display_name'])}\n"
        f"<b>Client Username:</b> <code>@{html.escape(cf['username'])}</code>\n"
        f"<b>Client User ID:</b> <code>{html.escape(cf['user_id'])}</code>\n"
        f"<b>Joined Discord:</b> {html.escape(cf['created_date'])}\n\n"
        f"\U0001F552 <i>Accepted: {html.escape(_fmt_dt_wat(event_dt))}</i>"
    )


def card_friend_online(my_display, my_user, cf, profile="", worker_group=WORKER_GROUP,
                       event_dt=None):
    return (
        f"\U0001F7E2 <b>FRIEND CAME ONLINE</b>\n"
        f"{DIVIDER}\n"
        f"<b>Profile:</b> {html.escape(str(profile))}\n"
        f"<b>Account:</b> {html.escape(my_display)} "
        f"(<code>@{html.escape(my_user)}</code>)\n"
        f"<b>Worker Group:</b> Group {html.escape(str(worker_group))}\n\n"
        f"<b>Friend Name:</b> {html.escape(cf['display_name'])}\n"
        f"<b>Friend Username:</b> <code>@{html.escape(cf['username'])}</code>\n"
        f"<b>Friend User ID:</b> <code>{html.escape(cf['user_id'])}</code>\n"
        f"<b>Joined Discord:</b> {html.escape(cf['created_date'])}\n\n"
        f"\U0001F552 <i>Came online: {html.escape(_fmt_dt_wat(event_dt))}</i>"
    )


def card_token_expired(account_label, worker_group=WORKER_GROUP):
    django_link = f"{DJANGO_BASE_URL}/notifier/discordaccount/" if DJANGO_BASE_URL else ""
    link_line = (
        f'\U0001F449 <a href="{html.escape(django_link)}">Tap here to paste new '
        f"token in Django</a>"
        if django_link
        else "\U0001F449 Paste a new token in the Django control panel"
    )
    return (
        f"⚠️ <b>ACCOUNT DISCONNECTED</b>\n"
        f"{DIVIDER}\n"
        f"<b>Profile:</b> {html.escape(str(account_label))}\n"
        f"<b>Worker Group:</b> Group {html.escape(str(worker_group))}\n"
        f"<b>Reason:</b> Token expired or Discord forced a password reset\n"
        f"{link_line}\n"
        f"\U0001F552 <i>{html.escape(_now_wat_str())}</i>"
    )


# ===========================================================================
# Monitoring client (one per Discord account)
# ===========================================================================
class MonitorClient(discord.Client):
    def __init__(self, account, ctx, **kwargs):
        super().__init__(**kwargs)
        self.account = account
        self.ctx = ctx
        self.is_online = False
        self._seen = set()            # dedup keys within this process
        # Known-friends snapshot now lives on ctx.known_friends[account_id] so it
        # survives client restarts across rotations.

    # ----- helpers --------------------------------------------------------- #
    def _me(self):
        u = self.user
        return (
            getattr(u, "global_name", None) or getattr(u, "display_name", None)
            or getattr(u, "name", self.account["label"]),
            getattr(u, "name", ""),
        )

    def _profile(self):
        """Desktop OutreachBrowser profile name (the account's label)."""
        return self.account.get("label", "")

    def _group(self):
        """This account's own worker group (not the process-wide WORKER_GROUP)."""
        return self.account.get("worker_group", WORKER_GROUP)

    def _should_notify(self):
        return self.ctx.telegram_enabled and is_active_now(self.ctx.settings)

    async def _log_event(self, event_type, cf, preview=""):
        """Record the event in Django (audit trail + de-dup source)."""
        await asyncio.to_thread(
            post_status,
            {
                "account_id": self.account["id"],
                "status": DiscordAccount_ONLINE,
                "discord_username": getattr(self.user, "name", "") or "",
                "event": {
                    "event_type": event_type,
                    "client_display_name": cf.get("display_name", ""),
                    "client_username": cf.get("username", ""),
                    "client_user_id": cf.get("user_id", ""),
                    "message_preview": preview[:1000],
                },
            },
        )

    async def _emit(self, event_type, caption, cf, preview="", photo_url=None,
                    dedup_id=None):
        """De-dup, send to Telegram (if enabled/active), and always log."""
        key = f"{event_type}:{cf.get('user_id','')}"
        if event_type == "DM_RECEIVED":
            # Use the message id (unique) rather than a 40-char preview prefix,
            # which collided for short/identical messages and dropped real DMs.
            key = f"{key}:{dedup_id if dedup_id is not None else preview[:40]}"
        if key in self._seen:
            return
        self._seen.add(key)

        if self._should_notify():
            await send_card(caption, photo_url=photo_url)
        await self._log_event(event_type, cf, preview)

    # ----- lifecycle ------------------------------------------------------- #
    async def on_ready(self):
        self.is_online = True
        uname = getattr(self.user, "name", "") or ""
        log.info("[%s] online as @%s", self.account["label"], uname)
        await asyncio.to_thread(
            post_status,
            {
                "account_id": self.account["id"],
                "status": DiscordAccount_ONLINE,
                "discord_username": uname,
                "error_message": "",
            },
        )
        try:
            await self._catch_up()
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] catch-up failed: %s", self.account["label"], exc)

    async def on_disconnect(self):
        self.is_online = False

    # ----- catch-up / reconciliation -------------------------------------- #
    def _relationships(self):
        rels = getattr(self, "relationships", None)
        if rels:
            return list(rels)
        u = self.user
        rels = getattr(u, "relationships", None) if u else None
        return list(rels) if rels else []

    async def _catch_up(self):
        """On connect, recover events missed while offline."""
        account_id = self.account["id"]
        prior = await asyncio.to_thread(fetch_recent_events, account_id)
        seen_fr_in = {
            e["client_user_id"]
            for e in prior
            if e.get("event_type") == "FRIEND_REQUEST_IN"
        }
        my_display, my_user = self._me()
        profile = self._profile()
        group = self._group()

        # Known-friends snapshot persists on ctx across client restarts/rotations,
        # so an acceptance that happened while this account was resting is detected
        # on the next connect (the per-client set reset every rotation before).
        prev_friends, seeded = self.ctx.known_friends.get(account_id, (set(), False))

        # 1) Pending incoming friend requests (full list arrives on connect).
        current_friends = set()
        for rel in self._relationships():
            rtype = rel_type_name(rel)
            ruser = getattr(rel, "user", None)
            if ruser is None:
                continue
            if rtype == "friend":
                current_friends.add(str(ruser.id))
            if rtype == "incoming_request":
                cf = user_fields(ruser)
                if cf["user_id"] in seen_fr_in:
                    self._seen.add(f"FRIEND_REQUEST_IN:{cf['user_id']}")
                    continue
                caption = card_friend_request_in(
                    my_display, my_user, cf, profile=profile, worker_group=group,
                    event_dt=getattr(rel, "created_at", None)
                    or datetime.now(timezone.utc),
                )
                await self._emit(
                    "FRIEND_REQUEST_IN", caption, cf, photo_url=cf["avatar_url"]
                )

        # 4) Reconcile accepted outgoing requests across reconnects.
        if seeded:
            new_friends = current_friends - prev_friends
            for rel in self._relationships():
                ruser = getattr(rel, "user", None)
                if ruser is None or str(ruser.id) not in new_friends:
                    continue
                cf = user_fields(ruser)
                caption = card_friend_accepted(
                    my_display, my_user, cf, profile=profile, worker_group=group,
                    event_dt=datetime.now(timezone.utc),
                )
                await self._emit(
                    "FRIEND_REQUEST_ACCEPTED", caption, cf, photo_url=cf["avatar_url"]
                )
        # Store the snapshot back on ctx (seeded=True from now on).
        self.ctx.known_friends[account_id] = (current_friends, True)

        # 2) New DMs — recover those that arrived while this account was resting,
        #    WITHOUT dumping old/already-read history.
        if not CATCHUP_DMS:
            return

        last_seen = self.account.get("last_seen")
        cutoff = None
        if last_seen:
            try:
                cutoff = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
            except ValueError:
                cutoff = None

        # First-ever connect of a never-seen account with no last_seen: SEED only.
        # Record the DM baseline and send nothing, so months-old already-read
        # messages are never forwarded. New DMs after this point are caught live
        # (on_message) or on later connects via the cutoff below.
        seeding = (cutoff is None) and (not self.ctx.dm_seeded.get(account_id, False))

        for channel in list(getattr(self, "private_channels", []) or []):
            if not isinstance(channel, discord.DMChannel):
                continue
            recipient = getattr(channel, "recipient", None)
            if recipient is None:
                continue
            try:
                async for msg in channel.history(limit=5):
                    if msg.author.id == self.user.id:
                        continue
                    if seeding:
                        # Baseline the de-dup set so these pre-existing messages
                        # are never emitted (now or on a later reconnect).
                        self._seen.add(f"DM_RECEIVED:{msg.author.id}:{msg.id}")
                        continue
                    # Skip anything Discord marks as already read.
                    if _dm_is_read(channel, msg):
                        continue
                    # Require a POSITIVE "new" signal before forwarding history,
                    # so we never dump old DMs: either the message is newer than
                    # the last_seen cutoff, or (no cutoff) Discord's read marker
                    # actively says it is unread. With neither signal available
                    # we trust live on_message instead of scanning history.
                    if cutoff is not None:
                        if msg.created_at <= cutoff:
                            continue
                    elif not _dm_is_unread(channel, msg):
                        continue
                    cf = user_fields(msg.author)
                    body = _build_dm_body(msg)
                    caption = card_dm(
                        my_display, my_user, cf, body,
                        profile=profile, worker_group=group,
                        event_dt=msg.created_at,
                    )
                    await self._emit(
                        "DM_RECEIVED", caption, cf, preview=body,
                        photo_url=cf["avatar_url"], dedup_id=str(msg.id),
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("[%s] DM history scan failed: %s",
                            self.account["label"], exc)
            # Small gentle delay to stay light on the REST API.
            await asyncio.sleep(0.5)

        # Mark seeded so later connects use the cutoff path, not another seed.
        self.ctx.dm_seeded[account_id] = True

    # ----- live events ----------------------------------------------------- #
    async def on_message(self, message):
        try:
            if not isinstance(message.channel, discord.DMChannel):
                return
            if self.user and message.author.id == self.user.id:
                return
            my_display, my_user = self._me()
            cf = user_fields(message.author)
            body = _build_dm_body(message)
            caption = card_dm(
                my_display, my_user, cf, body,
                profile=self._profile(), worker_group=self._group(),
                event_dt=message.created_at,
            )
            await self._emit(
                "DM_RECEIVED", caption, cf, preview=body,
                photo_url=cf["avatar_url"], dedup_id=str(message.id),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] on_message error: %s", self.account["label"], exc)

    async def on_relationship_add(self, relationship):
        try:
            if rel_type_name(relationship) != "incoming_request":
                return
            ruser = getattr(relationship, "user", None)
            if ruser is None:
                return
            my_display, my_user = self._me()
            cf = user_fields(ruser)
            caption = card_friend_request_in(
                my_display, my_user, cf,
                profile=self._profile(), worker_group=self._group(),
                event_dt=getattr(relationship, "created_at", None)
                or datetime.now(timezone.utc),
            )
            await self._emit(
                "FRIEND_REQUEST_IN", caption, cf, photo_url=cf["avatar_url"]
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] on_relationship_add error: %s",
                        self.account["label"], exc)

    async def on_relationship_update(self, before, after):
        try:
            if (
                rel_type_name(before) == "outgoing_request"
                and rel_type_name(after) == "friend"
            ):
                ruser = getattr(after, "user", None) or getattr(before, "user", None)
                if ruser is None:
                    return
                # Keep the persistent snapshot current so catch-up on the next
                # connect doesn't re-announce this acceptance.
                friends, _seeded = self.ctx.known_friends.get(
                    self.account["id"], (set(), True)
                )
                friends.add(str(ruser.id))
                self.ctx.known_friends[self.account["id"]] = (friends, True)
                my_display, my_user = self._me()
                cf = user_fields(ruser)
                caption = card_friend_accepted(
                    my_display, my_user, cf,
                    profile=self._profile(), worker_group=self._group(),
                    event_dt=datetime.now(timezone.utc),
                )
                await self._emit(
                    "FRIEND_REQUEST_ACCEPTED", caption, cf,
                    photo_url=cf["avatar_url"],
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] on_relationship_update error: %s",
                        self.account["label"], exc)

    async def on_presence_update(self, before, after):
        """Alert when a FRIEND comes online (online-only, throttled).

        Only fires on a transition TO online (idle/DND/offline ignored), only for
        users in this account's friend set, and at most once per friend per
        account per `presence_throttle_minutes`.
        """
        try:
            settings = self.ctx.settings
            if not settings.get("presence_alerts_enabled", True):
                return
            online = getattr(discord.Status, "online", "online")
            if getattr(after, "status", None) != online:
                return
            if getattr(before, "status", None) == online:
                return
            ruser = getattr(after, "user", None) or after
            uid = str(getattr(ruser, "id", "") or "")
            if not uid:
                return
            # Friends only (snapshot seeded during on_ready catch-up).
            friends, _seeded = self.ctx.known_friends.get(
                self.account["id"], (set(), False)
            )
            if uid not in friends:
                return
            if not self._should_notify():
                return
            # Throttle per (account, friend) using the ctx-persisted timestamp.
            throttle = max(1, int(settings.get("presence_throttle_minutes", 180)))
            now = datetime.now(timezone.utc)
            key = (self.account["id"], uid)
            last = self.ctx.presence_last.get(key)
            if last is not None and (now - last) < timedelta(minutes=throttle):
                return
            self.ctx.presence_last[key] = now

            my_display, my_user = self._me()
            cf = user_fields(ruser)
            caption = card_friend_online(
                my_display, my_user, cf,
                profile=self._profile(), worker_group=self._group(),
                event_dt=now,
            )
            # Dedicated send/log (not _emit: presence repeats on a time throttle,
            # not the one-shot _seen de-dup used for discrete events).
            await send_card(caption, photo_url=cf["avatar_url"])
            await self._log_event("FRIEND_ONLINE", cf, preview="came online")
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] on_presence_update error: %s",
                        self.account["label"], exc)


# Status constant (kept as a module name to avoid importing the Django model).
DiscordAccount_ONLINE = "ONLINE"


def _dm_is_read(channel, message):
    """Best-effort: True if `message` is already read on Discord.

    discord.py-self exposes read state inconsistently across versions, so every
    access is guarded. When no read marker is available we return False and let
    the last_seen cutoff decide, so we never wrongly suppress a real new DM.
    """
    try:
        # Common self-fork shapes: channel.read_state.last_acked_id, or a
        # channel.is_read()/channel.read helper.
        rs = getattr(channel, "read_state", None)
        if rs is not None:
            acked = getattr(rs, "last_acked_id", None) or getattr(
                rs, "last_message_id", None
            )
            if acked:
                return int(message.id) <= int(acked)
        is_read = getattr(channel, "is_read", None)
        if callable(is_read):
            # If the channel is fully read, every message in it is read.
            return bool(is_read())
    except Exception:  # noqa: BLE001
        pass
    return False


def _dm_is_unread(channel, message):
    """Best-effort: True only when Discord POSITIVELY marks `message` unread.

    Returns False when no reliable read marker exists, so a missing signal never
    causes an old message to be forwarded (the caller treats unknown as "skip").
    """
    try:
        rs = getattr(channel, "read_state", None)
        if rs is not None:
            acked = getattr(rs, "last_acked_id", None) or getattr(
                rs, "last_message_id", None
            )
            if acked:
                return int(message.id) > int(acked)
        is_read = getattr(channel, "is_read", None)
        if callable(is_read):
            return not bool(is_read())
    except Exception:  # noqa: BLE001
        pass
    return False


def _build_dm_body(message):
    """Build a human-readable DM body: text plus labels for non-text content
    (stickers, embeds/GIFs, polls, attachments) so cards never read empty."""
    parts = []
    content = (message.content or "").strip()
    if content:
        parts.append(content)

    try:
        stickers = getattr(message, "stickers", None) or []
        for st in stickers:
            parts.append(f"[sticker: {getattr(st, 'name', 'sticker')}]")
    except Exception:  # noqa: BLE001
        pass

    try:
        embeds = getattr(message, "embeds", None) or []
        for emb in embeds:
            title = getattr(emb, "title", None)
            url = getattr(emb, "url", None)
            label = title or url or "embed"
            parts.append(f"[link/embed: {label}]")
    except Exception:  # noqa: BLE001
        pass

    try:
        poll = getattr(message, "poll", None)
        if poll is not None:
            q = getattr(getattr(poll, "question", None), "text", None) or getattr(
                poll, "question", None
            )
            parts.append(f"[poll: {q}]" if q else "[poll]")
    except Exception:  # noqa: BLE001
        pass

    try:
        attachments = getattr(message, "attachments", None) or []
        n = len(attachments)
        if n:
            parts.append(f"[+{n} attachment{'s' if n != 1 else ''}]")
    except Exception:  # noqa: BLE001
        pass

    body = "\n".join(p for p in parts if p).strip()
    return body or "[no text]"


# ===========================================================================
# Per-account runner (staggered login, backoff, token-expiry handling)
# ===========================================================================
def _client_flags():
    flags = {
        "chunk_guilds_at_startup": False,
        "max_messages": None,
    }
    try:
        flags["member_cache_flags"] = discord.MemberCacheFlags.none()
    except Exception:  # noqa: BLE001
        pass
    return flags


async def run_account(ctx, account, stagger=0.0):
    """Login + run a single account with staggered start and backoff.

    Runs until the task is cancelled (account removed/token-rotated) or the token
    is found invalid. Cleans its own entry out of ``ctx.clients`` on exit.
    """
    account_id = account["id"]
    if stagger:
        await asyncio.sleep(stagger)

    proxy = account.get("proxy_url") or None
    flags = _client_flags()
    if proxy:
        flags["proxy"] = proxy

    backoff = 15
    max_backoff = 600
    try:
        while True:
            # Respect the active-hours window before connecting.
            while not is_active_now(ctx.settings):
                await asyncio.sleep(60)

            client = MonitorClient(account, ctx, **flags)
            ctx.clients[account_id] = client
            try:
                await client.start(account["token"])
                # Clean close (shouldn't normally happen); loop to reconnect.
            except asyncio.CancelledError:
                raise
            except discord.LoginFailure as exc:
                log.error("[%s] LOGIN FAILURE (token expired): %s",
                          account["label"], exc)
                await _handle_token_expired(ctx, account)
                return  # Do not hammer re-login on an invalid token.
            except discord.HTTPException as exc:
                status = getattr(exc, "status", None)
                if status in (401, 403):
                    log.error("[%s] auth error %s -> treating as invalid token",
                              account["label"], status)
                    await _handle_token_expired(ctx, account)
                    return
                log.warning("[%s] HTTP error %s; backing off %ss",
                            account["label"], status, backoff)
            except Exception as exc:  # noqa: BLE001
                log.warning("[%s] runtime error: %s; backing off %ss",
                            account["label"], exc, backoff)
                await asyncio.to_thread(
                    post_status,
                    {
                        "account_id": account_id,
                        "status": "ERROR",
                        "error_message": str(exc)[:500],
                    },
                )
            finally:
                try:
                    if not client.is_closed():
                        await client.close()
                except Exception:  # noqa: BLE001
                    pass
                ctx.clients.pop(account_id, None)

            # Exponential backoff with jitter before reconnecting.
            sleep_for = backoff + random.uniform(0, backoff * 0.3)
            await asyncio.sleep(sleep_for)
            backoff = min(backoff * 2, max_backoff)
    finally:
        ctx.clients.pop(account_id, None)


def spawn_account(ctx, account, stagger=0.0):
    """Create and register a per-account task."""
    account_id = account["id"]
    ctx.account_tokens[account_id] = account.get("token")
    task = asyncio.create_task(run_account(ctx, account, stagger))
    ctx.tasks[account_id] = task
    return task


async def stop_account(ctx, account_id):
    """Cancel an account's task and close its client."""
    task = ctx.tasks.pop(account_id, None)
    ctx.account_tokens.pop(account_id, None)
    client = ctx.clients.get(account_id)
    if client is not None:
        try:
            if not client.is_closed():
                await client.close()
        except Exception:  # noqa: BLE001
            pass
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    ctx.clients.pop(account_id, None)


async def reconcile_accounts(ctx, accounts):
    """Diff the desired account set against running tasks: start new ones, stop
    removed/deactivated ones, restart ones whose token rotated. Used at startup
    and on every heartbeat so new profiles go live without a redeploy."""
    desired = {a["id"]: a for a in accounts}

    # Stop accounts that are no longer active / present.
    for account_id in list(ctx.tasks.keys()):
        if account_id not in desired:
            log.info("reconcile: stopping account id=%s (removed/deactivated)", account_id)
            await stop_account(ctx, account_id)

    # Restart accounts whose token changed (re-login after expiry).
    for account_id, account in desired.items():
        if account_id in ctx.tasks and ctx.account_tokens.get(account_id) != account.get("token"):
            log.info("reconcile: restarting [%s] (token changed)", account["label"])
            await stop_account(ctx, account_id)

    # Start accounts not currently running (new, or just stopped for a token change).
    new_ids = [aid for aid in desired if aid not in ctx.tasks]
    delay = int(ctx.settings.get("startup_delay_seconds", 5))
    for i, account_id in enumerate(new_ids):
        account = desired[account_id]
        stagger = i * max(delay, 1) + random.uniform(0, max(delay, 1) * 0.5)
        log.info("reconcile: starting [%s] (group %s)", account["label"], WORKER_GROUP)
        spawn_account(ctx, account, stagger)


async def _handle_token_expired(ctx, account):
    """Report INVALID_TOKEN and send the Template 4 disconnect alert once."""
    await asyncio.to_thread(
        post_status,
        {
            "account_id": account["id"],
            "status": "INVALID_TOKEN",
            "error_message": "Token expired or Discord forced a password reset.",
            "event": {
                "event_type": "TOKEN_EXPIRED",
                "client_display_name": account["label"],
            },
        },
    )
    if ctx.telegram_enabled:
        caption = card_token_expired(
            account["label"], worker_group=account.get("worker_group", WORKER_GROUP)
        )
        await asyncio.to_thread(tg_send_message, caption)


# ===========================================================================
# Pool refresh + rotation scheduler + telemetry push
# ===========================================================================
async def refresh_pool(ctx):
    """Re-fetch settings + the full active, token-bearing account pool from
    Django, so new/removed accounts and setting changes are picked up without a
    redeploy. Does not itself start/stop clients."""
    try:
        data = await asyncio.to_thread(fetch_group_data)
        if data and "settings" in data:
            ctx.settings = data["settings"]
        ctx.pool = data.get("accounts", []) if data else []
        ctx.status_note = "healthy"
        return True
    except Exception as exc:  # noqa: BLE001
        ctx.status_note = f"pool refresh error: {exc}"
        log.warning("pool refresh error: %s", exc)
        return False


def _select_batch(ctx):
    """Pick the accounts that should be online this window.

    Rotation ON  -> a wrapping slice of `rotation_batch_size` starting at the
                    current offset. Rotation OFF -> the whole pool.
    Returns (selected_accounts, batch_size, window_minutes, current_batch,
    total_batches)."""
    pool = ctx.pool
    s = ctx.settings
    n = len(pool)
    if n == 0:
        return [], 0, max(int(s.get("sync_interval_minutes", 5)), 1), 0, 0

    rotation_on = bool(s.get("rotation_enabled", True))
    if rotation_on:
        batch = max(1, int(s.get("rotation_batch_size", 16)))
        window = max(1, int(s.get("rotation_window_minutes", 20)))
    else:
        batch = n
        window = max(1, int(s.get("sync_interval_minutes", 5)))

    batch = min(batch, n)
    total_batches = max(1, math.ceil(n / batch))
    offset = ctx.rotation_offset % n
    selected = [pool[(offset + i) % n] for i in range(batch)]
    current_batch = (offset // batch) % total_batches + 1
    return selected, batch, window, current_batch, total_batches


async def push_runtime(ctx):
    """Push live telemetry (who is actually online + rotation position) to the
    dashboard. Best-effort."""
    online_ids = [
        aid for aid, c in ctx.clients.items() if getattr(c, "is_online", False)
    ]
    payload = {
        "worker_group": WORKER_GROUP,
        "online_account_ids": online_ids,
        "current_batch": ctx.current_batch,
        "total_batches": ctx.total_batches,
        "batch_size": ctx.batch_size,
        "window_minutes": ctx.window_minutes,
        "rotation_offset": ctx.rotation_offset,
        "next_rotation_at": ctx.next_rotation_at.isoformat()
        if ctx.next_rotation_at
        else None,
        "note": ctx.status_note[:255],
    }
    await asyncio.to_thread(post_runtime, payload)


async def runtime_loop(ctx):
    """Keep the dashboard heartbeat fresh and snappy between rotations."""
    while True:
        await asyncio.sleep(max(5, RUNTIME_PUSH_SECONDS))
        try:
            await push_runtime(ctx)
        except Exception as exc:  # noqa: BLE001
            log.debug("runtime push loop error: %s", exc)


async def rotation_loop(ctx):
    """Own the set of accounts that are online. On each window: refresh the pool,
    pick the next batch, reconcile clients to it, push telemetry, then wait the
    window (dropping any mid-window deactivations promptly)."""
    await refresh_pool(ctx)
    while True:
        selected, batch, window, cur, total = _select_batch(ctx)
        ctx.batch_size = batch
        ctx.window_minutes = window
        ctx.current_batch = cur
        ctx.total_batches = total
        ctx.current_sel_ids = [a["id"] for a in selected]
        ctx.next_rotation_at = datetime.now(timezone.utc) + timedelta(minutes=window)

        if selected:
            await reconcile_accounts(ctx, selected)
            log.info(
                "rotation: batch %d/%d — %d account(s) online this window (%dm)",
                cur, total, len(selected), window,
            )
        else:
            # Nothing to run yet; make sure all clients are stopped.
            await reconcile_accounts(ctx, [])
            log.info("rotation: no active accounts in pool; waiting")

        await push_runtime(ctx)

        # Advance the offset for the next window (rotation only; when OFF the
        # whole pool is the batch so the offset stays effectively at 0).
        if len(ctx.pool) and batch:
            ctx.rotation_offset = (ctx.rotation_offset + batch) % len(ctx.pool)

        # Wait out the window, periodically refreshing the pool so the NEXT batch
        # sees new accounts, and dropping any account deactivated mid-window.
        total_secs = window * 60
        elapsed = 0
        step = min(total_secs, max(15, int(ctx.settings.get("sync_interval_minutes", 5)) * 60))
        while elapsed < total_secs:
            nap = min(step, total_secs - elapsed)
            await asyncio.sleep(nap)
            elapsed += nap
            await refresh_pool(ctx)
            # Drop any currently-selected account that is no longer in the pool
            # (deactivated / deleted / token cleared) without waiting for the swap.
            pool_ids = {a["id"] for a in ctx.pool}
            still_valid = [a for a in selected if a["id"] in pool_ids]
            if len(still_valid) != len(selected):
                selected = still_valid
                ctx.current_sel_ids = [a["id"] for a in selected]
                await reconcile_accounts(ctx, selected)
                log.info("rotation: dropped deactivated account(s) mid-window")


# ===========================================================================
# Keep-alive status payload (served by the Flask keep_alive server)
# ===========================================================================
def make_status_provider(ctx):
    """Return a zero-arg callable that produces the /health JSON payload."""

    def _status():
        return {
            "status": "ok",
            "worker_group": WORKER_GROUP,
            "monitor_all_groups": MONITOR_ALL_GROUPS,
            "pool_total": len(ctx.pool),
            "accounts_running": len(ctx.tasks),
            "accounts_online": ctx.online_count(),
            "online_account_ids": [
                aid for aid, c in ctx.clients.items()
                if getattr(c, "is_online", False)
            ],
            "rotation": {
                "batch": ctx.current_batch,
                "total_batches": ctx.total_batches,
                "batch_size": ctx.batch_size,
                "window_minutes": ctx.window_minutes,
                "next_rotation_at": ctx.next_rotation_at.isoformat()
                if ctx.next_rotation_at
                else None,
            },
            "note": ctx.status_note,
            "time_wat": _now_wat_str(),
        }

    return _status


# ===========================================================================
# Main
# ===========================================================================
def _validate_env():
    missing = []
    if not DJANGO_BASE_URL:
        missing.append("DJANGO_BASE_URL")
    if not WORKER_SECRET_KEY:
        missing.append("WORKER_SECRET_KEY")
    if not TELEGRAM_BOT_TOKEN:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not TELEGRAM_GROUP_CHAT_ID:
        missing.append("TELEGRAM_GROUP_CHAT_ID")
    if missing:
        log.error("Missing required env vars: %s", ", ".join(missing))
        return False
    return True


async def main():
    ctx = Context()
    # Start the Flask keep-alive server first so UptimeRobot/Render see the port
    # immediately (the worker's public URL), even while accounts are still
    # logging in. It runs in a background daemon thread.
    keep_alive(status_provider=make_status_provider(ctx), port=PORT)

    if not _validate_env():
        ctx.status_note = "missing environment variables"
        # Keep the health server alive so the deploy doesn't crash-loop; the
        # operator can fix env vars and redeploy.
        while True:
            await asyncio.sleep(3600)

    log.info(
        "Worker starting up (scope=%s)...",
        "ALL groups" if MONITOR_ALL_GROUPS else f"Group {WORKER_GROUP}",
    )

    ctx.status_note = "running"
    # rotation_loop owns which accounts are online (and does the initial pool
    # fetch itself); runtime_loop keeps the dashboard telemetry fresh. Both run
    # forever; per-account tasks live in ctx.tasks.
    await asyncio.gather(rotation_loop(ctx), runtime_loop(ctx))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Worker shutting down.")
