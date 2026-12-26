"""A small Telegram bot, served from this backend, that lets the site owner
switch ads off and on. Two scopes: reader ads only, or all ads; each for 24
hours, a week, a month, or indefinitely.

The on/off state lives in the settings table (so it survives restarts) and
rides along in /api/config, which the front end reads on load to decide
whether to show ads.

Only the configured admin (TELEGRAM_ADMIN_ID) can drive the bot, and
Telegram's webhook POST is verified by a shared secret header
(TELEGRAM_WEBHOOK_SECRET), so a forged request can't switch ads off.

Set these in the service's environment:
    TELEGRAM_BOT_TOKEN       the @BotFather token
    TELEGRAM_ADMIN_ID        your numeric Telegram id (from @userinfobot)
    TELEGRAM_WEBHOOK_SECRET  any random string, also given to setWebhook
Then point Telegram at <backend>/api/telegram (see README).
"""
import asyncio
import json
import os
import time
from typing import Optional

import httpx

from server import db, downloader

FOREVER = -1
_DAY = 86400
_DURATIONS = {"24h": _DAY, "7d": 7 * _DAY, "30d": 30 * _DAY, "forever": FOREVER}
_DURLABEL = {"24h": "24 hours", "7d": "1 week", "30d": "1 month", "forever": "indefinitely"}
_STATE_KEY = "ad_state"
_DLJOB_KEY = "dljob:%s"   # the admin's last resolved download, keyed by their id

_client: Optional[httpx.AsyncClient] = None


def _token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def _admin_id() -> str:
    return os.environ.get("TELEGRAM_ADMIN_ID", "").strip()


def _webhook_secret() -> str:
    return os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()


def is_configured() -> bool:
    return bool(_token() and _admin_id())


def verify_secret(header: Optional[str]) -> bool:
    """A forged POST can't drive the bot. If a secret is set, the header must
    match it; if none is set, we don't block (but setting one is documented
    as strongly recommended)."""
    secret = _webhook_secret()
    return not secret or header == secret


def _read() -> dict:
    try:
        return json.loads(db.get_setting(_STATE_KEY) or "{}") or {}
    except Exception:
        return {}


def _write(state: dict) -> None:
    db.set_setting(_STATE_KEY, json.dumps(state))


def _off(until, now: float) -> bool:
    # until: absent/0 = on, a future epoch second = off until then, -1 = forever.
    return until == FOREVER or (isinstance(until, (int, float)) and until > now)


def ad_state() -> dict:
    """What /api/config reports: are reader ads / all ads currently enabled?
    'All off' implies reader off too."""
    state = _read()
    now = time.time()
    all_off = _off(state.get("all"), now)
    return {"readerAds": not (all_off or _off(state.get("reader"), now)),
            "allAds": not all_off}


def _main_menu() -> dict:
    return {"inline_keyboard": [
        [{"text": "🔴 Turn OFF reader ads", "callback_data": "off:reader"}],
        [{"text": "🔴 Turn OFF all ads", "callback_data": "off:all"}],
        [{"text": "🟢 Turn everything ON", "callback_data": "on"}],
        [{"text": "📊 Ad status", "callback_data": "status"}],
        [{"text": "📈 Users & growth", "callback_data": "growth"}],
        [{"text": "📥 Download a manga", "callback_data": "dlhelp"}],
    ]}


def _duration_menu(scope: str) -> dict:
    return {"inline_keyboard": [
        [{"text": "24 hours", "callback_data": "set:%s:24h" % scope},
         {"text": "1 week", "callback_data": "set:%s:7d" % scope}],
        [{"text": "1 month", "callback_data": "set:%s:30d" % scope},
         {"text": "Indefinitely", "callback_data": "set:%s:forever" % scope}],
        [{"text": "⬅ Back", "callback_data": "menu"}],
    ]}


def _human(secs: float) -> str:
    mins = round(secs / 60)
    if mins < 60:
        return "%d minute%s" % (mins, "" if mins == 1 else "s")
    hrs = round(mins / 60)
    if hrs < 48:
        return "%d hour%s" % (hrs, "" if hrs == 1 else "s")
    days = round(hrs / 24)
    return "%d day%s" % (days, "" if days == 1 else "s")


def _slot_line(until, now: float) -> str:
    if until == FOREVER:
        return "OFF (indefinitely)"
    if isinstance(until, (int, float)) and until > now:
        return "OFF (back on in %s)" % _human(until - now)
    return "ON"


def _status_text(state: dict) -> str:
    now = time.time()
    return ("MangaWhere ads\n\n"
            "Reader ads: %s\n"
            "All ads: %s" % (_slot_line(state.get("reader"), now),
                             _slot_line(state.get("all"), now)))


# ---- users & growth (the first-100 onboarding tracker) ----

_GOAL = 100  # the first-100 onboarding goal shown on the bar


