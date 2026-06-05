"""
handlers/chats.py

Chat management commands:
  /mychats  — List all user's Telegram dialogs with multi-select inline UI
  /chats    — Show currently selected source/destination chats

The multi-select flow:
  1. /mychats fetches dialogs via Telethon and renders them as inline buttons.
  2. Each button toggles selected/deselected state stored in Redis.
  3. A "✅ Done" button saves the selection to MongoDB.

Display format:
  "Chat Name (ID: 123456789) - Type: group/channel/private"
"""
import json
import logging
from datetime import datetime, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, CallbackQueryHandler

from auth.session_manager import SessionManager
from database.mongodb import db, upsert_user
from database.redis_client import redis
from middleware.subscription_gate import subscription_required

logger = logging.getLogger(__name__)

# Redis key for pending chat selections (TTL: 10 minutes)
_SEL_TTL = 600
_SEL_KEY = "chatsel:{user_id}"

# Max dialogs to fetch and display
MAX_DIALOGS = 100
# Max buttons per Telegram inline keyboard message (Telegram limit: 100 buttons)
BUTTONS_PER_PAGE = 20


# ── Helpers ────────────────────────────────────────────────────────────────────

def _chat_type_label(entity) -> str:
    from telethon.tl.types import User, Chat, Channel
    if isinstance(entity, User):
        return "private"
    if isinstance(entity, Chat):
        return "group"
    if isinstance(entity, Channel):
        return "channel" if getattr(entity, "broadcast", False) else "supergroup"
    return "unknown"


def _chat_icon(chat_type: str) -> str:
    return {
        "private": "👤",
        "group": "👥",
        "supergroup": "👥",
        "channel": "📢",
    }.get(chat_type, "💬")


async def _get_selection(user_id: int) -> set:
    """Load the current in-progress selection from Redis."""
    key = _SEL_KEY.format(user_id=user_id)
    raw = await redis.get(key)
    if raw:
        return set(json.loads(raw))
    return set()


async def _save_selection(user_id: int, selected: set) -> None:
    """Persist the in-progress selection to Redis."""
    key = _SEL_KEY.format(user_id=user_id)
    await redis.setex(key, _SEL_TTL, json.dumps(list(selected)))


async def _clear_selection(user_id: int) -> None:
    key = _SEL_KEY.format(user_id=user_id)
    await redis.delete(key)


def _build_keyboard(dialogs: list, selected: set, page: int = 0) -> InlineKeyboardMarkup:
    """
    Build an inline keyboard for the chat selection UI.

    Each dialog gets a toggle button.  Selected chats show a ✅ prefix.
    Navigation buttons appear if there are multiple pages.
    A "✅ Done" button finalises the selection.
    """
    start = page * BUTTONS_PER_PAGE
    end = start + BUTTONS_PER_PAGE
    page_dialogs = dialogs[start:end]

    buttons = []
    for dialog in page_dialogs:
        entity = dialog.entity
        chat_id = str(entity.id)
        name = dialog.name or f"Chat {entity.id}"
        chat_type = _chat_type_label(entity)
        icon = _chat_icon(chat_type)
        is_selected = chat_id in selected
        label = f"{'✅' if is_selected else '☐'} {icon} {name}"
        # Truncate long names
        if len(label) > 60:
            label = label[:57] + "…"
        buttons.append([InlineKeyboardButton(
            label,
            callback_data=f"chatsel:toggle:{chat_id}:{page}",
        )])

    # Navigation row
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"chatsel:page:{page - 1}"))
    total_pages = (len(dialogs) + BUTTONS_PER_PAGE - 1) // BUTTONS_PER_PAGE
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"chatsel:page:{page + 1}"))
    if nav:
        buttons.append(nav)

    # Action row
    sel_count = len(selected)
    buttons.append([
        InlineKeyboardButton(
            f"✅ Done ({sel_count} selected)",
            callback_data="chatsel:done",
        ),
        InlineKeyboardButton("❌ Cancel", callback_data="chatsel:cancel"),
    ])

    return InlineKeyboardMarkup(buttons)


# ── /mychats ───────────────────────────────────────────────────────────────────

