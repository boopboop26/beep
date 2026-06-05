"""
handlers/archiver.py

Part 3: Archiver Core — User-facing commands for setting up forwarding.

Commands:
  /archive          — Set up archiving (select source/destination)
  /setdest          — Set destination chat
  /liveforward      — Toggle live forwarding
  /forwardhistory   — Forward old messages with filters
"""
import logging
from datetime import datetime

from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes, ConversationHandler, CommandHandler, CallbackQueryHandler

from archiver.forwarder import ForwardingEngine
from archiver.topic_manager import TopicManager
from auth.session_manager import SessionManager
from database.mongodb import db, log_action
from middleware.subscription_gate import subscription_required

logger = logging.getLogger(__name__)

# Conversation states
SELECT_SOURCE = 0
SELECT_DESTINATION = 1
CONFIRM_SETUP = 2


@subscription_required
async def archive_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Start the archive setup flow.
    User selects source and destination chats.
    """
    user_id = update.effective_user.id

    if not await SessionManager.is_logged_in(user_id):
        await update.message.reply_text(
            "🔑 You need to log in first.\\n\\nUse /login to connect your Telegram account."
        )
        return ConversationHandler.END

    # Fetch user's chats from DB
    chats = await db.chats.find({"user_id": user_id}).to_list(None)
    if not chats:
        await update.message.reply_text(
            "📭 No chats found. Use /mychats to sync your chats first."
        )
        return ConversationHandler.END

    # Build keyboard
    buttons = []
    for i, chat in enumerate(chats[:10], start=1):  # Limit to 10 for UI
        buttons.append([
            InlineKeyboardButton(
                f"{chat['chat_name']} ({chat['chat_type']})",
                callback_data=f"src_{chat['chat_id']}"
            )
        ])

    keyboard = InlineKeyboardMarkup(buttons)
    await update.message.reply_text(
        "📦 *Archive Setup*\\n\\n"
        "Select a source chat to archive from:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
    return SELECT_SOURCE


async def source_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """User selected a source chat."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    source_chat_id = int(query.data.split("_")[1])

    # Store in context
    context.user_data["source_chat_id"] = source_chat_id

    # Fetch destination chats
    chats = await db.chats.find({"user_id": user_id}).to_list(None)
    buttons = []
    for i, chat in enumerate(chats[:10], start=1):
        buttons.append([
            InlineKeyboardButton(
                f"{chat['chat_name']} ({chat['chat_type']})",
                callback_data=f"dst_{chat['chat_id']}"
            )
        ])

    keyboard = InlineKeyboardMarkup(buttons)
    await query.edit_message_text(
        "📍 *Select Destination*\\n\\n"
        "Where should messages be forwarded to?",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
    return SELECT_DESTINATION


async def destination_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """User selected a destination chat."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    destination_chat_id = int(query.data.split("_")[1])

    # Store in context
    context.user_data["destination_chat_id"] = destination_chat_id

    source_chat_id = context.user_data["source_chat_id"]

    # Fetch chat details
    source_chat = await db.chats.find_one({"user_id": user_id, "chat_id": source_chat_id})
    dest_chat = await db.chats.find_one({"user_id": user_id, "chat_id": destination_chat_id})

    # Confirm
    await query.edit_message_text(
        f"✅ *Confirm Setup*\\n\\n"
        f"📤 Source: {source_chat['chat_name']}\\n"
        f"📥 Destination: {dest_chat['chat_name']}\\n\\n"
        f"Ready to start archiving?",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Confirm", callback_data="confirm_archive"),
                InlineKeyboardButton("❌ Cancel", callback_data="cancel_archive"),
            ]
        ]),
    )
    return CONFIRM_SETUP


async def confirm_archive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Confirm and save the archive setup."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    source_chat_id = context.user_data["source_chat_id"]
    destination_chat_id = context.user_data["destination_chat_id"]

    # Fetch chat details
    source_chat = await db.chats.find_one({"user_id": user_id, "chat_id": source_chat_id})
    dest_chat = await db.chats.find_one({"user_id": user_id, "chat_id": destination_chat_id})

    # Set up archiving
    result = await ForwardingEngine.set_source_chat(
        user_id,
        source_chat_id,
        source_chat["chat_name"],
        source_chat["chat_type"],
    )

    if not result["ok"]:
        await query.edit_message_text(f"❌ Error: {result['error']}")
        return ConversationHandler.END

    result = await ForwardingEngine.set_destination_chat(
        user_id,
        destination_chat_id,
        dest_chat["chat_name"],
        dest_chat["chat_type"],
    )

    if not result["ok"]:
        await query.edit_message_text(f"❌ Error: {result['error']}")
        return ConversationHandler.END

    # Log action
    await log_action(user_id, "archive_setup", {
        "source_chat_id": source_chat_id,
        "destination_chat_id": destination_chat_id,
    })

    await query.edit_message_text(
        "✅ *Archive Setup Complete!*\\n\\n"
        f"📤 Source: {source_chat['chat_name']}\\n"
        f"📥 Destination: {dest_chat['chat_name']}\\n\\n"
        "Use /liveforward to enable live forwarding or /forwardhistory to archive old messages.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def cancel_archive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel archive setup."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("❌ Archive setup cancelled.")
    return ConversationHandler.END


@subscription_required
async def liveforward_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle live forwarding for a source chat."""
    user_id = update.effective_user.id

    # Fetch source chats
    sources = await db.chats.find({"user_id": user_id, "role": "source"}).to_list(None)
    if not sources:
        await update.message.reply_text(
            "📭 No source chats configured. Use /archive to set one up."
        )
        return

    buttons = []
    for source in sources:
        status = "🟢 ON" if source.get("live_forwarding") else "🔴 OFF"
        buttons.append([
            InlineKeyboardButton(
                f"{source['chat_name']} {status}",
                callback_data=f"toggle_live_{source['chat_id']}"
            )
        ])

    keyboard = InlineKeyboardMarkup(buttons)
    await update.message.reply_text(
        "🔄 *Live Forwarding*\\n\\n"
        "Click a chat to toggle live forwarding:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


async def toggle_live_forward(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle live forwarding for a specific chat."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    chat_id = int(query.data.split("_")[2])

    # Get current state
    chat = await db.chats.find_one({"user_id": user_id, "chat_id": chat_id})
    current_state = chat.get("live_forwarding", False)

    # Toggle
    result = await ForwardingEngine.toggle_live_forwarding(
        user_id,
        chat_id,
        not current_state,
    )

    if result["ok"]:
        new_status = "🟢 enabled" if not current_state else "🔴 disabled"
        await query.answer(f"Live forwarding {new_status}", show_alert=True)
        await log_action(user_id, "toggle_live_forward", {"chat_id": chat_id, "enabled": not current_state})
    else:
        await query.answer(f"❌ Error: {result['error']}", show_alert=True)


# Conversation handler for /archive
archive_conversation = ConversationHandler(
    entry_points=[CommandHandler("archive", archive_handler)],
    states={
        SELECT_SOURCE: [CallbackQueryHandler(source_selected, pattern="^src_")],
        SELECT_DESTINATION: [CallbackQueryHandler(destination_selected, pattern="^dst_")],
        CONFIRM_SETUP: [
            CallbackQueryHandler(confirm_archive, pattern="^confirm_archive$"),
            CallbackQueryHandler(cancel_archive, pattern="^cancel_archive$"),
        ],
    },
    fallbacks=[],
    allow_reentry=True,
)

