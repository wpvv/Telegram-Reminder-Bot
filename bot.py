import os
import json
import logging
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import dateparser
import httpx
from dateparser.search import search_dates
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN    = os.environ["BOT_TOKEN"]
ALLOWED_ID   = int(os.environ["ALLOWED_CHAT_ID"])
TIMEZONE     = os.environ.get("TIMEZONE", "UTC")
OLLAMA_URL   = os.environ.get("OLLAMA_URL", "")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:1b")
DB_PATH      = "/data/reminders.db"
JOBSTORE_URL = f"sqlite:///{DB_PATH}"

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.WARNING,
)
log = logging.getLogger(__name__)

_app = None  # set in main(); used by fire_reminder to avoid pickling Bot

# ── Database ──────────────────────────────────────────────────────────────────
def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute(
        """CREATE TABLE IF NOT EXISTS reminders (
            job_id TEXT PRIMARY KEY,
            message TEXT,
            fire_at TEXT
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS lists (
            name TEXT PRIMARY KEY,
            display_name TEXT,
            created_at TEXT
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS list_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            list_name TEXT,
            item TEXT,
            added_at TEXT
        )"""
    )
    con.commit()
    con.close()

def save_reminder(job_id: str, message: str, fire_at: datetime):
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT OR REPLACE INTO reminders VALUES (?, ?, ?)",
        (job_id, message, fire_at.isoformat()),
    )
    con.commit()
    con.close()

def delete_reminder(job_id: str):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM reminders WHERE job_id = ?", (job_id,))
    con.commit()
    con.close()

def list_reminders():
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT job_id, message, fire_at FROM reminders WHERE fire_at > ? ORDER BY fire_at",
        (datetime.now().isoformat(),),
    ).fetchall()
    con.close()
    return rows

# ── Lists storage ───────────────────────────────────────────────────────────--
def _norm(name: str) -> str:
    """Normalise a list name to a case-insensitive key."""
    return " ".join(name.strip().lower().split())

def create_list(name: str) -> bool:
    """Create an empty list. Returns False if it already existed."""
    key = _norm(name)
    con = sqlite3.connect(DB_PATH)
    cur = con.execute("SELECT 1 FROM lists WHERE name = ?", (key,))
    existed = cur.fetchone() is not None
    if not existed:
        con.execute(
            "INSERT INTO lists (name, display_name, created_at) VALUES (?, ?, ?)",
            (key, name.strip(), datetime.now().isoformat()),
        )
        con.commit()
    con.close()
    return not existed

def add_item(name: str, item: str) -> str:
    """Add an item to a list, creating the list if needed. Returns display name."""
    key = _norm(name)
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT display_name FROM lists WHERE name = ?", (key,)).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO lists (name, display_name, created_at) VALUES (?, ?, ?)",
            (key, name.strip(), datetime.now().isoformat()),
        )
        display = name.strip()
    else:
        display = row[0]
    con.execute(
        "INSERT INTO list_items (list_name, item, added_at) VALUES (?, ?, ?)",
        (key, item.strip(), datetime.now().isoformat()),
    )
    con.commit()
    con.close()
    return display

def get_list(name: str):
    """Return (display_name, [items]) for a list, or (None, None) if missing."""
    key = _norm(name)
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT display_name FROM lists WHERE name = ?", (key,)).fetchone()
    if row is None:
        con.close()
        return None, None
    items = [
        r[0]
        for r in con.execute(
            "SELECT item FROM list_items WHERE list_name = ? ORDER BY added_at",
            (key,),
        ).fetchall()
    ]
    con.close()
    return row[0], items

def clear_list(name: str) -> bool:
    """Remove all items from a list but keep the list. Returns False if missing."""
    key = _norm(name)
    con = sqlite3.connect(DB_PATH)
    exists = con.execute("SELECT 1 FROM lists WHERE name = ?", (key,)).fetchone() is not None
    if exists:
        con.execute("DELETE FROM list_items WHERE list_name = ?", (key,))
        con.commit()
    con.close()
    return exists

def delete_list(name: str) -> bool:
    """Delete a list and all its items. Returns False if missing."""
    key = _norm(name)
    con = sqlite3.connect(DB_PATH)
    exists = con.execute("SELECT 1 FROM lists WHERE name = ?", (key,)).fetchone() is not None
    if exists:
        con.execute("DELETE FROM list_items WHERE list_name = ?", (key,))
        con.execute("DELETE FROM lists WHERE name = ?", (key,))
        con.commit()
    con.close()
    return exists

