"""
One-off Telegram test: sends a sample "NEW MESSAGE RECEIVED" card to the group,
exactly in the worker's card style, so you can confirm the bot + chat id work.

Reads TELEGRAM_BOT_TOKEN and TELEGRAM_GROUP_CHAT_ID from render_worker/.env
(or the real environment). Run:  python send_test_card.py
"""

import html
import os
from datetime import datetime, timedelta, timezone

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

BOT = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("TELEGRAM_GROUP_CHAT_ID", "").strip()
WAT = timezone(timedelta(hours=1))

if not BOT or not CHAT or BOT.startswith("replace") or CHAT.startswith("replace"):
    raise SystemExit(
        "Missing TELEGRAM_BOT_TOKEN / TELEGRAM_GROUP_CHAT_ID.\n"
        "Fill them into render_worker/.env first."
    )

now = datetime.now(WAT)
hour12 = now.strftime("%I").lstrip("0") or "12"
stamp = f"{now.strftime('%b')} {now.day}, {now.strftime('%Y')} • {hour12}:{now.strftime('%M %p')} WAT"
divider = "━" * 20

caption = (
    "\U0001F4AC <b>NEW MESSAGE RECEIVED</b>\n"
    f"{divider}\n"
    "<b>Profile:</b> Loan Support\n"
    "<b>Account:</b> Loan Support (<code>@loansupport</code>)\n"
    "<b>Worker Group:</b> Group 1\n\n"
    "<b>Client Name:</b> Test Client\n"
    "<b>Client Username:</b> <code>@test_client</code>\n"
    "<b>Client User ID:</b> <code>123456789012345678</code>\n"
    "<b>Joined Discord:</b> Jan 1, 2023\n\n"
    "<b>Message:</b>\n"
    f"<blockquote>{html.escape('Hey! Is this monitor working? 👋 (test message)')}</blockquote>\n"
    f"\U0001F552 <i>{html.escape(stamp)}</i>"
)

resp = requests.post(
    f"https://api.telegram.org/bot{BOT}/sendMessage",
    data={
        "chat_id": CHAT,
        "text": caption,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    },
    timeout=20,
)
print("HTTP", resp.status_code)
print(resp.text[:500])
if resp.status_code == 200 and resp.json().get("ok"):
    print("\n✅ Sent — check your Telegram group.")
else:
    print("\n❌ Failed — see the response above (bad token or chat id is the usual cause).")
