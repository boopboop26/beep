"""
database/schemas.py

MongoDB index definitions for all collections.

Call create_indexes(db) once at startup (done automatically by init_db()).
Keeping index definitions here makes them easy to audit and extend.
"""
import logging
from pymongo import IndexModel, ASCENDING, DESCENDING
from pymongo.errors import OperationFailure

logger = logging.getLogger(__name__)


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


async def create_indexes(db) -> None:
    """
    Idempotently create all required indexes across every collection.
    Safe to call on every startup — MongoDB ignores already-existing indexes
    with the same definition.  Conflicts caused by stale auto-named indexes
    are resolved automatically by dropping and recreating.
    """

    # ── users ──────────────────────────────────────────────────────────────
    await _safe_create_indexes(db.users, [
        IndexModel([("user_id", ASCENDING)], unique=True, name="users_user_id_unique"),
        IndexModel([("username", ASCENDING)], name="users_username"),
        IndexModel([("is_premium", ASCENDING)], name="users_is_premium"),
        IndexModel([("created_at", DESCENDING)], name="users_created_at"),
    ])

    # ── archive_jobs ───────────────────────────────────────────────────────
    await _safe_create_indexes(db.archive_jobs, [
        IndexModel([("user_id", ASCENDING)], name="archive_jobs_user_id"),
        IndexModel([("status", ASCENDING)], name="archive_jobs_status"),
        IndexModel([("created_at", DESCENDING)], name="archive_jobs_created_at"),
        IndexModel([("job_type", ASCENDING)], name="archive_jobs_job_type"),
    ])

    # ── duplicate_logs ─────────────────────────────────────────────────────
    await _safe_create_indexes(db.duplicate_logs, [
        IndexModel([("user_id", ASCENDING)], name="duplicate_logs_user_id"),
        IndexModel([("file_hash", ASCENDING)], name="duplicate_logs_file_hash"),
        IndexModel([("created_at", DESCENDING)], name="duplicate_logs_created_at"),
    ])

    # ── premium_users ──────────────────────────────────────────────────────
    await _safe_create_indexes(db.premium_users, [
        IndexModel([("user_id", ASCENDING)], unique=True, name="premium_users_user_id_unique"),
        IndexModel([("expires_at", ASCENDING)], name="premium_users_expires_at"),
        IndexModel([("granted_by", ASCENDING)], name="premium_users_granted_by"),
    ])

    # ── admin_logs ─────────────────────────────────────────────────────────
    await _safe_create_indexes(db.admin_logs, [
        IndexModel([("admin_id", ASCENDING)], name="admin_logs_admin_id"),
        IndexModel([("action", ASCENDING)], name="admin_logs_action"),
        IndexModel([("target_user_id", ASCENDING)], name="admin_logs_target_user_id"),
        IndexModel([("created_at", DESCENDING)], name="admin_logs_created_at"),
    ])

    # ── message_maps ───────────────────────────────────────────────────────
    await _safe_create_indexes(db.message_maps, [
        IndexModel([("user_id", ASCENDING)], name="message_maps_user_id"),
        IndexModel([("job_id", ASCENDING)], name="message_maps_job_id"),
        IndexModel(
            [("original_chat_id", ASCENDING), ("original_msg_id", ASCENDING)],
            name="message_maps_original_lookup",
        ),
        IndexModel(
            [("target_chat_id", ASCENDING), ("forwarded_msg_id", ASCENDING)],
            name="message_maps_forwarded_lookup",
        ),
        IndexModel([("timestamp", DESCENDING)], name="message_maps_timestamp"),
    ])

    # ── archive_logs ───────────────────────────────────────────────────────
    await _safe_create_indexes(db.archive_logs, [
        IndexModel([("user_id", ASCENDING)], name="archive_logs_user_id"),
        IndexModel([("job_id", ASCENDING)], name="archive_logs_job_id"),
        IndexModel([("action", ASCENDING)], name="archive_logs_action"),
        IndexModel([("created_at", DESCENDING)], name="archive_logs_created_at"),
    ])

    logger.info(
        "✅ schemas.py indexes created "
        "(archive_jobs, duplicate_logs, premium_users, admin_logs, "
        "message_maps, archive_logs)"
    )