def growth_stats() -> dict:
    """Counts straight from the database for the /stats view. Each count is
    independent, so a single failing query returns 0 for that line rather than
    breaking the whole report."""
    now = time.time()
    conn = db.get_connection()

    def scalar(sql: str, params=()) -> int:
        try:
            row = conn.execute(sql, params).fetchone()
            return int((row["n"] if row else 0) or 0)
        except Exception as e:
            print("[adcontrol] stat query failed: %s" % e)
            return 0

    try:
        return {
            "users": scalar("SELECT COUNT(*) AS n FROM users"),
            "new_1d": scalar("SELECT COUNT(*) AS n FROM users WHERE created_at > ?", (now - _DAY,)),
            "new_7d": scalar("SELECT COUNT(*) AS n FROM users WHERE created_at > ?", (now - 7 * _DAY,)),
            "tracked": scalar("SELECT COUNT(*) AS n FROM watches"),
            "reachable": scalar(
                "SELECT COUNT(DISTINCT user_id) AS n FROM push_subscriptions WHERE user_id IS NOT NULL"
            ),
            "comments": scalar("SELECT COUNT(*) AS n FROM comments"),
        }
    finally:
        conn.close()


def _progress_bar(value: int, goal: int, width: int = 10) -> str:
    if goal <= 0:
        return ""
    filled = max(0, min(width, int(round(width * value / goal))))
    return "▓" * filled + "░" * (width - filled)


def _growth_text(s: dict) -> str:
    users = s["users"]
    pct = min(100, round(users * 100 / _GOAL)) if _GOAL else 0
    return ("MangaWhere — users & growth\n\n"
            "👥 Accounts: %d / %d  (%d%%)\n"
            "%s\n\n"
            "🆕 New today: %d\n"
            "🆕 New this week: %d\n"
            "🔖 Titles being tracked: %d\n"
            "🔔 Reachable by notification: %d\n"
            "💬 Comments posted: %d"
            % (users, _GOAL, pct, _progress_bar(users, _GOAL),
               s["new_1d"], s["new_7d"], s["tracked"], s["reachable"], s["comments"]))


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=15.0)
    return _client


async def _tg(method: str, payload: dict) -> None:
    token = _token()
    if not token:
        return
    try:
        await _get_client().post("https://api.telegram.org/bot%s/%s" % (token, method), json=payload)
    except Exception as e:
        print("[adcontrol] telegram %s failed: %s" % (method, e))


async def _tg_document(chat_id, filename: str, data: bytes, caption: str = "") -> None:
    """Upload a file to the chat. Separate from _tg because it's multipart, not
    JSON, and a chapter PDF can take longer than the shared client's timeout."""
    token = _token()
    if not token:
        return
    try:
        form = {"chat_id": str(chat_id)}
        if caption:
            form["caption"] = caption[:1000]
        await _get_client().post(
            "https://api.telegram.org/bot%s/sendDocument" % token,
            data=form, files={"document": (filename, data, "application/pdf")},
            timeout=180.0)
    except Exception as e:
        print("[adcontrol] telegram sendDocument failed: %s" % e)


# ---- the owner's personal manga downloader (server/downloader.py) -----------

def _save_dljob(chat_id, job: dict) -> None:
    try:
        db.set_setting(_DLJOB_KEY % chat_id, json.dumps(job))
    except Exception as e:
        print("[adcontrol] saving download job failed: %s" % e)


def _load_dljob(chat_id) -> Optional[dict]:
    try:
        raw = db.get_setting(_DLJOB_KEY % chat_id)
        return json.loads(raw) if raw else None
    except Exception:
        return None


async def _handle_download_query(chat_id, query: str) -> None:
    """Resolve a pasted title/link, then offer how-many-chapters buttons."""
    await _tg("sendMessage", {"chat_id": chat_id, "text": "🔎 Looking that up…"})
    try:
        job = await downloader.resolve(query)
    except Exception as e:
        print("[adcontrol] resolve failed: %s" % e)
        job = None
    if not job or not job.get("chapters"):
        await _tg("sendMessage", {"chat_id": chat_id, "text":
            "Couldn't find that. Paste a manga title, a reading-site link, or a "
            "MangaWhere link and I'll try again."})
        return
    _save_dljob(chat_id, job)
    chapters = job["chapters"]
    latest = chapters[-1].get("number")
    latest = ("%g" % latest) if isinstance(latest, (int, float)) else str(latest)
    await _tg("sendMessage", {"chat_id": chat_id, "text":
        "📚 %s\nFound %d chapters (latest: %s) on %s.\n\nType a range like "
        "1-5 or 1 to 7 (or a single number for the first that many), or tap a "
        "button below."
        % (job.get("title", "Manga"), len(chapters), latest, job.get("domain", "?")),
        "reply_markup": downloader.selection_keyboard(len(chapters))})


