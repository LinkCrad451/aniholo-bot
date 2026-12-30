import asyncio
import logging
import os
import re
import time
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from html import escape

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes,
    ConversationHandler, MessageHandler, filters,
)

# Run a second, separate bot with:  python bot.py .env.dual   (default file: .env)
# FIX: .env ফাইল না থাকলে এখন স্পষ্ট message দেখাবে, আর Docker/hosting-এর
# environment variable ঢাকা পড়বে না (override=False).
ENV_FILE = sys.argv[1] if len(sys.argv) > 1 else ".env"
if os.path.exists(ENV_FILE):
    load_dotenv(ENV_FILE, override=False)
else:
    print(f"[info] {ENV_FILE} not found in {os.getcwd()}, using system environment variables")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
DB_PATH = os.getenv("DB_PATH", "bot.db")
# MAIN/POST channel: public channel where posts (poster + info + Download button) are published.
# Every anime gets its OWN channel (files + quality buttons live there; the user joins it once).
POST_CHANNEL = os.getenv("POST_CHANNEL", "").strip()          # @mychannel or -100...
ANIME_LIST_CHANNEL = os.getenv("ANIME_LIST_CHANNEL", "").strip()  # Separate public channel for the auto-updating anime directory
_m = re.match(r"^https?://t\.me/([A-Za-z0-9_]+)/?$", ANIME_LIST_CHANNEL)
if _m:  # https://t.me/AniHoloList  ->  @AniHoloList
    ANIME_LIST_CHANNEL = "@" + _m.group(1)
# Optional: public link of the Anime List channel (needed only if ANIME_LIST_CHANNEL is a -100... ID)
ANIME_LIST_URL = os.getenv("ANIME_LIST_URL", "").strip()
# CATEGORY locks this bot to one type (e.g. "Sub" or "Dual") so it never asks.
# Leave empty for a bot that handles several types and asks Dub / Sub / Dual each time.
CATEGORY = os.getenv("CATEGORY", "").strip().lower()
# Files sent to users are deleted automatically after this many minutes (0 = never).
AUTO_DELETE_MINUTES = int(os.getenv("AUTO_DELETE_MINUTES", "30") or 0)
# Main channel gets ONE post per season (updated as episodes are added).
# Set POST_EACH_EPISODE=true to ALSO publish a separate main-channel post for every episode.
POST_EACH_EPISODE = os.getenv("POST_EACH_EPISODE", "false").strip().lower() in ("1", "true", "yes")
BACKUP_BUTTON_TEXT = os.getenv("BACKUP_BUTTON_TEXT", "♻️ Join Backup ♻️").strip()
# Search / latest commands are OFF by default: users just tap Download in the channel.
ENABLE_SEARCH = os.getenv("ENABLE_SEARCH", "false").strip().lower() in ("1", "true", "yes")


def main_channel_for(kind):
    """Main channel for a type: POST_CHANNEL_<KIND> if set, else POST_CHANNEL."""
    return os.getenv(f"POST_CHANNEL_{(kind or '').upper()}", "").strip() or POST_CHANNEL
# Optional fallback storage channel, used only for animes that have no channel of their own.
STORAGE_CHANNEL = os.getenv("STORAGE_CHANNEL", "").strip()    # -100...
if STORAGE_CHANNEL.lower() in ("none", "null", "false", "no", "-", "0"):
    STORAGE_CHANNEL = ""   # a placeholder typed into a form field means "not used"
# Optional global force-join, used only for animes without their own channel.
JOIN_CHANNEL = os.getenv("JOIN_CHANNEL", "").strip()
JOIN_URL = os.getenv("JOIN_URL", "").strip()
BACKUP_URL = os.getenv("BACKUP_URL", "").strip()              # link shown as 💾 Backup button

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in .env")
if not ADMIN_IDS:
    raise RuntimeError("ADMIN_IDS is missing in .env")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("anime-bot")

# Conversation states
(TITLE_EN, KIND, CHANNEL, TITLE_JP, SEASON, EPISODE, RATING, AUDIO, QUALITY,
 POSTER, FQUAL, FILE, AQID) = range(13)

HTML = ParseMode.HTML

# Works on old and new python-telegram-bot versions: no link preview in list posts.
try:
    from telegram import LinkPreviewOptions
    NO_PREVIEW = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
except ImportError:
    NO_PREVIEW = {"disable_web_page_preview": True}


def anime_list_url():
    """Link of the Anime List channel for the button under main-channel posts ('' if unknown)."""
    v = ANIME_LIST_URL or ANIME_LIST_CHANNEL
    if v.startswith("http"):
        return v
    if v.startswith("@"):
        return "https://t.me/" + v[1:]
    return ""


def chat_ref(x):
    """'@name' stays a string, '-100123' becomes int."""
    x = str(x).strip()
    return int(x) if x.lstrip("-").isdigit() else x


def now():
    return datetime.now(timezone.utc).isoformat()


# ───────────────────────── Database ─────────────────────────
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        joined_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS anime (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title_en TEXT NOT NULL,
        title_jp TEXT,
        season TEXT,
        episode TEXT,
        rating TEXT,
        audio TEXT,
        quality TEXT,
        poster_file_id TEXT,
        media_file_id TEXT NOT NULL,
        media_type TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    -- One row per quality (480p / 720p / 1080p ...) of an anime post
    CREATE TABLE IF NOT EXISTS anime_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        anime_id INTEGER NOT NULL,
        label TEXT NOT NULL,
        file_id TEXT NOT NULL,
        media_type TEXT NOT NULL,
        FOREIGN KEY(anime_id) REFERENCES anime(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS downloads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        anime_id INTEGER NOT NULL,
        label TEXT,
        at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """)
    conn.execute("""CREATE TABLE IF NOT EXISTS pending_deletes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        delete_at INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS season_posts (
        skey TEXT PRIMARY KEY,
        list_post_id INTEGER,
        main_post_id INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS anime_channels (
        title_key TEXT PRIMARY KEY, channel_id TEXT, channel_url TEXT)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(anime_files)")}
    if "storage_msg_id" not in cols:
        conn.execute("ALTER TABLE anime_files ADD COLUMN storage_msg_id INTEGER")
    if "storage_chat_id" not in cols:
        conn.execute("ALTER TABLE anime_files ADD COLUMN storage_chat_id TEXT")
    acols = {r[1] for r in conn.execute("PRAGMA table_info(anime)")}
    if "channel_id" not in acols:
        conn.execute("ALTER TABLE anime ADD COLUMN channel_id TEXT")
    if "channel_url" not in acols:
        conn.execute("ALTER TABLE anime ADD COLUMN channel_url TEXT")
    if "kind" not in acols:
        conn.execute("ALTER TABLE anime ADD COLUMN kind TEXT")
    if "channel_post_id" not in acols:
        conn.execute("ALTER TABLE anime ADD COLUMN channel_post_id INTEGER")
    # Migrate old single-file records into the new table
    conn.execute("""
        INSERT INTO anime_files(anime_id, label, file_id, media_type)
        SELECT a.id, COALESCE(NULLIF(a.quality, ''), 'Download'),
               a.media_file_id, a.media_type
        FROM anime a
        WHERE NOT EXISTS (SELECT 1 FROM anime_files f WHERE f.anime_id = a.id)
    """)
    conn.commit()
    conn.close()


def remember_user(user):
    conn = db()
    conn.execute("""
        INSERT INTO users(user_id, username, first_name, joined_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            first_name=excluded.first_name
    """, (user.id, user.username or "", user.first_name or "", now()))
    conn.commit()
    conn.close()


def is_admin(user_id):
    return user_id in ADMIN_IDS


def get_anime(anime_id):
    conn = db()
    row = conn.execute("SELECT * FROM anime WHERE id=?", (anime_id,)).fetchone()
    conn.close()
    return row


def get_files(anime_id):
    conn = db()
    rows = conn.execute(
        "SELECT * FROM anime_files WHERE anime_id=? ORDER BY id", (anime_id,)
    ).fetchall()
    conn.close()
    return rows


def ckey(title, kind):
    return f"{title.strip().lower()}|{kind or ''}"


def saved_channel(title, kind=None):
    conn = db()
    row = conn.execute("SELECT * FROM anime_channels WHERE title_key=?",
                       (ckey(title, kind),)).fetchone()
    conn.close()
    return row


def save_channel(title, kind, channel_id, channel_url):
    conn = db()
    conn.execute("""INSERT INTO anime_channels(title_key, channel_id, channel_url)
        VALUES (?,?,?) ON CONFLICT(title_key) DO UPDATE SET
        channel_id=excluded.channel_id, channel_url=excluded.channel_url""",
                 (ckey(title, kind), str(channel_id), channel_url))
    conn.commit()
    conn.close()


def get_file(file_row_id):
    conn = db()
    row = conn.execute("SELECT * FROM anime_files WHERE id=?", (file_row_id,)).fetchone()
    conn.close()
    return row


# ───────────────────────── Formatting / keyboards ─────────────────────────
def quality_labels(a):
    try:
        return ", ".join(f["label"] for f in get_files(a["id"]))
    except Exception:
        return ""


def clean_source(text):
    """Keep only the source part of what the admin typed (e.g. 'WEB-Rip').
    Resolutions such as 480p / 1080p / 4K are dropped, because the real list of
    available qualities is added automatically from the files."""
    parts = []
    for part in re.split(r"[,|/]", text or ""):
        part = re.sub(r"(?i)\b(\d{3,4}p|[48]k)\b", "", part)
        part = re.sub(r"[\[\]()]", " ", part)
        part = re.sub(r"\s{2,}", " ", part).strip(" -")
        if part:
            parts.append(part)
    return ", ".join(parts)


def quality_line(source_text, labels):
    pieces = []
    src = clean_source(source_text)
    if src:
        pieces.append(f"[{escape(src)}]")
    if labels:
        pieces.append(f"[{escape(labels)}]")
    return " ".join(pieces) or "[-]"


def format_post(a):
    q = quality_line(a["quality"], quality_labels(a))
    return (
        f"[🇺🇸] <i>{escape(a['title_en'])}</i>\n"
        f"[🇯🇵] <i>{escape(a['title_jp'] or '-')}</i>\n\n"
        f"» <i><u>Season</u> ~ {escape(a['season'] or '-')}</i>\n"
        f"» <i><u>Episode</u> ~ {escape(a['episode'] or '-')}</i>\n"
        f"» <i><u>Rating</u> ~ {escape(a['rating'] or '-')}</i>\n"
        f"» <i><u>Audio</u> ~ [{escape(a['audio'] or '-')}]</i>\n"
        f"» <i><u>Quality</u> ~ {q}</i>"
    )


def quality_markup(bot_username, anime_id):
    """Plain quality buttons (2 per row) + a wide Backup button, like a normal channel post."""
    rows, row = [], []
    for f in get_files(anime_id):
        row.append(InlineKeyboardButton(
            f["label"], url=f"https://t.me/{bot_username}?start=f{f['id']}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    if BACKUP_URL:
        rows.append([InlineKeyboardButton(BACKUP_BUTTON_TEXT, url=BACKUP_URL)])
    return InlineKeyboardMarkup(rows)


def download_keyboard(anime_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📥 Download", callback_data=f"dl:{anime_id}")],
    ])


def quality_keyboard(anime_id):
    files = get_files(anime_id)
    rows, row = [], []
    for f in files:
        row.append(InlineKeyboardButton(f"🎞 {f['label']}", callback_data=f"q:{f['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def join_keyboard(anime_id):
    a = get_anime(anime_id)
    url = (a and a["channel_url"]) or JOIN_URL or f"https://t.me/{JOIN_CHANNEL.lstrip('@')}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Join Channel", url=url)],
        [InlineKeyboardButton("✅ Joined — Continue", callback_data=f"dl:{anime_id}")],
    ])


def admin_keyboard():
    """Inline dashboard for the bot's real, implemented admin tools."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Anime", callback_data="admin:add"),
         InlineKeyboardButton("📚 Anime Library", callback_data="admin:list")],
        [InlineKeyboardButton("🎞 Add Quality", callback_data="admin:addquality"),
         InlineKeyboardButton("📊 Statistics", callback_data="admin:stats")],
        [InlineKeyboardButton("👤 Users", callback_data="admin:users"),
         InlineKeyboardButton("📢 Channels", callback_data="admin:channels")],
        [InlineKeyboardButton("🗄 Backup Database", callback_data="admin:backup"),
         InlineKeyboardButton("📣 Broadcast", callback_data="admin:broadcast")],
    ])


def broadcast_target_keyboard():
    """Choose whether a broadcast goes to users or configured Telegram channels."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👤 All Users", callback_data="admin:btarget:users")],
        [InlineKeyboardButton("📢 Main Channel", callback_data="admin:btarget:main")],
        [InlineKeyboardButton("📣 All Anime Channels", callback_data="admin:btarget:channels")],
        [InlineKeyboardButton("❌ Cancel", callback_data="admin:broadcast_cancel")],
    ])


