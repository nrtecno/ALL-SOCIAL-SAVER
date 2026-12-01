import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("dlbot")

# ---------- ENV VARIABLES (Render par set honge) ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
CHANNEL = os.environ.get("CHANNEL", "@nr_hackz")
TURSO_URL = os.environ["TURSO_URL"].replace("libsql://", "https://").rstrip("/")
TURSO_TOKEN = os.environ["TURSO_TOKEN"]
PORT = int(os.environ.get("PORT", "10000"))

# Cookies (Render Secret File: /etc/secrets/cookies.txt)
_COOKIES_SRC = os.environ.get("COOKIES_FILE", "/etc/secrets/cookies.txt")
COOKIES = None
if os.path.exists(_COOKIES_SRC):
    COOKIES = "/tmp/cookies.txt"
    shutil.copy(_COOKIES_SRC, COOKIES)  # writable copy, kyunki secret file read-only hoti hai

_http = httpx.AsyncClient(timeout=20)


# ---------- Turso database (HTTP API) ----------
async def db(sql: str, args=()):
    def arg(a):
        if isinstance(a, int):
            return {"type": "integer", "value": str(a)}
        return {"type": "text", "value": str(a)}

    body = {"requests": [
        {"type": "execute", "stmt": {"sql": sql, "args": [arg(a) for a in args]}},
        {"type": "close"},
    ]}
    r = await _http.post(f"{TURSO_URL}/v2/pipeline", json=body,
                         headers={"Authorization": f"Bearer {TURSO_TOKEN}"})
    r.raise_for_status()
    res = r.json()["results"][0]
    if res["type"] == "error":
        raise RuntimeError(res["error"]["message"])
    return res["response"]["result"]["rows"]


async def init_db(app):
    await db("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT)")


async def add_user(uid: int, name: str):
    await db("INSERT OR REPLACE INTO users (id, name) VALUES (?, ?)", (uid, name))


async def all_users():
    rows = await db("SELECT id FROM users")
    return [int(r[0]["value"]) for r in rows]


async def del_user(uid: int):
    await db("DELETE FROM users WHERE id = ?", (uid,))

URL_RE = re.compile(r"https?://\S+")
YT_RE = re.compile(r"(youtube\.com|youtu\.be)", re.I)
IG_RE = re.compile(r"instagram\.com", re.I)
MEDIA_EXT = ("mp4", "mov", "mkv", "webm", "mp3", "m4a", "jpg", "jpeg", "png", "webp")
MAX_SIZE = 50 * 1024 * 1024  # Telegram Bot API upload limit

QUALITIES = [("144p", "144"), ("360p", "360"), ("720p", "720"),
             ("1080p", "1080"), ("2K", "1440"), ("4K", "2160")]


# ---------- Render ke liye chhota health server ----------
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")

    def log_message(self, *a):
        pass


def run_health():
    HTTPServer(("0.0.0.0", PORT), Health).serve_forever()


# ---------- Channel membership ----------
async def is_member(bot, uid: int) -> bool:
    if uid == OWNER_ID:
        return True
    try:
        m = await bot.get_chat_member(CHANNEL, uid)
        return m.status in (ChatMemberStatus.MEMBER,
                            ChatMemberStatus.ADMINISTRATOR,
                            ChatMemberStatus.OWNER)
    except TelegramError as e:
        log.warning("member check failed: %s", e)
        return False


def join_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Channel Join Karo",
                              url=f"https://t.me/{CHANNEL.lstrip('@')}")],
        [InlineKeyboardButton("✅ Join Kar Liya, Check Karo", callback_data="chk")],
    ])


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    uid = update.effective_user.id
    if await is_member(context.bot, uid):
        return True
    if update.callback_query:
        await update.callback_query.answer("Pehle channel join karo!", show_alert=True)
    await context.bot.send_message(
        uid,
        f"⚠️ Bot use karne ke liye pehle {CHANNEL} join karna zaroori hai.\n"
        "Join karke 'Check Karo' dabao.",
        reply_markup=join_markup(),
    )
    return False


# ---------- /start ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    try:
        await add_user(uid, update.effective_user.first_name or "")
    except Exception:
        log.exception("add_user failed")
    if not await gate(update, context):
        return
    await update.message.reply_text(
        "✅ Welcome! Instagram, YouTube, Facebook, Twitter ya kisi bhi site ka link bhejo."
    )


async def check_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if await is_member(context.bot, q.from_user.id):
        await q.answer("Verified ✅")
        await q.edit_message_text("✅ Verified! Ab download karne ke liye link bhejo.")
    else:
        await q.answer("Abhi tak channel join nahi kiya ❌", show_alert=True)


# ---------- Download ----------
def do_download(url: str, mode: str, tmpdir: str):
    opts = {
        "outtmpl": f"{tmpdir}/%(id)s.%(ext)s",
        "quiet": True,
        "noplaylist": True,
        "merge_output_format": "mp4",
    }
    if COOKIES:
        opts["cookiefile"] = COOKIES
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                   "preferredcodec": "mp3",
                                   "preferredquality": "192"}]
    elif mode.isdigit():
        h = int(mode)
        opts["format"] = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
    else:
        opts["format"] = "best"
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    return sorted(os.path.join(tmpdir, f) for f in os.listdir(tmpdir))


def do_gallery(url: str, tmpdir: str):
    cmd = ["gallery-dl", "-D", tmpdir]
    if COOKIES:
        cmd += ["--cookies", COOKIES]
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    log.info("gallery-dl: %s", (r.stderr or r.stdout)[-300:])
    return sorted(os.path.join(tmpdir, f) for f in os.listdir(tmpdir)
                  if f.rsplit(".", 1)[-1].lower() in MEDIA_EXT)