@subscription_required
async def mychats_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Fetch the user's Telegram dialogs and present a multi-select UI.
    """
    user_id = update.effective_user.id

    if not await SessionManager.is_logged_in(user_id):
        await update.message.reply_text(
            "🔑 You need to log in first.\n\nUse /login to connect your Telegram account."
        )
        return

    await update.message.reply_text("⏳ Fetching your chats…")

    client = await SessionManager.get_client(user_id)
    if not client:
        await update.message.reply_text(
            "⚠️ Could not restore your session. Please /login again."
        )
        return

    try:
        dialogs = await client.get_dialogs(limit=MAX_DIALOGS)
    except Exception as e:
        logger.error(f"get_dialogs failed for user {user_id}: {e}")
        await update.message.reply_text(
            "❌ Failed to fetch chats. Please try again or /login again."
        )
        await client.disconnect()
        return
    finally:
        await client.disconnect()

    if not dialogs:
        await update.message.reply_text("📭 No chats found.")
        return

    # Cache dialogs in context for callback handlers
    context.user_data["mychats_dialogs"] = dialogs

    # Load any existing selection
    selected = await _get_selection(user_id)

    keyboard = _build_keyboard(dialogs, selected, page=0)
    total = len(dialogs)

    await update.message.reply_text(
        f"💬 *Your Chats* ({total} found)\n\n"
        "Select the chats you want to use as *source* for archiving.\n"
        "Tap a chat to toggle it, then tap *Done* when finished.",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


# ── /chats ─────────────────────────────────────────────────────────────────────

@subscription_required
async def chats_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the user's currently saved source and destination chats."""
    user_id = update.effective_user.id

    source_cursor = db.chats.find({"user_id": user_id, "role": "source"})
    dest_cursor = db.chats.find({"user_id": user_id, "role": "destination"})

    sources = await source_cursor.to_list(length=50)
    destinations = await dest_cursor.to_list(length=50)

    lines = ["📋 *Your Configured Chats*\n"]

    if sources:
        lines.append("📥 *Source chats* (archive from):")
        for chat in sources:
            icon = _chat_icon(chat.get("chat_type", ""))
            lines.append(
                f"  {icon} {chat['title']} "
                f"(ID: `{chat['chat_id']}`) — {chat.get('chat_type', '?')}"
            )
    else:
        lines.append("📥 *Source chats:* _none selected_")

    lines.append("")

    if destinations:
        lines.append("📤 *Destination chats* (archive to):")
        for chat in destinations:
            icon = _chat_icon(chat.get("chat_type", ""))
            lines.append(
                f"  {icon} {chat['title']} "
                f"(ID: `{chat['chat_id']}`) — {chat.get('chat_type', '?')}"
            )
    else:
        lines.append("📤 *Destination chats:* _none selected_")

    lines.append("\nUse /mychats to update your selection.")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ── Callback query handler ─────────────────────────────────────────────────────

async def chatsel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle all chatsel:* callback queries from the multi-select keyboard."""
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    data = query.data  # e.g. "chatsel:toggle:123456:0"

    dialogs = context.user_data.get("mychats_dialogs")
    if not dialogs:
        await query.edit_message_text(
            "⚠️ Session expired. Please run /mychats again."
        )
        return

    parts = data.split(":")

    if parts[1] == "toggle":
        chat_id = parts[2]
        page = int(parts[3]) if len(parts) > 3 else 0

        selected = await _get_selection(user_id)
        if chat_id in selected:
            selected.discard(chat_id)
        else:
            selected.add(chat_id)
        await _save_selection(user_id, selected)

        keyboard = _build_keyboard(dialogs, selected, page=page)
        await query.edit_message_reply_markup(reply_markup=keyboard)

    elif parts[1] == "page":
        page = int(parts[2])
        selected = await _get_selection(user_id)
        keyboard = _build_keyboard(dialogs, selected, page=page)
        await query.edit_message_reply_markup(reply_markup=keyboard)

    elif parts[1] == "done":
        selected = await _get_selection(user_id)
        await _clear_selection(user_id)

        if not selected:
            await query.edit_message_text(
                "ℹ️ No chats selected. Use /mychats to try again."
            )
            return

        # Build a lookup map from the cached dialogs
        dialog_map = {}
        for dialog in dialogs:
            entity = dialog.entity
            dialog_map[str(entity.id)] = dialog

        saved = 0
        from database.mongodb import new_chat_doc
        from telethon.tl.types import User, Chat, Channel

        for chat_id_str in selected:
            dialog = dialog_map.get(chat_id_str)
            if not dialog:
                continue

            entity = dialog.entity
            chat_type = _chat_type_label(entity)
            title = dialog.name or f"Chat {entity.id}"

            chat_doc = new_chat_doc(
                user_id=user_id,
                chat_id=entity.id,
                chat_type=chat_type,
                title=title,
                role="source",
            )
            try:
                await db.chats.update_one(
                    {"user_id": user_id, "chat_id": entity.id},
                    {"$set": chat_doc},
                    upsert=True,
                )
                saved += 1
            except Exception as e:
                logger.warning(f"Could not save chat {entity.id} for user {user_id}: {e}")

        await query.edit_message_text(
            f"✅ *{saved} chat(s) saved* as source chats.\n\n"
            "Use /chats to review your selection, or /archive to set up forwarding.",
            parse_mode="Markdown",
        )

    elif parts[1] == "cancel":
        await _clear_selection(user_id)
        await query.edit_message_text("❌ Chat selection cancelled.")


# ── Handler registration helper ────────────────────────────────────────────────

def register_chat_handlers(app) -> None:
    """Register all chat-related handlers on the Application."""
    from telegram.ext import CommandHandler
    app.add_handler(CommandHandler("mychats", mychats_handler))
    app.add_handler(CommandHandler("chats", chats_handler))
    app.add_handler(CallbackQueryHandler(chatsel_callback, pattern=r"^chatsel:"))