# ───────────────────────── Channel gate ─────────────────────────
def gate_chat(a):
    """The channel the user must be in: the anime's own channel, else the global one."""
    return (a and a["channel_id"]) or JOIN_CHANNEL


async def check_membership(user_id, context, chat):
    """True if the user is in `chat` (or if there is no gate)."""
    if not chat:
        return True
    try:
        m = await context.bot.get_chat_member(chat_ref(chat), user_id)
        if m.status in ("member", "administrator", "creator"):
            return True
        if m.status == "restricted" and getattr(m, "is_member", False):
            return True
        return False
    except Exception as e:
        # Usually: bot is not an admin of the channel, or wrong JOIN_CHANNEL.
        log.error("Membership check failed (is the bot admin in %s?): %s", chat, e)
        return True  # don't lock everyone out because of a config problem


# ───────────────────────── User commands ─────────────────────────
async def send_anime(message, anime_id):
    a = get_anime(anime_id)
    if not a:
        await message.reply_text("❌ Not found.")
        return
    caption, kb = format_post(a), download_keyboard(anime_id)
    if a["poster_file_id"]:
        await message.reply_photo(photo=a["poster_file_id"], caption=caption,
                                  parse_mode=HTML, reply_markup=kb)
    else:
        await message.reply_text(caption, parse_mode=HTML, reply_markup=kb)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)

    # Deep links:  ?start=a12  (anime → quality menu)   ?start=f7  (one quality file)
    if context.args:
        arg = context.args[0]
        if arg[:1] == "a" and arg[1:].isdigit():
            await download_flow(update.effective_chat.id, update.effective_user, context,
                                int(arg[1:]))
            return
        if arg[:1] == "f" and arg[1:].isdigit():
            await file_flow(update.effective_chat.id, update.effective_user, context,
                            int(arg[1:]))
            return

    rows = []
    if POST_CHANNEL.startswith("@"):
        rows.append([InlineKeyboardButton("📢 Open Channel",
                                          url=f"https://t.me/{POST_CHANNEL.lstrip('@')}")])
    await update.message.reply_text(
        "👋 <b>Welcome!</b>\n\n"
        "Open a post in our channel and tap <b>📥 Download</b> — "
        "then pick your quality and the file will arrive here.",
        parse_mode=HTML,
        reply_markup=admin_reply_keyboard() if is_admin(update.effective_user.id) else (InlineKeyboardMarkup(rows) if rows else None),
    )


async def search_cmd(update, context):
    remember_user(update.effective_user)
    q = " ".join(context.args).strip()
    if not q:
        await update.message.reply_text("Usage: /search <anime title>")
        return

    conn = db()
    rows = conn.execute("""
        SELECT id, title_en, title_jp, season, episode
        FROM anime
        WHERE title_en LIKE ? OR title_jp LIKE ?
        ORDER BY id DESC LIMIT 20
    """, (f"%{q}%", f"%{q}%")).fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("❌ No result found.")
        return

    buttons = [[InlineKeyboardButton(
        f"{a['title_en']} — S{a['season'] or '-'} E{a['episode'] or '-'}"[:60],
        callback_data=f"view:{a['id']}")] for a in rows]
    await update.message.reply_text("🔎 <b>Search results</b>", parse_mode=HTML,
                                    reply_markup=InlineKeyboardMarkup(buttons))


async def latest_cmd(update, context):
    remember_user(update.effective_user)
    conn = db()
    rows = conn.execute("""
        SELECT id, title_en, season, episode
        FROM anime ORDER BY id DESC LIMIT 15
    """).fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("Library is empty.")
        return

    buttons = [[InlineKeyboardButton(
        f"{a['title_en']} — S{a['season'] or '-'} E{a['episode'] or '-'}"[:60],
        callback_data=f"view:{a['id']}")] for a in rows]
    await update.message.reply_text("🆕 <b>Latest</b>", parse_mode=HTML,
                                    reply_markup=InlineKeyboardMarkup(buttons))


# ───────────────────────── Download flow ─────────────────────────
async def on_view(update, context):
    q = update.callback_query
    await q.answer()
    await send_anime(q.message, int(q.data.split(":")[1]))


async def download_flow(chat_id, user, context, anime_id, q=None):
    """Download tapped / deep link opened → channel gate → quality menu."""
    remember_user(user)
    bot = context.bot

    a = get_anime(anime_id)
    if not a:
        if q: await q.answer("File not found.", show_alert=True)
        else: await bot.send_message(chat_id, "❌ Not found.")
        return

    if not await check_membership(user.id, context, gate_chat(a)):
        if q: await q.answer("Please join the channel first.", show_alert=True)
        await bot.send_message(
            chat_id,
            f"🔒 <b>Join the {escape(a['title_en'])} channel first</b>\n\n"
            "Join once, then press <b>Joined — Continue</b>. "
            "You won't need to join again.",
            parse_mode=HTML, reply_markup=join_keyboard(anime_id))
        return

    if q: await q.answer()
    files = get_files(anime_id)
    if not files:
        await bot.send_message(chat_id, "❌ No files available yet.")
        return

    if len(files) == 1:
        await deliver(context, chat_id, user.id, files[0])
        return

    await bot.send_message(
        chat_id,
        f"🎞 <b>{escape(a['title_en'])}</b> — S{escape(a['season'] or '-')} "
        f"E{escape(a['episode'] or '-')}\n\nSelect a quality:",
        parse_mode=HTML, reply_markup=quality_keyboard(anime_id))


async def file_flow(chat_id, user, context, file_row_id):
    """Quality button in the anime channel tapped → gate → file."""
    remember_user(user)
    f = get_file(file_row_id)
    if not f:
        await context.bot.send_message(chat_id, "❌ File not found.")
        return
    a = get_anime(f["anime_id"])
    if not await check_membership(user.id, context, gate_chat(a)):
        await context.bot.send_message(
            chat_id, f"🔒 <b>Join the {escape(a['title_en'])} channel first</b>",
            parse_mode=HTML, reply_markup=join_keyboard(a["id"]))
        return
    await deliver(context, chat_id, user.id, f)


async def on_download(update, context):
    q = update.callback_query
    await download_flow(q.message.chat_id, q.from_user, context,
                        int(q.data.split(":")[1]), q)


async def on_quality(update, context):
    """Quality tapped → send that file."""
    q = update.callback_query
    f = get_file(int(q.data.split(":")[1]))
    if not f:
        await q.answer("File not found.", show_alert=True)
        return

    # Re-check so the gate can't be skipped by reusing an old menu.
    if not await check_membership(q.from_user.id, context, gate_chat(get_anime(f["anime_id"]))):
        await q.answer("Please join the channel first.", show_alert=True)
        await context.bot.send_message(
            q.message.chat_id, "🔒 <b>Join the anime channel first</b>",
            parse_mode=HTML, reply_markup=join_keyboard(f["anime_id"]))
        return

    await q.answer("Sending…")
    await deliver(context, q.message.chat_id, q.from_user.id, f)