def all_lists():
    """Return [(display_name, item_count)] for every list, ordered by name."""
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        """SELECT l.display_name, COUNT(i.id)
           FROM lists l
           LEFT JOIN list_items i ON i.list_name = l.name
           GROUP BY l.name, l.display_name
           ORDER BY l.display_name COLLATE NOCASE""",
    ).fetchall()
    con.close()
    return rows

# ── LLM parsing ───────────────────────────────────────────────────────────────
LIST_INTENTS = {"add_item", "create_list", "show_list", "clear_list", "delete_list", "show_all_lists"}

_SYSTEM_PROMPT = (
    'You classify a personal-assistant message and extract its fields. '
    'Output only JSON with these keys: '
    '"intent","when","what","list","item". '
    'Use null for any field that does not apply. '
    '"intent" is one of: '
    '"reminder" (be reminded at a time; fill when=time expression, what=task), '
    '"add_item" (add something to a named list; fill list and item), '
    '"create_list" (make a new empty list; fill list), '
    '"show_list" (show one list\'s contents; fill list), '
    '"clear_list" (empty a list but keep it; fill list), '
    '"delete_list" (remove a list entirely; fill list), '
    '"show_all_lists" (show all the user\'s lists; no other fields).'
)

_FEW_SHOT = (
    'Text: "remind me tomorrow at 9am to call dentist"\n'
    '{"intent":"reminder","when":"tomorrow at 9am","what":"call dentist","list":null,"item":null}\n'
    'Text: "in 30 minutes stretch"\n'
    '{"intent":"reminder","when":"in 30 minutes","what":"stretch","list":null,"item":null}\n'
    'Text: "add milk to my groceries list"\n'
    '{"intent":"add_item","when":null,"what":null,"list":"groceries","item":"milk"}\n'
    'Text: "groceries: eggs and bread"\n'
    '{"intent":"add_item","when":null,"what":null,"list":"groceries","item":"eggs and bread"}\n'
    'Text: "put The Hobbit on my books to read list"\n'
    '{"intent":"add_item","when":null,"what":null,"list":"books to read","item":"The Hobbit"}\n'
    'Text: "create a new list called packing"\n'
    '{"intent":"create_list","when":null,"what":null,"list":"packing","item":null}\n'
    'Text: "show me my groceries list"\n'
    '{"intent":"show_list","when":null,"what":null,"list":"groceries","item":null}\n'
    'Text: "clear the groceries list"\n'
    '{"intent":"clear_list","when":null,"what":null,"list":"groceries","item":null}\n'
    'Text: "delete my packing list"\n'
    '{"intent":"delete_list","when":null,"what":null,"list":"packing","item":null}\n'
    'Text: "what lists do I have"\n'
    '{"intent":"show_all_lists","when":null,"what":null,"list":null,"item":null}\n'
)

async def parse_with_llm(text: str) -> dict | None:
    """Returns the parsed intent dict using Ollama, or None on failure."""
    if not OLLAMA_URL:
        return None
    prompt = f'{_FEW_SHOT}Text: "{text}"\n'
    raw = None
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{OLLAMA_URL}/api/generate",
                json={
                    "model": OLLAMA_MODEL,
                    "system": _SYSTEM_PROMPT,
                    "prompt": prompt,
                    "stream": False,
                    "format": "json",
                    "keep_alive": -1,
                    "options": {
                        "num_ctx": 1024,
                        "num_predict": 120,
                    },
                },
            )
            resp.raise_for_status()
            raw = resp.json()["response"]
            log.warning("LLM raw response: %r", raw)
            data = json.loads(raw)
            result = {
                "intent": (data.get("intent") or "reminder"),
                "when": data.get("when") or None,
                "what": data.get("what") or None,
                "list": data.get("list") or None,
                "item": data.get("item") or None,
            }
            log.warning("LLM parsed: %r", result)
            return result
    except Exception as exc:
        log.warning("LLM parse failed: %s%s | raw=%r", type(exc).__name__, f": {exc}" if str(exc) else "", raw)
        return None

# ── Auth guard ────────────────────────────────────────────────────────────────
def authorized(update: Update) -> bool:
    return update.effective_chat.id == ALLOWED_ID

# ── Scheduler callback ────────────────────────────────────────────────────────
async def fire_reminder(chat_id: int, job_id: str, message: str):
    await _app.bot.send_message(chat_id=chat_id, text=message)
    delete_reminder(job_id)
    log.info("Fired reminder %s", job_id)

