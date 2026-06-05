"""
services/telethon_client.py

Telethon client factory and utilities.

Responsibilities:
  - Build TelegramClient instances with correct API credentials
  - Rate-limiting decorator with exponential backoff on FloodWaitError
  - Human-like random delays between API calls
  - Error handling for banned / restricted accounts

Usage:
    from services.telethon_client import build_client, rate_limited, human_delay

    client = build_client(session_string)
    await client.connect()
"""
import asyncio
import functools
import logging
import random
from typing import Callable, Optional

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import (
    FloodWaitError,
    UserDeactivatedBanError,
    AuthKeyUnregisteredError,
    SessionRevokedError,
)

from config.settings import settings

logger = logging.getLogger(__name__)

# ── Delay constants ────────────────────────────────────────────────────────────
HUMAN_DELAY_MIN = 0.5   # seconds
HUMAN_DELAY_MAX = 2.0   # seconds

# ── Retry constants ────────────────────────────────────────────────────────────
MAX_RETRIES = 5
BACKOFF_BASE = 2        # exponential base


# ── Client factory ─────────────────────────────────────────────────────────────

def build_client(session_string: str = "") -> TelegramClient:
    """
    Create a TelegramClient using the project's API credentials.

    Args:
        session_string: Telethon StringSession string. Pass "" for a fresh session.

    Returns:
        An unconnected TelegramClient instance.
    """
    return TelegramClient(
        StringSession(session_string),
        settings.TELEGRAM_API_ID,
        settings.TELEGRAM_API_HASH,
        # Reduce connection noise
        connection_retries=3,
        retry_delay=1,
        auto_reconnect=True,
    )


# ── Human-like delay ───────────────────────────────────────────────────────────

async def human_delay(
    min_seconds: float = HUMAN_DELAY_MIN,
    max_seconds: float = HUMAN_DELAY_MAX,
) -> None:
    """Sleep for a random duration to mimic human behaviour."""
    delay = random.uniform(min_seconds, max_seconds)
    await asyncio.sleep(delay)


# ── Rate-limiting decorator ────────────────────────────────────────────────────

def rate_limited(func: Callable) -> Callable:
    """
    Decorator that retries an async function on FloodWaitError with
    exponential backoff, and re-raises permanent errors immediately.

    Usage:
        @rate_limited
        async def my_api_call(client, ...):
            ...
    """
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        last_exc = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return await func(*args, **kwargs)
            except FloodWaitError as e:
                wait = e.seconds + random.uniform(1, 5)
                logger.warning(
                    f"FloodWaitError in {func.__name__}: waiting {wait:.1f}s "
                    f"(attempt {attempt}/{MAX_RETRIES})"
                )
                await asyncio.sleep(wait)
                last_exc = e
            except (UserDeactivatedBanError, AuthKeyUnregisteredError, SessionRevokedError) as e:
                # Permanent errors — no point retrying
                logger.error(f"Permanent Telethon error in {func.__name__}: {e}")
                raise
            except Exception as e:
                backoff = (BACKOFF_BASE ** attempt) + random.uniform(0, 1)
                logger.warning(
                    f"Transient error in {func.__name__}: {e} — "
                    f"retrying in {backoff:.1f}s (attempt {attempt}/{MAX_RETRIES})"
                )
                await asyncio.sleep(backoff)
                last_exc = e

        logger.error(f"{func.__name__} failed after {MAX_RETRIES} attempts: {last_exc}")
        raise last_exc

    return wrapper


# ── Safe disconnect helper ─────────────────────────────────────────────────────

async def safe_disconnect(client: Optional[TelegramClient]) -> None:
    """Disconnect a client without raising exceptions."""
    if client is None:
        return
    try:
        await client.disconnect()
    except Exception as e:
        logger.debug(f"safe_disconnect: {e}")
