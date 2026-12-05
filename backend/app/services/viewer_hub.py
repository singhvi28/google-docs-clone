"""
Per-worker multiplexed Redis Pub/Sub hub for read-only SSE viewers.

Shares ONE Redis Pub/Sub connection and ONE reader task across all viewed
documents on a worker, coalescing `sync_update` deltas per document into
periodic `sync_batch` SSE frames with O(1) fan-out via a bounded ring buffer
and `asyncio.Event` swap.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from app.config import get_settings
from app.services.redis import get_redis

logger = logging.getLogger(__name__)
settings = get_settings()

HISTORY_MAXLEN = 16
CHANNEL_PREFIX = "channel:"


@dataclass
class _DocStream:
    viewers: int = 0
    pending: List[str] = field(default_factory=list)
    flush_task: Optional[asyncio.Task] = None
    seq: int = 0
    history: deque[Tuple[int, str]] = field(
        default_factory=lambda: deque(maxlen=HISTORY_MAXLEN)
    )
    event: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False


class ViewerHub:
    """Multiplexes Redis Pub/Sub channels for all local SSE viewers."""

    def __init__(self) -> None:
        self._docs: Dict[str, _DocStream] = {}
        self._pubsub = None
        self._reader_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    async def subscribe(self, edit_key: str) -> int:
        """Register a viewer for edit_key and return its starting sequence number."""
        async with self._lock:
            doc = self._docs.get(edit_key)
            if doc is not None and not doc.closed:
                doc.viewers += 1
                return doc.seq

            doc = _DocStream(viewers=1)
            self._docs[edit_key] = doc

            channel = f"{CHANNEL_PREFIX}{edit_key}"
            if self._pubsub is None:
                r = await get_redis()
                self._pubsub = r.pubsub()
                await self._pubsub.subscribe(channel)
                self._reader_task = asyncio.create_task(self._reader_loop())
            else:
                await self._pubsub.subscribe(channel)
                if self._reader_task is None or self._reader_task.done():
                    self._reader_task = asyncio.create_task(self._reader_loop())

            return doc.seq

    async def unsubscribe(self, edit_key: str) -> None:
        """Unregister a viewer; tear down channel or shared Pub/Sub when empty."""
        async with self._lock:
            doc = self._docs.get(edit_key)
            if doc is None:
                return
            doc.viewers -= 1
            if doc.viewers > 0:
                return

            self._docs.pop(edit_key, None)
            if doc.flush_task and not doc.flush_task.done():
                doc.flush_task.cancel()
            doc.closed = True
            doc.event.set()

            if self._pubsub is not None:
                try:
                    await self._pubsub.unsubscribe(f"{CHANNEL_PREFIX}{edit_key}")
                except Exception:
                    pass

            if not self._docs:
                await self._teardown_pubsub_locked()

    def poll_or_wait_event(
        self, edit_key: str, last_seq: int
    ) -> Tuple[List[str], int, bool, Optional[asyncio.Event]]:
        """
        Synchronously fetch any flushed SSE frames newer than `last_seq`,
        or return the `asyncio.Event` to await for the next flush.

        Returns `(frames, new_seq, should_close, wait_event)`.
        """
        doc = self._docs.get(edit_key)
        if doc is None or doc.closed:
            return [], last_seq, True, None

        if doc.seq > last_seq:
            if not doc.history:
                return [], last_seq, True, None
            oldest_seq = doc.history[0][0]
            if last_seq + 1 < oldest_seq:
                # Viewer fell >HISTORY_MAXLEN batches behind; close so
                # browser EventSource reconnects for a fresh merged snapshot.
                return [], last_seq, True, None
            frames = [frame for seq, frame in doc.history if seq > last_seq]
            return frames, doc.seq, False, None

        return [], last_seq, False, doc.event

    async def close(self) -> None:
        """Close all streams, flush timers, and the shared Redis Pub/Sub socket."""
        async with self._lock:
            for doc in self._docs.values():
                if doc.flush_task and not doc.flush_task.done():
                    doc.flush_task.cancel()
                doc.closed = True
                doc.event.set()
            self._docs.clear()
            await self._teardown_pubsub_locked()

    async def _teardown_pubsub_locked(self) -> None:
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        pubsub = self._pubsub
        self._pubsub = None
        if pubsub is not None:
            try:
                await pubsub.aclose()
            except Exception:
                pass

    async def _reader_loop(self) -> None:
        pubsub = self._pubsub
        if pubsub is None:
            return
        try:
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue

                raw_ch = message.get("channel")
                if raw_ch is None:
                    continue
                ch = raw_ch.decode() if isinstance(raw_ch, bytes) else str(raw_ch)
                if not ch.startswith(CHANNEL_PREFIX):
                    continue
                edit_key = ch[len(CHANNEL_PREFIX):]

                doc = self._docs.get(edit_key)
                if doc is None or doc.closed:
                    continue

                raw = message.get("data")
                text = raw.decode() if isinstance(raw, bytes) else raw
                try:
                    parsed = json.loads(text)
                except (TypeError, json.JSONDecodeError):
                    continue

                # Viewers only need document deltas, not cursor awareness/approvals
                if parsed.get("type") != "sync_update":
                    continue
                delta = parsed.get("data")
                if not isinstance(delta, str) or not delta:
                    continue

                doc.pending.append(delta)
                if doc.flush_task is None or doc.flush_task.done():
                    delay = max(0.0, settings.VIEWER_BATCH_INTERVAL_MS / 1000.0)
                    doc.flush_task = asyncio.create_task(
                        self._flush_after_delay(edit_key, delay)
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("ViewerHub Redis reader error: %s", exc)
        finally:
            # If docs are still registered when reader exits unexpectedly,
            # mark them closed and wake viewers so EventSource reconnects.
            if self._docs and self._pubsub is pubsub:
                for doc in list(self._docs.values()):
                    if doc.flush_task and not doc.flush_task.done():
                        doc.flush_task.cancel()
                    doc.closed = True
                    doc.event.set()
                self._docs.clear()
                self._pubsub = None
                try:
                    await pubsub.aclose()
                except Exception:
                    pass

    async def _flush_after_delay(self, edit_key: str, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            self._flush_doc(edit_key)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("ViewerHub batch flush failed for %s", edit_key)

    def _flush_doc(self, edit_key: str) -> None:
        doc = self._docs.get(edit_key)
        if doc is None or doc.closed:
            return
        doc.flush_task = None
        if not doc.pending:
            return
        batch = doc.pending
        doc.pending = []

        frame = f'data: {json.dumps({"type": "sync_batch", "updates": batch})}\n\n'
        doc.seq += 1
        doc.history.append((doc.seq, frame))
        old_event = doc.event
        doc.event = asyncio.Event()
        old_event.set()


viewer_hub = ViewerHub()


async def close_viewer_hub() -> None:
    """Shut down the global viewer hub."""
    await viewer_hub.close()


async def reset_viewer_hub_for_tests() -> None:
    """Reset hub state between unit/integration tests."""
    await viewer_hub.close()
