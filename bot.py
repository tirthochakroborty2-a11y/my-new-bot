#!/usr/bin/env python3
"""
Telegram Registration Bot with Inline Buttons (TEST/EDUCATIONAL ONLY)
Render-ready single-file version.
Only BOT_TOKEN is taken from environment; everything else is hardcoded.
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
# =================================

if not BOT_TOKEN:
    raise SystemExit("❌ BOT_TOKEN environment variable is required!")

STATE = {}
MAIN_LOOP = None


# ---------------- helpers ----------------
def generate_mobile():
    return MOBILE_PREFIX + "".join(str(random.randint(0, 9)) for _ in range(9))


def get_xsrf(session):
    session.get(URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    token = session.cookies.get("XSRF-TOKEN")
    if not token:
        for c in session.cookies:
            if "xsrf" in c.name.lower():
                token = c.value
                break
    return urllib.parse.unquote(token) if token else None


def register(session, xsrf, name, mobile):
    headers = {
        "Content-Type": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-Inertia": "true",
        "X-Inertia-Version": INERTIA_VERSION,
        "X-XSRF-TOKEN": xsrf,
        "User-Agent": "Mozilla/5.0",
    }
    payload = {"name": name, "mobile": mobile, "fb_id": "https://www.facebook.com"}
    return session.post(URL, headers=headers, json=payload, timeout=30)


def is_success(resp):
    if resp.status_code not in (200, 201, 302):
        return False
    text = resp.text
    if "OtpPage" in text:
        return True
    try:
        data = resp.json()
        errors = data.get("props", {}).get("errors", {})
        if errors:
            return False
        flash = data.get("props", {}).get("flash", {})
        if flash.get("error"):
            return False
        return True
    except Exception:
        pass
    compact = text.replace(" ", "")
    if '"errors":{' in compact and '"errors":{}' not in compact:
        return False
    return True


async def safe_edit(query, text, reply_markup=None):
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            raise


def send_msg_sync(bot, chat_id, text):
    coro = bot.send_message(chat_id=chat_id, text=text)
    fut = asyncio.run_coroutine_threadsafe(coro, MAIN_LOOP)
    try:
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
    success = failed = attempted = 0

    for i in range(1, count + 1):
        if stop_event.is_set():
            send_msg_sync(bot, chat_id, "🛑 Stopped by user.")
            break

        attempted += 1
        session = requests.Session()
        xsrf = get_xsrf(session)
        if not xsrf:
            failed += 1
            send_msg_sync(bot, chat_id, f"[{i}/{count}] ❌ XSRF not found — Failed")
            continue

        mobile = generate_mobile()
        try:
            resp = register(session, xsrf, DEFAULT_NAME, mobile)
            if is_success(resp):
                success += 1
                status = "✅ Success (OTP Page)"
            else:
                failed += 1
                status = f"❌ Failed ({resp.status_code})"
        except Exception as e:
            failed += 1
            status = f"❌ Error: {e}"

        send_msg_sync(bot, chat_id, f"[{i}/{count}] {DEFAULT_NAME} → {mobile}\n{status}")

        for _ in range(SLEEP_SECONDS * 10):
            if stop_event.is_set():
                break
            time.sleep(0.1)

    report = (
        "📊 FINAL REPORT\n"
        f"Total attempted : {attempted}\n"
        f"✅ Success      : {success}\n"
        f"❌ Failed       : {failed}\n"
    )
    send_msg_sync(bot, chat_id, report)
    STATE.pop(chat_id, None)


# ---------------- handlers ----------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Welcome! Choose an option:",
        reply_markup=main_menu_kb(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
            "🔢 কতবার রেজিস্ট্রেশন করতে চান?\nএকটি সংখ্যা পাঠান (যেমন: 10, 50, 100)",
            reply_markup=back_kb(),
        )
        return

    if data == "manual":
        STATE[chat_id] = {"mode": "waiting_mobile", "stop": threading.Event()}
        await safe_edit(
            query,
            "📲 মোবাইল নম্বর পাঠান (8801 দিয়ে শুরু হতে হবে):",
            reply_markup=back_kb(),
        )
        return


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = update.message.text.strip()
    state = STATE.get(chat_id)

    if state and state.get("mode") == "waiting_count":
        if not text.isdigit() or int(text) <= 0:
            await update.message.reply_text("❌ সঠিক সংখ্যা দিন (যেমন 10)")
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

        await update.message.reply_text(
            f"🚀 Auto registration started for {count} attempts.\n/stop দিলে বন্ধ হবে।"
        )
        return

    if state and state.get("mode") == "waiting_mobile":
        if not text.isdigit() or not text.startswith(MOBILE_PREFIX):
            await update.message.reply_text(
                "❌ নম্বর 8801 দিয়ে শুরু হতে হবে এবং শুধু ডিজিট হতে হবে।"
            )
            return

        await update.message.reply_text(f"📲 Manual registration: {text}")
        session = requests.Session()
        xsrf = get_xsrf(session)

        if not xsrf:
            await update.message.reply_text("❌ XSRF not found")
            STATE.pop(chat_id, None)
            return

        try:
            resp = register(session, xsrf, DEFAULT_NAME, text)
            if is_success(resp):
                await update.message.reply_text(f"✅ Success (OTP Page) ({resp.status_code})")
            else:
                await update.message.reply_text(
                    f"❌ Failed ({resp.status_code})\n{resp.text[:200]}"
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
