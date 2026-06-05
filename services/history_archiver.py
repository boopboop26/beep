"""
services/history_archiver.py

Historical content archiving engine.

Fetches message history from a source chat (with pagination) and forwards
filtered messages to the target chat.  Progress updates are sent back to
the user via the bot's send_message callback.

Filters supported:
  - file_types: ["photo", "video", "audio", "document", "voice", "all"]
  - date_from / date_to: datetime objects (UTC)
  - message_ids: explicit list of message IDs to forward

Usage:
    from services.history_archiver import HistoryArchiver

    archiver = HistoryArchiver(
        client=client,
        job_doc=job_doc,
        progress_callback=my_async_callback,   # async fn(current, total, msg)
    )
    await archiver.run()
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Callable, List, Optional

from telethon import TelegramClient
from telethon.tl.types import (
    Message,
    MessageMediaPhoto,
    MessageMediaDocument,
    DocumentAttributeAudio,
    DocumentAttributeVideo,
)

from database.mongodb import db
from models.archive_job import new_archive_log_doc
from services.forwarder import Forwarder
from services.telethon_client import human_delay

logger = logging.getLogger(__name__)

# How many messages to fetch per Telegram API call
PAGE_SIZE = 100

# How often (in forwarded messages) to send a progress update
PROGRESS_INTERVAL = 25


class HistoryArchiver:
    """
    Archives historical messages from source_chat → target_chat.

    Args:
        client:            Connected TelegramClient (user's account).
        job_doc:           The archive_job MongoDB document.
        progress_callback: Optional async callable(current, total, status_msg).
                           Called every PROGRESS_INTERVAL messages.
    """

    def __init__(
        self,
        client: TelegramClient,
        job_doc: dict,
        progress_callback: Optional[Callable] = None,
    ):
        self.client = client
        self.job_doc = job_doc
        self.job_id = job_doc.get("_id")
        self.user_id: int = job_doc["user_id"]
        self.source_chat_id: int = job_doc["source_chat_id"]
        self.target_chat_id: int = job_doc["target_chat_id"]
        self.filters: dict = job_doc.get("filters", {"file_types": ["all"]})
        self.timer_seconds: float = job_doc.get("timer_seconds", 1.0)
        self.progress_callback = progress_callback
        self.forwarder = Forwarder(client, job_doc)

    # ── Public API ─────────────────────────────────────────────────────────────

    async def run(
        self,
        message_ids: Optional[List[int]] = None,
        min_id: int = 0,
        max_id: int = 0,
    ) -> dict:
        """
        Run the history archiving job.

        Args:
            message_ids: If provided, only forward these specific message IDs.
            min_id:      Start from this message ID (0 = beginning).
            max_id:      Stop at this message ID (0 = latest).

        Returns:
            {"forwarded": int, "failed": int, "skipped": int}
        """
        await self._set_job_status("running")
        await self._log("history_started", {
            "source_chat_id": self.source_chat_id,
            "target_chat_id": self.target_chat_id,
            "filters": self.filters,
        })

        stats = {"forwarded": 0, "failed": 0, "skipped": 0}

        try:
            if message_ids:
                await self._forward_by_ids(message_ids, stats)
            else:
                await self._forward_history(min_id, max_id, stats)
        except asyncio.CancelledError:
            logger.info(f"[job {self.job_id}] History archiving cancelled")
            await self._set_job_status("paused")
            raise
        except Exception as e:
            logger.error(f"[job {self.job_id}] History archiving error: {e}")
            await self._set_job_status("failed")
            await self._log("failed", {"error": str(e)})
            return stats

        await self._set_job_status("completed")
        await self._log("history_completed", stats)

        if self.progress_callback:
            total = stats["forwarded"] + stats["failed"] + stats["skipped"]
            await self.progress_callback(
                stats["forwarded"],
                total,
                f"✅ Done! Forwarded {stats['forwarded']}, "
                f"failed {stats['failed']}, skipped {stats['skipped']}.",
            )

        return stats

    # ── Internal ───────────────────────────────────────────────────────────────

    async def _forward_history(self, min_id: int, max_id: int, stats: dict) -> None:
        """Paginate through message history and forward matching messages."""
        offset_id = max_id if max_id else 0
        total_fetched = 0
        total_forwarded = 0

        date_from = self.filters.get("date_from")
        date_to = self.filters.get("date_to")

        while True:
            kwargs = {
                "entity": self.source_chat_id,
                "limit": PAGE_SIZE,
                "offset_id": offset_id,
                "reverse": False,  # newest first, then we reverse the page
            }
            if min_id:
                kwargs["min_id"] = min_id

            messages = await self.client.get_messages(**kwargs)

            if not messages:
                break

            # Process oldest-first within each page for chronological order
            page = list(reversed(messages))

            for msg in page:
                if not isinstance(msg, Message):
                    continue

                total_fetched += 1

                # Date filter
                if date_from and msg.date and msg.date < date_from:
                    continue
                if date_to and msg.date and msg.date > date_to:
                    continue

                # File type filter
                if not self._passes_filter(msg):
                    stats["skipped"] += 1
                    continue

                success = await self.forwarder.forward_message(msg)
                if success:
                    stats["forwarded"] += 1
                    total_forwarded += 1
                    await self.forwarder.sleep_timer()
                else:
                    stats["failed"] += 1

                # Progress update
                if total_forwarded > 0 and total_forwarded % PROGRESS_INTERVAL == 0:
                    if self.progress_callback:
                        await self.progress_callback(
                            total_forwarded,
                            None,  # total unknown during pagination
                            f"⏳ Archiving… {total_forwarded} forwarded so far",
                        )

            # Prepare next page
            offset_id = messages[-1].id
            if len(messages) < PAGE_SIZE:
                break  # Last page

            await human_delay(0.5, 1.5)

    async def _forward_by_ids(self, message_ids: List[int], stats: dict) -> None:
        """Forward a specific list of message IDs."""
        total = len(message_ids)

        for i, msg_id in enumerate(message_ids, start=1):
            try:
                messages = await self.client.get_messages(
                    self.source_chat_id, ids=msg_id
                )
                msg = messages if isinstance(messages, Message) else (
                    messages[0] if messages else None
                )

                if msg is None:
                    stats["skipped"] += 1
                    continue

                if not self._passes_filter(msg):
                    stats["skipped"] += 1
                    continue

                success = await self.forwarder.forward_message(msg)
                if success:
                    stats["forwarded"] += 1
                    await self.forwarder.sleep_timer()
                else:
                    stats["failed"] += 1

                if i % PROGRESS_INTERVAL == 0 and self.progress_callback:
                    await self.progress_callback(
                        i, total,
                        f"⏳ Archiving {i}/{total} messages…",
                    )

            except Exception as e:
                logger.warning(f"[job {self.job_id}] Skipping msg {msg_id}: {e}")
                stats["failed"] += 1

            await human_delay(0.3, 0.8)

    def _passes_filter(self, msg: Message) -> bool:
        """Return True if the message matches the configured file type filter."""
        file_types = self.filters.get("file_types", ["all"])
        if "all" in file_types:
            return True

        media = msg.media
        if media is None:
            return "text" in file_types

        if isinstance(media, MessageMediaPhoto):
            return "photo" in file_types

        if isinstance(media, MessageMediaDocument):
            doc = media.document
            attrs = getattr(doc, "attributes", [])
            for attr in attrs:
                if isinstance(attr, DocumentAttributeAudio):
                    if getattr(attr, "voice", False):
                        return "voice" in file_types
                    return "audio" in file_types
                if isinstance(attr, DocumentAttributeVideo):
                    if getattr(attr, "round_message", False):
                        return "video" in file_types
                    return "video" in file_types
            # Generic document
            return "document" in file_types

        return True  # Unknown media type — include by default

    async def _set_job_status(self, status: str) -> None:
        await db.archive_jobs.update_one(
            {"_id": self.job_id},
            {"$set": {"status": status, "updated_at": datetime.now(timezone.utc)}},
        )

    async def _log(self, action: str, details: dict) -> None:
        doc = new_archive_log_doc(
            user_id=self.user_id,
            job_id=self.job_id,
            action=action,
            details=details,
        )
        await db.archive_logs.insert_one(doc)