# ── Handlers ──────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    await update.message.reply_text(
        "👋 Hi! I'm your personal reminder & lists bot.\n\n"
        "⏰ *Reminders* — just tell me when and what:\n"
        "  • remind me tomorrow at 9am to call the dentist\n"
        "  • remind me in 2 hours to take medication\n\n"
        "🗂️ *Lists* — manage them in plain language:\n"
        "  • add milk to my groceries list\n"
        "  • groceries: eggs and bread\n"
        "  • create a new list called packing\n"
        "  • show me my groceries list\n"
        "  • clear the groceries list\n"
        "  • delete my packing list\n\n"
        "Commands:\n"
        "  /list       — show upcoming reminders\n"
        "  /cancel     — cancel a reminder\n"
        "  /lists      — show all your lists\n"
        "  /show       — show a list's items\n"
        "  /newlist    — create an empty list\n"
        "  /clearlist  — empty a list\n"
        "  /deletelist — delete a list\n"
        "  /help       — show this message",
        parse_mode="Markdown",
    )

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, ctx)

async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    rows = list_reminders()
    if not rows:
        await update.message.reply_text("✅ No upcoming reminders.")
        return
    tz = ZoneInfo(TIMEZONE)
    lines = []
    for i, (job_id, message, fire_at) in enumerate(rows, 1):
        dt = datetime.fromisoformat(fire_at).astimezone(tz)
        lines.append(f"{i}. {dt.strftime('%a %d %b %Y %H:%M')} — {message}\n   ID: `{job_id}`")
    await update.message.reply_text(
        "📋 Upcoming reminders:\n\n" + "\n\n".join(lines),
        parse_mode="Markdown",
    )

async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not ctx.args:
        await update.message.reply_text(
            "Usage: /cancel <job_id>\nUse /list to see job IDs."
        )
        return
    job_id = ctx.args[0]
    job = ctx.application.scheduler.get_job(job_id)
    if not job:
        await update.message.reply_text("❌ Reminder not found (it may have already fired).")
        return
    job.remove()
    delete_reminder(job_id)
    await update.message.reply_text("🗑️ Reminder cancelled.")

