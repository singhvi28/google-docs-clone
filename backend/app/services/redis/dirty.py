"""
Tracking for dirty documents that require periodic persistence to PostgreSQL.
"""
from typing import List

from app.services.redis.connection import (
    DIRTY_SET_KEY,
    _decode_member,
    get_redis,
)


async def mark_document_dirty(edit_key: str) -> None:
    """Mark a document as having in-memory Redis updates that need saving to DB."""
    r = await get_redis()
    await r.sadd(DIRTY_SET_KEY, edit_key)


async def clear_document_dirty(edit_key: str) -> None:
    """Remove a document from the dirty set after flushing to PostgreSQL."""
    r = await get_redis()
    await r.srem(DIRTY_SET_KEY, edit_key)


async def get_dirty_documents() -> List[str]:
    """Retrieve all document edit_keys that have unflushed changes."""
    r = await get_redis()
    members = await r.smembers(DIRTY_SET_KEY)
    return [_decode_member(m) for m in members]
