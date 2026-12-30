"""Run inside the bot folder:  python add_auto_restore.py
Every backup gets pinned in BACKUP_CHANNEL; an empty bot restores the pinned one on startup."""
import os
import shutil

MARK = "# === AUTO RESTORE ==="
BLOCK = MARK + '''
async def _private_backup_chat(bot):
    ref = os.getenv("BACKUP_CHANNEL", "").strip()
    if not ref:
        return None
    try:
        chat = await bot.get_chat(chat_ref(ref))
    except Exception as e:
        log.error("Cannot open BACKUP_CHANNEL: %s", e)
        return None
    if chat.username:  # public channel: never put user data there
        log.error("BACKUP_CHANNEL is public; not using it")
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


'''

code = open("bot.py", encoding="utf-8").read()
if MARK in code:
    print("Already added.")
else:
    at = code.rindex('if __name__ == "__main__":')
    new = code[:at] + BLOCK + code[at:]
    compile(new, "bot.py", "exec")
    shutil.copyfile("bot.py", "bot_old.bak")
    open("bot.py", "w", encoding="utf-8").write(new)
    print("Done. Auto restore added.")
if not os.path.exists("Dockerfile"):
    open("Dockerfile", "w").write(
        "FROM python:3.12-slim\nWORKDIR /app\nCOPY requirements.txt .\n"
        "RUN pip install --no-cache-dir -r requirements.txt\nCOPY bot.py .\n"
        'CMD ["python", "bot.py"]\n')
    print("Dockerfile created (for other hosting sites).")