# ── List commands ─────────────────────────────────────────────────────────────
async def cmd_lists(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    await handle_list_action(update, "show_all_lists", {})

async def cmd_show(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not ctx.args:
        await update.message.reply_text("Usage: /show <list name>")
        return
    await handle_list_action(update, "show_list", {"list": " ".join(ctx.args)})

async def cmd_newlist(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not ctx.args:
        await update.message.reply_text("Usage: /newlist <list name>")
        return
    await handle_list_action(update, "create_list", {"list": " ".join(ctx.args)})

async def cmd_clearlist(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not ctx.args:
        await update.message.reply_text("Usage: /clearlist <list name>")
        return
    await handle_list_action(update, "clear_list", {"list": " ".join(ctx.args)})

async def cmd_deletelist(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not ctx.args:
        await update.message.reply_text("Usage: /deletelist <list name>")
        return
    await handle_list_action(update, "delete_list", {"list": " ".join(ctx.args)})

async def handle_list_action(update: Update, intent: str, parsed: dict):
    """Handle a list-related intent extracted by the LLM."""
    list_name = (parsed.get("list") or "").strip()
    item = (parsed.get("item") or "").strip()

    if intent == "show_all_lists":
        rows = all_lists()
        if not rows:
            await update.message.reply_text("📭 You don't have any lists yet.")
            return
        lines = [f"• *{name}* ({count})" for name, count in rows]
        await update.message.reply_text(
            "🗂️ Your lists:\n\n" + "\n".join(lines),
            parse_mode="Markdown",
        )
        return

    if not list_name:
        await update.message.reply_text("🤔 I couldn't tell which list you meant.")
        return

    if intent == "add_item":
        if not item:
            await update.message.reply_text("🤔 I couldn't tell what to add to the list.")
            return
        display = add_item(list_name, item)
        _, items = get_list(display)
        await update.message.reply_text(
            f"✅ Added _{item}_ to *{display}* ({len(items)} item(s)).",
            parse_mode="Markdown",
        )
    elif intent == "create_list":
        created = create_list(list_name)
        if created:
            await update.message.reply_text(f"🆕 Created list *{list_name.strip()}*.", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"ℹ️ List *{list_name.strip()}* already exists.", parse_mode="Markdown")
    elif intent == "show_list":
        display, items = get_list(list_name)
        if display is None:
            await update.message.reply_text(f"❌ No list named *{list_name.strip()}*.", parse_mode="Markdown")
            return
        if not items:
            await update.message.reply_text(f"📭 *{display}* is empty.", parse_mode="Markdown")
            return
        lines = [f"{i}. {it}" for i, it in enumerate(items, 1)]
        await update.message.reply_text(
            f"📋 *{display}*:\n\n" + "\n".join(lines),
            parse_mode="Markdown",
        )
    elif intent == "clear_list":
        if clear_list(list_name):
            await update.message.reply_text(f"🧹 Cleared all items from *{list_name.strip()}*.", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ No list named *{list_name.strip()}*.", parse_mode="Markdown")
    elif intent == "delete_list":
        if delete_list(list_name):
            await update.message.reply_text(f"🗑️ Deleted list *{list_name.strip()}*.", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ No list named *{list_name.strip()}*.", parse_mode="Markdown")

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return

    text = update.message.text.strip()
    tz = ZoneInfo(TIMEZONE)
    now = datetime.now(tz)

    ds_settings = {
        "PREFER_DATES_FROM": "future",
        "TIMEZONE": TIMEZONE,
        "RETURN_AS_TIMEZONE_AWARE": True,
        "RELATIVE_BASE": now,
    }

    # Try LLM first; fall back to search_dates for reminders
    fire_at = None
    reminder_msg = None

    parsed = await parse_with_llm(text)
    if parsed and parsed.get("intent") in LIST_INTENTS:
        await handle_list_action(update, parsed["intent"], parsed)
        return

    when_str = parsed.get("when") if parsed else None
    what_str = parsed.get("what") if parsed else None
    if when_str:
        fire_at = dateparser.parse(when_str, settings=ds_settings)
        reminder_msg = what_str

    if not fire_at or fire_at <= now:
        results = search_dates(text, settings=ds_settings)
        fire_at = results[0][1] if results else None
        reminder_msg = None  # fall through to stripped text below

    if not fire_at or fire_at <= now:
        await update.message.reply_text(
            "🤔 I couldn't figure out when you want the reminder.\n"
            "Try something like:\n"
            "  • remind me in 30 minutes to stretch\n"
            "  • remind me tomorrow at 8am to check email"
        )
        return

    # If LLM didn't provide the message, strip common reminder preamble
    if not reminder_msg:
        reminder_msg = text
        for prefix in (
            "remind me to ", "remind me that ", "remind me ",
            "set a reminder to ", "set a reminder for ", "set reminder to ",
            "reminder to ", "reminder: ", "reminder ",
        ):
            if reminder_msg.lower().startswith(prefix):
                reminder_msg = reminder_msg[len(prefix):]
                break

    import uuid
    job_id = f"r_{uuid.uuid4().hex[:8]}"

    ctx.application.scheduler.add_job(
        fire_reminder,
        trigger="date",
        run_date=fire_at,
        id=job_id,
        kwargs={
            "chat_id": ALLOWED_ID,
            "job_id": job_id,
            "message": reminder_msg,
        },
    )
    save_reminder(job_id, reminder_msg, fire_at)

    local_str = fire_at.astimezone(tz).strftime("%a %d %b %Y at %H:%M")
    await update.message.reply_text(
        f"✅ Got it! I'll remind you on *{local_str}*:\n_{reminder_msg}_",
        parse_mode="Markdown",
    )
    log.info("Scheduled reminder %s at %s", job_id, fire_at)

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    logging.getLogger().setLevel(logging.INFO)
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    os.makedirs("/data", exist_ok=True)
    init_db()

    jobstores = {"default": SQLAlchemyJobStore(url=JOBSTORE_URL)}
    scheduler = AsyncIOScheduler(jobstores=jobstores, timezone=TIMEZONE)
    scheduler.start()

    global _app
    _app = ApplicationBuilder().token(BOT_TOKEN).build()
    _app.scheduler = scheduler

    _app.add_handler(CommandHandler("start",  cmd_start))
    _app.add_handler(CommandHandler("help",   cmd_help))
    _app.add_handler(CommandHandler("list",   cmd_list))
    _app.add_handler(CommandHandler("cancel", cmd_cancel))
    _app.add_handler(CommandHandler("lists",      cmd_lists))
    _app.add_handler(CommandHandler("show",       cmd_show))
    _app.add_handler(CommandHandler("newlist",    cmd_newlist))
    _app.add_handler(CommandHandler("clearlist",  cmd_clearlist))
    _app.add_handler(CommandHandler("deletelist", cmd_deletelist))
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    log.info("Bot started. Allowed chat ID: %s | Timezone: %s | Ollama: %s | Model: %s", ALLOWED_ID, TIMEZONE, OLLAMA_URL, OLLAMA_MODEL)
    _app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
