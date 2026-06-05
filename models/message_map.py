"""
models/message_map.py

MongoDB document schema for tracking original → forwarded message mappings.

Used to:
  - Forward edited messages as replies to the already-forwarded copy
  - Mark deleted messages in the archive log
  - Prevent duplicate forwarding

Collection: message_maps
"""
from datetime import datetime, timezone


def new_message_map_doc(
    user_id: int,
    job_id,
    original_chat_id: int,
    original_msg_id: int,
    target_chat_id: int,
    forwarded_msg_id: int,
    sender_id: int = None,
) -> dict:
    """
    Maps one original message to its forwarded copy.

    Fields:
        user_id           — the bot user who owns this job
        job_id            — ObjectId of the archive_job document (as string)
        original_chat_id  — source chat
        original_msg_id   — message ID in the source chat
        target_chat_id    — destination chat
        forwarded_msg_id  — message ID in the destination chat
        sender_id         — Telegram user ID of the original sender
        timestamp         — when the forward happened
    """
    return {
        "user_id": user_id,
        "job_id": str(job_id),
        "original_chat_id": original_chat_id,
        "original_msg_id": original_msg_id,
        "target_chat_id": target_chat_id,
        "forwarded_msg_id": forwarded_msg_id,
        "sender_id": sender_id,
        "is_deleted": False,
        "timestamp": datetime.now(timezone.utc),
    }
