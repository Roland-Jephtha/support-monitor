# Discord → Telegram Support Monitoring System

A two-part system for a customer-support team to monitor 70–80+ Discord outreach
accounts and forward three inbound events — **Direct Messages**, **Incoming Friend
Requests**, and **Accepted Outgoing Friend Requests** — as richly styled cards into
a single Telegram group.

- **Part 1 — `django_hub/`**: a centralized Django control panel (the *Discord Outreach
  Command Center*) hosted on the **PythonAnywhere** free tier. Manage every account and
  all worker settings from desktop or mobile, no code required. Includes a **real-time
  dashboard** at `/dashboard/`.
- **Part 2 — `render_worker/`**: an ultra-light, **strictly read-only** worker deployed as
  **one free Render Web Service**. Because a single 512 MB free instance can't keep 64+ Discord
  gateway clients online at once, the worker **rotates**: it keeps a batch (default 16) online
  for a window (default 20 min), then rotates to the next batch, covering everyone in turns.
  **UptimeRobot** pings its `/health` endpoint every 5 minutes to keep the free service awake.

> **Coverage note (free tier):** with rotation, each account is monitored a fraction of the
> time (e.g. 64 accounts, batch 16 → ~25% each; the last batch waits ~1 h at a 20-min window).
> Events that arrive while an account is "resting" are delivered when it next rotates online,
> via catch-up — **not** in real time. To make it real-time you'd raise the batch size (needs
> more RAM than the free 512 MB) or move to a bigger/always-on host; then set
> `rotation_enabled` OFF and every account stays online. All of this is tunable live from the
> admin — no redeploy.

```
support_monitor/
├── django_hub/                 # Part 1 — Django control panel (PythonAnywhere)
│   ├── manage.py
│   ├── requirements.txt
│   ├── discord_hub/            # project (settings, urls, wsgi, asgi)
│   └── notifier/               # app (models, admin, views, urls, migrations)
└── render_worker/              # Part 2 — Render worker
    ├── worker.py
    ├── keep_alive.py           # Flask keep-alive server (public /health URL)
    └── requirements.txt
```

---

## ⚠️ Important — read before deploying