async def deliver(context, chat_id, user_id, f):
    a = get_anime(f["anime_id"])
    caption = (
        f"📥 <b>{escape(a['title_en'])}</b> — S{escape(a['season'] or '-')} "
        f"E{escape(a['episode'] or '-')}\n🎞 Quality: <b>{escape(f['label'])}</b>"
    )
    if AUTO_DELETE_MINUTES:
        caption += (
            f"\n\n⚠️ <b>This file will be deleted automatically in "
            f"{AUTO_DELETE_MINUTES} minutes.</b>\n"
            "Forward it to your Saved Messages or share it now before it's gone."
        )
    bot = context.bot
    try:
        src = f["storage_chat_id"] or STORAGE_CHANNEL
        if f["storage_msg_id"] and src:
            # Copy straight from the anime's channel (no "forwarded from" tag).
            sent = await bot.copy_message(chat_id=chat_id, from_chat_id=chat_ref(src),
                                          message_id=f["storage_msg_id"],
                                          caption=caption, parse_mode=HTML)
        elif f["media_type"] == "video":
            sent = await bot.send_video(chat_id, f["file_id"], caption=caption, parse_mode=HTML)
        else:
            sent = await bot.send_document(chat_id, f["file_id"], caption=caption, parse_mode=HTML)
    except Exception as e:
        log.exception("Send media failed: %s", e)
        await bot.send_message(chat_id, "❌ Could not send the file. Please try again later.")
        return

    conn = db()
    conn.execute("INSERT INTO downloads(user_id, anime_id, label, at) VALUES (?,?,?,?)",
                 (user_id, f["anime_id"], f["label"], now()))
    if AUTO_DELETE_MINUTES:
        conn.execute("INSERT INTO pending_deletes(chat_id, message_id, delete_at) VALUES (?,?,?)",
                     (chat_id, sent.message_id, int(time.time()) + AUTO_DELETE_MINUTES * 60))
    conn.commit()
    conn.close()


async def sweep_deletes(bot):
    """Delete every file whose time is up, then tell each user once."""
    conn = db()
    rows = conn.execute("SELECT * FROM pending_deletes WHERE delete_at <= ?",
                        (int(time.time()),)).fetchall()
    conn.close()
    if not rows:
        return
    chats = set()
    for r in rows:
        try:
            await bot.delete_message(r["chat_id"], r["message_id"])
            chats.add(r["chat_id"])
        except Exception as e:
            log.info("Could not delete %s/%s (maybe already deleted): %s",
                     r["chat_id"], r["message_id"], e)
    conn = db()
    conn.executemany("DELETE FROM pending_deletes WHERE id=?", [(r["id"],) for r in rows])
    conn.commit()
    conn.close()
    for chat_id in chats:
        try:
            await bot.send_message(
                chat_id,
                f"🗑 Your file was deleted after {AUTO_DELETE_MINUTES} minutes.\n"
                "Tap <b>📥 Download</b> on the channel post again if you need it.",
                parse_mode=HTML)
        except Exception:
            pass


async def delete_worker(app):
    while True:
        await asyncio.sleep(20)
        try:
            await sweep_deletes(app.bot)
        except Exception as e:
            log.warning("Auto-delete sweep failed: %s", e)


async def post_init(app):
    if AUTO_DELETE_MINUTES:
        app.bot_data["delete_worker"] = asyncio.create_task(delete_worker(app))


async def is_main_channel(context, ref, kind=None):
    """True if `ref` is one of the public MAIN channels (files must never go there)."""
    if not ref:
        return False
    try:
        target = (await context.bot.get_chat(chat_ref(ref))).id
    except Exception:
        return False
    refs = {POST_CHANNEL, main_channel_for(kind), main_channel_for("dub"),
            main_channel_for("sub"), main_channel_for("dual")}
    for m in refs:
        if not m:
            continue
        try:
            if (await context.bot.get_chat(chat_ref(m))).id == target:
                return True
        except Exception:
            continue
    return False


# ───────────────────────── Season posts ─────────────────────────
def ep_num(ep):
    m = re.findall(r"\d+", ep or "")
    return int(m[0]) if m else 0


def skey(a):
    return f"{a['title_en'].strip().lower()}|{a['kind'] or ''}|{a['season'] or ''}"


def season_episodes(a):
    conn = db()
    rows = conn.execute(
        """SELECT * FROM anime WHERE lower(title_en)=lower(?)
           AND COALESCE(kind,'')=COALESCE(?,'') AND COALESCE(season,'')=COALESCE(?,'')""",
        (a["title_en"], a["kind"], a["season"])).fetchall()
    conn.close()
    return sorted(rows, key=lambda r: (ep_num(r["episode"]), r["id"]))


def get_sp(key):
    conn = db()
    row = conn.execute("SELECT * FROM season_posts WHERE skey=?", (key,)).fetchone()
    conn.close()
    return row


def set_sp(key, **cols):
    conn = db()
    conn.execute("INSERT OR IGNORE INTO season_posts(skey) VALUES (?)", (key,))
    for k, v in cols.items():
        conn.execute(f"UPDATE season_posts SET {k}=? WHERE skey=?", (v, key))
    conn.commit()
    conn.close()


async def refresh_season_list(context, a):
    """Keep one stylish Anime List post updated in the separate list channel."""
    if not ANIME_LIST_CHANNEL:
        return

    conn = db()
    rows = conn.execute("SELECT * FROM anime ORDER BY id ASC").fetchall()
    conn.close()

    # One entry per anime + type + season, not one entry per episode.
    grouped = {}
    for row in rows:
        key = skey(row)
        if key not in grouped:
            grouped[key] = row

    entries = []
    chat_cache = {}
    for key, row in grouped.items():
        season_post = get_sp(key)
        if not season_post or not season_post["main_post_id"]:
            continue
        main = main_channel_for(row["kind"])
        if not main:
            continue
        try:
            if main not in chat_cache:
                chat_cache[main] = await context.bot.get_chat(chat_ref(main))
            chat = chat_cache[main]
            if chat.username:
                post_url = f"https://t.me/{chat.username}/{season_post['main_post_id']}"
            else:
                # Private channel message links work only for members with access.
                internal_id = str(chat.id)
                if internal_id.startswith("-100"):
                    post_url = f"https://t.me/c/{internal_id[4:]}/{season_post['main_post_id']}"
                else:
                    continue
        except Exception as exc:
            log.warning("Could not build main post link for %s: %s", row["title_en"], exc)
            continue
        eps = season_episodes(row)
        nums = [ep_num(e["episode"]) for e in eps if ep_num(e["episode"])]
        ep_summary = f"EP {min(nums):02d}\u2013{max(nums):02d}" if nums else f"{len(eps)} ep"
        sn = str(row["season"] or "?")
        entries.append({
            "title": row["title_en"],
            "season": f"S{sn}" if sn[:1].isdigit() else sn,
            "kind": (row["kind"] or "Anime").upper(),
            "ep_summary": ep_summary, "url": post_url, "sort_id": row["id"],
        })

    entries.sort(key=lambda item: item["sort_id"], reverse=True)
    shown = entries[:96]   # Telegram allows max 100 buttons per message

    lines = [
        "\u2726 <b>ANIHOLO  \u2022  ANIME LIBRARY</b> \u2726",
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501",
        f"\U0001F4DA <b>{len(entries)}</b> anime season(s) available",
        "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501",
    ]
    if not shown:
        lines.append("\u2728 New anime will appear here automatically.")
    # Full names (clickable) in the text; stop before Telegram's 4096-character limit.
    used = sum(len(x) + 1 for x in lines) + 200
    listed = 0
    for i, item in enumerate(shown, 1):
        plain = f"{i}. {item['title']} \u00b7 {item['season']} \u00b7 {item['kind']} \u00b7 {item['ep_summary']}"
        if used + len(plain) + 1 > 3900:
            break
        lines.append(
            f"{i}. <a href=\"{escape(item['url'], quote=True)}\">{escape(item['title'])}</a> "
            f"\u00b7 {escape(item['season'])} \u00b7 {escape(item['kind'])} \u00b7 {item['ep_summary']}")
        used += len(plain) + 1
        listed += 1
    if shown and listed < len(shown):
        lines.append(f"\n\u2139\ufe0f Showing {listed} of {len(shown)} names here \u2014 every season is in the buttons below.")
    if len(entries) > 96:
        lines.append(f"\u2139\ufe0f Latest 96 of {len(entries)} seasons shown. Older ones are in the Main Channel.")
    if shown:
        lines.append("\n\U0001F50E <i>Tap a name or a button to open its Season Post.</i>")
    text_body = "\n".join(lines)

    # One button per row, so the title has the full width of the screen.
    buttons = []
    for item in shown:
        label = f"\U0001F3AC {item['title']} \u00b7 {item['season']}"
        if len(label) > 64:
            label = label[:61] + "\u2026"
        buttons.append([InlineKeyboardButton(label, url=item["url"])])
    keyboard = InlineKeyboardMarkup(buttons) if buttons else None

    conn = db()
    saved = conn.execute("SELECT value FROM settings WHERE key='anime_list_post_id'").fetchone()
    conn.close()
    list_post_id = int(saved["value"]) if saved and saved["value"] else None
    target = chat_ref(ANIME_LIST_CHANNEL)
    try:
        if list_post_id:
            try:
                await context.bot.edit_message_text(
                    text_body, chat_id=target, message_id=list_post_id,
                    parse_mode=HTML, reply_markup=keyboard, **NO_PREVIEW)
                return   # edited in place: no new post, no new pin
            except Exception as exc:
                err = str(exc).lower()
                if "not modified" in err:
                    return
                gone = any(k in err for k in ("message to edit not found", "message can't be edited",
                                              "message_id_invalid", "message not found"))
                if not gone:
                    # Temporary/other problem: keep the existing post, never create duplicates.
                    log.warning("Anime List edit failed (old post kept): %s", exc)
                    return
                log.info("Anime List post was deleted; creating a new one: %s", exc)
        msg = await context.bot.send_message(
            chat_id=target, text=text_body, parse_mode=HTML,
            reply_markup=keyboard, **NO_PREVIEW)
        conn = db()
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('anime_list_post_id', ?)",
                     (str(msg.message_id),))
        conn.commit()
        conn.close()
        # Pin only a brand-new post (once). Edits never pin again.
        try:
            await context.bot.pin_chat_message(target, msg.message_id, disable_notification=True)
        except Exception as exc:
            log.info("Could not pin Anime List post (check bot admin rights): %s", exc)
    except Exception as exc:
        log.exception("Anime List channel update failed: %s", exc)


def season_caption(a, eps):
    nums = [ep_num(e["episode"]) for e in eps if ep_num(e["episode"])]
    rng = f"{min(nums)}–{max(nums)}" if nums else "-"
    q = quality_line(a["quality"], quality_labels(eps[-1]) if eps else "")
    return (
        f"[🇺🇸] <i>{escape(a['title_en'])}</i>\n"
        f"[🇯🇵] <i>{escape(a['title_jp'] or '-')}</i>\n\n"
        f"» <i><u>Season</u> ~ {escape(a['season'] or '-')}</i>\n"
        f"» <i><u>Episodes</u> ~ {rng} ({len(eps)} available)</i>\n"
        f"» <i><u>Rating</u> ~ {escape(a['rating'] or '-')}</i>\n"
        f"» <i><u>Audio</u> ~ [{escape(a['audio'] or '-')}]</i>\n"
        f"» <i><u>Quality</u> ~ {q}</i>"
    )


