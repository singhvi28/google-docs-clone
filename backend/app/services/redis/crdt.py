"""
CRDT update log management, merging, and log checkpointing.
"""
import asyncio
import logging
from typing import List, Optional

from app.config import get_settings
from app.services.redis.connection import (
    _checkpoint_lock_key,
    _updates_key,
    get_redis,
)
from app.services.redis.dirty import mark_document_dirty

logger = logging.getLogger(__name__)
settings = get_settings()


async def append_crdt_update(edit_key: str, update: bytes) -> None:
    """Append a Yjs incremental update to the document's Redis log."""
    r = await get_redis()
    await r.rpush(_updates_key(edit_key), update)
    await mark_document_dirty(edit_key)
    await maybe_checkpoint_crdt_log(edit_key)


async def get_crdt_updates(edit_key: str) -> List[bytes]:
    """Return all accumulated binary updates for a document."""
    r = await get_redis()
    return await r.lrange(_updates_key(edit_key), 0, -1)


async def clear_crdt_updates(edit_key: str) -> None:
    """Truncate the Redis update log."""
    r = await get_redis()
    await r.delete(_updates_key(edit_key))


def merge_crdt_updates(updates: List[bytes]) -> Optional[bytes]:
    """Merge a sequence of Yjs updates into a single state block via pycrdt."""
    if not updates:
        return None
    # Single entry is already a complete state (or baseline seed) — no merge needed
    if len(updates) == 1:
        return updates[0]
    from pycrdt import Doc

    doc = Doc()
    applied = 0
    for update in updates:
        try:
            doc.apply_update(update)
            applied += 1
        except Exception:
            # Skip corrupt / non-Yjs payloads (e.g. stress-test markers)
            logger.warning("Skipping invalid CRDT update (%d bytes)", len(update))
        except BaseException as exc:
            # pycrdt raises PanicException (BaseException, not Exception) on truncated frames
            if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            logger.warning(
                "Skipping invalid CRDT update (%d bytes): %s",
                len(update),
                type(exc).__name__,
            )
    if applied == 0:
        return None
    return doc.get_update()


async def get_merged_crdt_state(edit_key: str) -> Optional[bytes]:
    """Merge the Redis update log into a single CRDT state blob (off event loop)."""
    updates = await get_crdt_updates(edit_key)
    return await asyncio.to_thread(merge_crdt_updates, updates)


async def maybe_checkpoint_crdt_log(edit_key: str) -> bool:
    """
    When the append log reaches CRDT_CHECKPOINT_THRESHOLD entries, merge it
    into a single baseline blob so join/flush stays O(1) in list length.
    """
    r = await get_redis()
    key = _updates_key(edit_key)
    length = await r.llen(key)
    if length < settings.CRDT_CHECKPOINT_THRESHOLD:
        return False

    lock_key = _checkpoint_lock_key(edit_key)
    acquired = await r.set(lock_key, b"1", nx=True, ex=10)
    if not acquired:
        return False

    try:
        updates = await get_crdt_updates(edit_key)
        if len(updates) < settings.CRDT_CHECKPOINT_THRESHOLD:
            return False
        merged = await asyncio.to_thread(merge_crdt_updates, updates)
        if not merged:
            return False
        await cache_crdt_state(edit_key, merged)
        logger.info(
            "Checkpointed CRDT log for %s (%d → 1 entries)",
            edit_key,
            len(updates),
        )
        return True
    finally:
        await r.delete(lock_key)


async def seed_crdt_state_if_empty(edit_key: str, state: bytes) -> None:
    """Seed the update log with a baseline state when the log is empty."""
    r = await get_redis()
    key = _updates_key(edit_key)
    if await r.llen(key) == 0:
        await r.rpush(key, state)


# Backward-compatible aliases used by older call sites / tests
async def cache_crdt_state(edit_key: str, state: bytes) -> None:
    """Replace the update log with a single baseline state."""
    await clear_crdt_updates(edit_key)
    r = await get_redis()
    await r.rpush(_updates_key(edit_key), state)


async def get_cached_crdt_state(edit_key: str) -> Optional[bytes]:
    """Retrieve the merged CRDT state from the Redis update log."""
    return await get_merged_crdt_state(edit_key)


async def delete_crdt_state(edit_key: str) -> None:
    """Remove the cached CRDT update log."""
    await clear_crdt_updates(edit_key)
