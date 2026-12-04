"""
Pending guest editor approval queue management.
"""
from typing import Dict

from app.services.redis.connection import get_redis


async def add_pending_editor(edit_key: str, user_id: str, moniker: str) -> None:
    """Add a user to the pending approval queue for a document."""
    r = await get_redis()
    await r.hset(f"doc:pending:{edit_key}", user_id, moniker)
    # Auto-expire pending requests after 10 minutes
    await r.expire(f"doc:pending:{edit_key}", 600)


async def remove_pending_editor(edit_key: str, user_id: str) -> None:
    """Remove a user from the pending approval queue."""
    r = await get_redis()
    await r.hdel(f"doc:pending:{edit_key}", user_id)


async def get_pending_editors(edit_key: str) -> Dict[str, str]:
    """Get all pending editor requests for a document."""
    r = await get_redis()
    pending = await r.hgetall(f"doc:pending:{edit_key}")
    return {k.decode(): v.decode() for k, v in pending.items()} if pending else {}