async def post_season(context, anime_id, create=True, refresh_list=True):
    """Main channel: ONE post for the whole season (created or updated).
    Returns a short status text for the admin."""
    a = get_anime(anime_id)
    if not a:
        return "❌ Anime not found."
    main = main_channel_for(a["kind"])
    if not main:
        return "⚠️ No main channel set (POST_CHANNEL)."
    eps = season_episodes(a)
    if not eps:
        return "❌ No episodes found for this season."
    key = skey(a)
    sp = get_sp(key)

    # Download opens the latest episode post in the anime channel
    # (public channel: that exact post; private channel: its invite link).
    last = eps[-1]
    me = await context.bot.get_me()
    url = f"https://t.me/{me.username}?start=a{last['id']}"
    curl = last["channel_url"] or ""
    if last["channel_id"] and curl:
        if last["channel_post_id"] and "+" not in curl and "joinchat" not in curl:
            url = f"{curl.rstrip('/')}/{last['channel_post_id']}"
        else:
            url = curl
    buttons = [[InlineKeyboardButton("📥 Download", url=url)]]
    if anime_list_url():
        buttons.append([InlineKeyboardButton("📚 Anime List", url=anime_list_url())])
    if BACKUP_URL:
        buttons.append([InlineKeyboardButton(BACKUP_BUTTON_TEXT, url=BACKUP_URL)])
    kb = InlineKeyboardMarkup(buttons)
    caption = season_caption(a, eps)
    poster = next((e["poster_file_id"] for e in eps if e["poster_file_id"]), None)

    if sp and sp["main_post_id"]:
        try:
            if poster:
                await context.bot.edit_message_caption(chat_ref(main), sp["main_post_id"],
                                                        caption=caption, parse_mode=HTML,
                                                        reply_markup=kb)
            else:
                await context.bot.edit_message_text(caption, chat_ref(main), sp["main_post_id"],
                                                    parse_mode=HTML, reply_markup=kb)
            if refresh_list:
                await refresh_season_list(context, a)
            return "✅ Full-season post updated in the main channel."
        except Exception as e:
            if "not modified" in str(e).lower():
                if refresh_list:
                    await refresh_season_list(context, a)
                return "✅ Full-season post is already up to date."
            log.info("Season post edit failed: %s", e)
    if not create:
        return ""
    if poster:
        msg = await context.bot.send_photo(chat_ref(main), poster, caption=caption,
                                           parse_mode=HTML, reply_markup=kb)
    else:
        msg = await context.bot.send_message(chat_ref(main), caption, parse_mode=HTML,
                                             reply_markup=kb)
    set_sp(key, main_post_id=msg.message_id)
    if refresh_list:
        await refresh_season_list(context, a)
    return "✅ Full-season post published in the main channel."


async def on_post_season(update, context):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer("Posting…")
    try:
        text = await post_season(context, int(q.data.split(":")[1]))
    except Exception as e:
        log.exception("Season post failed: %s", e)
        text = f"❌ Could not post the season: {escape(str(e))}"
    await q.message.reply_text(text, parse_mode=HTML)


async def forgetchannel_cmd(update, context):
    """/forgetchannel <English title>  → forget the saved channel of that anime (all types)."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    title = " ".join(context.args).strip().lower()
    if not title:
        await update.message.reply_text("Usage: /forgetchannel <English title>")
        return
    conn = db()
    n = conn.execute("DELETE FROM anime_channels WHERE title_key LIKE ?", (title + "|%",)).rowcount
    conn.commit()
    conn.close()
    await update.message.reply_text(f"✅ Forgot {n} saved channel(s). Next Add Anime will ask again.")


async def deleteanime_cmd(update, context):
    """/deleteanime <id>  → remove a wrong entry from the bot's database (channels are not touched)."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /deleteanime <ID>  (IDs are in Admin → Library)")
        return
    i = int(context.args[0])
    conn = db()
    conn.execute("DELETE FROM anime_files WHERE anime_id=?", (i,))
    n = conn.execute("DELETE FROM anime WHERE id=?", (i,)).rowcount
    conn.commit()
    conn.close()
    await update.message.reply_text("✅ Deleted from the database." if n else "❌ ID not found.\n"
                                    "Remember to delete its posts in the channels yourself.")


async def fixpost_cmd(update, context):
    """/fixpost <ID> → rebuild the caption and buttons of an existing episode post
    (and refresh the season post). Use it after updating the bot to apply new formatting."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /fixpost <ID>  (IDs are in Admin → Library)")
        return
    i = int(context.args[0])
    a = get_anime(i)
    if not a:
        await update.message.reply_text("❌ ID not found.")
        return
    ok = await refresh_quality_post(context, i)
    note = "✅ Episode post refreshed." if ok else "ℹ️ Episode post could not be refreshed (old entry or bot not admin)."
    try:
        status = await post_season(context, i, create=False)
        if status:
            note += "\n" + status
    except Exception as e:
        log.warning("fixpost season refresh failed: %s", e)
    await update.message.reply_text(note)


async def refreshall_cmd(update, context):
    """/refreshall -> re-edit EVERY season post in the main channel (adds the Anime List button)
    and rebuild the Anime List post once."""
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    conn = db()
    rows = conn.execute("SELECT * FROM anime ORDER BY id ASC").fetchall()
    conn.close()
    latest = {}
    for r in rows:
        latest[skey(r)] = r["id"]
    todo = [(k, i) for k, i in latest.items() if (get_sp(k) or {"main_post_id": None})["main_post_id"]]
    await update.message.reply_text(f"🔄 Updating {len(todo)} season post(s)… please wait.")
    ok = bad = 0
    for key, aid in todo:
        try:
            await post_season(context, aid, create=False, refresh_list=False)
            ok += 1
        except Exception as e:
            bad += 1
            log.warning("refreshall: season %s failed: %s", key, e)
        await asyncio.sleep(1.5)   # stay under Telegram's flood limits
    try:
        await refresh_season_list(context, None)
    except Exception as e:
        log.warning("refreshall: list refresh failed: %s", e)
    await update.message.reply_text(f"✅ Done. Season posts processed: {ok}, failed: {bad}.\n"
                                    "📚 Anime List updated.")


async def postseason_cmd(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /postseason <ID of any episode of that season>\n"
                                        "(IDs are shown in Admin → Library)")
        return
    try:
        text = await post_season(context, int(context.args[0]))
    except Exception as e:
        text = f"❌ {escape(str(e))}"
    await update.message.reply_text(text, parse_mode=HTML)


# ───────────────────────── Backup / restore ─────────────────────────
async def send_backup(context, chat_id, note="🗄 Database backup"):
    """Send a consistent copy of the database file to `chat_id` (an admin)."""
    tmp = os.path.join(tempfile.gettempdir(), os.path.basename(DB_PATH) + ".bak")
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(tmp)
    src.backup(dst)
    dst.close()
    src.close()
    with open(tmp, "rb") as fh:
        await context.bot.send_document(
            chat_id, fh, filename=os.path.basename(DB_PATH),
            caption=f"{note}\nTo restore: send this file back with the caption /restore")
    os.remove(tmp)


async def backup_cmd(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    await send_backup(context, update.effective_user.id)


async def restore_cmd(update, context):
    """Admin sends a backup .db file with caption /restore."""
    if not is_admin(update.effective_user.id):
        return
    tmp = os.path.join(tempfile.gettempdir(), "restore.db")
    try:
        tg_file = await update.message.document.get_file()
        await tg_file.download_to_drive(tmp)
        check = sqlite3.connect(tmp)
        tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check.close()
        if "anime" not in tables:
            raise ValueError("this is not a backup of this bot")
        shutil.copyfile(tmp, DB_PATH)
        init_db()  # apply any newer migrations
        await update.message.reply_text("✅ Database restored.")
    except Exception as e:
        log.exception("Restore failed: %s", e)
        await update.message.reply_text(f"❌ Restore failed: {escape(str(e))}", parse_mode=HTML)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


async def broadcast_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Capture any broadcast message (text, photo, video, document, audio, etc.) as a copyable draft."""
    user, message = update.effective_user, update.effective_message
    if not user or not message or not is_admin(user.id):
        return
    if not context.user_data.get("awaiting_broadcast"):
        return
    if message.text and message.text.strip() in ("/cancelbroadcast", "/cancel"):
        return

    # Store source message identifiers so Telegram can copy the original message,
    # preserving media, caption, formatting, and supported message types.
    context.user_data["broadcast_draft"] = {
        "chat_id": message.chat_id,
        "message_id": message.message_id,
    }
    context.user_data["awaiting_broadcast"] = False
    target = context.user_data.get("broadcast_target", "users")
    target_names = {
        "users": "সব registered user",
        "main": "Main Channel",
        "channels": "Main Channel ও সব saved Anime Channel",
    }
    target_name = target_names.get(target, "সব registered user")

    # Show a real copy of the submitted message in the admin chat as the preview.
    try:
        await context.bot.copy_message(
            chat_id=user.id,
            from_chat_id=message.chat_id,
            message_id=message.message_id,
        )
    except Exception as e:
        context.user_data.pop("broadcast_draft", None)
        context.user_data["awaiting_broadcast"] = True
        await message.reply_text(
            "❌ এই message-এর preview তৈরি করা যায়নি। অন্য message/photo দিয়ে আবার চেষ্টা করো.\n"
            f"কারণ: {escape(str(e))}", parse_mode=HTML)
        return

    await context.bot.send_message(
        chat_id=user.id,
        text=("📣 <b>Broadcast Preview</b>\n\n"
              f"Target: <b>{escape(target_name)}</b>\n"
              "উপরে তোমার পাঠানো message-এর preview দেখো। ঠিক থাকলে Confirm & Send চাপো."),
        parse_mode=HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Confirm & Send", callback_data="admin:broadcast_confirm"),
             InlineKeyboardButton("❌ Cancel", callback_data="admin:broadcast_cancel")]
        ]),
    )


# ───────────────────────── Admin reply panel ─────────────────────────
ADMIN_MENU_BUTTONS = {
    "➕ Add Anime", "📚 Library", "🎞 Add Quality",
    "📊 Stats", "👤 Users", "📢 Channels",
    "🗄 Backup", "📣 Broadcast", "🧰 More Tools",
}


