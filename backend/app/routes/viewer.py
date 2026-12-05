"""
SSE (Server-Sent Events) endpoint for read-only viewers.

Viewers receive an initial merged CRDT snapshot, then batched live deltas via
the per-worker multiplexed ViewerHub (1 Redis Pub/Sub connection per worker),
with periodic SSE keepalive comments so reverse proxies never drop idle streams.
"""
import asyncio
import base64
import logging

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Document
from app.services.redis import (
    get_merged_crdt_state,
    seed_crdt_state_if_empty,
)
from app.services.viewer_hub import viewer_hub

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(tags=["viewer"])


@router.get("/api/view/{view_key}/stream")
async def viewer_sse(view_key: str, request: Request):
    """SSE stream for read-only viewers — initial state then batched live deltas."""
    async with async_session_factory() as db:
        result = await db.execute(
            select(Document).where(Document.view_key == view_key)
        )
        doc = result.scalar_one_or_none()
        if not doc:
            return StreamingResponse(
                iter(['data: {"error": "not_found"}\n\n']),
                media_type="text/event-stream",
                status_code=404,
            )
        edit_key = doc.edit_key
        persisted_state = doc.crdt_state

    async def event_generator():
        # Subscribe BEFORE reading snapshot so no delta is missed during merge
        last_seq = await viewer_hub.subscribe(edit_key)
        try:
            if persisted_state:
                await seed_crdt_state_if_empty(edit_key, persisted_state)

            # Push initial merged state once so the page renders immediately
            state = await get_merged_crdt_state(edit_key)
            if not state and persisted_state:
                state = persisted_state
            if state:
                encoded = base64.b64encode(state).decode()
                yield f'data: {{"type":"state","data":"{encoded}"}}\n\n'
            else:
                yield 'data: {"type":"heartbeat"}\n\n'

            keepalive_s = max(1, settings.VIEWER_KEEPALIVE_INTERVAL_SECONDS)
            while True:
                if await request.is_disconnected():
                    break
                frames, last_seq, should_close, wait_event = (
                    viewer_hub.poll_or_wait_event(edit_key, last_seq)
                )
                if should_close:
                    break
                for frame in frames:
                    yield frame
                if wait_event is not None:
                    try:
                        await asyncio.wait_for(
                            wait_event.wait(),
                            timeout=keepalive_s,
                        )
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Viewer SSE error: %s", e)
        finally:
            await viewer_hub.unsubscribe(edit_key)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
