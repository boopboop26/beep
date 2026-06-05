"""
services/message_handler.py

Real-time message event handler for live forwarding.

Registers Telethon event handlers on a user's client to:
  - Listen for new messages in selected source chats
  - Forward them to the configured target chat(s)
  - Handle edited messages (forward as reply to original)
  - Handle deleted messages (mark in logs)
  - Store metadata in message_maps

Each user's live-forwarding session is represented by a LiveSession object
that holds the Telethon client and the active job documents.

Usage:
    from services.message_handler import LiveSessionManager

    await LiveSessionManager.start(user_id, job_doc)
    await LiveSessionManager.stop(user_id, job_id)
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from telethon import TelegramClient, events
from telethon.tl.types import Message

from database.mongodb import db
from services.forwarder import Forwarder
from services.session_manager import pool

logger = logging.getLogger(__name__)


class _LiveSession:
    """
    Holds the state for one user's live-forwarding setup.

    A single user may have multiple active jobs (different source→target pairs).
    All jobs share the same Telethon client (the user's account).
    """

    def __init__(self, user_id: int, client: TelegramClient):
        self.user_id = user_id
        self.client = client
        # job_id (str) → Forwarder
        self.forwarders: dict[str, Forwarder] = {}
        # source_chat_id → list of job_ids watching it
        self.source_map: dict[int, list[str]] = {}

    def add_job(self, job_doc: dict) -> None:
        job_id = str(job_doc["_id"])
        if job_id in self.forwarders:
            return  # already registered

        fwd = Forwarder(self.client, job_doc)
        self.forwarders[job_id] = fwd

        src = job_doc["source_chat_id"]
        self.source_map.setdefault(src, [])
        if job_id not in self.source_map[src]:
            self.source_map[src].append(job_id)

    def remove_job(self, job_id: str) -> None:
        fwd = self.forwarders.pop(job_id, None)
        if fwd:
            src = fwd.source_chat_id
            ids = self.source_map.get(src, [])
            if job_id in ids:
                ids.remove(job_id)
            if not ids:
                self.source_map.pop(src, None)

    def get_forwarders_for_source(self, chat_id: int) -> list[Forwarder]:
        job_ids = self.source_map.get(chat_id, [])
        return [self.forwarders[jid] for jid in job_ids if jid in self.forwarders]

    def is_empty(self) -> bool:
        return len(self.forwarders) == 0


class _LiveSessionManager:
    """
    Manages all active live-forwarding sessions across all users.
    """

    def __init__(self):
        # user_id → _LiveSession
        self._sessions: dict[int, _LiveSession] = {}

    async def start(self, user_id: int, job_doc: dict) -> bool:
        """
        Start live forwarding for a job.

        Returns True if successfully started, False otherwise.
        """
        job_id = str(job_doc["_id"])

        # Get or create the live session for this user
        session = self._sessions.get(user_id)

        if session is None:
            client = await pool.get(user_id)
            if client is None:
                logger.error(f"Cannot start live session for user {user_id}: no valid client")
                return False

            session = _LiveSession(user_id, client)
            self._sessions[user_id] = session

            # Register Telethon event handlers on this client
            self._register_handlers(session)

        session.add_job(job_doc)

        # Update job status in DB
        await db.archive_jobs.update_one(
            {"_id": job_doc["_id"]},
            {"$set": {"status": "active", "updated_at": datetime.now(timezone.utc)}},
        )

        logger.info(f"Live forwarding started: user={user_id} job={job_id}")
        return True

    async def stop(self, user_id: int, job_id: str) -> bool:
        """
        Stop live forwarding for a specific job.

        Returns True if the job was found and stopped.
        """
        session = self._sessions.get(user_id)
        if session is None:
            return False

        session.remove_job(job_id)

        # Update job status in DB
        from bson import ObjectId
        try:
            oid = ObjectId(job_id)
        except Exception:
            oid = job_id

        await db.archive_jobs.update_one(
            {"_id": oid},
            {"$set": {"status": "paused", "updated_at": datetime.now(timezone.utc)}},
        )

        # If no more jobs for this user, clean up the session
        if session.is_empty():
            self._sessions.pop(user_id, None)
            logger.info(f"Live session closed for user {user_id} (no active jobs)")

        logger.info(f"Live forwarding stopped: user={user_id} job={job_id}")
        return True

    async def stop_all(self, user_id: int) -> int:
        """Stop all live jobs for a user. Returns count stopped."""
        session = self._sessions.pop(user_id, None)
        if session is None:
            return 0

        count = len(session.forwarders)
        job_ids = list(session.forwarders.keys())

        from bson import ObjectId
        for jid in job_ids:
            try:
                oid = ObjectId(jid)
            except Exception:
                oid = jid
            await db.archive_jobs.update_one(
                {"_id": oid},
                {"$set": {"status": "paused", "updated_at": datetime.now(timezone.utc)}},
            )

        logger.info(f"Stopped all {count} live job(s) for user {user_id}")
        return count

    def is_live(self, user_id: int, job_id: str) -> bool:
        session = self._sessions.get(user_id)
        return session is not None and job_id in session.forwarders

    def _register_handlers(self, session: _LiveSession) -> None:
        """Attach Telethon event handlers to the session's client."""
        client = session.client

        @client.on(events.NewMessage())
        async def on_new_message(event):
            chat_id = event.chat_id
            forwarders = session.get_forwarders_for_source(chat_id)
            if not forwarders:
                return

            message: Message = event.message
            for fwd in forwarders:
                try:
                    success = await fwd.forward_message(message)
                    if success:
                        await fwd.sleep_timer()
                except Exception as e:
                    logger.error(
                        f"on_new_message error for user={session.user_id} "
                        f"job={fwd.job_id}: {e}"
                    )

        @client.on(events.MessageEdited())
        async def on_message_edited(event):
            chat_id = event.chat_id
            forwarders = session.get_forwarders_for_source(chat_id)
            if not forwarders:
                return

            message: Message = event.message
            for fwd in forwarders:
                try:
                    await fwd.forward_edit(message)
                except Exception as e:
                    logger.error(
                        f"on_message_edited error for user={session.user_id} "
                        f"job={fwd.job_id}: {e}"
                    )

        @client.on(events.MessageDeleted())
        async def on_message_deleted(event):
            # event.deleted_ids is a list of deleted message IDs
            # event.chat_id may be None for private chats
            chat_id = getattr(event, "chat_id", None)
            if chat_id is None:
                return

            forwarders = session.get_forwarders_for_source(chat_id)
            if not forwarders:
                return

            for msg_id in event.deleted_ids:
                for fwd in forwarders:
                    try:
                        await fwd.mark_deleted(msg_id)
                    except Exception as e:
                        logger.error(
                            f"on_message_deleted error for user={session.user_id} "
                            f"job={fwd.job_id}: {e}"
                        )


# Singleton — import this everywhere
LiveSessionManager = _LiveSessionManager()
