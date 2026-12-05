import asyncio
import json

import pytest

from app.services import viewer_hub as vh_mod
from app.services.viewer_hub import HISTORY_MAXLEN, ViewerHub


class FakeSharedPubSub:
    """In-memory multi-channel PubSub simulating redis.asyncio.PubSub."""

    def __init__(self, fail_with: Exception | None = None):
        self.subscribed_channels: set[str] = set()
        self.unsubscribed_channels: list[str] = []
        self.closed = False
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue()
        self._fail_with = fail_with

    async def subscribe(self, *channels: str) -> None:
        for ch in channels:
            self.subscribed_channels.add(ch)

    async def unsubscribe(self, *channels: str) -> None:
        for ch in channels:
            self.subscribed_channels.discard(ch)
            self.unsubscribed_channels.append(ch)

    async def push(self, channel: str, payload: dict) -> None:
        await self._queue.put({
            "type": "message",
            "channel": channel.encode(),
            "data": json.dumps(payload).encode(),
        })

    async def listen(self):
        if self._fail_with is not None:
            raise self._fail_with
        while not self.closed:
            msg = await self._queue.get()
            if msg is None:
                break
            yield msg

    async def aclose(self) -> None:
        self.closed = True
        await self._queue.put(None)


class FakeRedisFactory:
    def __init__(self, pubsub: FakeSharedPubSub):
        self.pubsub_calls = 0
        self._pubsub = pubsub

    def pubsub(self):
        self.pubsub_calls += 1
        return self._pubsub


@pytest.mark.asyncio
async def test_multiple_viewers_and_docs_share_single_pubsub(monkeypatch):
    fake_ps = FakeSharedPubSub()
    fake_redis = FakeRedisFactory(fake_ps)

    async def fake_get_redis():
        return fake_redis

    monkeypatch.setattr(vh_mod, "get_redis", fake_get_redis)
    hub = ViewerHub()

    seq_a1 = await hub.subscribe("doc-a")
    seq_a2 = await hub.subscribe("doc-a")
    seq_b1 = await hub.subscribe("doc-b")

    assert seq_a1 == 0 and seq_a2 == 0 and seq_b1 == 0
    assert fake_redis.pubsub_calls == 1
    assert fake_ps.subscribed_channels == {"channel:doc-a", "channel:doc-b"}

    await hub.unsubscribe("doc-a")
    assert "channel:doc-a" in fake_ps.subscribed_channels
    assert not fake_ps.closed

    await hub.unsubscribe("doc-a")
    assert "channel:doc-a" not in fake_ps.subscribed_channels
    assert not fake_ps.closed

    await hub.unsubscribe("doc-b")
    assert fake_ps.closed


@pytest.mark.asyncio
async def test_burst_coalesces_into_sync_batch_and_filters_awareness(monkeypatch):
    fake_ps = FakeSharedPubSub()
    fake_redis = FakeRedisFactory(fake_ps)

    async def fake_get_redis():
        return fake_redis

    monkeypatch.setattr(vh_mod, "get_redis", fake_get_redis)
    monkeypatch.setattr(vh_mod.settings, "VIEWER_BATCH_INTERVAL_MS", 30)

    hub = ViewerHub()
    try:
        last_seq = await hub.subscribe("doc-burst")

        # Publish awareness + 3 sync_updates in quick succession
        await fake_ps.push("channel:doc-burst", {"type": "awareness", "data": "cur"})
        await fake_ps.push(
            "channel:doc-burst",
            {"type": "awareness_batch", "cursors": [{"data": "c1", "_sid": "s1"}]},
        )
        await fake_ps.push(
            "channel:doc-burst", {"type": "sync_update", "data": "ZA==", "_sid": "ed1"}
        )
        await fake_ps.push(
            "channel:doc-burst", {"type": "sync_update", "data": "ZQ==", "_sid": "ed1"}
        )
        await fake_ps.push(
            "channel:doc-burst", {"type": "sync_update", "data": "Zg==", "_sid": "ed2"}
        )

        _, _, should_close, ev = hub.poll_or_wait_event("doc-burst", last_seq)
        assert not should_close
        assert ev is not None
        await asyncio.wait_for(ev.wait(), timeout=1.0)

        frames, new_seq, should_close, next_ev = hub.poll_or_wait_event(
            "doc-burst", last_seq
        )
        assert not should_close
        assert next_ev is None
        assert new_seq == 1
        assert len(frames) == 1
        assert frames[0].startswith("data: ") and frames[0].endswith("\n\n")
        payload = json.loads(frames[0][6:])
        assert payload == {"type": "sync_batch", "updates": ["ZA==", "ZQ==", "Zg=="]}
        assert "_sid" not in frames[0]
    finally:
        await hub.close()


@pytest.mark.asyncio
async def test_slow_viewer_falling_behind_ring_triggers_clean_close(monkeypatch):
    fake_ps = FakeSharedPubSub()
    fake_redis = FakeRedisFactory(fake_ps)

    async def fake_get_redis():
        return fake_redis

    monkeypatch.setattr(vh_mod, "get_redis", fake_get_redis)
    hub = ViewerHub()
    try:
        slow_seq = await hub.subscribe("doc-slow")
        doc = hub._docs["doc-slow"]

        # Flush more than HISTORY_MAXLEN batches without the slow viewer polling
        for i in range(HISTORY_MAXLEN + 3):
            doc.pending.append(f"delta-{i}")
            hub._flush_doc("doc-slow")

        frames, _, should_close, _ = hub.poll_or_wait_event("doc-slow", slow_seq)
        assert frames == []
        assert should_close is True
    finally:
        await hub.close()


@pytest.mark.asyncio
async def test_redis_reader_error_marks_streams_closed_and_wakes_viewers(monkeypatch):
    fake_ps = FakeSharedPubSub(fail_with=ConnectionError("redis dropped"))
    fake_redis = FakeRedisFactory(fake_ps)

    async def fake_get_redis():
        return fake_redis

    monkeypatch.setattr(vh_mod, "get_redis", fake_get_redis)
    hub = ViewerHub()
    try:
        last_seq = await hub.subscribe("doc-err")
        # Let reader task fail and wake waiters
        await asyncio.sleep(0.05)

        frames, _, should_close, _ = hub.poll_or_wait_event("doc-err", last_seq)
        assert frames == []
        assert should_close is True
        assert fake_ps.closed
    finally:
        await hub.close()