def admin_reply_keyboard():
    """Persistent 3x3 keyboard containing real features already supported by this bot."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("➕ Add Anime"), KeyboardButton("📚 Library"), KeyboardButton("🎞 Add Quality")],
            [KeyboardButton("📊 Stats"), KeyboardButton("👤 Users"), KeyboardButton("📢 Channels")],
            [KeyboardButton("🗄 Backup"), KeyboardButton("📣 Broadcast"), KeyboardButton("🧰 More Tools")],
        ], resize_keyboard=True, is_persistent=True
    )


async def add_entry_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start the existing Add Anime conversation from a reply-keyboard button."""
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ এই মেনুটি শুধু Admin ব্যবহার করতে পারবেন।")
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["files"] = []
    await update.effective_message.reply_text("Send the <b>English title</b>.", parse_mode=HTML)
    return TITLE_EN


async def add_quality_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start the existing Add Quality conversation from the reply keyboard."""
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ এই মেনুটি শুধু Admin ব্যবহার করতে পারবেন।")
        return ConversationHandler.END
    await update.effective_message.reply_text(
        "Send the <b>Anime ID</b> of the episode (see 📚 Library).", parse_mode=HTML)
    return AQID


async def admin_menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route persistent admin keyboard buttons to existing bot features."""
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not message.text:
        return
    choice = message.text.strip()
    if choice not in ADMIN_MENU_BUTTONS:
        return
    if not is_admin(user.id):
        await message.reply_text("⛔ এই মেনুটি শুধু Admin ব্যবহার করতে পারবেন।")
        return

    # These two are ConversationHandler entry points; it owns their next messages.
    if choice in ("➕ Add Anime", "🎞 Add Quality"):
        return

    if choice == "📚 Library":
        conn = db()
        rows = conn.execute("""
            SELECT a.id, a.title_en, a.season, a.episode,
                   (SELECT GROUP_CONCAT(label, ', ') FROM anime_files WHERE anime_id=a.id) AS quals
            FROM anime a ORDER BY a.id DESC LIMIT 30
        """).fetchall()
        conn.close()
        if not rows:
            await message.reply_text("📚 Library খালি আছে। Add Anime দিয়ে শুরু করো।", reply_markup=admin_reply_keyboard())
            return
        lines = [f"<code>{r['id']}</code> — {escape(r['title_en'])} | S{escape(r['season'] or '-')} E{escape(r['episode'] or '-')} | {escape(r['quals'] or '-')}" for r in rows]
        await message.reply_text("📚 <b>Anime Library</b>\n\n" + "\n".join(lines), parse_mode=HTML, reply_markup=admin_reply_keyboard())

    elif choice in ("📊 Stats", "👤 Users"):
        conn = db()
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        anime = conn.execute("SELECT COUNT(*) FROM anime").fetchone()[0]
        downloads = conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
        recent = conn.execute("SELECT user_id, username, first_name FROM users ORDER BY joined_at DESC LIMIT 15").fetchall() if choice == "👤 Users" else []
        conn.close()
        if choice == "📊 Stats":
            body = f"📊 <b>Bot Statistics</b>\n\n👤 Users: {users}\n🎬 Anime/Episode records: {anime}\n📥 Downloads: {downloads}"
        else:
            lines = [f"• {escape(r['first_name'] or 'Unknown')} — <code>{r['user_id']}</code>" + (f" (@{escape(r['username'])})" if r['username'] else "") for r in recent]
            body = f"👤 <b>User Management</b>\nTotal registered users: <b>{users}</b>\n\n" + ("\n".join(lines) if lines else "এখনো কোনো user নেই।")
        await message.reply_text(body, parse_mode=HTML, reply_markup=admin_reply_keyboard())

    elif choice == "📢 Channels":
        conn = db()
        rows = conn.execute("SELECT title_key, channel_id, channel_url FROM anime_channels ORDER BY title_key LIMIT 30").fetchall()
        conn.close()
        lines = [f"• <b>{escape(r['title_key'])}</b> — <code>{escape(r['channel_id'] or '-')}</code>" for r in rows]
        body = (f"📢 <b>Channel Settings</b>\n\nMain: <code>{escape(POST_CHANNEL or 'not configured')}</code>\nJoin: <code>{escape(JOIN_CHANNEL or 'not configured')}</code>\nStorage: <code>{escape(STORAGE_CHANNEL or 'not configured')}</code>\n\n<b>Saved anime channels</b>\n" + ("\n".join(lines) if lines else "কোনো saved anime channel নেই।") + "\n\nChannel configuration .env ফাইলে থাকে।")
        await message.reply_text(body, parse_mode=HTML, reply_markup=admin_reply_keyboard())

    elif choice == "🗄 Backup":
        try:
            await send_backup(context, user.id, "🗄 Admin Panel database backup")
            await message.reply_text("✅ Database backup তোমার private chat-এ পাঠানো হয়েছে।", reply_markup=admin_reply_keyboard())
        except Exception as e:
            log.exception("Manual backup failed")
            await message.reply_text("❌ Backup failed: " + escape(str(e)), parse_mode=HTML, reply_markup=admin_reply_keyboard())

    elif choice == "📣 Broadcast":
        context.user_data.pop("awaiting_broadcast", None)
        context.user_data.pop("broadcast_draft", None)
        context.user_data.pop("broadcast_target", None)
        await message.reply_text(
            "📣 <b>Broadcast Target নির্বাচন করো</b>\n\n"
            "👤 All Users — bot-এর registered users-দের private message\n"
            "📢 Main Channel — POST_CHANNEL-এ পোস্ট\n"
            "📣 All Anime Channels — main channel ও database-এ saved anime channels-এ পোস্ট\n\n"
            "Channel-এ পোস্ট করার জন্য bot-কে ওই channel-এর admin হতে হবে এবং post permission থাকতে হবে.",
            parse_mode=HTML, reply_markup=broadcast_target_keyboard())

    elif choice == "🧰 More Tools":
        body = (
            "🧰 <b>More Anime Tools</b>\n\n"
            "• Next Episode: Library থেকে episode খুলে Next Episode ব্যবহার করো।\n"
            "• Season post publish/update: <code>/postseason ID</code>\n"
            "• সব Season post + Anime List একসাথে update: <code>/refreshall</code>\n"
            "• Episode ও season post refresh: <code>/fixpost ID</code>\n"
            "• Anime database থেকে delete: <code>/deleteanime ID</code>\n"
            "• Saved channel ভুলে যেতে: <code>/forgetchannel Anime Title</code>\n"
            "• Database restore: backup .db file-টি <code>/restore</code> caption দিয়ে পাঠাও।\n"
            "• Add Quality-এর জন্য 🎞 Add Quality চাপো; নতুন quality যোগ করতে episode ID দাও।"
        )
        await message.reply_text(body, parse_mode=HTML, reply_markup=admin_reply_keyboard())


# ───────────────────────── Admin ─────────────────────────
async def cancel_admin_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    context.user_data.pop("awaiting_broadcast", None)
    context.user_data.pop("broadcast_draft", None)
    await update.effective_message.reply_text("❌ চলমান admin action বাতিল করা হয়েছে।", reply_markup=admin_reply_keyboard())


