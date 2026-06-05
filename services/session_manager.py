"""
services/session_manager.py

Multi-user Telethon session management.

This is a thin re-export layer that delegates to auth.session_manager
(which already handles encryption, MongoDB storage, and client creation)
while adding:
  - In-memory connection pool so we don't reconnect on every request
  - Session validation helper
  - Stale session cleanup (>30 days inactive)

The pool maps user_id → connected TelegramClient.
Clients are evicted when disconnected or when the session is deleted.

Usage:
    from services.session_manager import pool

    client = await pool.get(user_id)
    if client is None:
        # user not logged in or session invalid
        ...
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from telethon import TelegramClient
from telethon.errors import (
    AuthKeyUnregisteredError,
    SessionRevokedError,
    UserDeactivatedBanError,
)

from auth.session_manager import SessionManager as _BaseSessionManager
from database.mongodb import db
from services.telethon_client import safe_disconnect

logger = logging.getLogger(__name__)

SESSION_MAX_AGE_DAYS = 30


# ── Connection pool ────────────────────────────────────────────────────────────

class _ClientPool:
    """
    In-memory pool of connected TelegramClient instances keyed by user_id.

    Thread-safety: asyncio single-threaded — no locks needed.
    """

    def __init__(self):
        self._pool: dict[int, TelegramClient] = {}

    async def get(self, user_id: int) -> Optional[TelegramClient]:
        """
        Return a connected, authorized client for user_id.

        1. Check the in-memory pool first.
        2. If not pooled (or disconnected), load from MongoDB via SessionManager.
        3. Return None if no valid session exists.
        """
        client = self._pool.get(user_id)

        if client is not None:
            # Verify the pooled client is still alive
            try:
                if client.is_connected() and await client.is_user_authorized():
                    return client
            except Exception:
                pass
            # Stale — evict and reload
            await safe_disconnect(client)
            self._pool.pop(user_id, None)

        # Load from MongoDB
        client = await _BaseSessionManager.get_client(user_id)
        if client is not None:
            self._pool[user_id] = client

        return client

    async def release(self, user_id: int) -> None:
        """
        Disconnect and remove a client from the pool.
        Call this after a one-off operation that doesn't need a persistent connection.
        """
        client = self._pool.pop(user_id, None)
        await safe_disconnect(client)

    async def evict(self, user_id: int) -> None:
        """
        Evict a user's client from the pool without disconnecting gracefully.
        Used when a session is deleted (logout).
        """
        self._pool.pop(user_id, None)

    async def close_all(self) -> None:
        """Disconnect all pooled clients (call on shutdown)."""
        for uid, client in list(self._pool.items()):
            await safe_disconnect(client)
        self._pool.clear()


# Singleton pool — import this everywhere
pool = _ClientPool()


# ── Session validation ─────────────────────────────────────────────────────────

async def validate_session(user_id: int) -> bool:
    """
    Verify that the stored session is still valid with Telegram.
    Returns True if valid, False otherwise (and cleans up the bad session).
    """
    client = await pool.get(user_id)
    if client is None:
        return False

    try:
        authorized = await client.is_user_authorized()
        if not authorized:
            await _BaseSessionManager.delete_session(user_id)
            await pool.evict(user_id)
            return False
        return True
    except (AuthKeyUnregisteredError, SessionRevokedError, UserDeactivatedBanError) as e:
        logger.warning(f"Session for user {user_id} is permanently invalid: {e}")
        await _BaseSessionManager.delete_session(user_id)
        await pool.evict(user_id)
        return False
    except Exception as e:
        logger.error(f"validate_session error for user {user_id}: {e}")
        return False


# ── Stale session cleanup ──────────────────────────────────────────────────────

async def cleanup_stale_sessions() -> int:
    """
    Delete sessions that have been inactive for more than SESSION_MAX_AGE_DAYS.
    Returns the number of sessions deleted.

    Call this periodically (e.g. once a day via a background task).
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=SESSION_MAX_AGE_DAYS)
    result = await db.sessions.delete_many({"last_active": {"$lt": cutoff}})
    count = result.deleted_count
    if count:
        logger.info(f"Cleaned up {count} stale session(s) older than {SESSION_MAX_AGE_DAYS} days")
    return count


# ── Convenience re-exports from base SessionManager ───────────────────────────

is_logged_in = _BaseSessionManager.is_logged_in
save_session = _BaseSessionManager.save_session
delete_session = _BaseSessionManager.delete_session
