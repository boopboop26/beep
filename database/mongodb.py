"""
database/mongodb.py
MongoDB Atlas connection + schema definitions for all collections.
Collections:
  users         — registered bot users, login state, premium flag
  sessions      — encrypted Telethon sessions per user
  chats         — user's tracked source/destination chats
  jobs          — archive/forward jobs (pending, running, done, failed)
  logs          — action log (forwarded, duplicates, errors)
  premium       — premium user list with expiry
  subscriptions — which users passed the ads gate check
"""
import logging
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import IndexModel, ASCENDING, DESCENDING
from pymongo.errors import OperationFailure
from config.settings import settings

logger = logging.getLogger(__name__)

_client: AsyncIOMotorClient = None
db = None  # Accessible as: from database.mongodb import db


async def init_db():
    global _client, db
    _client = AsyncIOMotorClient(settings.MONGODB_URI)
    db = _client[settings.MONGODB_DB_NAME]
    await _create_indexes()
    from database.schemas import create_indexes as create_schema_indexes
    await create_schema_indexes(db)
    logger.info(f"✅ MongoDB connected → {settings.MONGODB_DB_NAME}")


async def close_db():
    if _client:
        _client.close()


async def _safe_create_indexes(collection, index_models: list) -> None:
    """
    Create indexes on a collection, handling conflicts where an index with the
    same key pattern already exists under a different name.  When that happens
    we drop all non-_id indexes on the collection and recreate them so the
    authoritative names defined here win.
    """
    try:
        await collection.create_indexes(index_models)
    except OperationFailure as exc:
        # Error code 85 = IndexOptionsConflict (different name, same key pattern)
        # Error code 86 = IndexKeySpecsConflict
        if exc.code in (85, 86) or "already exists with a different name" in str(exc):
            logger.warning(
                "Index conflict on '%s' — dropping existing indexes and recreating. "
                "Error: %s",
                collection.name,
                exc,
            )
            await collection.drop_indexes()
            await collection.create_indexes(index_models)
        else:
            raise


async def _create_indexes():
    """Create all necessary indexes, recovering gracefully from name conflicts."""

    # users
    await _safe_create_indexes(db.users, [
        IndexModel([("user_id", ASCENDING)], unique=True, name="users_user_id_unique"),
        IndexModel([("username", ASCENDING)], name="users_username"),
        IndexModel([("is_premium", ASCENDING)], name="users_is_premium"),
        IndexModel([("created_at", DESCENDING)], name="users_created_at"),
    ])

    # sessions
    await _safe_create_indexes(db.sessions, [
        IndexModel([("user_id", ASCENDING)], unique=True, name="sessions_user_id_unique"),
        IndexModel([("last_active", DESCENDING)], name="sessions_last_active"),
    ])

    # chats
    await _safe_create_indexes(db.chats, [
        IndexModel([("user_id", ASCENDING)], name="chats_user_id"),
        IndexModel([("chat_id", ASCENDING)], name="chats_chat_id"),
        IndexModel([("user_id", ASCENDING), ("chat_id", ASCENDING)], unique=True, name="chats_user_id_chat_id_unique"),
    ])

    # jobs
    await _safe_create_indexes(db.jobs, [
        IndexModel([("user_id", ASCENDING)], name="jobs_user_id"),
        IndexModel([("status", ASCENDING)], name="jobs_status"),
        IndexModel([("created_at", DESCENDING)], name="jobs_created_at"),
        IndexModel([("job_type", ASCENDING)], name="jobs_job_type"),
    ])

    # logs
    await _safe_create_indexes(db.logs, [
        IndexModel([("user_id", ASCENDING)], name="logs_user_id"),
        IndexModel([("action", ASCENDING)], name="logs_action"),
        IndexModel([("created_at", DESCENDING)], name="logs_created_at"),
    ])

    # premium
    await _safe_create_indexes(db.premium, [
        IndexModel([("user_id", ASCENDING)], unique=True, name="premium_user_id_unique"),
        IndexModel([("expires_at", ASCENDING)], name="premium_expires_at"),
    ])

    logger.info("✅ MongoDB indexes created")



# ── Document factories (create new docs with correct shape) ──

def new_user_doc(user_id: int, username: str = None, full_name: str = None) -> dict:
    return {
        "user_id": user_id,
        "username": username,
        "full_name": full_name,
        "is_premium": False,
        "is_admin": False,
        "is_banned": False,
        "test_mode": None,          # None | "premium" | "free"
        "login_state": "none",      # none | pending_phone | pending_otp | logged_in
        "phone_number": None,
        "subscriptions_verified": False,
        "free_restricted_used": 0,
        "default_destination": None,
        "settings": {
            "live_forward": False,
            "forward_with_timer": False,
            "timer_seconds": 2,
            "file_types": ["all"],
        },
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }


def new_session_doc(user_id: int, encrypted_session: str, phone: str) -> dict:
    return {
        "user_id": user_id,
        "encrypted_session": encrypted_session,
        "phone": phone,
        "created_at": datetime.now(timezone.utc),
        "last_active": datetime.now(timezone.utc),
    }


def new_chat_doc(user_id: int, chat_id: int, chat_type: str,
                 title: str, role: str, topic_id: int = None) -> dict:
    """
    role: "source" | "destination" | "both"
    chat_type: "private" | "group" | "supergroup" | "channel"
    """
    return {
        "user_id": user_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "title": title,
        "role": role,
        "topic_id": topic_id,
        "is_active": True,
        "created_at": datetime.now(timezone.utc),
    }


def new_job_doc(user_id: int, job_type: str, payload: dict) -> dict:
    """
    job_type: "archive" | "forward" | "duplicate_check" | "history_forward"
    status: "pending" | "running" | "done" | "failed" | "paused"
    """
    return {
        "user_id": user_id,
        "job_type": job_type,
        "status": "pending",
        "payload": payload,
        "progress": 0,
        "error": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }


def new_log_doc(user_id: int, action: str, details: dict = None) -> dict:
    """
    action: "forwarded" | "duplicate_found" | "duplicate_moved" |
            "download_restricted" | "login" | "logout" | "error" |
            "ban" | "mute" | "kick" | "admin_action"
    """
    return {
        "user_id": user_id,
        "action": action,
        "details": details or {},
        "created_at": datetime.now(timezone.utc),
    }


def new_premium_doc(user_id: int, granted_by: int, expires_at=None) -> dict:
    return {
        "user_id": user_id,
        "granted_by": granted_by,
        "expires_at": expires_at,   # None = lifetime
        "created_at": datetime.now(timezone.utc),
    }


# ── Convenience queries ──

async def get_user(user_id: int) -> dict | None:
    return await db.users.find_one({"user_id": user_id})


async def upsert_user(user_id: int, update_fields: dict):
    update_fields["updated_at"] = datetime.now(timezone.utc)
    await db.users.update_one(
        {"user_id": user_id},
        {"$set": update_fields},
        upsert=True,
    )


async def is_premium(user_id: int) -> bool:
    user = await get_user(user_id)
    if not user:
        return False
    # Check test_mode override
    if user.get("test_mode") == "premium":
        return True
    if user.get("test_mode") == "free":
        return False
    return user.get("is_premium", False)


async def log_action(user_id: int, action: str, details: dict = None):
    doc = new_log_doc(user_id, action, details)
    await db.logs.insert_one(doc)