async def admin_cmd(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    await update.message.reply_text(
        "🛠 <b>Anime Bot Admin Panel</b>\n\n"
        "নিচের ৯টি বাটন তোমার bot.py-তে থাকা বাস্তব ফিচারগুলোর সঙ্গে যুক্ত।\n"
        "Anime upload, Next Episode, Quality, Season Post, Download, Backup ও Restore workflow রাখা হয়েছে।",
        parse_mode=HTML, reply_markup=admin_reply_keyboard())
    await update.message.reply_text(
        "🎌 <b>Advanced Management</b> — একই ফিচারের inline shortcut:",
        parse_mode=HTML, reply_markup=admin_keyboard())


async def on_broadcast_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return
    target = q.data.rsplit(":", 1)[-1]
    if target not in ("users", "main", "channels"):
        return
    if target == "main" and not POST_CHANNEL:
        await q.message.reply_text("❌ POST_CHANNEL .env-এ সেট করা নেই। আগে Main Channel configure করো.", reply_markup=admin_reply_keyboard())
        return
    if target == "channels":
        conn = db()
        count = conn.execute("SELECT COUNT(DISTINCT channel_id) FROM anime_channels WHERE channel_id IS NOT NULL AND TRIM(channel_id) != ''").fetchone()[0]
        conn.close()
        if not POST_CHANNEL and not count and not any(main_channel_for(k) for k in ("dub", "sub", "dual")):
            await q.message.reply_text("❌ কোনো channel configure করা নেই। আগে .env বা Anime Channel settings configure করো.", reply_markup=admin_reply_keyboard())
            return
    context.user_data["broadcast_target"] = target
    context.user_data["awaiting_broadcast"] = True
    context.user_data.pop("broadcast_draft", None)
    target_name = {"users": "All Users", "main": "Main Channel", "channels": "All Anime Channels"}[target]
    await q.message.reply_text(
        f"📣 <b>{target_name} Broadcast</b>\nএখন যে text পাঠাতে চাও সেটি পাঠাও।\nপাঠানোর আগে preview ও confirmation দেখাবে.\n/cancelbroadcast দিয়ে বাতিল করতে পারবে.",
        parse_mode=HTML, reply_markup=admin_reply_keyboard())


async def on_admin(update, context):
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return

    action = q.data.split(":")[1]

    if action == "users":
        conn = db()
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        recent = conn.execute("SELECT user_id, username, first_name, joined_at FROM users ORDER BY joined_at DESC LIMIT 20").fetchall()
        conn.close()
        lines = [f"• {escape(r['first_name'] or 'Unknown')} — <code>{r['user_id']}</code>" +
                 (f" (@{escape(r['username'])})" if r['username'] else "") for r in recent]
        await q.message.reply_text(
            f"👤 <b>User Management</b>\nTotal registered: <b>{total}</b>\n\n" +
            ("\n".join(lines) if lines else "এখনো কোনো user নেই।"),
            parse_mode=HTML, reply_markup=admin_keyboard())

    elif action == "channels":
        conn = db()
        rows = conn.execute("SELECT title_key, channel_id, channel_url FROM anime_channels ORDER BY title_key LIMIT 40").fetchall()
        conn.close()
        configured = [f"• <b>{escape(r['title_key'])}</b>\n  ID: <code>{escape(r['channel_id'] or '-')}</code>\n  URL: {escape(r['channel_url'] or '-')}" for r in rows]
        await q.message.reply_text(
            "📢 <b>Channel Management</b>\n\n"
            f"Main channel: <code>{escape(POST_CHANNEL or 'not configured')}</code>\n"
            f"Join channel: <code>{escape(JOIN_CHANNEL or 'not configured')}</code>\n"
            f"Storage channel: <code>{escape(STORAGE_CHANNEL or 'not configured')}</code>\n\n"
            "<b>Saved anime channels</b>\n" + ("\n".join(configured) if configured else "কোনো saved anime channel নেই।") +
            "\n\nChannel settings .env-এ থাকে; পরিবর্তনের আগে bot বন্ধ করে .env আপডেট করো।",
            parse_mode=HTML, reply_markup=admin_keyboard())

    elif action == "backup":
        try:
            await send_backup(context, q.from_user.id, "🗄 Admin Panel database backup")
            await q.message.reply_text("✅ Database backup তোমার private chat-এ পাঠানো হয়েছে.", reply_markup=admin_keyboard())
        except Exception as e:
            log.exception("Manual backup failed")
            await q.message.reply_text("❌ Backup failed: " + escape(str(e)), parse_mode=HTML, reply_markup=admin_keyboard())

    elif action == "broadcast":
        context.user_data.pop("awaiting_broadcast", None)
        context.user_data.pop("broadcast_draft", None)
        context.user_data.pop("broadcast_target", None)
        await q.message.reply_text(
            "📣 <b>Broadcast Target নির্বাচন করো</b>\n\n"
            "👤 All Users — registered users-দের private message\n"
            "📢 Main Channel — POST_CHANNEL-এ পোস্ট\n"
            "📣 All Anime Channels — main channel ও saved anime channels-এ পোস্ট\n\n"
            "Channel-এ পোস্ট করতে bot-কে admin ও post permission দিতে হবে.",
            parse_mode=HTML, reply_markup=broadcast_target_keyboard())

    elif action == "broadcast_cancel":
        context.user_data.pop("awaiting_broadcast", None)
        context.user_data.pop("broadcast_draft", None)
        context.user_data.pop("broadcast_target", None)
        await q.edit_message_text("❌ Broadcast বাতিল করা হয়েছে.")

    elif action == "broadcast_confirm":
        draft = context.user_data.pop("broadcast_draft", None)
        target = context.user_data.pop("broadcast_target", "users")
        context.user_data.pop("awaiting_broadcast", None)
        if not isinstance(draft, dict) or "chat_id" not in draft or "message_id" not in draft:
            await q.edit_message_text("❌ কোনো broadcast draft পাওয়া যায়নি। আবার /admin থেকে শুরু করো.")
            return

        source_chat_id = draft["chat_id"]
        source_message_id = draft["message_id"]
        await q.edit_message_text("📣 Broadcast পাঠানো হচ্ছে…")
        sent = failed = 0
        if target == "users":
            conn = db()
            recipients = [row["user_id"] for row in conn.execute("SELECT user_id FROM users").fetchall()]
            conn.close()
            for recipient in recipients:
                try:
                    await context.bot.copy_message(chat_id=recipient, from_chat_id=source_chat_id, message_id=source_message_id)
                    sent += 1
                except Exception as e:
                    failed += 1
                    log.info("User broadcast delivery failed for %s: %s", recipient, e)
                if (sent + failed) % 20 == 0:
                    await asyncio.sleep(1)
            target_label = "users"
        else:
            recipients = []
            if target == "main":
                if POST_CHANNEL:
                    recipients = [POST_CHANNEL]
            else:
                if POST_CHANNEL:
                    recipients.append(POST_CHANNEL)
                conn = db()
                channel_rows = conn.execute(
                    "SELECT channel_id FROM anime_channels WHERE channel_id IS NOT NULL AND TRIM(channel_id) != ''"
                ).fetchall()
                conn.close()
                recipients.extend(row["channel_id"] for row in channel_rows)
                # Also include category-specific main channels when configured.
                for kind in ("dub", "sub", "dual"):
                    ch = main_channel_for(kind)
                    if ch:
                        recipients.append(ch)
                recipients = list(dict.fromkeys(str(x).strip() for x in recipients if str(x).strip()))

            if not recipients:
                await context.bot.send_message(
                    chat_id=q.from_user.id,
                    text="❌ কোনো channel configured নেই। .env-এ POST_CHANNEL সেট করো, অথবা Anime Channel save করো.",
                    reply_markup=admin_reply_keyboard())
                return
            for recipient in recipients:
                try:
                    await context.bot.copy_message(chat_id=chat_ref(recipient), from_chat_id=source_chat_id, message_id=source_message_id)
                    sent += 1
                except Exception as e:
                    failed += 1
                    log.warning("Channel broadcast failed for %s: %s", recipient, e)
                await asyncio.sleep(0.1)
            target_label = "channels"

        await context.bot.send_message(
            chat_id=q.from_user.id,
            text=f"✅ Broadcast শেষ।\n🎯 Target: {target_label}\n📨 Sent: {sent}\n⚠️ Failed: {failed}",
            reply_markup=admin_reply_keyboard())

    elif action == "list":
        conn = db()
        rows = conn.execute("""
            SELECT a.id, a.title_en, a.season, a.episode,
                   (SELECT GROUP_CONCAT(label, ', ') FROM anime_files WHERE anime_id=a.id) AS quals
            FROM anime a ORDER BY a.id DESC LIMIT 30
        """).fetchall()
        conn.close()
        if not rows:
            await q.message.reply_text("Library is empty.")
            return
        text = "\n".join(
            f"<code>{a['id']}</code> — {escape(a['title_en'])} | "
            f"S{escape(a['season'] or '-')} E{escape(a['episode'] or '-')} | "
            f"{escape(a['quals'] or '-')}"
            for a in rows
        )
        await q.message.reply_text("📚 <b>Library</b>\n\n" + text, parse_mode=HTML)

    elif action == "stats":
        conn = db()
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        anime = conn.execute("SELECT COUNT(*) FROM anime").fetchone()[0]
        dls = conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
        conn.close()
        await q.message.reply_text(
            f"📊 <b>Stats</b>\n\n👤 Users: {users}\n🎬 Anime records: {anime}\n📥 Downloads: {dls}",
            parse_mode=HTML,
        )


async def add_entry(update, context):
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["files"] = []
    await q.message.reply_text("Send the <b>English title</b>.", parse_mode=HTML)
    return TITLE_EN


async def next_entry(update, context):
    """➕ Next Episode: reuse every detail of the previous episode, ask only the new number."""
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return ConversationHandler.END
    a = get_anime(int(q.data.split(":")[1]))
    if not a:
        return ConversationHandler.END
    d = context.user_data
    d.clear()
    d.update(title_en=a["title_en"], title_jp=a["title_jp"] or "-", season=a["season"] or "-",
             rating=a["rating"] or "-", audio=a["audio"] or "-", quality=a["quality"] or "-",
             poster_file_id=a["poster_file_id"], channel_id=a["channel_id"],
             channel_url=a["channel_url"], kind=a["kind"], files=[], prefilled=True)
    n = ep_num(a["episode"])
    hint = f" (next: <code>{str(n + 1).zfill(len(a['episode'] or '1'))}</code>)" if n else ""
    await q.message.reply_text(
        f"➕ <b>{escape(a['title_en'])}</b> — Season {escape(a['season'] or '-')}\n"
        f"Everything else is reused. Send the new <b>Episode</b> number{hint}.",
        parse_mode=HTML)
    return EPISODE


async def add_title_en(update, context):
    context.user_data["title_en"] = update.message.text.strip()
    if CATEGORY:  # this bot only handles one type
        return await after_kind(update.message, context, CATEGORY)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🎙 Dub", callback_data="kind:dub"),
        InlineKeyboardButton("🈶 Sub", callback_data="kind:sub"),
        InlineKeyboardButton("🔀 Dual", callback_data="kind:dual"),
    ]])
    await update.message.reply_text("Which type is this?", parse_mode=HTML, reply_markup=kb)
    return KIND


async def add_kind(update, context):
    q = update.callback_query
    await q.answer()
    return await after_kind(q.message, context, q.data.split(":")[1])


async def after_kind(message, context, kind):
    d = context.user_data
    d["kind"] = kind
    label = kind.upper()
    sc = saved_channel(d["title_en"], kind)
    if sc:
        d["channel_id"], d["channel_url"] = sc["channel_id"], sc["channel_url"]
        await message.reply_text(
            f"✅ {label}. 📢 Using the saved channel.\n\n"
            "Send the <b>Japanese title</b> (or -).", parse_mode=HTML)
        return TITLE_JP
    await message.reply_text(
        f"✅ {label}.\n\n"
        "📢 Send this anime's <b>own channel</b>:\n"
        "• <code>@username</code> or numeric ID <code>-100…</code>\n"
        "• or forward any message from that channel\n"
        "(bot must be admin there) — or /skip for no channel.",
        parse_mode=HTML)
    return CHANNEL


async def add_channel(update, context):
    m = update.message
    ref = None
    fo = getattr(m, "forward_origin", None)
    if fo is not None and getattr(fo, "chat", None) is not None:
        ref = fo.chat.id
    elif m.text:
        t = m.text.strip()
        if "t.me/" in t and "+" not in t and "/c/" not in t:
            t = "@" + t.rstrip("/").rsplit("/", 1)[-1]
        ref = chat_ref(t)
    if ref is None:
        await m.reply_text("Send @username, numeric ID, or forward a message from the channel.")
        return CHANNEL
    try:
        chat = await context.bot.get_chat(ref)
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat.id, me.id)
        if member.status not in ("administrator", "creator"):
            raise ValueError("the bot is not an admin in that channel")
        if await is_main_channel(context, chat.id, context.user_data.get("kind")):
            raise ValueError("that is your MAIN channel. Send the anime's OWN separate channel "
                             "(files must not go to the main channel)")
        if chat.username:
            url = f"https://t.me/{chat.username}"
        else:
            url = chat.invite_link or await context.bot.export_chat_invite_link(chat.id)
    except Exception as e:
        await m.reply_text(f"❌ Could not use that channel: {escape(str(e))}\n"
                           "Add the bot as admin (with invite-link permission) and try again.")
        return CHANNEL
    d = context.user_data
    d["channel_id"], d["channel_url"] = str(chat.id), url
    save_channel(d["title_en"], d.get("kind"), chat.id, url)
    await m.reply_text(f"✅ Channel set: <b>{escape(chat.title or str(chat.id))}</b>\n\n"
                       "Send the <b>Japanese title</b> (or -).", parse_mode=HTML)
    return TITLE_JP


