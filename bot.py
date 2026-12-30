#!/usr/bin/env python3
"""
Telegram Registration Bot — Merged (Render-ready + Smart Retry + Fixed Success Detection)
Features:
- Render health-check web server (PORT env)
- BOT_TOKEN from environment
- OTP page → Success ✅
- user_id extraction
- Smart retry (3 fails → 20min → 3 fails → 10min → alternate)
- Infinite mode (0 input)
- /stop anytime
- Auto & Manual registration
"""

import asyncio
import os
import random
import threading
import time
import urllib.parse
import requests
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ============ CONFIG ============
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
URL = "https://webapp.ft.education/auth/registration"
INERTIA_VERSION = "2d7851f33f47aff3a3d7062e7084c04c"
SLEEP_SECONDS = 2
MOBILE_PREFIX = "8801"
DEFAULT_NAME = "Xyz Xyz"
PORT = int(os.environ.get("PORT", "8080"))

# ---- Smart Retry Config ----
FAIL_THRESHOLD      = 3
FIRST_WAIT_MINUTES  = 20
SECOND_WAIT_MINUTES = 10
# =================================

if not BOT_TOKEN:
    raise SystemExit("❌ BOT_TOKEN environment variable is required!")

STATE = {}
MAIN_LOOP = None


# ---------------- helpers ----------------
def generate_mobile():
    """8801 + 9 random digits = 13 digits"""
    return MOBILE_PREFIX + "".join(str(random.randint(0, 9)) for _ in range(9))