def _launch(chat_id, job: dict, kind: str, n: int = 0, lo: int = 0, hi: int = 0) -> None:
    """Run a resolved download in the background so the webhook returns at once."""
    async def send_message(text):
        await _tg("sendMessage", {"chat_id": chat_id, "text": text})

    async def send_document(filename, body, caption):
        await _tg_document(chat_id, filename, body, caption)

    asyncio.ensure_future(
        downloader.run_job(job, kind, n, send_message, send_document, lo, hi))


def _start_download(chat_id, owner_id, data: str) -> None:
    """Start a download chosen from the preset buttons (callback 'dl:kind:n')."""
    job = _load_dljob(owner_id)
    if not job:
        return
    parts = data.split(":")
    kind = parts[1] if len(parts) > 1 else "latest"
    n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    _launch(chat_id, job, kind, n)


def _start_range(chat_id, owner_id, lo: int, hi: int) -> Optional[dict]:
    """Start a download of a typed chapter range. Returns the job (for its
    title) or None when there's no resolved series to download from."""
    job = _load_dljob(owner_id)
    if not job:
        return None
    _launch(chat_id, job, "range", lo=lo, hi=hi)
    return job


_MENU_HINT = ("MangaWhere control — choose below, or paste a manga title or link "
              "to download it as PDFs.")


async def handle_update(update: dict) -> None:
    cb = update.get("callback_query")
    msg = update.get("message") or update.get("edited_message")
    frm = (cb or msg or {}).get("from") or {}

    # Only the owner may drive the bot. Everyone else is ignored.
    if str(frm.get("id")) != _admin_id():
        if cb:
            await _tg("answerCallbackQuery", {"callback_query_id": cb["id"], "text": "Not authorized."})
        return

    if msg and not cb:
        raw = (msg.get("text") or "").strip()
        low = raw.lower()
        if low in ("/stats", "stats", "/growth", "/users"):
            await _tg("sendMessage", {"chat_id": frm["id"],
                                      "text": _growth_text(growth_stats()),
                                      "reply_markup": _main_menu()})
            return
        if low in ("/menu", "/start", "/ads", "/help", "menu", "help", "/"):
            await _tg("sendMessage", {"chat_id": frm["id"],
                                      "text": _MENU_HINT,
                                      "reply_markup": _main_menu()})
            return
        # A typed amount for the series we just looked up — "1-5", "1 to 7",
        # or a single "5" — downloads that range. Checked before treating the
        # text as a new search, but only when a resolved series is waiting.
        rng = downloader.parse_range(raw)
        if rng and _load_dljob(frm["id"]):
            lo, hi = rng
            job = _start_range(frm["id"], frm["id"], lo, hi)
            if job:
                await _tg("sendMessage", {"chat_id": frm["id"], "text":
                    "⬇️ Downloading chapters %d–%d of “%s”… PDFs coming."
                    % (lo, hi, job.get("title", "this manga"))})
                return
        # Any other text is a manga to download: a title, or a link.
        if raw:
            await _handle_download_query(frm["id"], raw)
            return
        await _tg("sendMessage", {"chat_id": frm["id"],
                                  "text": _MENU_HINT,
                                  "reply_markup": _main_menu()})
        return

    if cb:
        data = cb.get("data") or ""
        message = cb.get("message") or {}
        chat = (message.get("chat") or {}).get("id")
        mid = message.get("message_id")

        async def edit(text: str, markup: dict) -> None:
            await _tg("editMessageText", {"chat_id": chat, "message_id": mid,
                                          "text": text, "reply_markup": markup})

        if data == "menu":
            await edit("MangaWhere ad control — choose:", _main_menu())
        elif data == "status":
            await edit(_status_text(_read()), _main_menu())
        elif data == "growth":
            await edit(_growth_text(growth_stats()), _main_menu())
        elif data == "on":
            _write({})
            await edit("🟢 All ads are back ON.", _main_menu())
        elif data.startswith("off:"):
            scope = data[4:]
            await edit("Turn OFF %s ads for how long?" % ("all" if scope == "all" else "reader"),
                       _duration_menu(scope))
        elif data.startswith("set:"):
            parts = data.split(":")
            if len(parts) == 3:
                _, scope, dur = parts
                secs = _DURATIONS.get(dur)
                if secs is not None and scope in ("reader", "all"):
                    until = FOREVER if secs == FOREVER else time.time() + secs
                    state = _read()
                    state[scope] = until
                    _write(state)
                    await edit("🔴 %s ads OFF %s.\n\n%s" % (
                        "All" if scope == "all" else "Reader", _DURLABEL[dur], _status_text(state)),
                        _main_menu())
        elif data == "dlhelp":
            await edit("📥 Paste a manga title, a reading-site link, or a MangaWhere "
                       "link here. I'll tell you how many chapters there are and let "
                       "you pick how many to download as PDFs.", _main_menu())
        elif data.startswith("dl:"):
            if _load_dljob(frm.get("id")):
                await edit("⬇️ Starting download… I'll send the PDFs here.", _main_menu())
                _start_download(chat, frm.get("id"), data)
            else:
                await edit("That list expired — paste the manga title or link again.",
                           _main_menu())
        await _tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
