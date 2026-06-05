"""
models/archive_job.py

MongoDB document schema and helpers for archive jobs.

An archive job represents a configured forwarding task:
  - source_chat_id  → where messages come from
  - target_chat_id  → where messages go
  - is_live         → whether real-time forwarding is active
  - status          → active | paused | completed | failed

Collections: archive_jobs
"""
from datetime import datetime, timezone
from typing import Optional


def new_archive_job_doc(
    user_id: int,
    source_chat_id: int,
    target_chat_id: int,
    is_live: bool = False,
    timer_seconds: float = 1.0,
    filters: Optional[dict] = None,
) -> dict:
    """
    Create a new archive job document.

    filters dict shape:
        {
            "file_types": ["photo", "video", "audio", "document", "voice", "all"],
            "date_from":  datetime | None,
            "date_to":    datetime | None,
        }
    """
    now = datetime.now(timezone.utc)
    return {
        "user_id": user_id,
        "source_chat_id": source_chat_id,
        "target_chat_id": target_chat_id,
        "is_live": is_live,
        # active | paused | completed | failed
        "status": "active" if is_live else "pending",
        "timer_seconds": timer_seconds,
        "filters": filters or {"file_types": ["all"], "date_from": None, "date_to": None},
        "forwarded_count": 0,
        "failed_count": 0,
        "last_forwarded_msg_id": None,
        "created_at": now,
        "updated_at": now,
    }


def new_archive_log_doc(
    user_id: int,
    job_id,
    action: str,
    details: Optional[dict] = None,
) -> dict:
    """
    action: "forwarded" | "skipped" | "failed" | "started" | "stopped" |
            "history_started" | "history_completed" | "edited" | "deleted"
    """
    return {
        "user_id": user_id,
        "job_id": str(job_id),
        "action": action,
        "details": details or {},
        "created_at": datetime.now(timezone.utc),
    }
