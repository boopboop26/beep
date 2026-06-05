"""
ARCHIVER BOT - Main Entry Point
Parts 1–3: Foundation, User Account Login, Archiver Core
"""
import asyncio
import logging
import os
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)
from config.settings import settings
from database.mongodb import init_db
from database.redis_client import init_redis
from middleware.subscription_gate import subscription_required
from handlers.start import start_handler, help_handler
from handlers.admin import admin_handler, add_premium_handler, test_mode_handler
from handlers.auth import login_conversation, logout_handler
from handlers.chats import register_chat_handlers
from handlers.archiver import register_archiver_handlers
from middleware.subscription_gate import handle_subscription_check_callback
from utils.keep_alive import start_keep_alive
from utils.logger import setup_logging

setup_logging()
logger = logging.getLogger(__name__)


async def post_init(application: Application) -> None:
    """Runs after bot is initialized — set up DB, Redis, etc."""
    await init_db()
    await init_redis()
    logger.info("✅ Database and Redis initialized")

    # Set bot commands menu
    from telegram import BotCommand
    commands = [
        BotCommand("start", "Start the bot"),
        BotCommand("help", "Show all commands"),
        BotCommand("login", "Connect your Telegram account"),
        BotCommand("logout", "Disconnect your account"),
        BotCommand("mychats", "List & select your chats"),
        BotCommand("chats", "Show configured archive chats"),
        BotCommand("setsource", "Set source chat to archive from"),
        BotCommand("settarget", "Set target chat to archive to"),
        BotCommand("startarchive", "Start live message forwarding"),
        BotCommand("stoparchive", "Stop live forwarding"),
        BotCommand("archivehistory", "Archive historical messages"),
        BotCommand("archivejobs", "List your archive jobs"),
        BotCommand("settimer", "Set delay between forwarded messages"),
        BotCommand("setdefault", "Set default destination chat"),
        BotCommand("duplicates", "Duplicate checker"),
        BotCommand("premium", "Premium status"),
    ]
    await application.bot.set_my_commands(commands)
    logger.info("✅ Bot commands menu set")


def main() -> None:
    logger.info("🚀 Starting Archiver Bot...")

    app = (
        Application.builder()
        .token(settings.BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # ── Core handlers ──────────────────────────────────────────────────────────
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("help", help_handler))

    # ── Admin handlers ─────────────────────────────────────────────────────────
    app.add_handler(CommandHandler("admintest", admin_handler))
    app.add_handler(CommandHandler("addpremium", add_premium_handler))
    app.add_handler(CommandHandler("testmode", test_mode_handler))

    # ── Part 2: Auth handlers ──────────────────────────────────────────────────
    # login_conversation handles /login, OTP, 2FA states, and /cancel
    app.add_handler(login_conversation)
    app.add_handler(CommandHandler("logout", logout_handler))

    # ── Part 2: Chat management ────────────────────────────────────────────────
    # /mychats (with multi-select UI), /chats, chatsel:* callbacks
    register_chat_handlers(app)

    # ── Part 3: Archiver core ──────────────────────────────────────────────────
    # /setsource, /settarget, /startarchive, /stoparchive,
    # /archivehistory, /setdefault, /settimer, /archivejobs, archcfg:* callbacks
    register_archiver_handlers(app)

    # ── Subscription gate callback ─────────────────────────────────────────────
    app.add_handler(CallbackQueryHandler(
        handle_subscription_check_callback,
        pattern=r"^check_subscription$",
    ))

    # ── Placeholder stubs (Parts 4–8 will fill these) ─────────────────────────
    from handlers.stubs import stub_handler
    for cmd in ["duplicates", "premium", "search", "translate", "transcribe"]:
        app.add_handler(CommandHandler(cmd, stub_handler))

    # ── Keep-alive health server ───────────────────────────────────────────────
    start_keep_alive()

    logger.info("✅ All handlers registered. Bot polling...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
