"""
Active editor presence tracking, heartbeat TTLs, and zombie session sweeping.
"""
import logging
from typing import List, Optional, Set

from app.config import get_settings
from app.services.redis.connection import (
    ACTIVE_DOCS_KEY,
    _decode_member,
    _session_ttl_key,
    _sessions_key,
    get_redis,
)

logger = logging.getLogger(__name__)
settings = get_settings()


async def get_active_editor_count(edit_key: str) -> int:
    """Get the number of active editors for a document."""
    r = await get_redis()
    return int(await r.scard(_sessions_key(edit_key)))


async def register_editor_session(edit_key: str, session_id: str) -> int:
    """Register a live editor session and return the new active count."""
    r = await get_redis()
    await r.sadd(_sessions_key(edit_key), session_id)
    await r.set(
        _session_ttl_key(edit_key, session_id),
        b"1",
        ex=settings.SESSION_TTL_SECONDS,
    )
    await r.sadd(ACTIVE_DOCS_KEY, edit_key)
    return await get_active_editor_count(edit_key)


async def heartbeat_editor_session(edit_key: str, session_id: str) -> bool:
    """Refresh the session TTL. Returns False if the session is no longer registered."""
    r = await get_redis()
    if not await r.sismember(_sessions_key(edit_key), session_id):
        return False
    await r.set(
        _session_ttl_key(edit_key, session_id),
        b"1",
        ex=settings.SESSION_TTL_SECONDS,
    )
    return True


async def unregister_editor_session(edit_key: str, session_id: str) -> int:
    """Remove a session and return the remaining active count."""
    r = await get_redis()
    await r.srem(_sessions_key(edit_key), session_id)
    await r.delete(_session_ttl_key(edit_key, session_id))
    count = await get_active_editor_count(edit_key)
    if count <= 0:
        await r.delete(_sessions_key(edit_key))
        await r.srem(ACTIVE_DOCS_KEY, edit_key)
        return 0
    return count


async def sweep_stale_editor_sessions() -> List[str]:
    """
    Drop sessions whose TTL key expired. Returns edit_keys that became empty
    (callers should flush those documents to Postgres).
    """
    r = await get_redis()
    empty_keys: List[str] = []
    active = await r.smembers(ACTIVE_DOCS_KEY)
    for ek_raw in active:
        edit_key = _decode_member(ek_raw)
        sessions = await r.smembers(_sessions_key(edit_key))
        for sid_raw in sessions:
            sid = _decode_member(sid_raw)
            if not await r.exists(_session_ttl_key(edit_key, sid)):
                await r.srem(_sessions_key(edit_key), sid)
                logger.info("Swept stale editor session %s on %s", sid, edit_key)
        if await get_active_editor_count(edit_key) == 0:
            await r.delete(_sessions_key(edit_key))
            await r.srem(ACTIVE_DOCS_KEY, edit_key)
            empty_keys.append(edit_key)
    return empty_keys


# Backward-compatible wrappers (generate ephemeral session ids when omitted)
async def increment_editor_count(edit_key: str, session_id: Optional[str] = None) -> int:
    """Increment and return the active editor count."""
    import uuid

    return await register_editor_session(edit_key, session_id or str(uuid.uuid4()))


async def decrement_editor_count(edit_key: str, session_id: Optional[str] = None) -> int:
    """
    Decrement and return the active editor count.

    Prefer unregister_editor_session with an explicit session_id. Without one,
    removes an arbitrary session (legacy test helper).
    """
    if session_id is not None:
        return await unregister_editor_session(edit_key, session_id)

    r = await get_redis()
    members: Set = await r.smembers(_sessions_key(edit_key))
    if not members:
        return 0
    sid = _decode_member(next(iter(members)))
    return await unregister_editor_session(edit_key, sid)