async def skip_channel(update, context):
    context.user_data["channel_id"] = None
    context.user_data["channel_url"] = None
    await update.message.reply_text("No own channel. Send the <b>Japanese title</b> (or -).",
                                    parse_mode=HTML)
    return TITLE_JP


async def add_title_jp(update, context):
    context.user_data["title_jp"] = update.message.text.strip()
    await update.message.reply_text("Send <b>Season</b> (e.g. 01).", parse_mode=HTML)
    return SEASON


async def add_season(update, context):
    context.user_data["season"] = update.message.text.strip()
    await update.message.reply_text("Send <b>Episode</b> (e.g. 25).", parse_mode=HTML)
    return EPISODE


async def add_episode(update, context):
    context.user_data["episode"] = update.message.text.strip()
    if context.user_data.get("prefilled"):
        await ask_fqual(update.message, context)
        return FQUAL
    await update.message.reply_text("Send <b>Rating</b> (e.g. 8.2/10) or -.", parse_mode=HTML)
    return RATING


async def add_rating(update, context):
    context.user_data["rating"] = update.message.text.strip()
    await update.message.reply_text("Send <b>Audio</b> (e.g. Dual-Audio).", parse_mode=HTML)
    return AUDIO


async def add_audio(update, context):
    context.user_data["audio"] = update.message.text.strip()
    await update.message.reply_text(
        "Send the <b>source</b> shown on the post, e.g. <code>WEB-Rip</code> "
        "(do NOT type 480p, 720p … here, the qualities are added automatically).",
        parse_mode=HTML)
    return QUALITY


async def add_quality(update, context):
    context.user_data["quality"] = update.message.text.strip()
    await update.message.reply_text(
        "Now send the <b>poster image</b>.\nOr send /skip to continue without a poster.",
        parse_mode=HTML)
    return POSTER


async def ask_fqual(message, context):
    n = len(context.user_data["files"])
    hint = "" if n == 0 else f"\n\n✅ {n} file(s) saved so far. Send /done to finish."
    await message.reply_text(
        "Send the <b>quality label</b> for the next file (e.g. <code>480p</code>)." + hint,
        parse_mode=HTML)


async def add_poster(update, context):
    if update.message.photo:
        context.user_data["poster_file_id"] = update.message.photo[-1].file_id
        await update.message.reply_text("Poster saved.")
        await ask_fqual(update.message, context)
        return FQUAL
    await update.message.reply_text("Please send an image, or /skip.")
    return POSTER


async def skip_poster(update, context):
    context.user_data["poster_file_id"] = None
    await ask_fqual(update.message, context)
    return FQUAL


async def add_fqual(update, context):
    context.user_data["cur_label"] = update.message.text.strip()[:30]
    await update.message.reply_text(
        f"Now send the <b>{escape(context.user_data['cur_label'])}</b> video/document file.",
        parse_mode=HTML)
    return FILE


async def add_file(update, context):
    m = update.message
    if m.document:
        file_id, media_type = m.document.file_id, "document"
    elif m.video:
        file_id, media_type = m.video.file_id, "video"
    else:
        await m.reply_text("Send a Telegram document or video.")
        return FILE

    d = context.user_data
    storage_msg_id = None
    # Files are NEVER copied into the anime channel or the main channel (anyone could grab them there).
    # They are kept as Telegram file_ids; an optional PRIVATE STORAGE_CHANNEL keeps an extra copy.
    target = STORAGE_CHANNEL
    if target and await is_main_channel(context, target, d.get("kind")):
        await m.reply_text("⚠️ STORAGE_CHANNEL is your MAIN channel — I did NOT copy the file there.")
        target = None
    if target:
        try:
            cap = (f"{escape(d['title_en'])} — S{escape(str(d.get('season') or '-'))} "
                   f"E{escape(str(d.get('episode') or '-'))} | <b>{escape(d['cur_label'])}</b>")
            copied = await context.bot.copy_message(
                chat_id=chat_ref(target), from_chat_id=m.chat_id,
                message_id=m.message_id, caption=cap, parse_mode=HTML)
            storage_msg_id = copied.message_id
        except Exception as e:
            log.warning("Copy to STORAGE_CHANNEL failed: %s", e)
            await m.reply_text("⚠️ Could not copy to STORAGE_CHANNEL (is the bot admin there?). "
                               "Saved by file_id only.")
    entry = (d["cur_label"], file_id, media_type, storage_msg_id,
             str(target) if (target and storage_msg_id) else None)
    # same quality sent twice in one session → keep only the newest file
    d["files"] = [x for x in d["files"] if x[0].strip().lower() != d["cur_label"].strip().lower()]
    d["files"].append(entry)
    await m.reply_text(f"✅ Saved <b>{escape(d['cur_label'])}</b>.", parse_mode=HTML)
    await ask_fqual(m, context)
    return FQUAL


async def refresh_quality_post(context, anime_id):
    """Rebuild caption + quality buttons of an episode's post in the anime channel."""
    a = get_anime(anime_id)
    if not a or not a["channel_id"] or not a["channel_post_id"]:
        return False
    me = await context.bot.get_me()
    kb = quality_markup(me.username, anime_id)
    chat = chat_ref(a["channel_id"])
    try:
        if a["poster_file_id"]:
            await context.bot.edit_message_caption(chat, a["channel_post_id"],
                                                    caption=format_post(a), parse_mode=HTML,
                                                    reply_markup=kb)
        else:
            await context.bot.edit_message_text(format_post(a), chat, a["channel_post_id"],
                                                parse_mode=HTML, reply_markup=kb)
        return True
    except Exception as e:
        if "not modified" in str(e).lower():
            return True
        log.warning("Quality post refresh failed: %s", e)
        return False


async def addq_start(message, context, anime_id):
    a = get_anime(anime_id)
    if not a:
        await message.reply_text("❌ Anime ID not found.")
        return ConversationHandler.END
    d = context.user_data
    d.clear()
    d.update(adding_to=anime_id, title_en=a["title_en"], season=a["season"] or "-",
             episode=a["episode"] or "-", kind=a["kind"], channel_id=a["channel_id"],
             channel_url=a["channel_url"], files=[])
    have = ", ".join(f["label"] for f in get_files(anime_id)) or "-"
    await message.reply_text(
        f"➕ <b>{escape(a['title_en'])}</b> — S{escape(a['season'] or '-')} "
        f"E{escape(a['episode'] or '-')}\n"
        f"Already has: <b>{escape(have)}</b>\n\n"
        "Send the <b>quality label</b> to add (e.g. <code>720p</code>). "
        "Using an existing label replaces that file.\n"
        "Send /done when finished, /cancel to stop.", parse_mode=HTML)
    return FQUAL


async def addq_entry(update, context):
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return ConversationHandler.END
    return await addq_start(q.message, context, int(q.data.split(":")[1]))


