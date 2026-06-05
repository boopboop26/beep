"""
handlers/archiver.py

Part 3: Archiver Core — command handlers.

Commands:
  /setsource      — Select source chat(s) to archive from
  /settarget      — Select destination chat(s) to forward to
  /startarchive   — Start live forwarding for a configured job
  /stoparchive    — Stop live forwarding
  /archivehistory — Archive old messages with optional filters
  /setdefault     — Set default destination chat
  /settimer       — Set delay between forwarded messages (seconds)
  /archivejobs    — List active/recent archive jobs

All commands require the user to be logged in via /login.
"""
import logging
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ContextTypes,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

from auth.session_manager import SessionManager
from database.mongodb import db, upsert_user, log_action, new_chat_doc
from middleware.subscription_gate import subscription_required
from models.archive_job import new_archive_job_doc
from services.message_handler import LiveSessionManager
from services.session_manager import pool

logger = logging.getLogger(__name__)

# ── Conversation states ────────────────────────────────────────────────────────
(
    AWAIT_SOURCE_CHAT,
    AWAIT_TARGET_CHAT,
    AWAIT_TIMER_VALUE,
    AWAIT_HISTORY_FILTER,
) = range(4)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _login_required_msg() -> str:
    return "🔑 You need to log in first.\n\nUse /login to connect your Telegram account."


async def _require_login(update: Update, user_id: int) -> bool:
    """Send login prompt and return False if user is not logged in."""
    if not await SessionManager.is_logged_in(user_id):
        await update.message.reply_text(_login_required_msg())
        return False
    return True


async def _get_user_chats(user_id: int, role: str) -> list:
    """Fetch saved chats for a user by role (source/destination)."""
    cursor = db.chats.find({"user_id": user_id, "role": role, "is_active": True})
    return await cursor.to_list(length=50)


def _format_chat_list(chats: list) -> str:
    if not chats:
        return "_None configured_"
    lines = []
    for c in chats:
        lines.append(
            f"• {c['title']} (ID: `{c['chat_id']}`) — {c.get('chat_type', '?')}"
        )
    return "\n".join(lines)


def _build_chat_select_keyboard(chats: list, selected_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """Build a one-of-many selection keyboard for chats."""
    buttons = []
    for chat in chats:
        label = chat["title"]
        if len(label) > 50:
            label = label[:47] + "…"
        is_sel = selected_id and chat["chat_id"] == selected_id
        prefix = "✅ " if is_sel else ""
        buttons.append([InlineKeyboardButton(
            f"{prefix}{label}",
            callback_data=f"archcfg:select:{chat['chat_id']}",
        )])
    buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="archcfg:cancel")])
    return InlineKeyboardMarkup(buttons)


# ── /setsource ─────────────────────────────────────────────────────────────────