def fresh_session_with_xsrf():
    """
    নতুন session বানায়, GET করে XSRF টোকেন নিয়ে আসে।
    Return: (session, xsrf_token) বা (None, None)
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })

    try:
        session.get(URL, timeout=30)
    except Exception:
        return None, None

    raw = session.cookies.get("XSRF-TOKEN")
    if not raw:
        for c in session.cookies:
            if "xsrf" in c.name.lower():
                raw = c.value
                break

    if not raw:
        return None, None

    xsrf = urllib.parse.unquote(raw)
    return session, xsrf


def register(session, xsrf, name, mobile):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "X-Inertia": "true",
        "X-Inertia-Version": INERTIA_VERSION,
        "X-XSRF-TOKEN": xsrf,
        "Origin": "https://webapp.ft.education",
        "Referer": URL,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    payload = {
        "name": name,
        "mobile": mobile,
        "fb_id": "https://www.facebook.com",
    }
    return session.post(URL, headers=headers, json=payload, timeout=30)


def is_success(resp):
    """
    সফল কিনা বোঝার লজিক:
    - OTP page মানেই registration সফল ✅
    - Non-empty errors → fail
    - CSRF/expired → fail
    """
    if resp.status_code not in (200, 201, 302):
        return False

    text = resp.text

    # ✅ OTP page → registration সফল
    if "OtpPage" in text:
        return True

    lower = text.lower()

    # ❌ CSRF / expired
    if "csrf" in lower or "expired" in lower:
        return False

    # ❌ Non-empty errors (empty errors:{} হলে fail নয়)
    if '"errors":{}' not in text and '"errors":' in text:
        return False

    return True


def extract_user_id(resp):
    """Response থেকে user_id বের করে"""
    try:
        data = resp.json()
        uid = data.get("props", {}).get("props", {}).get("user_id")
        if uid is None:
            def find(obj):
                if isinstance(obj, dict):
                    if "user_id" in obj and obj["user_id"] is not None:
                        return obj["user_id"]
                    for v in obj.values():
                        r = find(v)
                        if r is not None:
                            return r
                elif isinstance(obj, list):
                    for item in obj:
                        r = find(item)
                        if r is not None:
                            return r
                return None
            uid = find(data)
        return uid
    except Exception:
        return None


async def safe_edit(query, text, reply_markup=None):
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            raise


def send_msg_sync(bot, chat_id, text):
    if MAIN_LOOP is None or MAIN_LOOP.is_closed():
        return
    try:
        coro = bot.send_message(chat_id=chat_id, text=text)
        fut = asyncio.run_coroutine_threadsafe(coro, MAIN_LOOP)
        fut.result(timeout=30)
    except Exception as e:
        print("send_msg_sync error:", e)


# ---------------- keyboards ----------------
def main_menu_kb():
    kb = [
        [InlineKeyboardButton("🚀 Auto Registration", callback_data="auto")],
        [InlineKeyboardButton("📲 Manual Registration", callback_data="manual")],
        [InlineKeyboardButton("⬅️ Main Menu", callback_data="menu")],
    ]
    return InlineKeyboardMarkup(kb)


def back_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu")]])


# ---------------- auto loop ----------------
def auto_loop(chat_id, bot, count):
    stop_event = STATE[chat_id]["stop"]
    success = 0
    failed = 0
    attempted = 0
    consecutive_fail = 0
    fail_round = 0

    def send(msg):
        send_msg_sync(bot, chat_id, msg)

    def stoppable_sleep(seconds):
        ticks = int(seconds * 10)
        for _ in range(ticks):
            if stop_event.is_set():
                return False
            time.sleep(0.1)
        return True

    def do_one_attempt():
        nonlocal attempted
        attempted += 1

        session, xsrf = fresh_session_with_xsrf()
        if not xsrf or session is None:
            return False, "❌ XSRF not found", ""

        mobile = generate_mobile()
        try:
            resp = register(session, xsrf, DEFAULT_NAME, mobile)

            if is_success(resp):
                uid = extract_user_id(resp)
                if uid:
                    return True, f"✅ Success → {mobile} (user_id: {uid})", ""
                else:
                    return True, f"✅ Success → {mobile}", ""

            body = resp.text[:250].replace("\n", " ")
            return False, f"❌ Failed ({resp.status_code}) → {mobile}", body

        except Exception as e:
            return False, f"❌ Error: {e}", ""

    if count == 0:
        send("♾️ Auto registration started (অসীম)।\n/stop দিলে বন্ধ হবে।")
    else:
        send(f"🚀 Auto registration started for {count} successes.\n/stop দিলে বন্ধ হবে।")

    while not stop_event.is_set():
        if count > 0 and success >= count:
            break

        ok, status, debug = do_one_attempt()

        if ok:
            success += 1
            consecutive_fail = 0
            fail_round = 0
            send(f"[Attempt {attempted}] {status}")
        else:
            failed += 1
            consecutive_fail += 1
            msg = f"[Attempt {attempted}] {status}"
            if debug:
                msg += f"\n   ↳ {debug}"
            send(msg)

            if consecutive_fail >= FAIL_THRESHOLD:
                wait_min = FIRST_WAIT_MINUTES if (fail_round % 2 == 0) else SECOND_WAIT_MINUTES
                fail_round += 1
                send(
                    f"⚠️ পরপর {consecutive_fail} বার fail।\n"
                    f"⏳ {wait_min} মিনিট অপেক্ষা করব...\n(/stop দিলে থেমে যাবে)"
                )
                if not stoppable_sleep(wait_min * 60):
                    send("🛑 Stopped during wait.")
                    break
                consecutive_fail = 0
                send("🔁 আবার চেষ্টা করছি...")
                continue

        if not stoppable_sleep(SLEEP_SECONDS):
            send("🛑 Stopped by user.")
            break

    report = (
        "📊 FINAL REPORT\n"
        f"Total attempted : {attempted}\n"
        f"✅ Success      : {success}\n"
        f"❌ Failed       : {failed}\n"
    )
    send(report)
    STATE.pop(chat_id, None)


# ---------------- handlers ----------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global MAIN_LOOP
    if MAIN_LOOP is None:
        MAIN_LOOP = asyncio.get_running_loop()
    await update.message.reply_text(
        "👋 Welcome! Choose an option:",
        reply_markup=main_menu_kb(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global MAIN_LOOP
    if MAIN_LOOP is None:
        MAIN_LOOP = asyncio.get_running_loop()

    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    data = query.data

    if data == "menu":
        await safe_edit(query, "👋 Welcome! Choose an option:", reply_markup=main_menu_kb())
        return

    if data == "auto":
        STATE[chat_id] = {"mode": "waiting_count", "stop": threading.Event()}
        await safe_edit(
            query,
            "🔢 কতবার সফল রেজিস্ট্রেশন চান?\n"
            "সংখ্যা পাঠান (যেমন: 10, 50, 100)\n"
            "♾️ অসীম চাইলে 0 পাঠান।",
            reply_markup=back_kb(),
        )
        return

    if data == "manual":
        STATE[chat_id] = {"mode": "waiting_mobile", "stop": threading.Event()}
        await safe_edit(
            query,
            "📲 মোবাইল নম্বর পাঠান (8801 দিয়ে শুরু):",
            reply_markup=back_kb(),
        )
        return


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global MAIN_LOOP
    if MAIN_LOOP is None:
        MAIN_LOOP = asyncio.get_running_loop()

    chat_id = update.effective_chat.id
    text = update.message.text.strip()
    state = STATE.get(chat_id)

    if state and state.get("mode") == "waiting_count":
        if not text.isdigit():
            await update.message.reply_text("❌ সঠিক সংখ্যা দিন (যেমন 10)। অসীম চাইলে 0।")
            return

        count = int(text)
        state["mode"] = "running_auto"
        t = threading.Thread(
            target=auto_loop,
            args=(chat_id, context.bot, count),
            daemon=True,
        )
        state["thread"] = t
        t.start()

        if count == 0:
            await update.message.reply_text("♾️ Auto started (অসীম)। /stop দিলে বন্ধ হবে।")
        else:
            await update.message.reply_text(f"🚀 Auto started for {count} successes. /stop দিলে বন্ধ হবে।")
        return

    if state and state.get("mode") == "waiting_mobile":
        if not text.isdigit() or not text.startswith(MOBILE_PREFIX):
            await update.message.reply_text("❌ নম্বর 8801 দিয়ে শুরু এবং শুধু ডিজিট হতে হবে।")
            return

        await update.message.reply_text(f"📲 Manual registration: {text}")
        session, xsrf = fresh_session_with_xsrf()
        if not xsrf:
            await update.message.reply_text("❌ XSRF not found")
            STATE.pop(chat_id, None)
            return

        try:
            resp = register(session, xsrf, DEFAULT_NAME, text)
            if is_success(resp):
                uid = extract_user_id(resp)
                await update.message.reply_text(
                    f"✅ Success ({resp.status_code})\nuser_id: {uid}"
                )
            else:
                await update.message.reply_text(
                    f"❌ Failed ({resp.status_code})\n{resp.text[:300]}"
                )
        except Exception as e:
            await update.message.reply_text(f"❌ Error: {e}")

        STATE.pop(chat_id, None)
        return

    await update.message.reply_text("মেনু থেকে বাটন সিলেক্ট করুন। /start দিন।")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = STATE.get(chat_id)
    if state and "stop" in state:
        state["stop"].set()
        await update.message.reply_text("🛑 Stop requested.")
    else:
        await update.message.reply_text("কিছু চলছে না।")


# ---------------- Render health-check web server ----------------
async def health(request):
    return web.Response(text="Bot is running ✅")


async def start_web_server():
    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/healthz", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"✅ Health server listening on 0.0.0.0:{PORT}")


# ---------------- main ----------------
async def run_bot_and_web():
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()

    # 1) Start dummy web server for Render
    await start_web_server()

    # 2) Build and run the Telegram bot
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    print("🤖 Bot is starting...")
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    print("🤖 Bot polling started ✅")

    # 3) Keep running forever
    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


def main():
    try:
        asyncio.run(run_bot_and_web())
    except (KeyboardInterrupt, SystemExit):
        print("Shutting down...")


if __name__ == "__main__":
    main()
