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
    url = JOIN_URL or f"https://t.me/{JOIN_CHANNEL.lstrip('@')}"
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
    """The channel the user must be in (only the optional global JOIN_CHANNEL)."""
    return JOIN_CHANNEL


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


async def season_flow(chat_id, user, context, anime_id):
    """Season link: one episode -> straight to it; several -> episode buttons."""
    a = get_anime(anime_id)
    eps = season_episodes(a) if a else []
    if len(eps) <= 1:
        await download_flow(chat_id, user, context, anime_id)
        return
    remember_user(user)
    for start_at in range(0, len(eps), 100):   # Telegram: max 100 buttons per message
        buttons = [InlineKeyboardButton(f"EP {e['episode'] or '-'}", callback_data=f"dl:{e['id']}")
                   for e in eps[start_at:start_at + 100]]
        await context.bot.send_message(
            chat_id,
            f"🎬 <b>{escape(a['title_en'])}</b> — Season {escape(a['season'] or '-')}\n\n"
            "Select an episode:",
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup([buttons[i:i + 4] for i in range(0, len(buttons), 4)]))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)

    # Deep links:  ?start=a12  (anime → quality menu)   ?start=f7  (one quality file)
    if context.args:
        arg = context.args[0]
        if arg[:1] == "s" and arg[1:].isdigit():
            await season_flow(update.effective_chat.id, update.effective_user, context,
                              int(arg[1:]))
            return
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
            "🔒 <b>Join our channel 
