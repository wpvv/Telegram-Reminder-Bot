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

# ── LLM parsing ───────────────────────────────────────────────────────────────
_SYSTEM_PROMPT = (
    'You extract a future time and a short task from reminder text. '
    'Output only JSON: {"when":"<future time expression>","what":"<task only, no time words>"}.'
)

_FEW_SHOT = (
    'Text: "remind me tomorrow at 9am to call dentist"\n'
    '{"when":"tomorrow at 9am","what":"call dentist"}\n'
    'Text: "in 30 minutes stretch"\n'
    '{"when":"in 30 minutes","what":"stretch"}\n'
    'Text: "ping me on friday at 6pm to buy groceries"\n'
    '{"when":"friday at 6pm","what":"buy groceries"}\n'
)

async def parse_with_llm(text: str) -> tuple[str | None, str | None]:
    """Returns (when_str, what_str) using Ollama, or (None, None) on failure."""
    if not OLLAMA_URL:
        return None, None
    prompt = f'{_FEW_SHOT}Text: "{text}"\n'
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
                        "num_ctx": 512,
                        "num_predict": 80,
                    },
                },
            )
            resp.raise_for_status()
            raw = resp.json()["response"]
            log.warning("LLM raw response: %r", raw)
            data = json.loads(raw)
            when = data.get("when") or None
            what = data.get("what") or None
            log.warning("LLM parsed: when=%r what=%r", when, what)
            return when, what
    except Exception as exc:
        log.warning("LLM parse failed: %s%s | raw=%r", type(exc).__name__, f": {exc}" if str(exc) else "", locals().get("raw", "<no response>"))
        return None, None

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
        "👋 Hi! I'm your personal reminder bot.\n\n"
        "Just tell me when and what, for example:\n"
        "  • remind me tomorrow at 9am to call the dentist\n"
        "  • remind me in 2 hours to take medication\n"
        "  • remind me on Friday at 18:00 to buy groceries\n\n"
        "Commands:\n"
        "  /list   — show upcoming reminders\n"
        "  /cancel — cancel a reminder\n"
        "  /help   — show this message"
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

    # Try LLM first; fall back to search_dates
    fire_at = None
    reminder_msg = None

    when_str, what_str = await parse_with_llm(text)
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
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    log.info("Bot started. Allowed chat ID: %s | Timezone: %s | Ollama: %s | Model: %s", ALLOWED_ID, TIMEZONE, OLLAMA_URL, OLLAMA_MODEL)
    _app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
