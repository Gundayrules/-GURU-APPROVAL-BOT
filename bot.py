import os, asyncio, logging
from datetime import datetime, timezone
from telegram import Update, Chat, ChatMember
from telegram.ext import Application, CommandHandler, ChatJoinRequestHandler, ContextTypes
from telegram.error import TelegramError

TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("guru-approval")

# PostgreSQL on Heroku; SQLite is provided for local testing only.
if DATABASE_URL:
    import psycopg
    from psycopg.rows import dict_row
    def db():
        return psycopg.connect(DATABASE_URL.replace("postgres://", "postgresql://", 1), row_factory=dict_row)
    def init_db():
        with db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS settings
                (chat_id BIGINT PRIMARY KEY, autoapprove BOOLEAN DEFAULT FALSE,
                 notify BOOLEAN DEFAULT TRUE, leftban BOOLEAN DEFAULT FALSE,
                 message TEXT DEFAULT 'Welcome! Your join request has been approved.')""")
            c.execute("""CREATE TABLE IF NOT EXISTS users
                (user_id BIGINT PRIMARY KEY, username TEXT, first_name TEXT, seen_at TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS chats
                (chat_id BIGINT PRIMARY KEY, title TEXT, type TEXT, seen_at TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS bans (user_id BIGINT PRIMARY KEY)""")
else:
    import sqlite3
    def db():
        c = sqlite3.connect("guru_approval.db")
        c.row_factory = sqlite3.Row
        return c
    def init_db():
        with db() as c:
            c.executescript("""CREATE TABLE IF NOT EXISTS settings
                (chat_id INTEGER PRIMARY KEY, autoapprove INTEGER DEFAULT 0,
                 notify INTEGER DEFAULT 1, leftban INTEGER DEFAULT 0,
                 message TEXT DEFAULT 'Welcome! Your join request has been approved.');
                CREATE TABLE IF NOT EXISTS users
                (user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, seen_at TEXT);
                CREATE TABLE IF NOT EXISTS chats
                (chat_id INTEGER PRIMARY KEY, title TEXT, type TEXT, seen_at TEXT);
                CREATE TABLE IF NOT EXISTS bans (user_id INTEGER PRIMARY KEY);""")

def setting(chat_id):
    with db() as c:
        row = c.execute("SELECT * FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
        if not row:
            c.execute("INSERT INTO settings(chat_id) VALUES(?)", (chat_id,))
            row = c.execute("SELECT * FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
        return dict(row)

def update_setting(chat_id, key, value):
    if key not in {"autoapprove", "notify", "leftban", "message"}: return
    with db() as c:
        c.execute(f"UPDATE settings SET {key}=? WHERE chat_id=?", (value, chat_id))

def record_user(user):
    if not user: return
    with db() as c:
        c.execute("""INSERT INTO users(user_id,username,first_name,seen_at) VALUES(?,?,?,?)
          ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
          first_name=excluded.first_name, seen_at=excluded.seen_at""",
          (user.id, user.username, user.first_name, datetime.now(timezone.utc).isoformat()))

def record_chat(chat):
    with db() as c:
        c.execute("""INSERT INTO chats(chat_id,title,type,seen_at) VALUES(?,?,?,?)
          ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,type=excluded.type,seen_at=excluded.seen_at""",
          (chat.id, chat.title or str(chat.id), chat.type, datetime.now(timezone.utc).isoformat()))

async def is_admin(update, context):
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user: return False
    try:
        m = await context.bot.get_chat_member(chat.id, user.id)
        return m.status in (ChatMember.ADMINISTRATOR, ChatMember.OWNER)
    except TelegramError:
        return False

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    record_user(update.effective_user)
    await update.message.reply_text(
        "🤖 GURU APPROVAL BOT\\n\\n"
        "Add me as an administrator to your channel/group.\\n"
        "Channel: grant Invite Users.\\n"
        "Group: grant Invite Users and Delete Messages.\\n\\n"
        "Commands: /help"
    )

async def help_cmd(update, context):
    await update.message.reply_text(
        "📌 ADMIN COMMANDS (use in the target chat)\\n"
        "/approveall [limit] - approve pending requests\\n"
        "/declineall [limit] - decline pending requests\\n"
        "/turbo [limit] - approve pending requests in batches\\n"
        "/pending - show pending count (best-effort)\\n"
        "/autoapprove on|off\\n/notify on|off\\n/leftban on|off\\n"
        "/settings - show settings\\n/setmsg Your message\\n/reset\\n/unbanall\\n/unban USER_ID\\n"
        "/id - show chat and user IDs\\n/stats - bot statistics\\n\\n"
        "OWNER (private chat): /status /chats /broadcast [text] /ban USER_ID /unban USER_ID"
    )

async def on_join_request(update, context):
    req = update.chat_join_request
    chat, user = req.chat, req.from_user
    record_user(user); record_chat(chat)
    s = setting(chat.id)
    if s["autoapprove"]:
        try:
            await context.bot.approve_chat_join_request(chat.id, user.id)
            if s["notify"]:
                await context.bot.send_message(chat.id, f"Approved: {user.mention_html()}", parse_mode="HTML")
        except TelegramError as e: log.warning("Auto-approve failed: %s", e)
    elif s["notify"]:
        try:
            await context.bot.send_message(OWNER_ID, f"📥 Join request\\nChat: {chat.title or chat.id}\\nUser: {user.full_name} (@{user.username or 'no username'})\\nID: {user.id}")
        except TelegramError: pass

async def _bulk(update, context, approve=True, turbo=False):
    chat = update.effective_chat
    if not await is_admin(update, context):
        await update.effective_message.reply_text("Only a chat administrator can use this command.")
        return
    limit = 1000
    if context.args:
        try: limit = max(1, min(int(context.args[0]), 5000))
        except ValueError: pass
    # Telegram does not provide an API to list all pending join requests.
    # Requests are collected from update events; process only users recorded as pending.
    pending = context.application.bot_data.setdefault("pending", {}).get(chat.id, set())
    if not pending:
        await update.effective_message.reply_text("No tracked pending requests. Telegram does not expose a method to fetch the full pending-request list.")
        return
    done, failed = 0, 0
    for uid in list(pending)[:limit]:
        try:
            if approve: await context.bot.approve_chat_join_request(chat.id, uid)
            else: await context.bot.decline_chat_join_request(chat.id, uid)
            pending.discard(uid); done += 1
            if turbo: await asyncio.sleep(0.05)
        except TelegramError:
            failed += 1
    await update.effective_message.reply_text(f"Completed: {done}\\nFailed: {failed}\\nRemaining tracked: {len(pending)}")

async def approveall(u,c): await _bulk(u,c,True,False)
async def declineall(u,c): await _bulk(u,c,False,False)
async def turbo(u,c): await _bulk(u,c,True,True)

async def pending_cmd(update, context):
    if not await is_admin(update, context): return
    n = len(context.application.bot_data.setdefault("pending", {}).get(update.effective_chat.id, set()))
    await update.message.reply_text(f"Tracked pending requests: {n}\\nNote: Telegram does not expose a full pending-request listing.")

async def toggle(update, context, key):
    if not await is_admin(update, context):
        await update.message.reply_text("Only chat admins can change settings."); return
    if not context.args or context.args[0].lower() not in ("on","off"):
        await update.message.reply_text(f"Usage: /{key} on|off"); return
    value = context.args[0].lower() == "on"
    update_setting(update.effective_chat.id, key, value)
    await update.message.reply_text(f"{key}: {'ON' if value else 'OFF'}")

async def autoapprove(u,c): await toggle(u,c,"autoapprove")
async def notify(u,c): await toggle(u,c,"notify")
async def leftban(u,c): await toggle(u,c,"leftban")

async def settings_cmd(update, context):
    if not await is_admin(update, context): return
    s = setting(update.effective_chat.id)
    await update.message.reply_text(
        f"Auto approve: {s['autoapprove']}\\nNotifications: {s['notify']}\\n"
        f"Left ban: {s['leftban']}\\nMessage: {s['message']}")

async def setmsg(update, context):
    if not await is_admin(update, context): return
    msg = " ".join(context.args).strip()
    if not msg:
        await update.message.reply_text("Usage: /setmsg Your approval message"); return
    update_setting(update.effective_chat.id, "message", msg[:1000])
    await update.message.reply_text("Approval message saved.")

async def reset(update, context):
    if not await is_admin(update, context): return
    with db() as c:
        c.execute("DELETE FROM settings WHERE chat_id=?", (update.effective_chat.id,))
    await update.message.reply_text("Settings reset to defaults.")

async def id_cmd(update, context):
    await update.message.reply_text(f"Chat ID: {update.effective_chat.id}\\nUser ID: {update.effective_user.id}")

async def stats(update, context):
    if not await is_admin(update, context) and update.effective_user.id != OWNER_ID: return
    with db() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        chats = c.execute("SELECT COUNT(*) n FROM chats").fetchone()["n"]
    await update.message.reply_text(f"Users recorded: {users}\\nChats recorded: {chats}")

async def owner_only(update):
    return update.effective_user and update.effective_user.id == OWNER_ID

async def status(update, context):
    if not await owner_only(update): return
    await update.message.reply_text("✅ GURU APPROVAL BOT is running.")

async def chats(update, context):
    if not await owner_only(update): return
    with db() as c:
        rows = c.execute("SELECT chat_id,title,type FROM chats ORDER BY title LIMIT 50").fetchall()
    out = "\\n".join(f"{r['title']} | {r['type']} | {r['chat_id']}" for r in rows) or "No chats recorded."
    await update.message.reply_text(out[:4000])

async def broadcast(update, context):
    if not await owner_only(update): return
    msg = " ".join(context.args).strip()
    if not msg:
        await update.message.reply_text("Usage: /broadcast Your message"); return
    with db() as c:
        rows = c.execute("SELECT user_id FROM users").fetchall()
        rows2 = c.execute("SELECT chat_id FROM chats").fetchall()
    sent = failed = 0
    targets = [r["user_id"] for r in rows] + [r["chat_id"] for r in rows2]
    for target in set(targets):
        try: await context.bot.send_message(target, msg); sent += 1
        except TelegramError: failed += 1
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"Broadcast finished. Sent: {sent}, failed: {failed}")

async def ban_user(update, context):
    if not await owner_only(update): return
    if not context.args:
        await update.message.reply_text("Usage: /ban USER_ID"); return
    uid = int(context.args[0])
    with db() as c: c.execute("INSERT INTO bans(user_id) VALUES(?) ON CONFLICT DO NOTHING", (uid,))
    await update.message.reply_text(f"User {uid} added to bot ban list.")

async def unban_user(update, context):
    if not await owner_only(update) and not await is_admin(update, context): return
    if not context.args:
        await update.message.reply_text("Usage: /unban USER_ID"); return
    uid = int(context.args[0])
    with db() as c: c.execute("DELETE FROM bans WHERE user_id=?", (uid,))
    await update.message.reply_text(f"User {uid} removed from bot ban list.")

async def unbanall(update, context):
    if not await is_admin(update, context): return
    await update.message.reply_text("Telegram requires individual user IDs to unban; this bot cannot enumerate every banned member.")

async def member_update(update, context):
    cm = update.chat_member
    if not cm: return
    if cm.old_chat_member.status in ("member","administrator") and cm.new_chat_member.status in ("left","kicked"):
        s = setting(cm.chat.id)
        if s["leftban"] and cm.new_chat_member.status == "left":
            try: await context.bot.ban_chat_member(cm.chat.id, cm.new_chat_member.user.id)
            except TelegramError as e: log.info("Left-ban failed: %s", e)

async def join_request_tracker(update, context):
    req = update.chat_join_request
    context.application.bot_data.setdefault("pending", {}).setdefault(req.chat.id, set()).add(req.from_user.id)
    await on_join_request(update, context)

def main():
    if not TOKEN or not OWNER_ID:
        raise RuntimeError("Set BOT_TOKEN and OWNER_ID environment variables.")
    init_db()
    app = Application.builder().token(TOKEN).build()
    handlers = [
        ("start", start), ("help", help_cmd), ("approveall", approveall),
        ("declineall", declineall), ("turbo", turbo), ("pending", pending_cmd),
        ("autoapprove", autoapprove), ("notify", notify), ("leftban", leftban),
        ("settings", settings_cmd), ("setmsg", setmsg), ("reset", reset),
        ("id", id_cmd), ("stats", stats), ("status", status), ("chats", chats),
        ("broadcast", broadcast), ("ban", ban_user), ("unban", unban_user),
        ("unbanall", unbanall)
    ]
    for name, fn in handlers: app.add_handler(CommandHandler(name, fn))
    app.add_handler(ChatJoinRequestHandler(join_request_tracker))
    from telegram.ext import ChatMemberHandler
    app.add_handler(ChatMemberHandler(member_update, ChatMemberHandler.CHAT_MEMBER))
    log.info("Starting GURU APPROVAL BOT")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