def fetch(url: str, mode: str, tmpdir: str):
    try:
        files = do_download(url, mode, tmpdir)
        if files:
            return files
    except Exception as e:
        if not IG_RE.search(url):
            raise
        log.info("yt-dlp fail (%s), gallery-dl try kar raha hu", str(e)[:120])
    files = do_gallery(url, tmpdir)
    if not files:
        raise RuntimeError("Media nahi mila. Post private ho sakta hai ya cookies expire ho gayi.")
    return files


async def process(message, context, url: str, mode: str):
    status = await message.reply_text("⏳ Download ho raha hai...")
    tmpdir = tempfile.mkdtemp()
    try:
        files = await asyncio.to_thread(fetch, url, mode, tmpdir)
        if not files:
            await status.edit_text("❌ Kuch download nahi hua.")
            return
        await status.edit_text("📤 Upload ho raha hai...")
        sent = 0
        for f in files:
            if os.path.getsize(f) > MAX_SIZE:
                await message.reply_text(
                    "⚠️ File 50MB se badi hai, Telegram bot se nahi bheji ja sakti. "
                    "Kam quality try karo.")
                continue
            ext = f.rsplit(".", 1)[-1].lower()
            with open(f, "rb") as fh:
                if ext in ("mp4", "mov"):
                    await message.reply_video(fh, supports_streaming=True)
                elif ext in ("mp3", "m4a", "ogg", "opus"):
                    await message.reply_audio(fh)
                elif ext in ("jpg", "jpeg", "png", "webp"):
                    try:
                        await message.reply_photo(fh)
                    except TelegramError:
                        fh.seek(0)
                        await message.reply_document(fh)
                else:
                    await message.reply_document(fh)
            sent += 1
        await status.delete() if sent else None
    except Exception as e:
        log.exception("download error")
        await status.edit_text(f"❌ Error: {str(e)[:300]}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def on_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await gate(update, context):
        return
    m = URL_RE.search(update.message.text or "")
    if not m:
        await update.message.reply_text("❌ Valid link bhejo.")
        return
    url = m.group(0)

    if YT_RE.search(url):
        links = context.bot_data.setdefault("links", {})
        if len(links) > 500:
            links.clear()
        key = uuid.uuid4().hex[:8]
        links[key] = url
        rows = []
        for i in range(0, len(QUALITIES), 2):
            rows.append([InlineKeyboardButton(f"🎬 {lbl}", callback_data=f"dl|{key}|{val}")
                         for lbl, val in QUALITIES[i:i + 2]])
        rows.append([InlineKeyboardButton("🎵 Audio (MP3)", callback_data=f"dl|{key}|audio")])
        await update.message.reply_text("Quality chuno 👇", reply_markup=InlineKeyboardMarkup(rows))
    else:
        await process(update.message, context, url, "best")


async def on_quality(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await gate(update, context):
        return
    _, key, mode = q.data.split("|")
    url = context.bot_data.get("links", {}).get(key)
    if not url:
        await q.answer("Link expire ho gaya, dobara bhejo.", show_alert=True)
        return
    await q.answer()
    await q.edit_message_text(f"Selected: {mode if mode == 'audio' else mode + 'p'}")
    await process(q.message, context, url, mode)


# ---------- Broadcast (/cast) ----------
async def cast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    state = "ON ✅" if context.bot_data.get("cast") else "OFF ❌"
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🟢 ON", callback_data="cast|on"),
        InlineKeyboardButton("🔴 OFF", callback_data="cast|off"),
    ]])
    await update.message.reply_text(f"📢 Broadcast mode: {state}", reply_markup=kb)


async def cast_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != OWNER_ID:
        await q.answer("Sirf owner ke liye.", show_alert=True)
        return
    on = q.data.endswith("on")
    context.bot_data["cast"] = on
    await q.answer()
    await q.edit_message_text(
        "🟢 Broadcast ON. Ab jo bhi message bhejoge sabhi users ko chala jayega."
        if on else "🔴 Broadcast OFF. Bot normal mode me hai.")


async def cast_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if (not msg or update.effective_user.id != OWNER_ID
            or not context.bot_data.get("cast")
            or (msg.text and msg.text.startswith("/"))):
        return
    ids = await all_users()
    ok = fail = 0
    status = await msg.reply_text(f"📤 Bhej raha hu... (0/{len(ids)})")
    for i, uid in enumerate(ids, 1):
        try:
            await context.bot.copy_message(uid, msg.chat_id, msg.message_id)
            ok += 1
        except Forbidden:
            fail += 1
            await del_user(uid)
        except TelegramError:
            fail += 1
        await asyncio.sleep(0.05)
    await status.edit_text(f"✅ Broadcast done\nSent: {ok}\nFailed/Blocked: {fail}")
    raise ApplicationHandlerStop


# ---------- Main ----------
def main():
    threading.Thread(target=run_health, daemon=True).start()
    app = ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(True).post_init(init_db).build()

    app.add_handler(MessageHandler(filters.ALL, cast_gate), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cast", cast_cmd))
    app.add_handler(CallbackQueryHandler(check_join, pattern=r"^chk$"))
    app.add_handler(CallbackQueryHandler(cast_toggle, pattern=r"^cast\|"))
    app.add_handler(CallbackQueryHandler(on_quality, pattern=r"^dl\|"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_link))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
                       