The worker logs into Discord **user accounts** with raw account tokens (a "self-bot").
**This violates Discord's Terms of Service and can get accounts suspended or banned.**
You have accepted this risk. The system is engineered to minimise it — the worker is
**strictly read-only** (it never sends messages, friend requests, reactions, typing
indicators, or presence changes) — but the risk cannot be eliminated. See
[Ban-reduction measures](#ban-reduction-measures-built-in) below. Keep tokens secret:
anyone with a token has full control of that Discord account.

---

## Canonical environment variables

These names are used **identically** in `worker.py` and in this guide — enter them
into Render's Environment tab exactly as written.

### Django (PythonAnywhere)

| Variable | Required | Example / default | Purpose |
|---|---|---|---|
| `SECRET_KEY` | Yes (prod) | a long random string | Django crypto signing key |
| `WORKER_SECRET_KEY` | **Yes** | a long random string | Shared secret workers send in `X-Worker-Key` |
| `DJANGO_ALLOWED_HOSTS` | Recommended | `yourname.pythonanywhere.com` | Comma-separated allowed hosts |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Recommended | `https://yourname.pythonanywhere.com` | CSRF trusted origins for the admin |
| `DJANGO_DEBUG` | No | `0` | Set `1` only for local debugging |

### Render worker

| Variable | Required | Example | Purpose |
|---|---|---|---|
| `WORKER_GROUP` | **Yes** | `all` | `all` = monitor every account (single-worker setup). An integer (`1`) restricts it to that group if you ever run several services. |
| `DJANGO_BASE_URL` | **Yes** | `https://yourname.pythonanywhere.com` | Base URL of the control panel (no trailing slash) |
| `WORKER_SECRET_KEY` | **Yes** | *(same value as Django's)* | Must match Django's `WORKER_SECRET_KEY` |
| `TELEGRAM_BOT_TOKEN` | **Yes** | `123456:ABC-DEF...` | Bot token from @BotFather |
| `TELEGRAM_GROUP_CHAT_ID` | **Yes** | `-1001234567890` | Target Telegram group chat id |
| `PORT` | Auto | *(injected by Render)* | Health-server port |
| `CATCHUP_DMS` | No | `1` | `1` scans unread DMs on reconnect, `0` disables. Keep `1` — under rotation it's the main delivery path. |
| `RUNTIME_PUSH_SECONDS` | No | `20` | How often the worker pushes live telemetry to the dashboard |
| `REQUEST_TIMEOUT` | No | `20` | HTTP timeout (seconds) for Telegram/Django calls |

> The `WORKER_SECRET_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_GROUP_CHAT_ID` are **single
> shared values** — you use **one** Telegram bot and **one** group for everything. The
> `WORKER_SECRET_KEY` must be **identical** on PythonAnywhere and the worker, or the API rejects
> the worker with HTTP 403.
>
> **Rotation knobs live in the Django admin** (Worker Settings → *Rotation*), not in env:
> `rotation_enabled`, `rotation_batch_size` (default 16), `rotation_window_minutes` (default 20).
> Tune them any time from your phone; the worker picks up changes on its next cycle.

---

## Part 1 — Deploy the Django control panel (PythonAnywhere free tier)

1. **Upload the code.** In a PythonAnywhere **Bash console**, clone your repo (or upload
   the `django_hub/` folder):
   ```bash
   git clone https://github.com/<you>/<repo>.git
   cd <repo>/django_hub
   ```

2. **Create a virtualenv and install dependencies:**
   ```bash
   mkvirtualenv --python=/usr/bin/python3.10 discordhub
   pip install -r requirements.txt
   ```

3. **Create the web app.** In the PythonAnywhere **Web** tab → *Add a new web app* →
   *Manual configuration* → *Python 3.10*. Then set:
   - **Source code**: `/home/<you>/<repo>/django_hub`
   - **Virtualenv**: `/home/<you>/.virtualenvs/discordhub`

4. **Edit the WSGI file** (Web tab → the link to your WSGI configuration file). Replace its
   contents with the snippet below, filling in your username and secrets. Setting the env
   vars **here** is what makes them available to the app:
   ```python
   import os
   import sys

   # --- Make the project importable ---
   path = "/home/<you>/<repo>/django_hub"
   if path not in sys.path:
       sys.path.insert(0, path)

   # --- Environment variables (secrets) ---
   os.environ["DJANGO_SETTINGS_MODULE"] = "discord_hub.settings"
   os.environ["SECRET_KEY"] = "PUT-A-LONG-RANDOM-STRING-HERE"
   os.environ["WORKER_SECRET_KEY"] = "PUT-THE-SHARED-WORKER-SECRET-HERE"
   os.environ["DJANGO_ALLOWED_HOSTS"] = "<you>.pythonanywhere.com"
   os.environ["DJANGO_CSRF_TRUSTED_ORIGINS"] = "https://<you>.pythonanywhere.com"

   # --- Start Django ---
   from discord_hub.wsgi import application  # noqa: E402
   ```

5. **Run migrations, collect static, create your admin login.** Back in the Bash console
   (with the virtualenv active, env vars set — e.g. `export WORKER_SECRET_KEY=...`):
   ```bash
   python manage.py migrate
   python manage.py collectstatic --noinput   # makes the custom admin UI look clean
   python manage.py createsuperuser
   ```

6. **Map static files.** In the Web tab → *Static files* add:
   - **URL**: `/static/`
   - **Directory**: `/home/<you>/<repo>/django_hub/staticfiles`

7. **Reload** the web app (big green button). Visit `https://<you>.pythonanywhere.com/`,
   log in, and you'll land on the **Discord Outreach Command Center**. The **real-time
   dashboard** is at `https://<you>.pythonanywhere.com/dashboard/` (same admin login).

8. **Add settings + accounts:**
   - Open **Worker Settings** → create the single settings row (you can't add a second).
     In the **Rotation** section, leave `rotation_enabled` ON and the defaults (batch 16,
     window 20 min) unless you have more RAM.
   - Open **Discord Accounts** → *Add*. Use the on-page **1-Click Token Grabber** helper to
     copy a token, paste it, and save. Use the list view's inline editing and bulk actions to
     activate dozens of accounts at once. (With the single rotating worker you don't need to
     micro-manage worker groups — it monitors them **all**.)

---

## Part 2 — Deploy the Render worker (one free service, rotation)

Deploy the repo **once** as a single free Web Service. It monitors **all** accounts by rotating
through them.

> **Use a Render "Web Service", not a "Background Worker"** (background workers are paid-only).
> The worker runs a small Flask keep-alive server (`keep_alive.py`) on `PORT`, so a Web Service
> gives it a public URL for UptimeRobot to ping. Free Web Services sleep after inactivity —
> UptimeRobot's 5-minute pings keep it awake.
>
> **Why only one?** Render's free tier gives ~750 instance-hours/month **per account**, shared
> across all free Web Services — enough for roughly **one** always-on service. Running several
> free services around the clock exceeds the pool and suspends them all until next month. So the
> design is one service + rotation. (If you later pay for more RAM, flip `rotation_enabled` OFF
> and the one service keeps everyone online at once.)

1. Render Dashboard → **New +** → **Web Service** → connect your GitHub repo.
2. Configure:
   - **Root Directory**: `render_worker`
   - **Runtime**: Python 3
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `python worker.py`
   - **Instance Type**: Free
3. **Environment** tab → add the variables (names **exactly** as in the table above):
   ```
   WORKER_GROUP=all
   DJANGO_BASE_URL=https://<you>.pythonanywhere.com
   WORKER_SECRET_KEY=<same shared secret as Django>
   TELEGRAM_BOT_TOKEN=<your bot token>
   TELEGRAM_GROUP_CHAT_ID=<your group chat id>
   ```
   > Do **not** set `PORT` yourself — Render injects it.

4. **Deploy.** Watch the logs: `Health server listening on 0.0.0.0:<port>`, then
   `rotation: batch 1/4 — 16 account(s) online this window (20m)` as each batch logs in on a
   staggered schedule and reports `ONLINE` back to Django.
5. Copy the service's public URL (e.g. `https://discord-worker.onrender.com`).

### Getting the Telegram values
- **Bot token**: message **@BotFather** → `/newbot` → copy the token.
- **Add the bot to your group** and give it permission to post.
- **Group chat id**: add **@RawDataBot** (or **@getidsbot**) to the group briefly; it prints
  the chat id (supergroups look like `-1001234567890`). Remove the helper bot afterward.

---

## Part 3 — UptimeRobot (keep the free service awake)

1. UptimeRobot → **Add New Monitor**.
2. **Monitor Type**: HTTP(s).
3. **URL**: `https://discord-worker.onrender.com/health` (your service's URL + `/health`).
4. **Monitoring Interval**: **5 minutes**.
5. Save.

The `/health` endpoint returns JSON like:
```json
{"status":"ok","worker_group":1,"monitor_all_groups":true,"pool_total":64,
 "accounts_running":16,"accounts_online":16,"online_account_ids":[1,2,3],
 "rotation":{"batch":1,"total_batches":4,"batch_size":16,"window_minutes":20,
 "next_rotation_at":"2026-12-13T02:20:00+00:00"},
 "note":"healthy","time_wat":"Dec 12, 2026 • 11:15 PM WAT"}
```

### The live dashboard
Open `https://<you>.pythonanywhere.com/dashboard/` (admin login) for a real-time view: how many
accounts are online now, a countdown ring to the next batch rotation, which accounts are in the
current batch, a worker **Live / Stale / Down** chip, and a streaming feed of DM / friend-request
events. It polls every few seconds and works on a phone.

---

## Part 4 — OutreachBrowser desktop app: tokens & auto-sync

The accounts are managed in the **OutreachBrowser** desktop app. Two ways get tokens into the
panel; you don't paste tokens by hand.

### One-time bulk import of the account roster (optional)
Seed all accounts (names, emails, worker groups) from the app's database so the full roster shows
up immediately as **Awaiting Token**:
```bash
cd django_hub
python manage.py import_profiles /path/to/OutreachBrowser/app.db --group-size 64
```
`--group-size 64` puts everyone in one pool (the single rotating worker monitors them all with
`WORKER_GROUP=all`, so grouping is cosmetic). Idempotent (safe to re-run). Each profile maps to
one account keyed by its stable profile id.

### Token Sync (automatic)
In the OutreachBrowser app: **File → Settings → Token Sync**:
1. **Enable token sync**.
2. **Panel base URL**: `https://<you>.pythonanywhere.com`.
3. **Worker secret**: the **same** `WORKER_SECRET_KEY` used by Django and the workers.
4. Save.

Now:
- **Logging into a Discord account** captures its token and pushes it to the panel — the account
  flips from *Awaiting Token* to *Offline* and the worker picks it up within ~5 minutes. A
  re-login after an expiry auto-updates the token (the account **self-heals**).
- **Creating or renaming a profile** auto-creates/updates the matching account in the panel.
- **Deleting a profile** marks its account **inactive** in the panel, so the worker drops it and
  the dashboard count falls. (The row stays, marked inactive, for history; hard-delete it in the
  admin to remove it entirely.)
- **File → Sync all Discord Tokens…** opens each active profile in turn to capture tokens in bulk
  for profiles whose Discord session is still logged in (others are flagged for a manual login).
- **File → Free background memory** closes every profile except the active one to reclaim RAM.

> The app also suppresses the automatic Windows "Choose a passkey for discord.com" popup
> (WebAuthn conditional autofill). A passkey login you start yourself still works.

### API endpoints the app uses (all require the `X-Worker-Key` header)
- `POST /api/set-token/` — `{source_profile_id, name, source_email, token}` → sets/refreshes a token.
- `POST /api/upsert-account/` — `{source_profile_id, name, source_email, is_active}` → upserts metadata.

---

## How it fits together

```
 Discord gateway ──(read-only)──▶ Render worker (group N) ──sendPhoto/sendMessage──▶ Telegram group
                                        │  ▲
              GET /api/active-accounts   │  │  POST /api/report-status   (heartbeat + events)
              GET /api/recent-events ────┘  └──────────────┐
                                                           ▼
                                        PythonAnywhere — Django control panel
                                     (admin UI, accounts, settings, audit log)
```

- The worker polls `GET /api/active-accounts/?group=all` for the full account pool + settings,
  then rotates a batch online at a time.
- It reports in with `POST /api/report-status/` (status, auto-filled username, events).
  The audit log auto-prunes to the newest **500** rows to stay within the 512 MB free limit.
- It pushes live telemetry with `POST /api/worker-runtime/`, which feeds `/dashboard/`.
- On each connect, it calls `GET /api/recent-events/?account=<id>` to de-duplicate catch-up
  cards so a rotation/restart never re-sends alerts already delivered.

### Missed-event catch-up
A gateway listener only receives events **while connected**. On every connect — which, under
rotation, is **every time an account's batch comes online** — the worker reconciles what it
missed: it re-sends cards for pending **incoming friend requests**, scans recent **unread DMs**
since the account's last heartbeat (set `CATCHUP_DMS=0` to skip), and detects **offline-accepted**
outgoing requests — all de-duplicated against the audit log. Under rotation this catch-up is the
**primary** delivery path for accounts that were resting, so keep `CATCHUP_DMS=1`. (Truly
ephemeral state that Discord itself does not persist cannot be recovered by anyone.)

---

## Ban-reduction measures (built in)

1. **Strictly read-only** — the single biggest factor; the worker never sends anything.
2. **Humanlike staggered logins with jitter** — no thundering herd of simultaneous logins.
3. **Rotation keeps login bursts small** — only `rotation_batch_size` accounts log in per window
   (default 16), never all 64+ at once, which is the main trigger for IP-level cooldowns on the
   single free instance. **Optional per-account proxy** (`proxy_url`) is left blank by default.
4. **No presence changes** — the worker never calls `change_presence`.
5. **Minimal footprint** — `chunk_guilds_at_startup=False`, `max_messages=None`,
   `member_cache_flags=none()`; no history scraping or member fetches beyond catch-up.
6. **Backoff, no token hammering** — an invalid token is reported once (Template 4 alert) and
   that client stops; transient errors use exponential backoff with jitter.
7. **Low, jittered 5-minute polling** so the services never call the API in lockstep.
8. **Active-hours window** (`active_start_hour`/`active_end_hour`) if you don't want 24/7.
9. **Bounded concurrency** — rotation caps how many sessions share the one IP at any moment,
   limiting blast radius if the IP is flagged.

---

## Local development / verification

```bash
cd django_hub
python -m venv .venv && .venv\Scripts\activate       # Windows
pip install -r requirements.txt
set WORKER_SECRET_KEY=devkey                          # PowerShell: $env:WORKER_SECRET_KEY="devkey"
set DJANGO_DEBUG=1
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```
Visit http://127.0.0.1:8000/ and log in; the dashboard is at http://127.0.0.1:8000/dashboard/.
Test the API, e.g.:
```bash
curl -H "X-Worker-Key: devkey" "http://127.0.0.1:8000/api/active-accounts/?group=all"
```
(Without the header you get HTTP 403.)

For the worker, set the required env vars (`WORKER_GROUP=all`, `DJANGO_BASE_URL`,
`WORKER_SECRET_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_GROUP_CHAT_ID`) and run
`python render_worker/worker.py`; it starts the Flask keep-alive server on `PORT`, fetches the
pool, and rotates a batch of accounts online at a time (tune batch/window in the admin).
