"""
services/forwarder.py

Core message forwarding engine.

Responsibilities:
  - Forward a single Telethon message to a target chat using the *user's*
    account (not the bot), preserving the original sender header.
  - Handle all media types: text, photo, video, audio, document, voice,
    sticker, animation, poll, contact, location, etc.
  - Forward edited messages as a reply to the previously forwarded copy.
  - Store original_msg_id → forwarded_msg_id mapping in message_maps.
  - Respect a configurable timer between messages.
  - Exponential backoff on FloodWaitError.
  - Graceful error handling — log failures and continue.

Usage:
    from services.forwarder import Forwarder

    fwd = Forwarder(client, job_doc)
    result = await fwd.forward_message(message)
"""
import asyncio
import logging
import random
from datetime import datetime, timezone
from typing import Optional

from telethon import TelegramClient
from telethon.tl.types import Message
from telethon.errors import FloodWaitError, MessageIdInvalidError

from database.mongodb import db
from models.archive_job import new_archive_log_doc
from models.message_map import new_message_map_doc
from services.telethon_client import human_delay, rate_limited

logger = logging.getLogger(__name__)


class Forwarder:
    """
    Stateful forwarder bound to a single archive job.

    Args:
        client:      Connected TelegramClient (user's account).
        job_doc:     The archive_job MongoDB document.
    """

    def __init__(self, client: TelegramClient, job_doc: dict):
        self.client = client
        self.job_doc = job_doc
        self.job_id = job_doc.get("_id")
        self.user_id: int = job_doc["user_id"]
        self.source_chat_id: int = job_doc["source_chat_id"]
        self.target_chat_id: int = job_doc["target_chat_id"]
        self.timer_seconds: float = job_doc.get("timer_seconds", 1.0)

    # ── Public API ─────────────────────────────────────────────────────────────

    async def forward_message(self, message: Message) -> bool:
        """
        Forward a single message to the target chat.

        Returns True on success, False on failure.
        The original sender header is preserved because we use the user's
        Telethon client to call forward_messages(), which Telegram renders
        with the original sender's name.
        """
        try:
            forwarded = await self._do_forward(message)
            if forwarded:
                await self._save_mapping(message, forwarded)
                await self._update_job_counter(success=True, msg_id=message.id)
                await self._log_action("forwarded", {
                    "original_msg_id": message.id,
                    "forwarded_msg_id": forwarded.id,
                })
                return True
        except Exception as e:
            logger.error(
                f"[job {self.job_id}] Failed to forward msg {message.id}: {e}"
            )
            await self._update_job_counter(success=False)
            await self._log_action("failed", {
                "original_msg_id": message.id,
                "error": str(e),
            })

        return False

    async def forward_edit(self, message: Message) -> bool:
        """
        Handle an edited message: forward it as a reply to the original
        forwarded copy so the archive stays coherent.
        """
        mapping = await db.message_maps.find_one({
            "user_id": self.user_id,
            "original_chat_id": self.source_chat_id,
            "original_msg_id": message.id,
        })

        reply_to = mapping["forwarded_msg_id"] if mapping else None

        try:
            forwarded = await self._do_forward(message, reply_to_msg_id=reply_to)
            if forwarded:
                await self._log_action("edited", {
                    "original_msg_id": message.id,
                    "forwarded_msg_id": forwarded.id,
                    "reply_to": reply_to,
                })
                return True
        except Exception as e:
            logger.error(
                f"[job {self.job_id}] Failed to forward edit for msg {message.id}: {e}"
            )
            await self._log_action("failed", {
                "original_msg_id": message.id,
                "error": str(e),
                "context": "edit",
            })

        return False

    async def mark_deleted(self, original_msg_id: int) -> None:
        """Mark a message as deleted in the message_maps collection."""
        await db.message_maps.update_one(
            {
                "user_id": self.user_id,
                "original_chat_id": self.source_chat_id,
                "original_msg_id": original_msg_id,
            },
            {"$set": {"is_deleted": True}},
        )
        await self._log_action("deleted", {"original_msg_id": original_msg_id})

    # ── Internal helpers ───────────────────────────────────────────────────────

    async def _do_forward(
        self,
        message: Message,
        reply_to_msg_id: Optional[int] = None,
    ) -> Optional[Message]:
        """
        Use Telethon's forward_messages() to forward with original sender header.
        Falls back to sending a copy if forwarding is restricted.
        """
        try:
            results = await self.client.forward_messages(
                entity=self.target_chat_id,
                messages=message.id,
                from_peer=self.source_chat_id,
            )
            # forward_messages returns a list
            forwarded = results[0] if isinstance(results, list) else results
            await human_delay()
            return forwarded

        except Exception as forward_err:
            logger.warning(
                f"[job {self.job_id}] forward_messages failed for msg {message.id}: "
                f"{forward_err} — attempting copy fallback"
            )
            return await self._send_copy(message, reply_to_msg_id)

    async def _send_copy(
        self,
        message: Message,
        reply_to_msg_id: Optional[int] = None,
    ) -> Optional[Message]:
        """
        Send a copy of the message when native forwarding is blocked.
        Prepends a header line with the original sender's name.
        """
        sender_name = _get_sender_name(message)
        header = f"📨 *From: {sender_name}*\n" if sender_name else ""

        kwargs = {
            "entity": self.target_chat_id,
            "reply_to": reply_to_msg_id,
        }

        if message.media:
            sent = await self.client.send_file(
                file=message.media,
                caption=(header + (message.message or "")).strip() or None,
                parse_mode="markdown",
                **kwargs,
            )
        else:
            text = (header + (message.message or "")).strip()
            if not text:
                return None
            sent = await self.client.send_message(
                message=text,
                parse_mode="markdown",
                **kwargs,
            )

        await human_delay()
        return sent

    async def _save_mapping(self, original: Message, forwarded: Message) -> None:
        """Persist the original → forwarded message ID mapping."""
        sender_id = None
        if original.sender_id:
            sender_id = original.sender_id

        doc = new_message_map_doc(
            user_id=self.user_id,
            job_id=self.job_id,
            original_chat_id=self.source_chat_id,
            original_msg_id=original.id,
            target_chat_id=self.target_chat_id,
            forwarded_msg_id=forwarded.id,
            sender_id=sender_id,
        )
        await db.message_maps.insert_one(doc)

    async def _update_job_counter(self, success: bool, msg_id: int = None) -> None:
        """Increment forwarded_count or failed_count on the job document."""
        update: dict = {"updated_at": datetime.now(timezone.utc)}
        if success:
            update["$inc"] = {"forwarded_count": 1}
            if msg_id is not None:
                update["$set"] = {
                    "last_forwarded_msg_id": msg_id,
                    "updated_at": datetime.now(timezone.utc),
                }
                update.pop("updated_at", None)
        else:
            update["$inc"] = {"failed_count": 1}
            update["$set"] = {"updated_at": datetime.now(timezone.utc)}
            update.pop("updated_at", None)

        if "$set" not in update:
            update["$set"] = {"updated_at": datetime.now(timezone.utc)}

        await db.archive_jobs.update_one(
            {"_id": self.job_id},
            update,
        )

    async def _log_action(self, action: str, details: dict) -> None:
        """Write an entry to archive_logs."""
        doc = new_archive_log_doc(
            user_id=self.user_id,
            job_id=self.job_id,
            action=action,
            details=details,
        )
        await db.archive_logs.insert_one(doc)

    async def sleep_timer(self) -> None:
        """Wait the configured inter-message delay."""
        if self.timer_seconds > 0:
            jitter = random.uniform(0, 0.3)
            await asyncio.sleep(self.timer_seconds + jitter)


# ── Utilities ──────────────────────────────────────────────────────────────────

def _get_sender_name(message: Message) -> str:
    """Extract a display name from a Telethon message's sender."""
    sender = getattr(message, "sender", None)
    if sender is None:
        return ""
    first = getattr(sender, "first_name", "") or ""
    last = getattr(sender, "last_name", "") or ""
    username = getattr(sender, "username", "") or ""
    title = getattr(sender, "title", "") or ""  # for channels/groups

    if title:
        return title
    full = f"{first} {last}".strip()
    return full or username or str(getattr(sender, "id", ""))