@subscription_required
async def setsource_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /setsource — Show the user's saved chats and let them pick a source.

    If args are provided (/setsource 123456789), set directly.
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    # Direct ID argument
    if context.args:
        raw = context.args[0]
        if raw.lstrip("-").isdigit():
            chat_id = int(raw)
            await db.chats.update_one(
                {"user_id": user_id, "chat_id": chat_id},
                {"$set": {"role": "source", "is_active": True,
                          "updated_at": datetime.now(timezone.utc)}},
                upsert=False,
            )
            context.user_data["source_chat_id"] = chat_id
            await update.message.reply_text(
                f"✅ Source chat set to `{chat_id}`.\n\n"
                "Now use /settarget to set the destination.",
                parse_mode="Markdown",
            )
            return

    chats = await _get_user_chats(user_id, "source")
    if not chats:
        await update.message.reply_text(
            "📭 You have no source chats saved.\n\n"
            "Use /mychats to select chats from your Telegram account first."
        )
        return

    keyboard = _build_chat_select_keyboard(
        chats, context.user_data.get("source_chat_id")
    )
    await update.message.reply_text(
        "📥 *Select Source Chat*\n\n"
        "Choose the chat you want to archive *from*:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
    context.user_data["archcfg_mode"] = "source"


# ── /settarget ─────────────────────────────────────────────────────────────────

@subscription_required
async def settarget_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /settarget — Pick a destination chat for forwarding.
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    if context.args:
        raw = context.args[0]
        if raw.lstrip("-").isdigit():
            chat_id = int(raw)
            context.user_data["target_chat_id"] = chat_id
            await update.message.reply_text(
                f"✅ Target chat set to `{chat_id}`.\n\n"
                "Use /startarchive to begin live forwarding.",
                parse_mode="Markdown",
            )
            return

    # Show destination chats (role=destination) + source chats as options
    dest_chats = await _get_user_chats(user_id, "destination")
    src_chats = await _get_user_chats(user_id, "source")
    all_chats = {c["chat_id"]: c for c in dest_chats + src_chats}.values()
    chats = list(all_chats)

    if not chats:
        await update.message.reply_text(
            "📭 You have no chats saved.\n\n"
            "Use /mychats to select chats from your Telegram account first."
        )
        return

    keyboard = _build_chat_select_keyboard(
        chats, context.user_data.get("target_chat_id")
    )
    await update.message.reply_text(
        "📤 *Select Target Chat*\n\n"
        "Choose the chat you want to archive *to*:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
    context.user_data["archcfg_mode"] = "target"


# ── /startarchive ──────────────────────────────────────────────────────────────

@subscription_required
async def startarchive_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /startarchive — Create an archive job and start live forwarding.

    Requires source and target to be set via /setsource and /settarget.
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    source_id = context.user_data.get("source_chat_id")
    target_id = context.user_data.get("target_chat_id")
    timer = context.user_data.get("timer_seconds", 1.0)

    if not source_id or not target_id:
        await update.message.reply_text(
            "⚠️ Please configure source and target first:\n\n"
            "1. /setsource — pick the chat to archive from\n"
            "2. /settarget — pick the chat to archive to\n"
            "3. /startarchive — start live forwarding"
        )
        return

    # Check for an existing active job for this pair
    existing = await db.archive_jobs.find_one({
        "user_id": user_id,
        "source_chat_id": source_id,
        "target_chat_id": target_id,
        "status": "active",
    })
    if existing:
        await update.message.reply_text(
            "ℹ️ Live forwarding is already active for this source→target pair.\n\n"
            "Use /stoparchive to stop it first."
        )
        return

    # Create the job document
    job_doc = new_archive_job_doc(
        user_id=user_id,
        source_chat_id=source_id,
        target_chat_id=target_id,
        is_live=True,
        timer_seconds=timer,
    )
    result = await db.archive_jobs.insert_one(job_doc)
    job_doc["_id"] = result.inserted_id

    # Start live session
    started = await LiveSessionManager.start(user_id, job_doc)
    if not started:
        await db.archive_jobs.delete_one({"_id": result.inserted_id})
        await update.message.reply_text(
            "❌ Could not start live forwarding. "
            "Please /login again and retry."
        )
        return

    await log_action(user_id, "archive_started", {
        "job_id": str(result.inserted_id),
        "source_chat_id": source_id,
        "target_chat_id": target_id,
    })

    await update.message.reply_text(
        "✅ *Live forwarding started!*\n\n"
        f"📥 Source: `{source_id}`\n"
        f"📤 Target: `{target_id}`\n"
        f"⏱ Timer: {timer}s between messages\n\n"
        "New messages in the source chat will be forwarded automatically.\n"
        "Use /stoparchive to stop.",
        parse_mode="Markdown",
    )


# ── /stoparchive ───────────────────────────────────────────────────────────────

@subscription_required
async def stoparchive_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /stoparchive — Stop live forwarding.

    /stoparchive        — stop all active jobs
    /stoparchive <id>   — stop a specific job by ID
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    if context.args:
        job_id = context.args[0]
        stopped = await LiveSessionManager.stop(user_id, job_id)
        if stopped:
            await update.message.reply_text(f"✅ Job `{job_id}` stopped.", parse_mode="Markdown")
        else:
            await update.message.reply_text(
                f"⚠️ No active job found with ID `{job_id}`.", parse_mode="Markdown"
            )
        return

    count = await LiveSessionManager.stop_all(user_id)
    if count:
        await update.message.reply_text(
            f"✅ Stopped {count} active forwarding job(s).\n\n"
            "Use /startarchive to resume."
        )
    else:
        await update.message.reply_text("ℹ️ No active forwarding jobs to stop.")

    await log_action(user_id, "archive_stopped", {"count": count})


# ── /archivehistory ────────────────────────────────────────────────────────────

@subscription_required
async def archivehistory_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /archivehistory — Archive historical messages from source to target.

    Optional args:
      /archivehistory photos          — only photos
      /archivehistory videos          — only videos
      /archivehistory audio           — only audio
      /archivehistory documents       — only documents
      /archivehistory voice           — only voice messages
      /archivehistory all             — everything (default)
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    source_id = context.user_data.get("source_chat_id")
    target_id = context.user_data.get("target_chat_id")

    if not source_id or not target_id:
        await update.message.reply_text(
            "⚠️ Please set source and target first:\n\n"
            "/setsource — pick source chat\n"
            "/settarget — pick target chat"
        )
        return

    # Parse file type filter from args
    valid_types = {"photos": "photo", "videos": "video", "audio": "audio",
                   "documents": "document", "voice": "voice", "all": "all"}
    file_types = ["all"]
    if context.args:
        arg = context.args[0].lower()
        mapped = valid_types.get(arg)
        if mapped:
            file_types = [mapped]
        else:
            await update.message.reply_text(
                "❌ Unknown filter. Valid options: photos, videos, audio, documents, voice, all"
            )
            return

    timer = context.user_data.get("timer_seconds", 1.0)

    # Create the job
    job_doc = new_archive_job_doc(
        user_id=user_id,
        source_chat_id=source_id,
        target_chat_id=target_id,
        is_live=False,
        timer_seconds=timer,
        filters={"file_types": file_types, "date_from": None, "date_to": None},
    )
    result = await db.archive_jobs.insert_one(job_doc)
    job_doc["_id"] = result.inserted_id

    progress_msg = await update.message.reply_text(
        f"⏳ Starting history archive…\n"
        f"📥 Source: `{source_id}`\n"
        f"📤 Target: `{target_id}`\n"
        f"🔍 Filter: {', '.join(file_types)}",
        parse_mode="Markdown",
    )

    # Build progress callback that edits the status message
    async def progress_callback(current: int, total, status_msg: str):
        try:
            total_str = f"/{total}" if total else ""
            await progress_msg.edit_text(
                f"{status_msg}\n\n"
                f"📥 Source: `{source_id}`\n"
                f"📤 Target: `{target_id}`",
                parse_mode="Markdown",
            )
        except Exception:
            pass

    # Run the archiver in the background so the handler returns immediately
    import asyncio
    from services.history_archiver import HistoryArchiver

    client = await pool.get(user_id)
    if not client:
        await progress_msg.edit_text(
            "❌ Could not connect your account. Please /login again."
        )
        return

    archiver = HistoryArchiver(
        client=client,
        job_doc=job_doc,
        progress_callback=progress_callback,
    )

    asyncio.create_task(archiver.run())

    await log_action(user_id, "history_archive_started", {
        "job_id": str(result.inserted_id),
        "source_chat_id": source_id,
        "target_chat_id": target_id,
        "file_types": file_types,
    })


# ── /setdefault ────────────────────────────────────────────────────────────────

@subscription_required
async def setdefault_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /setdefault <chat_id> — Set the default destination chat for all archive jobs.
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    if not context.args:
        user = await db.users.find_one({"user_id": user_id})
        current = user.get("default_destination") if user else None
        await update.message.reply_text(
            f"📍 *Default Destination*\n\n"
            f"Current: `{current or 'not set'}`\n\n"
            "Usage: `/setdefault <chat_id>`",
            parse_mode="Markdown",
        )
        return

    raw = context.args[0]
    if not raw.lstrip("-").isdigit():
        await update.message.reply_text("❌ Please provide a valid chat ID (number).")
        return

    chat_id = int(raw)
    await upsert_user(user_id, {"default_destination": chat_id})
    context.user_data["target_chat_id"] = chat_id

    await update.message.reply_text(
        f"✅ Default destination set to `{chat_id}`.",
        parse_mode="Markdown",
    )


# ── /settimer ──────────────────────────────────────────────────────────────────

@subscription_required
async def settimer_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /settimer <seconds> — Set the delay between forwarded messages.

    Range: 0–300 seconds. Default: 1 second.
    """
    user_id = update.effective_user.id
    if not await _require_login(update, user_id):
        return

    if not context.args:
        current = context.user_data.get("timer_seconds", 1.0)
        await update.message.reply_text(
            f"⏱ *Message Timer*\n\n"
            f"Current delay: `{current}` second(s)\n\n"
            "Usage: `/settimer <seconds>` (0–300)",
            parse_mode="Markdown",
        )
        return

    try:
        seconds = float(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Please provide a number, e.g. `/settimer 2`",
                                        parse_mode="Markdown")
        return

    if not (0 <= seconds <= 300):
        await update.message.reply_text("❌ Timer must be between 0 and 300 seconds.")
        return

    context.user_data["timer_seconds"] = seconds
    await upsert_user(user_id, {"settings.timer_seconds": seconds})

    await update.message.reply_text(
        f"✅ Timer set to `{seconds}` second(s) between messages.",
        parse_mode="Markdown",
    )


# ── /archivejobs ───────────────────────────────────────────────────────────────

@subscription_required
async def archivejobs_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /archivejobs — List the user's recent archive jobs with status.
    """
    user_id = update.effective_user.id

    cursor = db.archive_jobs.find(
        {"user_id": user_id},
        sort=[("created_at", -1)],
        limit=10,
    )
    jobs = await cursor.to_list(length=10)

    if not jobs:
        await update.message.reply_text(
            "📭 No archive jobs found.\n\n"
            "Use /startarchive or /archivehistory to create one."
        )
        return

    status_icons = {
        "active": "🟢",
        "pending": "🟡",
        "paused": "⏸",
        "completed": "✅",
        "failed": "❌",
        "running": "⏳",
    }

    lines = ["📋 *Your Archive Jobs* (last 10)\n"]
    for job in jobs:
        icon = status_icons.get(job.get("status", ""), "❓")
        job_type = "🔴 Live" if job.get("is_live") else "📜 History"
        lines.append(
            f"{icon} {job_type} | "
            f"`{job['source_chat_id']}` → `{job['target_chat_id']}`\n"
            f"   Forwarded: {job.get('forwarded_count', 0)} | "
            f"Failed: {job.get('failed_count', 0)} | "
            f"ID: `{job['_id']}`"
        )

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ── Callback: chat selection from /setsource and /settarget ───────────────────

async def archcfg_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle archcfg:* callback queries."""
    query = update.callback_query
    await query.answer()

    data = query.data
    parts = data.split(":")

    if parts[1] == "cancel":
        await query.edit_message_text("❌ Cancelled.")
        return

    if parts[1] == "select":
        chat_id = int(parts[2])
        mode = context.user_data.get("archcfg_mode", "source")

        if mode == "source":
            context.user_data["source_chat_id"] = chat_id
            await query.edit_message_text(
                f"✅ Source chat set to `{chat_id}`.\n\n"
                "Now use /settarget to set the destination.",
                parse_mode="Markdown",
            )
        else:
            context.user_data["target_chat_id"] = chat_id
            await query.edit_message_text(
                f"✅ Target chat set to `{chat_id}`.\n\n"
                "Use /startarchive to begin live forwarding, or "
                "/archivehistory to archive old messages.",
                parse_mode="Markdown",
            )


# ── Handler registration helper ────────────────────────────────────────────────

def register_archiver_handlers(app) -> None:
    """Register all archiver command and callback handlers."""
    app.add_handler(CommandHandler("setsource", setsource_handler))
    app.add_handler(CommandHandler("settarget", settarget_handler))
    app.add_handler(CommandHandler("startarchive", startarchive_handler))
    app.add_handler(CommandHandler("stoparchive", stoparchive_handler))
    app.add_handler(CommandHandler("archivehistory", archivehistory_handler))
    app.add_handler(CommandHandler("setdefault", setdefault_handler))
    app.add_handler(CommandHandler("settimer", settimer_handler))
    app.add_handler(CommandHandler("archivejobs", archivejobs_handler))
    app.add_handler(CallbackQueryHandler(archcfg_callback, pattern=r"^archcfg:"))
