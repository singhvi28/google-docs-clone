"""
Redis connection management, key schema, and base client utilities.
"""
import asyncio
import logging
from typing import Any, Optional

import redis.asyncio as redis

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# Global Redis connection pool
_redis_pool: Optional[redis.Redis] = None

# Redis set keys
DIRTY_SET_KEY = "doc:dirty"
ACTIVE_DOCS_KEY = "doc:active_edit_keys"


def _updates_key(edit_key: str) -> str:
    """Redis list key storing incremental binary Yjs updates for a document."""
    return f"doc:updates:{edit_key}"


def _sessions_key(edit_key: str) -> str:
    """Redis set key storing active editor session IDs for a document."""
    return f"doc:sessions:{edit_key}"


def _session_ttl_key(edit_key: str, session_id: str) -> str:
    """Redis key refreshed by editor heartbeats to track session liveness."""
    return f"doc:session:{edit_key}:{session_id}"


def _checkpoint_lock_key(edit_key: str) -> str:
    """Distributed lock key to prevent concurrent checkpoints for the same document."""
    return f"doc:checkpoint_lock:{edit_key}"


def _decode_member(value: Any) -> str:
    """Safely decode Redis set/hash members into strings."""
    return value.decode() if isinstance(value, bytes) else str(value)


async def get_redis() -> Any:
    """Get or create the global Redis connection."""
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = redis.from_url(
            settings.REDIS_URL,
            encoding="utf-8",
            decode_responses=False,  # We handle binary CRDT data
        )
    return _redis_pool


async def close_redis() -> None:
    """Close the Redis connection pool."""
    global _redis_pool
    if _redis_pool is not None:
        if hasattr(_redis_pool, "close"):
            res = _redis_pool.close()
            if asyncio.iscoroutine(res):
                await res
        _redis_pool = None
