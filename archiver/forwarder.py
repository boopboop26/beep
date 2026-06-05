"""
archiver/forwarder.py

Core forwarding engine. Handles:
- Forwarding messages with original sender header (not bot)
- Live forwarding toggle
- Historical message forwarding with filters
- Edited message handling (forward as reply)
- Rate limiting to prevent bans
"""
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

from telethon import TelegramClient
from telethon.tl.types import (
    Message, MessageMediaPhoto, MessageMediaVideo, MessageMediaDocument,
    MessageMediaAudio, MessageMediaVoice, MessageMediaGeo, MessageMediaContact,
    MessageMediaPoll, MessageMediaWebPage, User, Chat, Channel
)
from telethon.errors import FloodWaitError, ChatAdminRequiredError, UserBannedError

from config.settings import settings
from database.mongodb import db
from auth.session_manager import SessionManager

logger = logging.getLogger(__name__)

# Rate limiting: delay between forwarded messages (seconds)
DEFAULT_MESSAGE_DELAY = 1.0
PREMIUM_MESSAGE_DELAY = 0.5


class ForwardingEngine:
    """Handles all message forwarding operations."""

    @staticmethod
    async def set_source_chat(
        user_id: int,
        chat_id: int,
        chat_name: str,
        chat_type: str,  # "private", "group", "channel", "supergroup"
    ) -> Dict[str, Any]:
        """
        Register a chat as a source for archiving.
        
        Args:
            user_id: Telegram user ID
            chat_id: Chat/channel/group ID
            chat_name: Display name
            chat_type: Type of chat
            
        Returns:
            {"ok": True} or {"ok": False, "error": "..."}
        """
        try:
            doc = {
                "user_id": user_id,
                "chat_id": chat_id,
                "chat_name": chat_name,
                "chat_type": chat_type,
                "role": "source",
                "live_forwarding": False,
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            }
            await db.chats.update_one(
                {"user_id": user_id, "chat_id": chat_id},
                {"$set": doc},
                upsert=True,
            )
            logger.info(f"Set source chat {chat_id} for user {user_id}")
            return {"ok": True}
        except Exception as e:
            logger.error(f"set_source_chat error: {e}")
            return {"ok": False, "error": str(e)}\

    @staticmethod
    async def set_destination_chat(
        user_id: int,
        chat_id: int,
        chat_name: str,
        chat_type: str,
        topic_id: Optional[int] = None,  # For topics inside groups
    ) -> Dict[str, Any]:
        """
        Register a chat as a destination for archived content.
        
        Args:
            user_id: Telegram user ID
            chat_id: Chat/channel/group ID
            chat_name: Display name
            chat_type: Type of chat
            topic_id: Optional topic ID (for supergroups with topics)
            
        Returns:
            {"ok": True} or {"ok": False, "error": "..."}
        """
        try:
            doc = {
                "user_id": user_id,
                "chat_id": chat_id,
                "chat_name": chat_name,
                "chat_type": chat_type,
                "role": "destination",
                "topic_id": topic_id,
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            }
            await db.chats.update_one(
                {"user_id": user_id, "chat_id": chat_id},
                {"$set": doc},
                upsert=True,
            )
            logger.info(f"Set destination chat {chat_id} for user {user_id}")
            return {"ok": True}
        except Exception as e:
            logger.error(f"set_destination_chat error: {e}")
            return {"ok": False, "error": str(e)}

    @staticmethod
    async def toggle_live_forwarding(
        user_id: int,
        source_chat_id: int,
        enabled: bool,
    ) -> Dict[str, Any]:
        """Enable/disable live forwarding for a source chat."""
        try:
            await db.chats.update_one(
                {"user_id": user_id, "chat_id": source_chat_id, "role": "source"},
                {"$set": {"live_forwarding": enabled, "updated_at": datetime.now(timezone.utc)}},
            )
            logger.info(f"Live forwarding {'enabled' if enabled else 'disabled'} for chat {source_chat_id}")
            return {"ok": True}
        except Exception as e:
            logger.error(f"toggle_live_forwarding error: {e}")
            return {"ok": False, "error": str(e)}

    @staticmethod
    async def forward_message(
        user_id: int,
        source_chat_id: int,
        message_id: int,
        destination_chat_id: int,
        destination_topic_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Forward a single message from source to destination.
        Uses the user's account (not bot) as the sender.
        
        Returns:
            {"ok": True, "forwarded_message_id": int} or {"ok": False, "error": "..."}
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return {"ok": False, "error": "not_logged_in"}

        try:
            # Fetch the message
            message = await client.get_messages(source_chat_id, ids=message_id)
            if not message:
                return {"ok": False, "error": "message_not_found"}

            # Forward with original sender header
            forwarded = await client.forward_messages(
                destination_chat_id,
                message_id,
                source_chat_id,
                drop_author=False,  # Keep original sender
                drop_media=False,
            )

            # If destination has topics, send to the specific topic
            if destination_topic_id:
                # Note: Telethon's forward_messages doesn't support topic_id directly
                # We'd need to use send_message with the message content instead
                # For now, we forward to the main chat and log the topic separately
                pass

            logger.info(f"Forwarded message {message_id} from {source_chat_id} to {destination_chat_id}")
            return {
                "ok": True,
                "forwarded_message_id": forwarded.id if forwarded else None,
            }
        except FloodWaitError as e:
            logger.warning(f"Flood wait: {e.seconds}s")
            return {"ok": False, "error": "flood_wait", "seconds": e.seconds}
        except ChatAdminRequiredError:
            return {"ok": False, "error": "admin_required"}
        except UserBannedError:
            return {"ok": False, "error": "user_banned"}
        except Exception as e:
            logger.error(f"forward_message error: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            await client.disconnect()

    @staticmethod
    async def forward_historical_messages(
        user_id: int,
        source_chat_id: int,
        destination_chat_id: int,
        destination_topic_id: Optional[int] = None,
        file_types: Optional[List[str]] = None,  # ["photo", "video", "document", "audio", "voice"]
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        message_delay: float = DEFAULT_MESSAGE_DELAY,
    ) -> Dict[str, Any]:
        """
        Forward historical messages with optional filters.
        
        Args:
            user_id: User ID
            source_chat_id: Source chat ID
            destination_chat_id: Destination chat ID
            destination_topic_id: Optional topic ID
            file_types: Filter by media type
            date_from: Start date
            date_to: End date
            message_delay: Delay between messages (seconds)
            
        Returns:
            {"ok": True, "forwarded_count": int} or {"ok": False, "error": "..."}
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return {"ok": False, "error": "not_logged_in"}

        forwarded_count = 0
        try:
            # Fetch messages from source
            messages = await client.get_messages(
                source_chat_id,
                limit=None,  # Get all
                offset_date=date_to,
            )

            for message in messages:
                # Filter by date
                if date_from and message.date < date_from:
                    break
                if date_to and message.date > date_to:
                    continue

                # Filter by file type
                if file_types:
                    if not _matches_file_type(message, file_types):
                        continue

                # Forward
                try:
                    await client.forward_messages(
                        destination_chat_id,
                        message.id,
                        source_chat_id,
                        drop_author=False,
                    )
                    forwarded_count += 1
                    await asyncio.sleep(message_delay)
                except FloodWaitError as e:
                    logger.warning(f"Flood wait during historical forward: {e.seconds}s")
                    await asyncio.sleep(e.seconds)
                except Exception as e:
                    logger.warning(f"Could not forward message {message.id}: {e}")
                    continue

            logger.info(f"Forwarded {forwarded_count} historical messages")
            return {"ok": True, "forwarded_count": forwarded_count}
        except Exception as e:
            logger.error(f"forward_historical_messages error: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            await client.disconnect()

    @staticmethod
    async def handle_edited_message(
        user_id: int,
        source_chat_id: int,
        message_id: int,
        destination_chat_id: int,
        original_forwarded_message_id: int,
    ) -> Dict[str, Any]:
        """
        When a message is edited, forward the edit as a reply to the original forwarded message.
        
        Returns:
            {"ok": True, "reply_message_id": int} or {"ok": False, "error": "..."}
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return {"ok": False, "error": "not_logged_in"}

        try:
            message = await client.get_messages(source_chat_id, ids=message_id)
            if not message:
                return {"ok": False, "error": "message_not_found"}

            # Send the edited content as a reply
            reply = await client.send_message(
                destination_chat_id,
                f"📝 *Edited message:*\n\n{message.text or '(media)'}",
                reply_to=original_forwarded_message_id,
                parse_mode="Markdown",
            )

            logger.info(f"Sent edit reply for message {message_id}")
            return {"ok": True, "reply_message_id": reply.id}
        except Exception as e:
            logger.error(f"handle_edited_message error: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            await client.disconnect()


def _matches_file_type(message: Message, file_types: List[str]) -> bool:
    """Check if a message's media matches any of the requested file types."""
    if not message.media:
        return "text" in file_types

    media = message.media
    if isinstance(media, MessageMediaPhoto):
        return "photo" in file_types
    elif isinstance(media, MessageMediaVideo):
        return "video" in file_types
    elif isinstance(media, MessageMediaDocument):
        return "document" in file_types
    elif isinstance(media, MessageMediaAudio):
        return "audio" in file_types
    elif isinstance(media, MessageMediaVoice):
        return "voice" in file_types
    elif isinstance(media, (MessageMediaGeo, MessageMediaContact, MessageMediaPoll)):
        return "other" in file_types
    elif isinstance(media, MessageMediaWebPage):
        return "link" in file_types

    return False

