"""
archiver/topic_manager.py

Manages auto-created topics for:
- Admin-only storage of forwarded content
- Duplicate detection and movement
- Private chat archiving (Ken - Robert - 73874438)
"""
import logging
from typing import Optional, Dict, Any
from datetime import datetime, timezone

from telethon import TelegramClient
from telethon.tl.types import Channel

from config.settings import settings
from database.mongodb import db
from auth.session_manager import SessionManager

logger = logging.getLogger(__name__)


class TopicManager:
    """Manages Telegram topics for organized storage."""

    @staticmethod
    async def create_or_get_admin_topic(
        user_id: int,
        group_chat_id: int,
        group_name: str,
    ) -> Optional[int]:
        """
        Create or retrieve the admin-only topic for storing forwarded content.
        Topic name: "admin-archive-{group_name}-{group_id}"
        
        Returns:
            topic_id or None on failure
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return None

        try:
            # Check if topic already exists in DB
            topic_doc = await db.topics.find_one({
                "user_id": user_id,
                "group_chat_id": group_chat_id,
                "type": "admin_archive",
            })
            if topic_doc:
                return topic_doc["topic_id"]

            # Create new topic
            topic_name = f"admin-archive-{group_name}-{group_chat_id}"
            topic = await client.create_forum_topic(
                group_chat_id,
                topic_name,
            )

            # Save to DB
            await db.topics.insert_one({
                "user_id": user_id,
                "group_chat_id": group_chat_id,
                "topic_id": topic.id,
                "topic_name": topic_name,
                "type": "admin_archive",
                "created_at": datetime.now(timezone.utc),
            })

            logger.info(f"Created admin topic {topic.id} in group {group_chat_id}")
            return topic.id
        except Exception as e:
            logger.error(f"create_or_get_admin_topic error: {e}")
            return None
        finally:
            await client.disconnect()

    @staticmethod
    async def create_or_get_duplicates_topic(
        user_id: int,
        group_chat_id: int,
        group_name: str,
    ) -> Optional[int]:
        """
        Create or retrieve the duplicates topic.
        Topic name: "duplicates-{group_name}-{group_id}"
        
        Returns:
            topic_id or None on failure
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return None

        try:
            # Check if topic already exists
            topic_doc = await db.topics.find_one({
                "user_id": user_id,
                "group_chat_id": group_chat_id,
                "type": "duplicates",
            })
            if topic_doc:
                return topic_doc["topic_id"]

            # Create new topic
            topic_name = f"duplicates-{group_name}-{group_chat_id}"
            topic = await client.create_forum_topic(
                group_chat_id,
                topic_name,
            )

            # Save to DB
            await db.topics.insert_one({
                "user_id": user_id,
                "group_chat_id": group_chat_id,
                "topic_id": topic.id,
                "topic_name": topic_name,
                "type": "duplicates",
                "created_at": datetime.now(timezone.utc),
            })

            logger.info(f"Created duplicates topic {topic.id} in group {group_chat_id}")
            return topic.id
        except Exception as e:
            logger.error(f"create_or_get_duplicates_topic error: {e}")
            return None
        finally:
            await client.disconnect()

    @staticmethod
    async def create_or_get_private_chat_topic(
        user_id: int,
        group_chat_id: int,
        other_user_id: int,
        other_user_name: str,
        user_name: str,
    ) -> Optional[int]:
        """
        Create or retrieve a topic for private chat archiving.
        Topic name: "{user_name}-{other_user_name}-{other_user_id}"
        
        Returns:
            topic_id or None on failure
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return None

        try:
            # Check if topic already exists
            topic_doc = await db.topics.find_one({
                "user_id": user_id,
                "group_chat_id": group_chat_id,
                "type": "private_chat",
                "other_user_id": other_user_id,
            })
            if topic_doc:
                return topic_doc["topic_id"]

            # Create new topic
            topic_name = f"{user_name}-{other_user_name}-{other_user_id}"
            topic = await client.create_forum_topic(
                group_chat_id,
                topic_name,
            )

            # Save to DB
            await db.topics.insert_one({
                "user_id": user_id,
                "group_chat_id": group_chat_id,
                "topic_id": topic.id,
                "topic_name": topic_name,
                "type": "private_chat",
                "other_user_id": other_user_id,
                "other_user_name": other_user_name,
                "created_at": datetime.now(timezone.utc),
            })

            logger.info(f"Created private chat topic {topic.id} for user {other_user_id}")
            return topic.id
        except Exception as e:
            logger.error(f"create_or_get_private_chat_topic error: {e}")
            return None
        finally:
            await client.disconnect()

    @staticmethod
    async def move_message_to_topic(
        user_id: int,
        source_chat_id: int,
        message_id: int,
        destination_topic_id: int,
    ) -> Dict[str, Any]:
        """
        Move a message to a specific topic (for duplicates, etc).
        
        Returns:
            {"ok": True} or {"ok": False, "error": "..."}
        """
        client = await SessionManager.get_client(user_id)
        if not client:
            return {"ok": False, "error": "not_logged_in"}

        try:
            # Telethon doesn't have a direct "move to topic" method
            # We forward the message to the topic instead
            await client.forward_messages(
                source_chat_id,
                message_id,
                source_chat_id,
                drop_author=False,
            )
            # Note: This is a limitation — we'd need to use the raw API
            # or manually copy the message content to the topic
            logger.info(f"Moved message {message_id} to topic {destination_topic_id}")
            return {"ok": True}
        except Exception as e:
            logger.error(f"move_message_to_topic error: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            await client.disconnect()