async def addq_cmd(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Admin only.")
        return ConversationHandler.END
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(
            "Send the <b>Anime ID</b> of the episode (see Admin → 📚 Library).", parse_mode=HTML)
        return AQID
    return await addq_start(update.message, context, int(context.args[0]))


async def addq_panel(update, context):
    """Admin panel button: ask for the episode ID."""
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.answer("Admin only.", show_alert=True)
        return ConversationHandler.END
    await q.message.reply_text(
        "Send the <b>Anime ID</b> of the episode (see 📚 Library).", parse_mode=HTML)
    return AQID


async def addq_id(update, context):
    t = (update.message.text or "").strip()
    if not t.isdigit():
        await update.message.reply_text("❌ Send the ID as a number (example: 25).")
        return AQID
    if not get_anime(int(t)):
        await update.message.reply_text("❌ ID not found. Check 📚 Library and try again.")
        return AQID
    return await addq_start(update.message, context, int(t))


async def finish_add(update, context):
    d = context.user_data
    if not d.get("files"):
        await update.message.reply_text("Add at least one file first.")
        return FQUAL

    # ➕ Add quality to an EXISTING episode (no new post is created)
    if d.get("adding_to"):
        anime_id = d["adding_to"]
        conn = db()
        for lbl, fid, mt, sid, cid in d["files"]:
            conn.execute("DELETE FROM anime_files WHERE anime_id=? AND lower(label)=lower(?)",
                         (anime_id, lbl))
            conn.execute(
                "INSERT INTO anime_files(anime_id, label, file_id, media_type, storage_msg_id, "
                "storage_chat_id) VALUES (?,?,?,?,?,?)", (anime_id, lbl, fid, mt, sid, cid))
        conn.commit()
        conn.close()
        ok = await refresh_quality_post(context, anime_id)
        have = ", ".join(f["label"] for f in get_files(anime_id))
        await update.message.reply_text(
            f"✅ Added. Qualities now: <b>{escape(have)}</b>\n"
            + ("🔄 Quality buttons in the anime channel updated."
               if ok else "ℹ️ The channel post could not be updated (old entry?)."),
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "➕ Add another quality", callback_data=f"addq:{anime_id}")]]))
        try:
            await send_backup(context, update.effective_user.id, "🗄 Auto-backup after adding quality")
        except Exception as e:
            log.warning("Auto-backup failed: %s", e)
        context.user_data.clear()
        return ConversationHandler.END

    first_id, first_type = d["files"][0][1], d["files"][0][2]
    conn = db()
    cur = conn.execute("""
        INSERT INTO anime(
            title_en, title_jp, season, episode, rating, audio, quality,
            poster_file_id, media_file_id, media_type, created_at,
            channel_id, channel_url, kind
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (d["title_en"], d["title_jp"], d["season"], d["episode"], d["rating"],
          d["audio"], d["quality"], d.get("poster_file_id"), first_id, first_type, now(),
          d.get("channel_id"), d.get("channel_url"), d.get("kind")))
    anime_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO anime_files(anime_id, label, file_id, media_type, storage_msg_id, storage_chat_id) VALUES (?,?,?,?,?,?)",
        [(anime_id, lbl, fid, mt, sid, cid) for lbl, fid, mt, sid, cid in d["files"]])
    conn.commit()
    conn.close()

    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=a{anime_id}"
    a = get_anime(anime_id)

    published = ""

    async def publish(chat, kb):
        if a["poster_file_id"]:
            return await context.bot.send_photo(chat_ref(chat), a["poster_file_id"],
                                                caption=format_post(a), parse_mode=HTML,
                                                reply_markup=kb)
        return await context.bot.send_message(chat_ref(chat), format_post(a),
                                              parse_mode=HTML, reply_markup=kb)

    # Where the main-channel Download button should send people:
    # the anime's own channel (its quality post), else straight to the bot.
    download_url = link

    # 1) Anime's own channel: post with one button per quality → opens the bot → file
    if a["channel_id"]:
        try:
            qpost = await publish(a["channel_id"], quality_markup(me.username, anime_id))
            conn = db()
            conn.execute("UPDATE anime SET channel_post_id=? WHERE id=?",
                         (qpost.message_id, anime_id))
            conn.commit()
            conn.close()
            curl = a["channel_url"] or ""
            if curl and "+" not in curl and "joinchat" not in curl:
                download_url = f"{curl.rstrip('/')}/{qpost.message_id}"   # public: opens that post
            elif curl:
                download_url = curl                                      # private: invite link
            published += "\n\n📢 Episode post published in the anime channel."
        except Exception as e:
            log.exception("Anime-channel publish failed: %s", e)
            published += "\n\n⚠️ Could not post in the anime channel."

    # 2) Main channel: Download button → anime channel (quality post) → tap quality → bot → file
    main_channel = main_channel_for(d.get("kind"))
    if main_channel and POST_EACH_EPISODE:
        buttons = [[InlineKeyboardButton("📥 Download", url=download_url)]]
        if anime_list_url():
            buttons.append([InlineKeyboardButton("📚 Anime List", url=anime_list_url())])
        if BACKUP_URL:
            buttons.append([InlineKeyboardButton(BACKUP_BUTTON_TEXT, url=BACKUP_URL)])
        try:
            await publish(main_channel, InlineKeyboardMarkup(buttons))
            published += "\n📢 Published to the main channel."
        except Exception as e:
            log.exception("Main publish failed: %s", e)
            published += "\n⚠️ Could not publish to the main channel."

    # 3) Main channel: ONE season post, created with the first episode and updated by later ones.
    #    (Also removes the old 'Ep 01 | Ep 02 ...' list post that earlier versions made.)
    try:
        sp = get_sp(skey(a))
        if a["channel_id"] and sp and sp["list_post_id"]:
            try:
                await context.bot.delete_message(chat_ref(a["channel_id"]), sp["list_post_id"])
            except Exception:
                pass
            set_sp(skey(a), list_post_id=None)
        if not POST_EACH_EPISODE:
            published += "\n" + await post_season(context, anime_id, create=True)
        elif sp and sp["main_post_id"]:
            await post_season(context, anime_id, create=False)
            published += "\n🔄 Full-season post updated."
    except Exception as e:
        log.warning("Season post failed: %s", e)
        published += "\n⚠️ Could not create/update the season post in the main channel."

    await update.message.reply_text(
        "✅ <b>Episode added successfully.</b>\n\n" + format_post(a) + published,
        parse_mode=HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Next Episode", callback_data=f"next:{anime_id}")],
            [InlineKeyboardButton("🎞 Add Quality Later", callback_data=f"addq:{anime_id}")],
            [InlineKeyboardButton("📥 Test Download", callback_data=f"dl:{anime_id}")],
        ]),
    )
    try:
        await send_backup(context, update.effective_user.id, "🗄 Auto-backup after adding")
    except Exception as e:
        log.warning("Auto-backup failed: %s", e)
    context.user_data.clear()
    return ConversationHandler.END


async def cancel_add(update, context):
    context.user_data.clear()
    await update.message.reply_text("❌ Add operation cancelled.")
    return ConversationHandler.END


# ───────────────────────── Main ─────────────────────────
def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    text = filters.TEXT & ~filters.COMMAND
    add_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(add_entry, pattern=r"^admin:add$"),
                      MessageHandler(filters.Regex(r"^➕ Add Anime$"), add_entry_reply),
                      CallbackQueryHandler(next_entry, pattern=r"^next:\d+$"),
                      CallbackQueryHandler(addq_entry, pattern=r"^addq:\d+$"),
                      CallbackQueryHandler(addq_panel, pattern=r"^admin:addquality$"),
                      MessageHandler(filters.Regex(r"^🎞 Add Quality$"), add_quality_reply),
                      CommandHandler("addquality", addq_cmd)],
        states={
            TITLE_EN: [MessageHandler(text, add_title_en)],
            KIND: [CallbackQueryHandler(add_kind, pattern=r"^kind:(dub|sub|dual)$")],
            AQID: [MessageHandler(text, addq_id)],
            CHANNEL: [
                MessageHandler((filters.TEXT | filters.FORWARDED) & ~filters.COMMAND, add_channel),
                CommandHandler("skip", skip_channel),
            ],
            TITLE_JP: [MessageHandler(text, add_title_jp)],
            SEASON: [MessageHandler(text, add_season)],
            EPISODE: [MessageHandler(text, add_episode)],
            RATING: [MessageHandler(text, add_rating)],
            AUDIO: [MessageHandler(text, add_audio)],
            QUALITY: [MessageHandler(text, add_quality)],
            POSTER: [
                MessageHandler(filters.PHOTO, add_poster),
                CommandHandler("skip", skip_poster),
            ],
            FQUAL: [
                MessageHandler(text, add_fqual),
                CommandHandler("done", finish_add),
            ],
            FILE: [MessageHandler(filters.Document.ALL | filters.VIDEO, add_file)],
        },
        fallbacks=[CommandHandler("cancel", cancel_add)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    if ENABLE_SEARCH:
        app.add_handler(CommandHandler("search", search_cmd))
        app.add_handler(CommandHandler("latest", latest_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("cancelbroadcast", cancel_admin_action))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, broadcast_message_handler), group=-1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_menu_button), group=1)
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("postseason", postseason_cmd))
    app.add_handler(CommandHandler("refreshall", refreshall_cmd))
    app.add_handler(CommandHandler("fixpost", fixpost_cmd))
    app.add_handler(CommandHandler("forgetchannel", forgetchannel_cmd))
    app.add_handler(CommandHandler("deleteanime", deleteanime_cmd))
    app.add_handler(CallbackQueryHandler(on_post_season, pattern=r"^pseason:\d+$"))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/restore"),
                                   restore_cmd))
    app.add_handler(add_conv)
    app.add_handler(CallbackQueryHandler(on_view, pattern=r"^view:\d+$"))
    app.add_handler(CallbackQueryHandler(on_download, pattern=r"^dl:\d+$"))
    app.add_handler(CallbackQueryHandler(on_quality, pattern=r"^q:\d+$"))
    app.add_handler(CallbackQueryHandler(on_broadcast_target, pattern=r"^admin:btarget:(users|main|channels)$"))
    app.add_handler(CallbackQueryHandler(on_admin, pattern=r"^admin:(list|stats|users|channels|backup|broadcast|broadcast_confirm|broadcast_cancel)$"))

    log.info("Bot started.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


# === AUTO RESTORE ===
async def _private_backup_chat(bot):
    ref = os.getenv("BACKUP_CHANNEL", "").strip()
    if ref.lower() in ("", "none", "null", "false", "no", "-", "0"):
        ref = STORAGE_CHANNEL   # আলাদা backup চ্যানেল না থাকলে storage চ্যানেল
    if not ref:
        return None
    try:
        chat = await bot.get_chat(chat_ref(ref))
    except Exception as e:
        log.error("Cannot open backup/storage channel: %s", e)
        return None
    if chat.username:  # public channel: never put user data there
        log.error("Backup/storage channel is public; not using it")
        return None
    return chat


def _anime_count(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM anime").fetchone()[0]
    finally:
        conn.close()


async def send_backup(context, chat_id, note="🗄 Database backup"):
    chat = await _private_backup_chat(context.bot)
    target = chat.id if chat else chat_id
    if not target:
        return None
    if not chat:  # channel-e keno jacche na, seta janabe
        ref = os.getenv("BACKUP_CHANNEL", "").strip() or STORAGE_CHANNEL
        try:
            c = await context.bot.get_chat(chat_ref(ref))
            reason = f"channel public (@{c.username})" if c.username else "unknown"
        except Exception as e:
            reason = str(e)
        await context.bot.send_message(
            chat_id, f"⚠️ Channel-e jayni. ID: {ref}, karon: {reason}")
    with tempfile.TemporaryDirectory() as folder:
        tmp = os.path.join(folder, os.path.basename(DB_PATH))
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(tmp)
        src.backup(dst)
        dst.close()
        src.close()
        has_data = _anime_count(tmp) > 0
        with open(tmp, "rb") as fh:
            msg = await context.bot.send_document(
                target, fh, filename=os.path.basename(DB_PATH),
                caption=f"{note} ({now()[:16]} UTC)")
    if chat and has_data:  # an empty database must never replace the pinned backup
        try:
            await context.bot.pin_chat_message(target, msg.message_id, disable_notification=True)
        except Exception as e:
            log.error("Could not pin backup (give the bot Edit Messages right): %s", e)
    return target


async def _auto_restore(bot):
    if _anime_count(DB_PATH) > 0:
        return
    chat = await _private_backup_chat(bot)
    chat_pin = chat.pinned_message if chat else None
    doc = getattr(chat_pin, "document", None)
    if not doc:
        log.warning("Database is empty and no pinned backup was found")
        return
    with tempfile.TemporaryDirectory() as folder:
        tmp = os.path.join(folder, "restore.db")
        tg_file = await bot.get_file(doc.file_id)
        await tg_file.download_to_drive(tmp)
        _anime_count(tmp)  # raises if this is not this bot's database
        shutil.copyfile(tmp, DB_PATH)
    init_db()
    log.info("Database restored from the pinned backup")


_old_post_init = post_init


async def _timed_backup(app):
    while True:
        await asyncio.sleep(24 * 3600)
        try:
            await send_backup(app, None, "🗄 Daily backup")
        except Exception as e:
            log.warning("Daily backup failed: %s", e)


async def post_init(app):
    try:
        await _auto_restore(app.bot)
    except Exception as e:
        log.error("Auto restore failed: %s", e)
    await _old_post_init(app)
    if "backup_worker" not in app.bot_data:
        app.bot_data["backup_worker"] = asyncio.create_task(_timed_backup(app))


if __name__ == "__main__":
    main()
